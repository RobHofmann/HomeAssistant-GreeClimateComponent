"""A fake aiomqtt client, for the MQTT transport.

This is the one place in the suite where the wire is replaced. MQTT needs a
broker, and running one in a unit test costs more than it proves. What the
transport itself does is worth testing: which topics it subscribes to, how it
matches a response to the request that is waiting, how it counts devices on one
connection, and what it does with a pushed status.

So the broker is faked and everything above it is real. The class below has the
same surface as `aiomqtt.Client` for the parts the transport uses.

`FakeMqttBroker` goes one step further, for the config flow tests. It hands
every request to a `FakeGreeDevice` and sends the reply back on the response
topic, so a bind over the cloud runs the real protocol end to end. It can also
refuse the connection, as the Gree broker does with a stale token, and it can
accept only some tokens, as the Gree broker does after a new login. And it can
send an extra reply before the real one, as the Gree cloud does when it sends
a late copy of an earlier reply.
"""

import asyncio
from collections.abc import Callable
import json
from types import TracebackType
from typing import TYPE_CHECKING, Any, NamedTuple, Self, override

from aiogree.helpers import gree_encrypt_pack
from aiomqtt.exceptions import MqttConnectError
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

if TYPE_CHECKING:
    from .device import FakeGreeDevice

# The MQTT 3.1.1 return code for a refused user name or password.
CONNACK_NOT_AUTHORIZED = 5


def connack_reason(name: str) -> ReasonCode:
    """Return a CONNACK reason the way paho 2 reports it, also for MQTT 3.1.1.

    paho turns the 3.1.1 return code 4 into "Bad user name or password"
    (code 134), so that is what aiomqtt puts in `MqttConnectError.rc`.
    """
    return ReasonCode(PacketTypes.CONNACK, name)


class FakeMqttMessage:
    """One message, shaped like the aiomqtt one."""

    def __init__(self, topic: str, payload: str) -> None:
        """Hold a topic and a payload."""
        self.topic = topic
        self.payload = payload.encode()


