"""Tests for the MQTT transport.

The broker is faked here, see `tests/fakes/mqtt.py` for why. Everything above
it is the shipped code: the topics it follows, how it matches a response to the
request that is waiting, how it counts devices on one connection, and what it
does with a status the device pushes on its own.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from typing import Any

from aiogree import transport_mqtt
from aiogree.api import gree_try_bind
from aiogree.cipher import CipherBase, EncryptionVersion, get_cipher
from aiogree.cloud_api import GreeRegion
from aiogree.errors import GreeBindingError, GreeRuntimeError
from aiogree.helpers import gree_decrypt_pack, gree_encrypt_pack
from aiogree.transport import make_reply_check
from aiogree.transport_mqtt import MQTT_SERVERS, GreeMqttTransport
import pytest

from .conftest import RecordingHandler
from .fakes.device import DEFAULT_SESSION_KEY, ROTATED_SESSION_KEY
from .fakes.mqtt import FakeMqttClient

MAC = "9424b8fd5ba3"
# Two VRF sub-units behind the controller MAC above.
SUB_MACS = (f"{MAC}00", f"{MAC}01")
# A controller of another device on the same cloud account.
OTHER_MAC = "c03937b12280"
# The generic V1 cipher, to put a reply on the wire the way a device does.
CIPHER = get_cipher(EncryptionVersion.V1)
# The cipher of a bound device. Every reply after the bind uses it, but the
# bind reply itself uses the generic key above.
SESSION_CIPHER = get_cipher(EncryptionVersion.V1, DEFAULT_SESSION_KEY)
# The reply to a bind, as a unit sends it.
BIND_REPLY = {"t": "bindok", "mac": MAC, "key": DEFAULT_SESSION_KEY}


@pytest.fixture
async def transport(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[GreeMqttTransport]:
    """Build an MQTT transport wired to a fake broker."""
    FakeMqttClient.instances.clear()
    monkeypatch.setattr(transport_mqtt.aiomqtt, "Client", FakeMqttClient)

    mqtt = GreeMqttTransport(
        user_id="4242", token="cloud-token", region=GreeRegion.EU, timeout=0.5
    )
    try:
        yield mqtt
    finally:
        await mqtt.disconnect()


def broker() -> FakeMqttClient:
    """Return the client the transport built last."""
    return FakeMqttClient.instances[-1]


async def settle() -> None:
    """Let the receive loop pick up what was just delivered."""
    await asyncio.sleep(0.05)


def test_every_region_has_a_broker() -> None:
    """A region without a host would fail at connect with a KeyError."""
    assert set(MQTT_SERVERS) == set(GreeRegion)


async def test_connect_uses_the_broker_of_the_region(
    transport: GreeMqttTransport,
) -> None:
    """The account credentials go in as the MQTT user and password."""
    await transport.connect()

    assert broker().entered
    assert broker().options["hostname"] == MQTT_SERVERS[GreeRegion.EU]
    assert broker().options["username"] == "4242"
    assert broker().options["password"] == "cloud-token"
    assert broker().options["identifier"] == f"app_{transport.cid}"


async def test_connecting_twice_reuses_the_connection(
    transport: GreeMqttTransport,
) -> None:
    """One broker connection carries every device on the account."""
    await transport.connect()
    await transport.connect()

    assert len(FakeMqttClient.instances) == 1


async def add(transport: GreeMqttTransport, mac: str = MAC) -> None:
    """Add one device of the controller MAC to the transport."""
    await transport.add_device(mac_addr=mac, mac_addr_controller=MAC)


async def test_adding_a_device_follows_the_three_topics(
    transport: GreeMqttTransport,
) -> None:
    """Responses, pushed status and the connect message each have a topic."""
    await add(transport)

    assert broker().subscriptions == [
        f"response/{MAC}/#",
        f"status/{MAC}/#",
        f"connect/{MAC}",
    ]


async def test_a_second_device_does_not_subscribe_twice(
    transport: GreeMqttTransport,
) -> None:
    """Two devices on one controller share the subscription."""
    await add(transport, SUB_MACS[0])
    await add(transport, SUB_MACS[1])

    assert len(broker().subscriptions) == 3
    assert transport.connections == {MAC: list(SUB_MACS)}


async def test_the_last_device_closes_the_connection(
    transport: GreeMqttTransport,
) -> None:
    """The connection stays open while anything is still using it."""
    await add(transport, SUB_MACS[0])
    await add(transport, SUB_MACS[1])

    await transport.remove_device(mac_addr=SUB_MACS[0], mac_addr_controller=MAC)
    assert not broker().unsubscriptions
    assert not broker().exited

    await transport.remove_device(mac_addr=SUB_MACS[1], mac_addr_controller=MAC)
    assert broker().unsubscriptions == [
        f"response/{MAC}/#",
        f"status/{MAC}/#",
        f"connect/{MAC}",
    ]
    assert broker().exited


async def test_a_request_is_published_and_waits_for_its_response(
    transport: GreeMqttTransport,
) -> None:
    """MQTT has no retries. One request, one response."""
    await add(transport)

    task = asyncio.ensure_future(transport.request(MAC, '{"t":"status"}'))
    await settle()

    assert broker().published == [(f"request/{MAC}", '{"t":"status"}')]

    broker().deliver(f"response/{MAC}", '{"t":"dat"}')

    assert await task == '{"t":"dat"}'


@pytest.mark.parametrize(
    "version", [None, EncryptionVersion.V1], ids=["auto", "v1-given"]
)
async def test_a_cloud_bind_tries_v1_once(
    transport: GreeMqttTransport, version: EncryptionVersion | None
) -> None:
    """The relay server uses V1 for every unit, so V2 would only cost a timeout.

    Issue 622: a late V1 reply also failed the V2 attempt that waited for it.
    """
    await add(transport)

    with pytest.raises(GreeBindingError):
        await gree_try_bind(MAC, 0, version, None, transport)

    assert [topic for topic, _ in broker().published] == [f"request/{MAC}"]
    envelope = json.loads(broker().published[0][1])
    assert "tag" not in envelope
    assert gree_decrypt_pack(envelope, CIPHER)["pack"]["t"] == "bind"


async def wait_for_reply(
    transport: GreeMqttTransport,
    mac_device: str | None = None,
    is_reply: Callable[[str], bool] | None = None,
) -> asyncio.Future[str]:
    """Publish a request and return the task that waits for its response."""
    task = asyncio.ensure_future(
        transport.request(
            MAC, '{"t":"status"}', mac_device=mac_device, is_reply=is_reply
        )
    )
    await settle()
    return task


async def assert_ignored(
    task: asyncio.Future[str], topic: str, payload: str = '{"t":"wrong"}'
) -> None:
    """Deliver a response and check that it did not complete the request."""
    broker().deliver(topic, payload)
    await settle()

    assert not task.done()


async def test_a_late_reply_of_another_controller_is_ignored(
    transport: GreeMqttTransport, gree_logs: RecordingHandler
) -> None:
    """Issue 622: a late reply of one device completed the bind of another."""
    await add(transport)
    task = await wait_for_reply(transport)

    await assert_ignored(task, f"response/{OTHER_MAC}/{OTHER_MAC}00")
    broker().deliver(f"response/{MAC}", '{"t":"dat"}')

    assert await task == '{"t":"dat"}'
    # Only the controller of the response is looked at, and nothing waits there.
    assert any("no request is waiting" in line for line in gree_logs.messages())


async def add_other(transport: GreeMqttTransport) -> None:
    """Add a device of another controller on the same account."""
    await transport.add_device(mac_addr=OTHER_MAC, mac_addr_controller=OTHER_MAC)


def request_other(transport: GreeMqttTransport) -> asyncio.Future[str]:
    """Start a request to the other controller."""
    return asyncio.ensure_future(transport.request(OTHER_MAC, '{"t":"other"}'))


async def test_two_controllers_each_get_their_own_reply(
    transport: GreeMqttTransport,
) -> None:
    """Review of PR 648: a late controller does not hold up another."""
    await add(transport)
    await add_other(transport)
    first = await wait_for_reply(transport)
    second = request_other(transport)
    await settle()

    assert len(broker().published) == 2

    broker().deliver(f"response/{OTHER_MAC}", "other reply")
    assert await second == "other reply"
    assert not first.done()

    broker().deliver(f"response/{MAC}", "reply")
    assert await first == "reply"


async def test_a_silent_controller_does_not_block_another(
    transport: GreeMqttTransport,
) -> None:
    """A device that never answers costs only its own requests the timeout."""
    await add(transport)
    await add_other(transport)
    silent = asyncio.ensure_future(
        transport.request(MAC, '{"t":"status"}', timeout=0.5)
    )
    await settle()

    other = request_other(transport)
    await settle()
    broker().deliver(f"response/{OTHER_MAC}", "other reply")

    assert await other == "other reply"
    assert not silent.done()
    with pytest.raises(TimeoutError):
        await silent


async def test_sub_units_of_one_controller_wait_for_each_other(
    transport: GreeMqttTransport,
) -> None:
    """Sub-units may answer on the controller topic, so one request at a time."""
    await add(transport, SUB_MACS[0])
    await add(transport, SUB_MACS[1])
    first = await wait_for_reply(transport, mac_device=SUB_MACS[0])
    second = await wait_for_reply(transport, mac_device=SUB_MACS[1])

    assert len(broker().published) == 1

    broker().deliver(f"response/{MAC}/{SUB_MACS[0]}", "first reply")
    assert await first == "first reply"
    await settle()

    assert len(broker().published) == 2
    assert not second.done()

    broker().deliver(f"response/{MAC}/{SUB_MACS[1]}", "second reply")
    assert await second == "second reply"


async def test_a_response_of_another_controller_does_not_complete_a_request(
    transport: GreeMqttTransport,
) -> None:
    """Only the request of the controller in the topic can take the response."""
    await add(transport)
    task = await wait_for_reply(transport)

    await assert_ignored(task, f"response/{OTHER_MAC}")
    broker().deliver(f"response/{MAC}", "reply")

    assert await task == "reply"


async def test_a_timeout_frees_the_controller_for_the_next_request(
    transport: GreeMqttTransport,
) -> None:
    """The request that timed out leaves nothing behind for its controller."""
    await add(transport)

    with pytest.raises(TimeoutError):
        await transport.request(MAC, '{"t":"status"}', timeout=0.1)

    assert MAC not in transport._pending  # noqa: SLF001

    task = await wait_for_reply(transport)
    broker().deliver(f"response/{MAC}", "reply")

    assert await task == "reply"


async def test_a_reply_of_a_sibling_sub_unit_is_ignored(
    transport: GreeMqttTransport,
) -> None:
    """Two sub-units share a controller, but not a response topic."""
    await add(transport, SUB_MACS[0])
    task = await wait_for_reply(transport, mac_device=SUB_MACS[0])

    await assert_ignored(task, f"response/{MAC}/{SUB_MACS[1]}")
    broker().deliver(f"response/{MAC}/{SUB_MACS[0]}", '{"t":"dat"}')

    assert await task == '{"t":"dat"}'


@pytest.mark.parametrize(
    "topic",
    [f"response/{MAC}/{SUB_MACS[0]}", f"response/{MAC}"],
    ids=["device-topic", "controller-topic"],
)
async def test_a_sub_unit_request_completes_on_its_topics(
    transport: GreeMqttTransport, topic: str
) -> None:
    """A request addressed to the controller only may come back without the sub."""
    await add(transport, SUB_MACS[0])
    task = await wait_for_reply(transport, mac_device=SUB_MACS[0])

    broker().deliver(topic, '{"t":"dat"}')

    assert await task == '{"t":"dat"}'


@pytest.mark.parametrize("mac_device", [None, MAC], ids=["no-device", "same-mac"])
async def test_a_plain_request_ignores_a_sub_unit_topic(
    transport: GreeMqttTransport, mac_device: str | None, gree_logs: RecordingHandler
) -> None:
    """A plain unit answers on the controller topic only."""
    await add(transport)
    task = await wait_for_reply(transport, mac_device=mac_device)

    await assert_ignored(task, f"response/{MAC}/{MAC}00")
    broker().deliver(f"response/{MAC}", '{"t":"dat"}')

    assert await task == '{"t":"dat"}'
    assert any(
        "not the topic of the pending request" in line for line in gree_logs.messages()
    )


async def test_the_topic_match_ignores_case(transport: GreeMqttTransport) -> None:
    """The cloud and the config entry may write a MAC in another case."""
    await add(transport, SUB_MACS[0])
    task = await wait_for_reply(transport, mac_device=SUB_MACS[0].upper())

    broker().deliver(f"response/{MAC.upper()}/{SUB_MACS[0]}", '{"t":"dat"}')

    assert await task == '{"t":"dat"}'


@pytest.mark.parametrize(
    ("mac_device", "topic"),
    [
        (None, f"response/{MAC}1"),
        (SUB_MACS[0], f"response/{MAC}/{SUB_MACS[0]}1"),
        (SUB_MACS[0], f"response/{MAC}1/{SUB_MACS[0]}"),
    ],
    ids=["controller", "device", "controller-of-sub"],
)
async def test_a_mac_that_only_shares_a_prefix_does_not_match(
    transport: GreeMqttTransport, mac_device: str | None, topic: str
) -> None:
    """The topic is compared segment by segment, not as a prefix."""
    await add(transport)
    task = await wait_for_reply(transport, mac_device=mac_device)

    await assert_ignored(task, topic)
    broker().deliver(f"response/{MAC}", '{"t":"dat"}')

    assert await task == '{"t":"dat"}'


async def test_a_copy_of_an_earlier_reply_is_skipped(
    transport: GreeMqttTransport, gree_logs: RecordingHandler
) -> None:
    """A reply that the check rejects does not complete the request."""
    await add(transport)
    task = await wait_for_reply(transport, is_reply=lambda raw: raw != "copy")

    await assert_ignored(task, f"response/{MAC}", "copy")
    broker().deliver(f"response/{MAC}", "reply")

    assert await task == "reply"
    assert any("a copy of an earlier reply" in line for line in gree_logs.messages())


async def test_a_reply_check_that_raises_accepts_the_response(
    transport: GreeMqttTransport,
) -> None:
    """The caller's own error handling judges a response the check cannot read."""
    await add(transport)

    def broken(raw: str) -> bool:
        raise ValueError("cannot read")

    task = await wait_for_reply(transport, is_reply=broken)
    broker().deliver(f"response/{MAC}", "garbage")

    assert await task == "garbage"


