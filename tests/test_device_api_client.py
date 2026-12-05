"""Tests for `DeviceApiClient`, the bound session with one device.

This is where the bind, the column probe and the diagnostic sweeps live. All of
it runs against a real UDP socket, so the retries and timeouts are real too.

The column probe is the expensive part to get wrong: it decides how many
columns every later poll may carry. A device that answers nothing must not end
up with a wrong limit that stays until the next rebind.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

from collections.abc import AsyncIterator, Callable
import logging
from typing import Any, override

from aiogree import device_api_client
from aiogree.api import POLLED_PROPS, GreeProp, StatusResult, gree_try_bind
from aiogree.cipher import EncryptionVersion
from aiogree.const import (
    MIN_PACK_PROPS,
    STATUS_CANARY_PROP,
    STATUS_CANARY_PROP_MAX_REQUESTS,
)
from aiogree.device_api_client import DeviceApiClient
from aiogree.errors import GreeBindingError, GreeConnectionError
from aiogree.helpers import gree_encrypt_pack
from aiogree.transport_udp import GreeUdpTransport
import pytest

from .conftest import RecordingHandler
from .fakes.device import (
    DEFAULT_MAC,
    DEFAULT_SESSION_KEY,
    ROTATED_SESSION_KEY,
    FakeGreeDevice,
)
from .fakes.transport import FakePushTransport
from .fakes.vrf import GATEWAY_MAC, FakeVrfGateway, sub_device_macs


@pytest.fixture
async def device() -> AsyncIterator[FakeGreeDevice]:
    """Start a plain device on a free port."""
    fake = FakeGreeDevice()
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


async def connect(device: FakeGreeDevice) -> tuple[DeviceApiClient, GreeUdpTransport]:
    """Build a client on a transport that points at the fake."""
    transport = GreeUdpTransport(device.host, device.port, max_retries=1, timeout=0.3)
    client = DeviceApiClient(mac=device.mac, userid=0)
    await client.set_transport(transport)
    return client, transport


def status_column_counts(device: FakeGreeDevice) -> list[int]:
    """How many columns each status request carried."""
    return [len(pack["cols"]) for pack in device.packs if pack.get("t") == "status"]


def canary_requests(device: FakeGreeDevice) -> int:
    """How many status requests asked for the canary prop alone."""
    return sum(
        1
        for pack in device.packs
        if pack.get("t") == "status" and pack.get("cols") == [STATUS_CANARY_PROP]
    )


def bind_requests(device: FakeGreeDevice) -> int:
    """How many bind requests reached the device."""
    return sum(1 for pack in device.packs if pack.get("t") == "bind")


async def test_bind_gets_the_key_and_version(device: FakeGreeDevice) -> None:
    """After a bind the client holds the session key the device handed out."""
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
    finally:
        await transport.disconnect()

    assert client.bound
    assert client.available
    assert client.encryption_key == DEFAULT_SESSION_KEY
    assert client.encryption_version == EncryptionVersion.V1
    assert client.binding_info is not None


async def test_bind_twice_does_nothing(device: FakeGreeDevice) -> None:
    """A second bind on a bound client is a no-op, not a second key exchange."""
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        device.reset_record()
        await client.bind(device.mac)
    finally:
        await transport.disconnect()

    assert device.requests == []


async def test_bind_without_a_transport_is_refused() -> None:
    """There is nothing to bind over."""
    client = DeviceApiClient(mac=DEFAULT_MAC, userid=0)

    with pytest.raises(GreeBindingError, match="No transport configured"):
        await client.bind(DEFAULT_MAC)


async def test_bind_without_a_controller_mac_is_refused(
    device: FakeGreeDevice,
) -> None:
    """Every request is addressed to a controller, so the MAC is required."""
    client, transport = await connect(device)

    try:
        with pytest.raises(GreeBindingError, match="No controller MAC provided"):
            await client.bind("  ")
    finally:
        await transport.disconnect()


async def test_a_device_that_never_answers_the_bind(device: FakeGreeDevice) -> None:
    """The bind fails and the client stays unbound."""
    device.answer_bind = False
    client, transport = await connect(device)

    try:
        with pytest.raises(GreeBindingError):
            await client.bind(device.mac)
    finally:
        await transport.disconnect()

    assert not client.bound


async def test_a_v2_device_binds_without_an_error_line(
    gree_logs: RecordingHandler,
) -> None:
    """V1 is tried first and fails on a V2 unit. That is not an error yet.

    The V1 bind goes unanswered, so it times out, and V2 then works. Users read
    an ERROR with a stack trace as a broken setup (issue 606), so the failed
    V1 attempt is logged at DEBUG, with its stack trace kept for debug logs.
    """
    fake = FakeGreeDevice(encryption_version=EncryptionVersion.V2)
    await fake.start()
    transport = GreeUdpTransport(fake.host, fake.port, max_retries=1, timeout=0.3)

    try:
        result = await gree_try_bind(fake.mac, 0, None, None, transport)
    finally:
        await transport.disconnect()
        fake.close()

    assert result.encryption_version == EncryptionVersion.V2
    assert result.encryption_key == DEFAULT_SESSION_KEY
    assert not [r for r in gree_logs.records if r.levelno >= logging.ERROR]

    failed_v1 = [
        r
        for r in gree_logs.records
        if r.levelno == logging.DEBUG
        and "Error in bind request" in r.getMessage()
        and r.getMessage().endswith("version 1")
    ]
    assert len(failed_v1) == 1
    assert failed_v1[0].exc_info is not None


async def test_a_bind_that_fails_with_every_version_logs_one_error(
    device: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Only when no version works is there an ERROR, and only one."""
    device.answer_bind = False
    transport = GreeUdpTransport(device.host, device.port, max_retries=1, timeout=0.3)

    try:
        with pytest.raises(GreeBindingError):
            await gree_try_bind(device.mac, 0, None, None, transport)
    finally:
        await transport.disconnect()

    errors = [r for r in gree_logs.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "every encryption version" in errors[0].getMessage()
    assert errors[0].exc_info is not None


async def test_a_device_without_a_column_limit(
    device: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """One probe is enough when the first one passes, and no limit is kept."""
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        probes = status_column_counts(device)
        device.reset_record()
        await client.query_props(
            [prop.value for prop in POLLED_PROPS], len(POLLED_PROPS)
        )
    finally:
        await transport.disconnect()

    assert probes == [len(POLLED_PROPS)]
    assert any("are not limited" in line for line in gree_logs.messages())
    assert status_column_counts(device) == [len(POLLED_PROPS)]


async def test_a_device_with_a_column_limit(gree_logs: RecordingHandler) -> None:
    """The probe finds the largest request the device still answers."""
    device = FakeGreeDevice(max_columns=12)
    await device.start()
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        device.reset_record()
        await client.query_props(
            [prop.value for prop in POLLED_PROPS], len(POLLED_PROPS)
        )
    finally:
        await transport.disconnect()
        device.close()

    assert any(
        "Status requests are limited to 12 columns" in line
        for line in gree_logs.messages()
    )
    assert max(status_column_counts(device)) == 12


async def test_a_device_that_answers_no_columns_at_all(
    gree_logs: RecordingHandler,
) -> None:
    """Every probe fails. The client falls back to the smallest request."""
    device = FakeGreeDevice(max_columns=0)
    await device.start()
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        device.reset_record()
        await client.query_props(
            [prop.value for prop in POLLED_PROPS], len(POLLED_PROPS)
        )
    finally:
        await transport.disconnect()
        device.close()

    assert any(
        "the device may be answering nothing at all" in line
        for line in gree_logs.warnings()
    )
    assert max(status_column_counts(device)) == MIN_PACK_PROPS


async def test_a_request_is_split_by_the_learned_limit() -> None:
    """After the probe, every request stays within the limit, in full chunks."""
    device = FakeGreeDevice(max_columns=12)
    await device.start()
    client, transport = await connect(device)
    props = [prop.value for prop in POLLED_PROPS]

    try:
        await client.bind(device.mac)
        device.reset_record()
        await client.query_props(props, len(props))
    finally:
        await transport.disconnect()
        device.close()

    full, rest = divmod(len(props), 12)
    assert status_column_counts(device) == [12] * full + ([rest] if rest else [])


async def test_a_device_that_stays_silent_above_its_limit(
    gree_logs: RecordingHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some firmwares send no reply at all above their limit, not even an empty one.

    The probe still finds the limit. Each silent probe is sent once and waits
    the probe timeout, so the transport retries do not multiply the bind time.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT_LOCAL", 0.2, raising=False)
    device = FakeGreeDevice(silent_above=12)
    await device.start()
    transport = GreeUdpTransport(device.host, device.port, max_retries=3, timeout=0.3)
    client = DeviceApiClient(mac=device.mac, userid=0)
    await client.set_transport(transport)

    try:
        await client.bind(device.mac)
    finally:
        await transport.disconnect()
        device.close()

    silent = [count for count in status_column_counts(device) if count > 12]
    assert silent
    assert len(silent) == len(set(silent))
    assert any(
        "Status requests are limited to 12 columns" in line
        for line in gree_logs.messages()
    )


def record_probe_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """Record the timeout that each column probe request gets.

    A probe is the only status request with the throw-away name X00.
    """
    timeouts: list[float | None] = []
    real_get_status = device_api_client.gree_get_status

    async def spy(*args: Any, **kwargs: Any) -> StatusResult:
        if "X00" in args[3]:
            timeouts.append(args[8] if len(args) > 8 else kwargs.get("timeout"))
        return await real_get_status(*args, **kwargs)

    monkeypatch.setattr(device_api_client, "gree_get_status", spy)
    return timeouts


async def test_a_local_probe_waits_the_short_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 635: a silent probe over UDP waited 5 s, twice per unit at every start.

    A LAN reply comes in milliseconds, and a late UDP reply cannot answer the
    next probe, so a local probe waits PROBE_TIMEOUT_LOCAL instead.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.3)
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT_LOCAL", 0.2, raising=False)
    timeouts = record_probe_timeouts(monkeypatch)
    device = FakeGreeDevice(silent_above=12)
    await device.start()
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
    finally:
        await transport.disconnect()
        device.close()

    assert timeouts
    assert set(timeouts) == {0.2}


class FakeRepeatingTransport(FakePushTransport):
    """A transport that can hand a late copy of a reply to a later request, as MQTT."""

    repeats_replies = True


async def test_a_probe_over_a_repeating_transport_keeps_the_long_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over MQTT a late probe reply can answer a later probe the unit did not answer.

    That would set the limit too high, so these probes keep PROBE_TIMEOUT.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.3)
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT_LOCAL", 0.2, raising=False)
    timeouts = record_probe_timeouts(monkeypatch)
    fake = FakeGreeDevice(max_columns=12)
    client = DeviceApiClient(mac=fake.mac, userid=0)
    await client.set_transport(FakeRepeatingTransport(fake))

    await client.bind(fake.mac)

    assert len(timeouts) > 1
    assert set(timeouts) == {0.3}


async def test_a_query_reports_what_the_device_left_out(
    device: FakeGreeDevice,
) -> None:
    """A device may answer fewer columns than asked. That is normal."""
    device.unsupported_props = {GreeProp.FEAT_TURBO_MODE.value}
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        result = await client.query_props(
            [GreeProp.POWER.value, GreeProp.FEAT_TURBO_MODE.value], 2
        )
    finally:
        await transport.disconnect()

    assert result.prop_values == {GreeProp.POWER.value: "1"}
    assert result.missing_props == [GreeProp.FEAT_TURBO_MODE.value]


async def test_a_query_raises_when_the_device_goes_quiet(
    device: FakeGreeDevice,
) -> None:
    """A normal poll must fail loudly, so the entity goes unavailable.

    It sends no canary: the error is raised either way, so a canary would
    only add a wait and a warning to every poll of a unit that is off.
    """
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        device.answer_status = False
        device.reset_record()

        with pytest.raises(GreeConnectionError):
            await client.query_props([GreeProp.TARGET_TEMPERATURE_1.value])
    finally:
        await transport.disconnect()

    assert canary_requests(device) == 0
    assert not client.available


async def test_a_sweep_goes_on_when_the_device_answers_the_canary(
    device: FakeGreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prop the device never answers is missing, and the sweep goes on.

    After each unanswered request one canary request checks that the device
    still talks. It does, so the next prop is asked as normal.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        device.ignored_props = {"ElcDatDte", "ElcDatHor"}
        device.reset_record()

        result = await client.query_props(
            [
                GreeProp.TARGET_TEMPERATURE_1.value,
                "ElcDatDte",
                "ElcDatHor",
                GreeProp.OP_MODE.value,
            ],
            request_batch=1,
            error_as_missing=True,
            max_attempts=1,
        )
    finally:
        await transport.disconnect()

    assert result.prop_values == {
        GreeProp.TARGET_TEMPERATURE_1.value: "21",
        GreeProp.OP_MODE.value: "1",
    }
    assert sorted(result.missing_props) == ["ElcDatDte", "ElcDatHor"]
    assert canary_requests(device) == 2
    assert client.available


async def test_a_sweep_raises_when_the_device_stops_answering(
    device: FakeGreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device that does not answer the canary either is gone.

    The error is raised even with error_as_missing, so a sweep does not wait
    out every prop on a device that stopped talking.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    client, transport = await connect(device)
    props = [f"Prop{i:02d}" for i in range(12)]

    try:
        await client.bind(device.mac)
        device.answer_status = False
        device.reset_record()

        with pytest.raises(GreeConnectionError):
            await client.query_props(
                props, request_batch=1, error_as_missing=True, max_attempts=1
            )
    finally:
        await transport.disconnect()

    assert status_column_counts(device) == [1] * (1 + STATUS_CANARY_PROP_MAX_REQUESTS)
    assert canary_requests(device) == STATUS_CANARY_PROP_MAX_REQUESTS
    assert not client.available


async def test_a_sweep_stops_when_the_device_dies_part_way(
    device: FakeGreeDevice,
    gree_logs: RecordingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that answers the first props and then goes quiet is gone.

    The sweep stops at the first unanswered prop plus one canary round, and
    logs one canary warning. It does not wait out the rest of the props.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    client, transport = await connect(device)
    props = [GreeProp.POWER.value, GreeProp.OP_MODE.value]
    props += [f"Prop{i:02d}" for i in range(10)]

    try:
        await client.bind(device.mac)
        device.reset_record()
        device.drop_after = 2

        with pytest.raises(GreeConnectionError):
            await client.query_props(
                props, request_batch=1, error_as_missing=True, max_attempts=1
            )
    finally:
        await transport.disconnect()

    # A dropped request is not decrypted, so it is in `requests` but not in
    # `packs`. Every request after the reset is a one-column status request.
    assert len(device.requests) == 2 + 1 + STATUS_CANARY_PROP_MAX_REQUESTS
    assert not client.available
    canary_warnings = [
        line
        for line in gree_logs.warnings()
        if "Assessing if device is responding" in line
    ]
    assert len(canary_warnings) == 1


async def test_one_attempt_asks_an_ignored_prop_once(
    device: FakeGreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With max_attempts=1 an ignored prop costs one request, not every retry.

    The default uses the retries of the transport, so the same sweep asks the
    ignored prop more than once.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    transport = GreeUdpTransport(device.host, device.port, max_retries=3, timeout=0.3)
    client = DeviceApiClient(mac=device.mac, userid=0)
    await client.set_transport(transport)
    props = [GreeProp.POWER.value, "ElcDatDte"]

    def asked_ignored() -> int:
        return sum(
            1
            for pack in device.packs
            if pack.get("t") == "status" and pack.get("cols") == ["ElcDatDte"]
        )

    try:
        await client.bind(device.mac)
        device.ignored_props = {"ElcDatDte"}

        device.reset_record()
        result = await client.query_props(
            props, request_batch=1, error_as_missing=True, max_attempts=1
        )
        with_one_attempt = asked_ignored()

        device.reset_record()
        await client.query_props(props, request_batch=1, error_as_missing=True)
        with_default = asked_ignored()
    finally:
        await transport.disconnect()

    assert result.missing_props == ["ElcDatDte"]
    assert with_one_attempt == 1
    assert with_default > 1


async def test_a_sweep_keeps_going_while_the_device_answers(
    device: FakeGreeDevice,
) -> None:
    """Props the device does not know cost one timeout each, not a whole sweep."""
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        device.unsupported_props = {"Unknown1", "Unknown2"}
        result = await client.query_props(
            [GreeProp.POWER.value, "Unknown1", "Unknown2", GreeProp.OP_MODE.value],
            request_batch=1,
            error_as_missing=True,
            max_attempts=1,
        )
    finally:
        await transport.disconnect()

    assert result.prop_values == {
        GreeProp.POWER.value: "1",
        GreeProp.OP_MODE.value: "1",
    }
    assert sorted(result.missing_props) == ["Unknown1", "Unknown2"]


async def test_set_props_reaches_the_device(device: FakeGreeDevice) -> None:
    """A command changes the value the device reports afterwards."""
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        await client.set_props({GreeProp.POWER.value: 0})
    finally:
        await transport.disconnect()

    assert device.values[GreeProp.POWER.value] == 0


async def test_a_query_on_an_unbound_client_tries_to_bind_first() -> None:
    """Without a controller MAC there is nothing to rebind to."""
    client = DeviceApiClient(mac=DEFAULT_MAC, userid=0)

    with pytest.raises(GreeBindingError):
        await client.query_props([GreeProp.POWER.value])


async def test_unbind_and_rebind(device: FakeGreeDevice) -> None:
    """A rebind measures the device again, because firmware can change."""
    client, transport = await connect(device)

    try:
        await client.bind(device.mac)
        await client.unbind()

        assert not client.bound
        assert not client.available

        device.reset_record()
        await client.rebind()
    finally:
        await transport.disconnect()

    assert client.bound
    assert client.encryption_key == DEFAULT_SESSION_KEY
    assert status_column_counts(device) == [len(POLLED_PROPS)]


async def test_unbind_on_an_unbound_client_does_nothing() -> None:
    """Calling it twice is safe."""
    client = DeviceApiClient(mac=DEFAULT_MAC, userid=0)

    await client.unbind()

    assert not client.bound


async def test_a_pushed_status_reaches_the_listeners() -> None:
    """Over MQTT the device sends status without being asked."""
    fake = FakeGreeDevice()
    transport = FakePushTransport(fake)
    client = DeviceApiClient(mac=fake.mac, userid=0)
    await client.set_transport(transport)
    await client.bind(fake.mac)

    seen: list[dict[str, str]] = []
    client.add_status_listener(seen.append)

    payload = gree_encrypt_pack(
        {"t": "pack", "pack": {"t": "dat", "cols": ["Pow"], "dat": [1]}},
        fake.session_cipher(),
    )
    transport.push(fake.mac, f"gree/{fake.mac}/status", payload)

    assert seen == [{"Pow": "1"}]


async def test_a_pushed_message_on_another_topic_is_ignored() -> None:
    """Only the status topic carries state."""
    fake = FakeGreeDevice()
    transport = FakePushTransport(fake)
    client = DeviceApiClient(mac=fake.mac, userid=0)
    await client.set_transport(transport)
    await client.bind(fake.mac)

    seen: list[dict[str, str]] = []
    client.add_status_listener(seen.append)

    payload = gree_encrypt_pack(
        {"t": "pack", "pack": {"t": "dat", "cols": ["Pow"], "dat": [1]}},
        fake.session_cipher(),
    )
    transport.push(fake.mac, f"gree/{fake.mac}/res", payload)

    assert not seen


async def test_a_listener_that_raises_does_not_stop_the_others(
    gree_logs: RecordingHandler,
) -> None:
    """One broken entity must not block the rest of the update."""
    fake = FakeGreeDevice()
    transport = FakePushTransport(fake)
    client = DeviceApiClient(mac=fake.mac, userid=0)
    await client.set_transport(transport)
    await client.bind(fake.mac)

    seen: list[dict[str, str]] = []

    def broken(_: dict[str, str]) -> None:
        raise RuntimeError("entity is gone")

    client.add_status_listener(broken)
    client.add_status_listener(seen.append)

    payload = gree_encrypt_pack(
        {"t": "pack", "pack": {"t": "dat", "cols": ["Pow"], "dat": [1]}},
        fake.session_cipher(),
    )
    transport.push(fake.mac, f"gree/{fake.mac}/status", payload)

    assert seen == [{"Pow": "1"}]
    assert any(
        "Error during listener execution" in line for line in gree_logs.messages()
    )


async def test_removing_a_listener_that_is_not_there_is_logged(
    gree_logs: RecordingHandler,
) -> None:
    """It is a programming error, but it must not raise."""
    client = DeviceApiClient(mac=DEFAULT_MAC, userid=0)

    client.remove_status_listener(lambda _: None)

    assert any("not in the listeners list" in line for line in gree_logs.warnings())


async def bind_sub_units(
    gateway: FakeVrfGateway,
) -> tuple[FakePushTransport, list[DeviceApiClient]]:
    """Bind two sub-units of one gateway over one shared transport."""
    transport = FakePushTransport(gateway)
    clients: list[DeviceApiClient] = []

    for mac in sub_device_macs(gateway.mac, 2):
        client = DeviceApiClient(mac=mac, userid=0)
        await client.set_transport(transport)
        await client.bind(gateway.mac)
        clients.append(client)

    return transport, clients


async def test_sub_units_of_one_controller_share_one_bind() -> None:
    """The transport binds once per controller MAC, not once per sub-unit."""
    gateway = FakeVrfGateway()
    sub_macs = sub_device_macs(GATEWAY_MAC, 2)

    transport, clients = await bind_sub_units(gateway)

    assert bind_requests(gateway) == 1
    assert all(client.bound for client in clients)
    assert all(client.encryption_key == DEFAULT_SESSION_KEY for client in clients)
    assert transport.subscriptions == [GATEWAY_MAC]
    assert transport.connections == {GATEWAY_MAC: sub_macs}
    assert transport.listener_macs() == set(sub_macs)


async def test_polling_a_bound_sub_unit_does_not_bind_again() -> None:
    """A poll uses the shared binding, so no key exchange goes out."""
    gateway = FakeVrfGateway()
    sub_macs = sub_device_macs(GATEWAY_MAC, 2)
    _, clients = await bind_sub_units(gateway)
    gateway.reset_record()

    for client in clients:
        result = await client.query_props([GreeProp.POWER.value])
        assert result.prop_values == {GreeProp.POWER.value: "1"}

    assert bind_requests(gateway) == 0
    assert [pack["mac"] for pack in gateway.packs] == sub_macs


class DeviceRecordingTransport(FakePushTransport):
    """Remember the device MAC that each request names."""

    def __init__(self, device: FakeGreeDevice) -> None:
        """Wrap a fake device and start an empty record."""
        super().__init__(device)
        self.mac_devices: list[str | None] = []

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
        """Record the device MAC, then answer like the plain fake."""
        self.mac_devices.append(mac_device)
        return await super().request(
            mac_controller, json_str, max_attempts, timeout, mac_device, is_reply
        )


async def test_the_bind_of_a_sub_unit_names_the_sub_unit() -> None:
    """The bind goes to the gateway but names the sub-unit (issue 622).

    Over MQTT a sub-unit may get the bind reply on its own topic, so the
    transport must know which device asked.
    """
    gateway = FakeVrfGateway()
    sub_mac = sub_device_macs(GATEWAY_MAC, 1)[0]
    transport = DeviceRecordingTransport(gateway)
    client = DeviceApiClient(mac=sub_mac, userid=0)
    await client.set_transport(transport)

    await client.bind(gateway.mac)

    assert bind_requests(gateway) == 1
    assert transport.mac_devices[0] == sub_mac


async def test_a_forced_rebind_gives_every_sub_unit_the_new_key() -> None:
    """After a key rotation, one forced rebind fixes every sub-unit.

    The other sub-unit stays bound the whole time, so the transport still has
    a binding for the controller. The fresh key must replace it.
    """
    gateway = FakeVrfGateway()
    _, clients = await bind_sub_units(gateway)

    gateway.rotate_key()
    gateway.reset_record()
    await clients[0].rebind(force_bind=True)

    assert bind_requests(gateway) == 1
    assert all(client.encryption_key == ROTATED_SESSION_KEY for client in clients)

    for client in clients:
        result = await client.query_props([GreeProp.POWER.value])
        assert result.prop_values == {GreeProp.POWER.value: "1"}
        assert client.bound


async def test_the_binding_goes_when_the_last_sub_unit_leaves() -> None:
    """The binding lives while any device of the controller is connected."""
    gateway = FakeVrfGateway()
    transport, clients = await bind_sub_units(gateway)

    await clients[0].unbind()

    assert transport.get_controller_binding_info(GATEWAY_MAC) is not None
    assert clients[1].bound
    assert not transport.unsubscriptions

    await clients[1].unbind()

    assert transport.get_controller_binding_info(GATEWAY_MAC) is None
    assert transport.connections == {}
    assert transport.unsubscriptions == [GATEWAY_MAC]
    assert not transport.connected
