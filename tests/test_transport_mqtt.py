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
from aiogree.cipher import EncryptionVersion, get_cipher
from aiogree.cloud_api import GreeRegion
from aiogree.errors import GreeBindingError, GreeRuntimeError
from aiogree.helpers import gree_decrypt_pack, gree_encrypt_pack
from aiogree.transport import make_reply_check
from aiogree.transport_mqtt import MQTT_SERVERS, GreeMqttTransport
import pytest

from .conftest import RecordingHandler
from .fakes.mqtt import FakeMqttClient

MAC = "9424b8fd5ba3"
# Two VRF sub-units behind the controller MAC above.
SUB_MACS = (f"{MAC}00", f"{MAC}01")
# A controller of another device on the same cloud account.
OTHER_MAC = "c03937b12280"
# The generic V1 cipher, to put a reply on the wire the way a device does.
CIPHER = get_cipher(EncryptionVersion.V1)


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


def encrypted_reply(pack: dict[str, Any]) -> str:
    """Return a reply as it comes over the wire, the pack encrypted."""
    return json.dumps(gree_encrypt_pack({"t": "pack", "pack": pack}, CIPHER))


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


async def test_a_copy_of_an_empty_reply_is_not_the_answer(
    transport: GreeMqttTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway repeats its replies; an empty one passes any content check.

    The copy arrives after the next request went out. It must not be taken as
    the answer to that request: the real answer comes right after it.
    """
    monkeypatch.setattr(transport_mqtt, "DUPLICATE_RESPONSE_WINDOW", 5.0)
    await add(transport)
    empty = '{"t":"dat","cols":[]}'

    first = asyncio.ensure_future(transport.request(MAC, '{"t":"a"}'))
    await settle()
    broker().deliver(f"response/{MAC}", empty)
    assert await first == empty

    second = asyncio.ensure_future(
        transport.request(MAC, '{"t":"b"}', is_reply=lambda raw: True)
    )
    await settle()
    broker().deliver(f"response/{MAC}", empty)
    await settle()
    assert not second.done()

    broker().deliver(f"response/{MAC}", '{"t":"dat","cols":["Pow"]}')
    assert await second == '{"t":"dat","cols":["Pow"]}'


async def test_an_equal_answer_inside_the_window_is_not_lost(
    transport: GreeMqttTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle unit answers two requests in a row with the same bytes."""
    monkeypatch.setattr(transport_mqtt, "DUPLICATE_RESPONSE_WINDOW", 5.0)
    monkeypatch.setattr(transport_mqtt, "COPY_GRACE", 0.1)
    await add(transport)

    first = asyncio.ensure_future(transport.request(MAC, '{"t":"a"}'))
    await settle()
    broker().deliver(f"response/{MAC}", '{"t":"dat"}')
    await first

    second = asyncio.ensure_future(transport.request(MAC, '{"t":"b"}'))
    await settle()
    broker().deliver(f"response/{MAC}", '{"t":"dat"}')
    assert await second == '{"t":"dat"}'


async def test_an_equal_answer_after_the_window_is_taken_at_once(
    transport: GreeMqttTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Polls a minute apart are never taken for copies."""
    monkeypatch.setattr(transport_mqtt, "DUPLICATE_RESPONSE_WINDOW", 0.0)
    monkeypatch.setattr(transport_mqtt, "COPY_GRACE", 5.0)
    await add(transport)

    for _ in range(2):
        task = asyncio.ensure_future(transport.request(MAC, '{"t":"status"}'))
        await settle()
        broker().deliver(f"response/{MAC}", '{"t":"dat"}')
        assert await asyncio.wait_for(task, 1) == '{"t":"dat"}'