async def test_a_response_never_reaches_the_listeners(
    transport: GreeMqttTransport,
) -> None:
    """A response with no request waiting is dropped, not passed on as status."""
    seen: list[str] = []
    await transport.add_device(
        mac_addr=MAC,
        mac_addr_controller=MAC,
        listener=lambda topic, payload: seen.append(topic),
    )

    broker().deliver(f"response/{MAC}", json.dumps({"t": "pack"}))
    await settle()

    assert not seen


def encrypted_reply(pack: dict[str, Any], cipher: CipherBase = CIPHER) -> str:
    """Return a reply as it comes over the wire, the pack encrypted."""
    return json.dumps(gree_encrypt_pack({"t": "pack", "pack": pack}, cipher))


async def test_a_stale_status_copy_does_not_answer_the_next_request(
    transport: GreeMqttTransport,
) -> None:
    """Issue 622: asked one column at a time, each answer was the previous one."""
    await add(transport)
    payload = {
        "cid": "app",
        "t": "pack",
        "pack": {"t": "status", "mac": MAC, "cols": ["WdSpd"]},
    }
    task = asyncio.ensure_future(
        transport.request_json(MAC, payload, CIPHER, mac_device=MAC)
    )
    await settle()

    stale = {"t": "dat", "cols": ["SetTem"], "dat": [24]}
    await assert_ignored(task, f"response/{MAC}", encrypted_reply(stale))

    fresh = {"t": "dat", "cols": ["WdSpd"], "dat": [3]}
    broker().deliver(f"response/{MAC}", encrypted_reply(fresh))

    assert (await task)["pack"] == fresh


