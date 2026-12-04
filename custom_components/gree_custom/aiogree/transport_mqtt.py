"""Handles MQTT connections."""

import asyncio
from collections import defaultdict
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import json
import logging
import random
import ssl
from typing import override

import aiomqtt

from .cloud_api import GreeRegion
from .errors import GreeRuntimeError
from .transport import GreeBaseTransport

_LOGGER = logging.getLogger(__name__)


MQTT_SERVERS = {
    GreeRegion.AU: "mqtt-au.gree.com",
    GreeRegion.CN: "mqtt-cn.gree.com",
    GreeRegion.AS: "mqtt-as.gree.com",
    GreeRegion.EU: "mqtt-eu.gree.com",
    GreeRegion.IN: "mqtt-in.gree.com",
    GreeRegion.LA: "mqtt-la.gree.com",
    GreeRegion.ME: "mqtt-me.gree.com",
    GreeRegion.US: "mqtt-na.gree.com",
    GreeRegion.RU: "mqtt-ru.gree.com",
    GreeRegion.SA: "mqtt-sa.gree.com",
}


# The cloud sends one reply two or three times, 10 to 100 ms apart, so a copy
# of an earlier reply can answer a later request, also two requests later. A
# response whose encrypted pack is the same as a response taken from that
# controller less than this many seconds ago may be such a copy.
_COPY_WINDOW = 2.0
# How long a request waits for another response after it got a possible copy.
# The copies come 7 to 100 ms after the next request and the real reply 140 to
# 400 ms after it, so the real reply comes well within this time. When no
# other response comes, the request takes the held one. See docs/protocol.md,
# section Cloud.
_SETTLE_DELAY = 0.8


@dataclass(slots=True)
class _PendingRequest:
    """A request that waits for its response."""

    future: asyncio.Future[str]
    # The response topics that may complete it, as lowercase segments.
    topics: set[tuple[str, ...]]
    # The check of the response content, None to take any response.
    is_reply: Callable[[str], bool] | None
    # A response that may be a copy of the previous reply. The request takes
    # it when no other response comes within _SETTLE_DELAY.
    held: str | None = None
    # The timer that takes the held response.
    settle_timer: asyncio.TimerHandle | None = None

    def cancel_settle_timer(self) -> None:
        """Stop the timer of the held response, if there is one."""
        if self.settle_timer is not None:
            self.settle_timer.cancel()
            self.settle_timer = None