class FakeMqttClient:
    """Stands in for `aiomqtt.Client`."""

    # Every client built during one test, newest last.
    instances: list[FakeMqttClient] = []

    def __init__(self, **kwargs: Any) -> None:
        """Record how the transport configured the client."""
        self.options = kwargs
        self.subscriptions: list[str] = []
        self.unsubscriptions: list[str] = []
        self.published: list[tuple[str, str]] = []
        self.entered = False
        self.exited = False

        self._queue: asyncio.Queue[FakeMqttMessage] = asyncio.Queue()
        FakeMqttClient.instances.append(self)

    async def __aenter__(self) -> Self:
        """Open the connection."""
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the connection."""
        self.exited = True

    async def subscribe(self, topic: str, qos: int = 0) -> None:
        """Follow a topic."""
        self.subscriptions.append(topic)

    async def unsubscribe(self, topic: str) -> None:
        """Stop following a topic."""
        self.unsubscriptions.append(topic)

    async def publish(self, topic: str, payload: str, qos: int = 0) -> None:
        """Send one message."""
        self.published.append((topic, payload))

    def deliver(self, topic: str, payload: str) -> None:
        """Hand a message to the receive loop, as a broker would."""
        self._queue.put_nowait(FakeMqttMessage(topic, payload))

    @property
    def messages(self) -> FakeMqttMessages:
        """The stream the transport reads in its receive loop."""
        return FakeMqttMessages(self._queue)


class FakeMqttMessages:
    """An endless stream of messages, like the aiomqtt one."""

    def __init__(self, queue: asyncio.Queue[FakeMqttMessage]) -> None:
        """Read from this queue."""
        self._queue = queue

    def __aiter__(self) -> Self:
        """Iterate over the messages."""
        return self

    async def __anext__(self) -> FakeMqttMessage:
        """Wait for the next message."""
        return await self._queue.get()


class ExtraReply(NamedTuple):
    """A reply the broker sends once, before the reply to a matching request."""

    # Tells from the decrypted request pack whether this is the request.
    when: Callable[[dict[str, Any]], bool]
    # The plain reply pack. The broker encrypts it. None for a copy.
    pack: dict[str, Any] | None
    # True to encrypt with the generic key, as a bind reply. False for the
    # session key, as every reply after the bind.
    generic_key: bool
    # For a copy: tells from a decrypted request pack whose reply to send
    # again. The broker sends the reply to the last such request, byte for
    # byte. None for a reply built from pack.
    copy_of: Callable[[dict[str, Any]], bool] | None = None


class FakeMqttBroker:
    """A broker that answers every request with a fake device.

    Install `client` in place of `aiomqtt.Client`. Each client the code under
    test builds is kept in `clients`, so a test can tell which connections are
    still open when a flow or an entry is done.
    """

    def __init__(self) -> None:
        """Start with no devices and a broker that accepts every login."""
        self.devices: dict[str, FakeGreeDevice] = {}
        # Refuse every connection with this reason
        self.refuse_connect = False
        self.refuse_reason: int | ReasonCode = CONNACK_NOT_AUTHORIZED
        # When set, only these tokens may connect. The others get "Bad user
        # name or password", as a token that a newer login replaced.
        self.accepted_tokens: set[str] | None = None
        self.clients: list[BrokerClient] = []
        # Replies to send before the real reply, oldest first. See send_before
        # and send_copy_before.
        self.extra_replies: list[ExtraReply] = []
        # Every reply of a device, oldest first: the controller MAC, the
        # decrypted request pack and the reply exactly as it went on the wire.
        # See send_copy_before.
        self.sent_replies: list[tuple[str, dict[str, Any], str]] = []

    def add(self, device: FakeGreeDevice, mac_controller: str | None = None) -> None:
        """Answer the requests for one controller MAC with this device."""
        self.devices[mac_controller or device.mac] = device

    def send_before(
        self,
        when: Callable[[dict[str, Any]], bool],
        pack: dict[str, Any],
        *,
        generic_key: bool = False,
    ) -> None:
        """Send this reply pack before the reply to a request that `when` accepts.

        The Gree cloud can send one reply two or three times, so a copy of an
        earlier reply can arrive while the next request waits. This puts such a
        copy on the response topic, right before the real reply. Each extra
        reply is sent once. They are used in the order they were added: only
        the oldest one that is left is checked against each request.
        """
        self.extra_replies.append(ExtraReply(when, pack, generic_key))

    def send_copy_before(
        self,
        when: Callable[[dict[str, Any]], bool],
        copy_of: Callable[[dict[str, Any]], bool],
    ) -> None:
        """Send an earlier reply again, before the reply to a request that `when` accepts.

        The reply sent again is the one to the last request that `copy_of`
        accepts, byte for byte, as the Gree cloud sends a copy. A reply that
        send_before builds from a dict is encrypted again and need not be the
        same string. It shares the queue of send_before, so the same order
        rules hold. Nothing is sent when no earlier request matches.
        """
        self.extra_replies.append(ExtraReply(when, None, False, copy_of))

    def client(self, **kwargs: Any) -> BrokerClient:
        """Build a client, the way `aiomqtt.Client(...)` does."""
        client = BrokerClient(self, **kwargs)
        self.clients.append(client)
        return client

    def open_clients(self) -> list[BrokerClient]:
        """Return the clients that connected and did not disconnect."""
        return [c for c in self.clients if c.entered and not c.exited]


class BrokerClient(FakeMqttClient):
    """A fake client whose requests reach a fake device."""

    def __init__(self, broker: FakeMqttBroker, **kwargs: Any) -> None:
        """Remember the broker this client talks to."""
        super().__init__(**kwargs)
        self.broker = broker

    @override
    async def __aenter__(self) -> Self:
        """Open the connection, unless the broker refuses the login."""
        if self.broker.refuse_connect:
            raise MqttConnectError(self.broker.refuse_reason)
        accepted = self.broker.accepted_tokens
        if accepted is not None and self.options.get("password") not in accepted:
            raise MqttConnectError(connack_reason("Bad user name or password"))
        return await super().__aenter__()

    @override
    async def publish(self, topic: str, payload: str, qos: int = 0) -> None:
        """Send one message, and deliver the reply of the device it is for."""
        await super().publish(topic, payload, qos)

        kind, _, mac = topic.partition("/")
        device = self.broker.devices.get(mac)
        if kind != "request" or device is None:
            return

        envelope = json.loads(payload)
        device.requests.append(envelope)

        known = len(device.packs)
        reply = device.handle(envelope)

        # The device records the pack it could decrypt, so a new one is the
        # pack of this request.
        request_pack = device.packs[-1] if len(device.packs) > known else None
        if request_pack is not None:
            self._send_extra_reply(mac, device, request_pack)

        if reply is not None:
            raw_reply = json.dumps(reply)
            if request_pack is not None:
                self.broker.sent_replies.append((mac, request_pack, raw_reply))
            self.deliver(f"response/{mac}", raw_reply)

    def _send_extra_reply(
        self, mac: str, device: FakeGreeDevice, request_pack: dict[str, Any]
    ) -> None:
        """Send the oldest extra reply that is left, if it is for this request."""
        extras = self.broker.extra_replies
        if not extras or not extras[0].when(request_pack):
            return

        extra = extras.pop(0)
        if extra.copy_of is not None:
            self._send_copy(mac, extra.copy_of)
            return

        cipher = (
            device.generic_cipher() if extra.generic_key else device.session_cipher()
        )
        envelope = gree_encrypt_pack({"t": "pack", "pack": extra.pack}, cipher)
        self.deliver(f"response/{mac}", json.dumps(envelope))

    def _send_copy(self, mac: str, copy_of: Callable[[dict[str, Any]], bool]) -> None:
        """Send the reply to the last request of this MAC that copy_of accepts."""
        for sent_mac, request_pack, raw_reply in reversed(self.broker.sent_replies):
            if sent_mac == mac and copy_of(request_pack):
                self.deliver(f"response/{mac}", raw_reply)
                return