async def test_a_bind_reply_copy_does_not_answer_the_first_status_request(
    transport: GreeMqttTransport, gree_logs: RecordingHandler
) -> None:
    """Issue 649: the bind reply came twice, and the copy failed the first probe."""
    await add(transport)
    payload = {
        "cid": "app",
        "t": "pack",
        "pack": {"t": "status", "mac": MAC, "cols": ["Pow", "X00"]},
    }
    task = asyncio.ensure_future(
        transport.request_json(MAC, payload, SESSION_CIPHER, mac_device=MAC)
    )
    await settle()

    # A bind reply is encrypted with the generic key, not the session key.
    await assert_ignored(task, f"response/{MAC}", encrypted_reply(BIND_REPLY))

    fresh = {"t": "dat", "cols": ["Pow"], "dat": [1]}
    broker().deliver(f"response/{MAC}", encrypted_reply(fresh, SESSION_CIPHER))

    assert (await task)["pack"] == fresh
    assert any("a copy of an earlier reply" in line for line in gree_logs.messages())


#
# The settle window
#
# A copy of a reply has the same encrypted pack as the reply itself. When a
# response has the same pack as a response of the controller within the copy
# window, the request holds it and waits the settle delay for another
# response.
#

# A status reply with no columns, as for a column the unit does not know.
EMPTY_REPLY = encrypted_reply(
    {"t": "dat", "mac": MAC, "r": 200, "cols": [], "dat": []}, SESSION_CIPHER
)
FULL_PACK = {"t": "dat", "mac": MAC, "r": 200, "cols": ["Pow", "Mod"], "dat": [1, 1]}
FULL_REPLY = encrypted_reply(FULL_PACK, SESSION_CIPHER)


