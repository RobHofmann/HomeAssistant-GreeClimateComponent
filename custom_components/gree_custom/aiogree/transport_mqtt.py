"""Handles MQTT connections."""

import asyncio
from collections import defaultdict
from collections.abc import Callable
import contextlib
import json
import logging
import random
import ssl
import time
from typing import NamedTuple, override

import aiomqtt

from .cloud_api import GreeRegion
from .errors import GreeRuntimeError
from .transport import GreeBaseTransport

_LOGGER = logging.getLogger(__name__)


# A gateway sub-unit (#622) can publish the same
# response two or three times, from 7 to about 200 ms apart. A copy of an
# empty reply ('cols': []) or of the bind reply passes is_reply, so a payload
# that is byte for byte the previous response of the controller, inside this
# window, is taken for a copy. The request then waits COPY_GRACE for another
# answer, and takes the copy if none comes (an idle unit answers with the same
# bytes, so an equal answer is not always a copy).
DUPLICATE_RESPONSE_WINDOW = 0.5
COPY_GRACE = 0.5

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


class _PendingRequest(NamedTuple):
    """A request that waits for its response."""

    future: asyncio.Future[str]
    # The response topics that may complete it, as lowercase segments.
    topics: set[tuple[str, ...]]
    # The check of the response content, None to take any response.
    is_reply: Callable[[str], bool] | None


class GreeMqttTransport(GreeBaseTransport):
    """MQTT transport."""

    batch_support = True
    # The bind goes to the Gree relay server, which uses V1 for every unit.
    # Another version only costs a timeout, see docs/protocol.md.
    bind_fallback = False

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
        # Last response per controller: (payload, monotonic arrival time),
        # and the copy ignored for the pending request with its grace timer.
        self._last_response: dict[str, tuple[str, float]] = {}
        self._pending_copy: dict[str, tuple[str, asyncio.TimerHandle]] = {}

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

        self._pending.clear()
        for _payload, timer in self._pending_copy.values():
            timer.cancel()
        self._pending_copy.clear()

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
        See docs/protocol.md, section Cloud.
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
                copy = self._pending_copy.pop(controller, None)
                if copy is not None:
                    copy[1].cancel()
                # disconnect() may have cleared it, so remove only our own.
                if self._pending.get(controller) is pending:
                    del self._pending[controller]

    def _complete_pending(self, topic: str, payload: str) -> None:
        """Complete the request of the topic's controller, if this is its reply."""
        segments = _topic_segments(topic)
        controller = segments[1] if len(segments) > 1 else ""
        now = time.monotonic()
        last = self._last_response.get(controller)
        is_copy = (
            last is not None
            and last[0] == payload
            and now - last[1] < DUPLICATE_RESPONSE_WINDOW
        )
        # Every response moves the window on, so a slow burst is caught
        self._last_response[controller] = (payload, now)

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

        if is_copy:
            _LOGGER.debug(
                "Ignoring MQTT response on %s: same bytes as the previous response",
                topic,
            )
            if controller not in self._pending_copy:
                timer = asyncio.get_running_loop().call_later(
                    COPY_GRACE, self._answer_with_copy, controller, pending
                )
                self._pending_copy[controller] = (payload, timer)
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

        pending.future.set_result(payload)

    def _answer_with_copy(self, controller: str, pending: _PendingRequest) -> None:
        """Take the ignored copy as the answer when no other answer came."""
        copy = self._pending_copy.pop(controller, None)
        if (
            copy is not None
            and self._pending.get(controller) is pending
            and not pending.future.done()
        ):
            pending.future.set_result(copy[0])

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