class GreeMqttTransport(GreeBaseTransport):
    """MQTT transport."""

    batch_support = True
    # The bind goes to the Gree relay server, which uses V1 for every unit.
    # Another version only costs a timeout, see docs/protocol.md.
    bind_fallback = False
    # The cloud sends one reply two or three times, so a late copy can answer
    # a later request. See docs/protocol.md, section Cloud.
    repeats_replies = True
    # The units publish their status on the status topic on their own.
    pushes_status = True

    def __init__(
        self,
        user_id: str,
        token: str,
        region: GreeRegion,
        port: int = 1984,
        keepalive: int = 60,
        timeout: float = 10.0,
    ) -> None:
        """Initialize the MQTT transport object."""
        super().__init__()

        self._user_id = user_id
        self._token = token
        self._region = region
        self._port = port

        self._timeout = timeout
        self._keepalive = keepalive

        # Stable for the lifetime of this MQTT session.
        self._cid = str(random.randint(1_000_000_000, 9_999_999_999))

        self._client: aiomqtt.Client | None = None
        self._connected = False

        self._receive_task: asyncio.Task | None = None

        # One lock and one pending request per controller MAC, in lowercase.
        # Requests to different controllers run in parallel. Requests to one
        # controller wait for each other, also for its sub-units: they may all
        # answer on response/<controller>, so two waiting requests there could
        # not tell their responses apart.
        self._request_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._pending: dict[str, _PendingRequest] = {}
        # Per controller MAC, in lowercase: the encrypted packs of the
        # responses that completed a request less than _COPY_WINDOW ago, each
        # with the loop time it came. A response with one of these packs may
        # be a copy of it.
        self._recent_replies: dict[str, dict[str, float]] = {}

    @override
    def __str__(self) -> str:
        """Representation of the MQTT transport."""
        return f"MQTT({self._user_id}, {self._region.name})"

    @override
    async def connect(self) -> None:
        if self._connected:
            return

        # Create TLS context for secure connection
        tls_context = ssl.create_default_context()
        # Allow self-signed certificates (Gree broker uses custom cert)
        tls_context.check_hostname = False
        tls_context.verify_mode = ssl.CERT_NONE

        self._client = aiomqtt.Client(
            hostname=MQTT_SERVERS[self._region],
            port=self._port,
            username=self._user_id,
            password=self._token,
            identifier=f"app_{self._cid}",
            protocol=aiomqtt.ProtocolVersion.V311,
            keepalive=self._keepalive,
            tls_context=tls_context,
            timeout=self._timeout,
        )

        await self._client.__aenter__()  # pylint: disable=unnecessary-dunder-call
        self._connected = True

        # Create receiving task
        self._receive_task = asyncio.create_task(self._receive_loop())
        self._receive_task.add_done_callback(self._receive_task_done)

        _LOGGER.debug("Connected to MQTT broker %s:%d", self._region.value, self._port)

    @override
    async def disconnect(self) -> None:
        if not self._connected or not self._client:
            return

        # Close MQTT client
        try:
            await self._client.__aexit__(None, None, None)  # pylint: disable=unnecessary-dunder-call
        except Exception:
            _LOGGER.exception("Error closing MQTT client")
        finally:
            self._client = None

        # Clear receive task
        if self._receive_task:
            self._receive_task.cancel()

            with contextlib.suppress(asyncio.CancelledError):
                await self._receive_task

            self._receive_task.remove_done_callback(self._receive_task_done)
            self._receive_task = None

        # No timer may take a held response after this.
        for pending in self._pending.values():
            pending.cancel_settle_timer()
        self._pending.clear()
        self._recent_replies.clear()

        self._connected = False
        _LOGGER.debug("Disconnected from MQTT broker")

    @override
    async def _subscribe(self, mac_controller: str) -> None:
        await self.connect()

        if not self._connected or not self._client:
            raise GreeRuntimeError("MQTT transport not connected")

        if mac_controller not in self.connections:
            topics = [
                f"response/{mac_controller}/#",
                f"status/{mac_controller}/#",
                f"connect/{mac_controller}",
            ]

            for topic in topics:
                await self._client.subscribe(topic, qos=1)
                _LOGGER.debug("Subscribed to topic: %s", topic)

    @override
    async def _unsubscribe(self, mac_controller: str) -> None:
        if not self._connected or not self._client:
            raise GreeRuntimeError("MQTT transport not connected")

        if len(self.get_controller_connected_devices(mac_controller)) == 0:
            topics = [
                f"response/{mac_controller}/#",
                f"status/{mac_controller}/#",
                f"connect/{mac_controller}",
            ]

            for topic in topics:
                await self._client.unsubscribe(topic)
                _LOGGER.debug("Unsubscribed from topic: %s", topic)

        if len(self.connections) == 0:
            return await self.disconnect()

        return None

    @override
    async def request(
        self,
        mac_controller: str,
        json_str: str,
        max_attempts: int | None = None,
        timeout: float | None = None,
        mac_device: str | None = None,
        is_reply: Callable[[str], bool] | None = None,
    ) -> str:
        """Publish one MQTT request and wait for its response.

        MQTT sends each request once, so max_attempts is accepted for API parity only.
        timeout overrides the transport's reply timeout for this one request.

        All devices of the account share this connection, and the cloud often
        answers late. So only a response on the topic of this device completes
        the request, and a response that is_reply rejects is skipped as a copy
        of an earlier reply. Requests to different controllers run in parallel.
        Requests to one controller, also to its sub-units, wait for each other.

        The cloud sends one reply two or three times. A response with the same
        encrypted pack as a response this controller sent less than
        _COPY_WINDOW seconds ago may be a late copy of it. The request
        then holds it and waits _SETTLE_DELAY seconds for another response.
        Another response that passes the checks wins. If none comes, the
        request takes the held one, because the device may really have sent
        the same reply again. See docs/protocol.md, section Cloud.
        """

        if not self._connected or not self._client:
            raise GreeRuntimeError("Transport not connected")

        controller = mac_controller.lower()
        async with self._request_locks[controller]:
            future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            pending = _PendingRequest(
                future, _response_topics(mac_controller, mac_device), is_reply
            )
            self._pending[controller] = pending

            try:
                await self._client.publish(
                    topic=f"request/{mac_controller}",
                    payload=json_str,
                    qos=1,
                )

                return await asyncio.wait_for(
                    future,
                    timeout=timeout or self._timeout,
                )

            finally:
                # After a timeout, a cancel or an error, no timer may take a
                # held response later.
                pending.cancel_settle_timer()
                # disconnect() may have cleared it, so remove only our own.
                if self._pending.get(controller) is pending:
                    del self._pending[controller]

    def _complete_pending(self, topic: str, payload: str) -> None:
        """Complete the request of the topic's controller, if this is its reply."""
        segments = _topic_segments(topic)
        controller = segments[1] if len(segments) > 1 else ""
        pending = self._pending.get(controller)
        if pending is None or pending.future.done():
            _LOGGER.debug("Ignoring MQTT response on %s: no request is waiting", topic)
            return

        if segments not in pending.topics:
            _LOGGER.debug(
                "Ignoring MQTT response on %s: not the topic of the pending request",
                topic,
            )
            return

        # Checked first, because it needs no decrypt. A copy is only held when
        # the reply check below would take it too.
        pack = _reply_pack(payload)
        is_suspect = self._is_recent_reply(controller, pack)
        if (
            is_suspect
            and pending.held is not None
            and _reply_pack(pending.held) == pack
        ):
            _LOGGER.debug(
                "Ignoring MQTT response on %s: the same reply as before, again",
                topic,
            )
            return

        if pending.is_reply is not None:
            try:
                is_reply = pending.is_reply(payload)
            except Exception:  # noqa: BLE001
                # Let the caller's own error handling judge the response.
                is_reply = True

            if not is_reply:
                _LOGGER.debug(
                    "Ignoring MQTT response on %s: a copy of an earlier reply",
                    topic,
                )
                return

        if is_suspect:
            self._hold(controller, pending, topic, payload)
            return

        self._accept(controller, pending, payload)

    def _is_recent_reply(self, controller: str, pack: str | None) -> bool:
        """Tell if the controller sent a response with this pack within the window."""
        if pack is None:
            return False

        return pack in self._prune_recent_replies(controller)

    def _prune_recent_replies(self, controller: str) -> dict[str, float]:
        """Drop the packs of the controller that are older than the window.

        Returns what is left, as the dict the transport keeps, so a caller can
        add to it.
        """
        now = asyncio.get_running_loop().time()
        recent = self._recent_replies.setdefault(controller, {})
        for pack, accepted_at in list(recent.items()):
            if now - accepted_at >= _COPY_WINDOW:
                del recent[pack]
        return recent

    def _hold(
        self, controller: str, pending: _PendingRequest, topic: str, payload: str
    ) -> None:
        """Hold a possible copy, and take it when no other response comes.

        A later possible copy with another pack replaces the held one, and the
        timer keeps running. Copies come first and the real reply comes last,
        so the last one is the best guess. That happens when the real reply is
        the same as another recent reply, such as the second status read at
        bind after a copy of an older reply.
        """
        if pending.held is not None:
            _LOGGER.debug(
                "Holding MQTT response on %s instead of the held one: another "
                "recent reply, and the later one is more likely the real reply",
                topic,
            )
            pending.held = payload
            return

        _LOGGER.debug(
            "Holding MQTT response on %s: the same reply as before, so it may be "
            "a copy. Waiting %.1f s for another reply",
            topic,
            _SETTLE_DELAY,
        )
        pending.held = payload
        pending.settle_timer = asyncio.get_running_loop().call_later(
            _SETTLE_DELAY, self._take_held, controller, pending, topic
        )

    def _take_held(self, controller: str, pending: _PendingRequest, topic: str) -> None:
        """Take the held response, because no other response came."""
        pending.settle_timer = None
        if pending.future.done() or pending.held is None:
            return

        _LOGGER.debug(
            "Using the held MQTT response on %s: the same reply as before is "
            "used, because no other reply came",
            topic,
        )
        self._accept(controller, pending, pending.held)

    def _accept(self, controller: str, pending: _PendingRequest, payload: str) -> None:
        """Complete the request with this response, and remember its pack."""
        pending.cancel_settle_timer()
        if pending.future.done():
            return

        pending.future.set_result(payload)

        pack = _reply_pack(payload)
        if pack is not None:
            recent = self._prune_recent_replies(controller)
            recent[pack] = asyncio.get_running_loop().time()

    def _receive_task_done(self, task: asyncio.Task[None]) -> None:
        """Handle receive task completion."""
        if task.cancelled():
            _LOGGER.debug("MQTT receive loop cancelled")
            return

        exception = task.exception()
        if exception:
            _LOGGER.debug(
                "MQTT receive loop stopped with exception",
                exc_info=exception,
            )
        else:
            _LOGGER.debug("MQTT receive loop stopped normally")

    async def _receive_loop(self) -> None:
        """Receive MQTT messages."""

        if not self._connected or not self._client:
            raise GreeRuntimeError("Transport not connected.")

        async for message in self._client.messages:
            topic = str(message.topic)
            payload = message.payload.decode()

            _LOGGER.debug("Received MQTT Message with topic: %s", topic)

            #
            # response/ completes the pending request, or is ignored
            #
            if topic.startswith("response/"):
                self._complete_pending(topic, payload)
                continue

            #
            # status/ and connect/
            #
            for target_mac, listeners in self._listeners.items():
                if target_mac not in topic:
                    continue

                for listener in listeners:
                    try:
                        listener(topic, json.loads(payload))
                    except Exception:
                        _LOGGER.exception("MQTT listener raised")

    @property
    def cid(self) -> str:
        """MQTT client identifier used in request envelopes."""
        return self._cid


def _reply_pack(payload: str) -> str | None:
    """Return the encrypted pack of a response, or None if it has none.

    Only the pack is compared. A copy has the same pack, because the same
    plain text gives the same AES-ECB cipher text, but the fields around it
    may differ.
    """
    try:
        pack = json.loads(payload).get("pack")
    except Exception:  # noqa: BLE001
        return None

    return pack if isinstance(pack, str) and pack else None


def _topic_segments(topic: str) -> tuple[str, ...]:
    """Split a topic into lowercase segments, for an exact match."""
    return tuple(segment.lower() for segment in topic.split("/"))


def _response_topics(
    mac_controller: str, mac_device: str | None
) -> set[tuple[str, ...]]:
    """Return the topics a response to a request for this device may come on.

    A plain unit answers on response/<controller>. A sub-unit answers on
    response/<controller>/<device>. Which topic a sub-unit uses for each kind
    of request is not verified, so response/<controller> is accepted for it
    as well.
    """
    topics = {_topic_segments(f"response/{mac_controller}")}
    if mac_device and mac_device.lower() != mac_controller.lower():
        topics.add(_topic_segments(f"response/{mac_controller}/{mac_device}"))
    return topics