def request_status(
    transport: GreeMqttTransport, timeout: float | None = None
) -> asyncio.Future[dict[str, Any]]:
    """Start a status request for Pow and Mod, with the real reply check."""
    payload = {
        "cid": "app",
        "t": "pack",
        "pack": {"t": "status", "mac": MAC, "cols": ["Pow", "Mod"]},
    }
    return asyncio.ensure_future(
        transport.request_json(
            MAC, payload, SESSION_CIPHER, timeout=timeout, mac_device=MAC
        )
    )


async def answer_one_request(transport: GreeMqttTransport, raw_reply: str) -> None:
    """Send one status request and answer it, so the transport remembers the reply."""
    task = request_status(transport)
    await settle()
    broker().deliver(f"response/{MAC}", raw_reply)
    await task


@pytest.fixture
async def loop_errors() -> AsyncIterator[list[dict[str, Any]]]:
    """Record what the event loop reports, such as an error in a timer callback."""
    loop = asyncio.get_running_loop()
    errors: list[dict[str, Any]] = []
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    try:
        yield errors
    finally:
        loop.set_exception_handler(old_handler)


async def test_an_empty_copy_waits_for_the_real_reply(
    transport: GreeMqttTransport,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
) -> None:
    """gree_custom 5.0.9 log: the copy of an empty reply answered the next read.

    An empty reply names no column, so the reply check takes it for any
    status request. Its pack is the same as the last reply, so it is held,
    and the real reply that comes after it wins.
    """
    monkeypatch.setattr(transport_mqtt, "_SETTLE_DELAY", 0.3)
    await add(transport)
    await answer_one_request(transport, EMPTY_REPLY)

    task = request_status(transport)
    await settle()
    broker().deliver(f"response/{MAC}", EMPTY_REPLY)
    await settle()

    assert not task.done()

    broker().deliver(f"response/{MAC}", FULL_REPLY)

    assert (await task)["pack"] == FULL_PACK
    assert any("Holding MQTT response" in line for line in gree_logs.messages())


async def test_a_copy_from_two_requests_back_waits_for_the_real_reply(
    transport: GreeMqttTransport,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
) -> None:
    """gree_custom 5.0.9 log: a copy came back 1.56 s later, two requests on.

    Every reply taken within the copy window is remembered, not only the
    last one. So a copy of an older reply is held too.
    """
    monkeypatch.setattr(transport_mqtt, "_SETTLE_DELAY", 0.3)
    await add(transport)
    await answer_one_request(transport, EMPTY_REPLY)
    other_reply = encrypted_reply(
        {"t": "dat", "mac": MAC, "r": 200, "cols": ["Pow"], "dat": [0]},
        SESSION_CIPHER,
    )
    await answer_one_request(transport, other_reply)

    task = request_status(transport)
    await settle()
    broker().deliver(f"response/{MAC}", EMPTY_REPLY)
    await settle()

    assert not task.done()

    broker().deliver(f"response/{MAC}", FULL_REPLY)

    assert (await task)["pack"] == FULL_PACK
    assert any("Holding MQTT response" in line for line in gree_logs.messages())


async def test_the_same_reply_is_taken_after_the_settle_delay(
    transport: GreeMqttTransport,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
) -> None:
    """A unit whose state did not change sends the same reply again.

    The request holds it and takes it when no other reply comes. A later
    copy of it is ignored, and does not start a second wait.
    """
    settle_delay = 0.2
    monkeypatch.setattr(transport_mqtt, "_SETTLE_DELAY", settle_delay)
    await add(transport)
    await answer_one_request(transport, FULL_REPLY)
    loop = asyncio.get_running_loop()

    task = request_status(transport)
    await settle()
    start = loop.time()
    broker().deliver(f"response/{MAC}", FULL_REPLY)
    broker().deliver(f"response/{MAC}", FULL_REPLY)

    assert (await task)["pack"] == FULL_PACK
    # The loop may run a timer up to its clock resolution early.
    assert loop.time() - start >= settle_delay - 0.01
    messages = gree_logs.messages()
    assert any("the same reply as before, again" in line for line in messages)
    assert any("because no other reply came" in line for line in messages)


async def test_the_same_reply_after_the_copy_window_is_taken_at_once(
    transport: GreeMqttTransport,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
) -> None:
    """A poll a minute later may get the same reply, and must not wait.

    The settle delay is longer than the request timeout here, so a reply that
    was held by mistake would end in a timeout.
    """
    monkeypatch.setattr(transport_mqtt, "_COPY_WINDOW", 0.1)
    monkeypatch.setattr(transport_mqtt, "_SETTLE_DELAY", 5.0)
    await add(transport)
    await answer_one_request(transport, FULL_REPLY)
    await asyncio.sleep(0.15)

    task = request_status(transport)
    await settle()
    broker().deliver(f"response/{MAC}", FULL_REPLY)

    assert (await task)["pack"] == FULL_PACK
    assert not any("Holding MQTT response" in line for line in gree_logs.messages())


async def hold_a_reply(
    transport: GreeMqttTransport, timeout: float | None = None
) -> tuple[asyncio.Future[dict[str, Any]], asyncio.TimerHandle]:
    """Start a request that holds the same reply as before, and return its timer."""
    await add(transport)
    await answer_one_request(transport, FULL_REPLY)

    task = request_status(transport, timeout)
    await settle()
    broker().deliver(f"response/{MAC}", FULL_REPLY)
    await settle()

    pending = transport._pending[MAC]  # noqa: SLF001
    assert pending.held == FULL_REPLY
    assert pending.settle_timer is not None
    return task, pending.settle_timer


@pytest.mark.parametrize("end", ["timeout", "cancel"])
async def test_a_request_that_ends_while_holding_takes_nothing_later(
    transport: GreeMqttTransport,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
    loop_errors: list[dict[str, Any]],
    end: str,
) -> None:
    """The timer of the held reply stops with the request.

    Otherwise it would complete a future that is already done, and the loop
    would report an InvalidStateError.
    """
    monkeypatch.setattr(transport_mqtt, "_SETTLE_DELAY", 0.5)
    task, timer = await hold_a_reply(transport, timeout=0.25)

    if end == "timeout":
        with pytest.raises(TimeoutError):
            await task
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert timer.cancelled()
    assert MAC not in transport._pending  # noqa: SLF001

    # Past the end of the settle delay.
    await asyncio.sleep(0.5)

    assert not loop_errors
    assert not any("no other reply came" in line for line in gree_logs.messages())


async def test_a_disconnect_while_holding_stops_the_timer(
    transport: GreeMqttTransport,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
    loop_errors: list[dict[str, Any]],
) -> None:
    """A disconnect drops the held reply and forgets the recent replies."""
    monkeypatch.setattr(transport_mqtt, "_SETTLE_DELAY", 0.3)
    task, timer = await hold_a_reply(transport)

    await transport.disconnect()

    assert timer.cancelled()
    assert not transport._recent_replies  # noqa: SLF001
    # Nothing completes the request after a disconnect, as before.
    with pytest.raises(TimeoutError):
        await task

    assert not loop_errors
    assert not any("no other reply came" in line for line in gree_logs.messages())


STATUS_PACK = {"t": "status", "mac": MAC, "cols": ["Pow", "Mod"]}
CMD_PACK = {"t": "cmd", "sub": MAC, "opt": ["Pow", "Mod"], "p": [1, 2]}


@pytest.mark.parametrize(
    ("request_pack", "reply_pack", "expected"),
    [
        (STATUS_PACK, {"t": "dat", "cols": ["SetTem"], "dat": [24]}, False),
        (STATUS_PACK, {"t": "dat", "cols": ["Pow", "SetTem"], "dat": [1, 24]}, False),
        (STATUS_PACK, {"t": "dat", "cols": ["Pow", "Mod"], "dat": [1, 2]}, True),
        (STATUS_PACK, {"t": "dat", "cols": ["Pow"], "dat": [1]}, True),
        (STATUS_PACK, {"t": "dat", "cols": [], "dat": []}, True),
        (STATUS_PACK, {"t": "dat", "r": 200}, True),
        (CMD_PACK, {"t": "res", "opt": ["SetTem"], "p": [24], "r": 200}, False),
        (CMD_PACK, {"t": "res", "opt": ["Pow", "Mod"], "p": [1, 2], "r": 200}, True),
        (CMD_PACK, {"t": "res", "opt": ["Pow"], "p": [1], "r": 200}, True),
        (CMD_PACK, {"t": "res", "r": 200}, True),
        (STATUS_PACK, {"t": "res", "r": 200}, False),
        (CMD_PACK, {"t": "dat", "cols": [], "dat": []}, False),
        (STATUS_PACK, BIND_REPLY, False),
        (CMD_PACK, BIND_REPLY, False),
        (STATUS_PACK, {"t": "subList", "i": 0, "c": 0, "r": 200}, False),
        (CMD_PACK, {"t": "dev", "mac": MAC}, False),
        (STATUS_PACK, {"cols": ["Pow"], "dat": [1]}, True),
        (CMD_PACK, {"opt": ["Pow"], "p": [1], "r": 200}, True),
    ],
    ids=[
        "status-other-cols",
        "status-extra-col",
        "status-same-cols",
        "status-fewer-cols",
        "status-no-cols",
        "status-cols-missing",
        "cmd-other-opt",
        "cmd-same-opt",
        "cmd-fewer-opt",
        "cmd-opt-missing",
        "status-got-cmd-reply",
        "cmd-got-status-reply",
        "status-got-bind-reply",
        "cmd-got-bind-reply",
        "status-got-other-type",
        "cmd-got-other-type",
        "status-no-type",
        "cmd-no-type",
    ],
)
def test_the_reply_check_rejects_only_a_reply_to_another_request(
    request_pack: dict[str, Any], reply_pack: dict[str, Any], expected: bool
) -> None:
    """A device may answer fewer columns than asked, never other ones."""
    is_reply = make_reply_check(request_pack, CIPHER)

    assert is_reply is not None
    assert is_reply(encrypted_reply(reply_pack)) is expected


@pytest.mark.parametrize(
    ("request_pack", "reply_pack", "reply_key", "expected"),
    [
        (STATUS_PACK, BIND_REPLY, None, False),
        (CMD_PACK, BIND_REPLY, None, False),
        (STATUS_PACK, {"t": "dat", "cols": ["Pow"], "dat": [1]}, None, True),
        (CMD_PACK, {"t": "res", "opt": ["Pow"], "p": [1], "r": 200}, None, True),
        (STATUS_PACK, BIND_REPLY, ROTATED_SESSION_KEY, True),
        (CMD_PACK, BIND_REPLY, ROTATED_SESSION_KEY, True),
    ],
    ids=[
        "status-bind-reply-generic-key",
        "cmd-bind-reply-generic-key",
        "status-reply-generic-key",
        "cmd-reply-generic-key",
        "status-unknown-key",
        "cmd-unknown-key",
    ],
)
def test_the_reply_check_rejects_a_bind_reply_under_the_generic_key(
    request_pack: dict[str, Any],
    reply_pack: dict[str, Any],
    reply_key: str | None,
    expected: bool,
) -> None:
    """Issue 649: a bind reply copy is encrypted with the generic key.

    The session key cannot open it, so its type can only be read with the
    generic key. A reply of the expected type under the generic key, or a
    reply that no key opens, still goes to the normal error handling.
    """
    is_reply = make_reply_check(request_pack, SESSION_CIPHER)
    cipher = get_cipher(EncryptionVersion.V1, reply_key)

    assert is_reply is not None
    assert is_reply(encrypted_reply(reply_pack, cipher)) is expected


@pytest.mark.parametrize(
    "raw",
    ['{"t": "pack", "pack": "not-encrypted"}', "not json", '{"t": "pack"}'],
    ids=["undecryptable", "not-json", "no-pack"],
)
def test_the_reply_check_accepts_what_it_cannot_read(raw: str) -> None:
    """Only positive evidence of a mismatch rejects a reply."""
    is_reply = make_reply_check(STATUS_PACK, CIPHER)

    assert is_reply is not None
    assert is_reply(raw) is True


@pytest.mark.parametrize(
    "pack",
    [{"t": "bind", "mac": MAC, "uid": 0}, {"t": "status", "mac": MAC}, None],
    ids=["bind", "status-without-cols", "no-pack"],
)
def test_there_is_no_reply_check_without_an_echoed_list(pack: Any) -> None:
    """A bind or a scan reply has nothing to compare with."""
    assert make_reply_check(pack, CIPHER) is None


async def test_a_request_without_an_answer_times_out(
    transport: GreeMqttTransport,
) -> None:
    """The caller must not wait forever on a broker that says nothing."""
    await add(transport)

    with pytest.raises(TimeoutError):
        await transport.request(MAC, '{"t":"status"}', timeout=0.1)


async def test_a_request_before_connecting_is_refused(
    transport: GreeMqttTransport,
) -> None:
    """There is no broker to publish to yet."""
    with pytest.raises(GreeRuntimeError, match="Transport not connected"):
        await transport.request(MAC, '{"t":"status"}')


async def test_removing_a_device_before_connecting_is_refused(
    transport: GreeMqttTransport,
) -> None:
    """Nothing was ever followed."""
    with pytest.raises(GreeRuntimeError, match="not connected"):
        await transport.remove_device(mac_addr=MAC, mac_addr_controller=MAC)


async def test_a_pushed_status_reaches_the_listeners(
    transport: GreeMqttTransport,
) -> None:
    """The device sends state without being asked. That is the point of MQTT."""
    seen: list[tuple[str, dict]] = []
    await transport.add_device(
        mac_addr=MAC,
        mac_addr_controller=MAC,
        listener=lambda topic, payload: seen.append((topic, payload)),
    )

    broker().deliver(f"status/{MAC}/1", json.dumps({"t": "pack", "pack": "abc"}))
    await settle()

    assert seen == [(f"status/{MAC}/1", {"t": "pack", "pack": "abc"})]


async def test_a_status_for_another_device_is_ignored(
    transport: GreeMqttTransport,
) -> None:
    """One connection carries every device, so the MAC has to match."""
    await add(transport)
    seen: list[tuple[str, dict]] = []
    transport.add_listener(MAC, lambda topic, payload: seen.append((topic, payload)))

    broker().deliver("status/c03937b12280/1", json.dumps({"t": "pack"}))
    await settle()

    assert not seen


async def test_a_listener_that_raises_is_logged(
    transport: GreeMqttTransport, gree_logs: RecordingHandler
) -> None:
    """One broken entity must not stop the receive loop."""
    await add(transport)

    def broken(topic: str, payload: dict) -> None:
        raise RuntimeError("entity is gone")

    transport.add_listener(MAC, broken)
    broker().deliver(f"status/{MAC}/1", json.dumps({"t": "pack"}))
    await settle()

    assert any("MQTT listener raised" in line for line in gree_logs.messages())


async def test_a_listener_can_be_removed(transport: GreeMqttTransport) -> None:
    """An entity that goes away stops hearing about the device."""
    await add(transport)
    seen: list[str] = []

    def listener(topic: str, payload: dict) -> None:
        seen.append(topic)

    transport.add_listener(MAC, listener)
    transport.remove_listener(MAC, listener)
    transport.remove_listener(MAC, listener)

    broker().deliver(f"status/{MAC}/1", json.dumps({"t": "pack"}))
    await settle()

    assert not seen


async def test_disconnect_is_safe_when_nothing_is_connected(
    transport: GreeMqttTransport,
) -> None:
    """Calling it twice must not raise."""
    await transport.disconnect()
    await transport.disconnect()

    assert not FakeMqttClient.instances


def test_the_transport_names_itself_by_account_and_region(
    transport: GreeMqttTransport,
) -> None:
    """Log lines carry this, so it has to say which account and region."""
    assert str(transport) == "MQTT(4242, EU)"
