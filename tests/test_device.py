"""Tests for `GreeDevice`, the object Home Assistant talks to.

Two kinds of test live here. The first drives the real bind and poll cycle
against a fake device over UDP. The second checks the rules between features:
sleep, turbo, energy saving, smart heat and humidity control all switch each
other off, and several of them are only allowed in one operation mode. Those
rules are what a user runs into, and they are pure state logic once a device
is bound.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from aiogree import device_api_client, transport_mqtt
from aiogree.api import (
    AuxiliaryHeatMode,
    FanSpeed,
    GreeProp,
    HorizontalSwingMode,
    HumidityControlMode,
    InfoProp,
    OperationMode,
    OtherProps,
    SleepMode,
    TemperatureUnits,
    VerticalSwingMode,
)
from aiogree.cloud_api import CLOUD_SERVERS, GreeRegion
from aiogree.device import GreeDevice
from aiogree.errors import (
    GreeBindingError,
    GreeConnectionError,
    GreeContinuousDryUnavailable,
    GreeEnergySavingUnavailable,
    GreeHumidityControlTargetUnavailable,
    GreeHumidityControlUnavailable,
    GreeProtocolError,
    GreeSleepUnavailable,
    GreeSmartDryUnavailable,
    GreeSmartHeatUnavailable,
    GreeTurboUnavailable,
)
from aiogree.transport_mqtt import GreeMqttTransport
from aiogree.transport_udp import GreeUdpTransport
import pytest

from .conftest import RecordingHandler
from .fakes.cloud import FakeGreeCloud
from .fakes.device import DEFAULT_MAC, DEFAULT_SESSION_KEY, FakeGreeDevice
from .fakes.mqtt import FakeMqttBroker, FakeMqttClient

# A unit that reports something for every property, so nothing is pruned by
# accident. The values are plausible ones from a real poll.
LIVE_VALUES: dict[str, Any] = {
    GreeProp.POWER.value: 1,
    GreeProp.OP_MODE.value: OperationMode.cool.value,
    GreeProp.FAN_SPEED.value: FanSpeed.auto.value,
    GreeProp.TARGET_TEMPERATURE_1.value: 21,
    GreeProp.TARGET_TEMPERATURE_BIT_1.value: 0,
    GreeProp.TARGET_TEMPERATURE_UNIT_1.value: TemperatureUnits.C.value,
    GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: 61,
    GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value: 52,
    GreeProp.SENSOR_HUMIDITY_1.value: 55,
    GreeProp.FEATURE_HUMIDITY_CONTROL.value: HumidityControlMode.disabled.value,
    GreeProp.FEATURE_HUMIDITY_TARGET.value: 6,
    InfoProp.HID.value: "362001065279+U-CS532Z(LT)V3.75.bin",
    InfoProp.PROTOCOL_VERSION.value: "V1.2.1",
    InfoProp.DEVICE_NAME.value: "Study",
    InfoProp.MODEL_TYPE.value: 32768,
    InfoProp.VENDER.value: 1,
}


@pytest.fixture
async def unit() -> AsyncIterator[FakeGreeDevice]:
    """Start a fake unit that reports a full state."""
    fake = FakeGreeDevice()
    fake.values.update(LIVE_VALUES)
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


async def bind(unit: FakeGreeDevice) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind a device to a transport that points at the fake unit."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    return device, transport


@pytest.fixture
async def bound(unit: FakeGreeDevice) -> AsyncIterator[GreeDevice]:
    """Bind a device and run its info fetch and first poll."""
    device, transport = await bind(unit)
    try:
        yield device
    finally:
        await transport.disconnect()


@pytest.fixture
async def bound_sub_unit(unit: FakeGreeDevice) -> AsyncIterator[GreeDevice]:
    """Bind an indoor unit that sits behind the fake unit as its VRF gateway."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study VRF", mac_addr=f"{unit.mac}01")
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    try:
        yield device
    finally:
        await transport.disconnect()


#
# Bind and poll
#


async def test_bind_fetches_info_and_status(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A finished bind leaves the device available and knowing its firmware."""
    assert bound.is_bound
    assert bound.available
    assert bound.encryption_key == DEFAULT_SESSION_KEY
    assert bound.mac_address == unit.mac
    assert bound.unique_id == unit.mac
    assert bound.firmware_version == "3.75 (Protocol: 1.2.1)"
    assert bound.firmware_code == "362001065279 (UDP)"
    assert bound.power_mode is True


async def test_bind_without_a_transport_is_refused() -> None:
    """There is nothing to talk over."""
    device = GreeDevice(name="Study", mac_addr=DEFAULT_MAC)

    with pytest.raises(GreeBindingError, match="No transport provided"):
        await device.bind_with_transport()


async def test_bind_without_a_controller_mac_is_refused(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """A transport with no controller MAC cannot be used, so no attempt is left."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeBindingError):
            await device.bind_with_transport(local_transport=transport)
    finally:
        await transport.disconnect()

    assert any(
        "No controller MAC provided for local transport" in line
        for line in gree_logs.messages()
    )


async def test_bind_fails_when_the_unit_never_answers(unit: FakeGreeDevice) -> None:
    """The error from the last attempt is what the caller gets."""
    unit.answer_bind = False
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeBindingError):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )
    finally:
        await transport.disconnect()

    assert not device.is_bound


async def test_a_unit_that_answers_an_empty_status_is_not_pruned(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """An empty status is a failed request, not proof that nothing is supported.

    Pruning on it would leave the device with nothing to poll for good, so the
    bind fails instead and Home Assistant retries later.
    """
    unit.max_columns = 0
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    polled_before = set(device._state.polled_properties)  # noqa: SLF001

    try:
        with pytest.raises(GreeProtocolError, match="returned no status values"):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )
    finally:
        await transport.disconnect()

    assert set(device._state.polled_properties) == polled_before  # noqa: SLF001
    assert not any(
        "is unsupported on this device" in line for line in gree_logs.messages()
    )


async def test_a_property_the_unit_does_not_answer_is_dropped(
    unit: FakeGreeDevice,
) -> None:
    """What the unit leaves out of its first status is never asked for again."""
    unit.unsupported_props = {GreeProp.FEAT_TURBO_MODE.value}
    device, transport = await bind(unit)

    try:
        assert not device.supports_property(GreeProp.FEAT_TURBO_MODE)
        assert device.supports_property(GreeProp.POWER)
    finally:
        await transport.disconnect()


async def test_a_poll_after_the_bind_asks_only_the_kept_props(
    unit: FakeGreeDevice,
) -> None:
    """A unit without a column limit gets every kept prop in one request.

    The props the bind dropped stay out of every later poll.
    """
    unit.unsupported_props = {GreeProp.FEAT_TURBO_MODE.value}
    device, transport = await bind(unit)

    try:
        unit.reset_record()
        await device.fetch_device_status()
    finally:
        await transport.disconnect()

    kept = {prop.value for prop in device._state.polled_properties}  # noqa: SLF001
    polls = [pack["cols"] for pack in unit.packs if pack.get("t") == "status"]
    assert len(polls) == 1
    assert set(polls[0]) == kept
    assert GreeProp.FEAT_TURBO_MODE.value not in polls[0]


async def test_an_info_reply_with_a_value_missing_still_binds(
    unit: FakeGreeDevice,
) -> None:
    """Some GCM units name more info columns than they send values for.

    The values cannot be matched to the names, so the device asks for the info
    again, one column at a time. The column without a value is left out, and
    the other columns keep their own values.
    """
    unit.unsupported_props = {
        InfoProp.BC.value,
        InfoProp.MODEL_NEW.value,
        InfoProp.MID_TYPE.value,
        InfoProp.BUS.value,
    }
    unit.valueless_props = {InfoProp.SERVER.value}
    device, transport = await bind(unit)

    try:
        assert device.is_bound
        assert device.firmware_version == "3.75 (Protocol: 1.2.1)"
        assert device.firmware_code == "362001065279 (UDP)"
        assert InfoProp.SERVER not in device._state.info  # noqa: SLF001

        info_requests = [
            pack["cols"]
            for pack in unit.packs
            if pack.get("t") == "status" and InfoProp.HID.value in pack["cols"]
        ]
        assert len(info_requests[0]) == len(InfoProp)
        assert info_requests[1:] == [[InfoProp.HID.value]]
    finally:
        await transport.disconnect()


async def test_only_the_sensor_that_reports_is_kept(unit: FakeGreeDevice) -> None:
    """A unit exposes the same sensor under several names, most of them zero."""
    device, transport = await bind(unit)

    try:
        assert device.supports_property(GreeProp.SENSOR_INDOOR_TEMPERATURE_1)
        assert not device.supports_property(GreeProp.SENSOR_INDOOR_TEMPERATURE_2)
    finally:
        await transport.disconnect()


async def test_the_room_temperature_prefers_temsen(unit: FakeGreeDevice) -> None:
    """A unit that answers both room columns shows TemSen (issue 592).

    In Heat, EnvTem reads about 3 degrees above TemSen. The unit regulates on
    TemSen, and the Gree app shows it, so the room and the target agree.
    """
    unit.values.update({"TemSen": 61, "EnvTem": 64})
    device, transport = await bind(unit)

    try:
        assert device.indoors_temperature_c == 21
        assert device.supports_property(GreeProp("TemSen"))
        assert not device.supports_property(GreeProp("EnvTem"))
    finally:
        await transport.disconnect()


async def test_the_room_temperature_falls_back_to_envtem(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers TemSen with 0 shows EnvTem."""
    unit.values.update({"TemSen": 0, "EnvTem": 64})
    device, transport = await bind(unit)

    try:
        assert device.indoors_temperature_c == 24
        assert device.supports_property(GreeProp("EnvTem"))
        assert not device.supports_property(GreeProp("TemSen"))
    finally:
        await transport.disconnect()


async def test_the_outdoor_temperature_prefers_temssenout(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers both outdoor columns shows TemsSenOut (issue 592)."""
    unit.values.update({"TemSen": 61, "TemsSenOut": 45, "OutEnvTem": 52})
    device, transport = await bind(unit)

    try:
        assert device.outdoors_temperature_c == 5
        assert not device.supports_property(GreeProp("OutEnvTem"))
    finally:
        await transport.disconnect()


async def test_the_outdoor_temperature_falls_back_to_outenvtem(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers TemsSenOut with 0 shows OutEnvTem."""
    unit.values.update({"TemSen": 61, "TemsSenOut": 0, "OutEnvTem": 52})
    device, transport = await bind(unit)

    try:
        assert device.outdoors_temperature_c == 12
        assert not device.supports_property(GreeProp("TemsSenOut"))
    finally:
        await transport.disconnect()


async def test_a_sensor_that_reports_celsius_plus_forty_is_corrected(
    bound: GreeDevice,
) -> None:
    """61 indoors is not real. The resolver takes the offset off."""
    assert bound.indoors_temperature_c == 21
    assert bound.outdoors_temperature_c == 12
    assert bound.humidity == 55


#
# Outdoor temperature offset
#
# The outdoor sensor has a wide window (-40 to 60 degrees), so most values fit
# both readings. While undecided, it follows the room sensor, and assumes the
# offset when the room sensor is undecided too. Each test reads the outdoor
# value first, because each sensor entity reads its own property and the order
# in a poll is not fixed.


async def outdoor_unit(
    unit: FakeGreeDevice, room_raw: int, outdoor_raw: int
) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind a unit with the given raw room and outdoor values."""
    unit.values.update(
        {
            GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: room_raw,
            GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value: outdoor_raw,
        }
    )
    return await bind(unit)


async def test_outdoor_follows_a_room_sensor_with_the_offset(
    unit: FakeGreeDevice,
) -> None:
    """The report on PR 587: raw 39 outdoors is -1 degrees, not 39.

    39 fits the outdoor window with and without the offset. The room sensor at
    62 can only have the offset (62 degrees indoors is not real).
    """
    device, transport = await outdoor_unit(unit, room_raw=62, outdoor_raw=39)

    try:
        assert device.outdoors_temperature_c == -1
        assert device.indoors_temperature_c == 22
    finally:
        await transport.disconnect()


async def test_outdoor_follows_a_room_sensor_without_the_offset(
    unit: FakeGreeDevice,
) -> None:
    """A unit like the one in issue 246 sends plain Celsius.

    A room sensor at 22 cannot have the offset (that would be -18 degrees
    indoors), so outdoor 30 is 30, also on a hot day with 55.
    """
    device, transport = await outdoor_unit(unit, room_raw=22, outdoor_raw=30)

    try:
        assert device.outdoors_temperature_c == 30
        assert device.indoors_temperature_c == 22

        unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 55
        await device.fetch_device_status()
        assert device.outdoors_temperature_c == 55
    finally:
        await transport.disconnect()


async def test_outdoor_assumes_the_offset_while_the_room_is_undecided(
    unit: FakeGreeDevice,
) -> None:
    """Room 30 fits both readings, so the room keeps "no offset".

    The outdoor sensor assumes the offset instead, so outdoor 30 is -10.
    """
    device, transport = await outdoor_unit(unit, room_raw=30, outdoor_raw=30)

    try:
        assert device.outdoors_temperature_c == -10
        assert device.indoors_temperature_c == 30
    finally:
        await transport.disconnect()


async def test_an_outdoor_zero_does_not_decide(unit: FakeGreeDevice) -> None:
    """Raw 0 is -40 degrees with the offset, so it fits the window both ways.

    The resolver keeps its lowest value until the next start. If raw 0 decided
    "no offset", raw 39 would show 39 again.
    """
    device, transport = await outdoor_unit(unit, room_raw=62, outdoor_raw=39)

    try:
        unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 0
        await device.fetch_device_status()
        assert device.outdoors_temperature_c == -40

        unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 39
        await device.fetch_device_status()
        assert device.outdoors_temperature_c == -1
    finally:
        await transport.disconnect()


#
# Compressor telemetry
#

# A unit that reports compressor telemetry while its compressor runs. The
# temperatures carry the offset of 40, as the room sensor of this unit does.
COMPRESSOR_VALUES: dict[str, Any] = {
    GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 58,
    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 115,
    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: 48,
    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value: 85,
}
COMPRESSOR_PROPS = [
    GreeProp.SENSOR_COMPRESSOR_FREQUENCY,
    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE,
    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE,
    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE,
]


async def test_a_unit_without_compressor_columns_has_no_compressor_data(
    unit: FakeGreeDevice,
) -> None:
    """The dev unit leaves the columns out. Nothing is kept or shown."""
    unit.unsupported_props = {prop.value for prop in COMPRESSOR_PROPS}
    device, transport = await bind(unit)

    try:
        for prop in COMPRESSOR_PROPS:
            assert not device.supports_property(prop)
            assert prop not in device._state.polled_properties  # noqa: SLF001
        assert not device.has_compressor_data
        assert device.compressor_frequency is None
        assert device.compressor_running is None
        assert device.compressor_temperature_c is None
        assert device.indoor_coil_temperature_c is None
        assert device.outdoor_coil_temperature_c is None
    finally:
        await transport.disconnect()


async def test_a_unit_without_compressor_columns_logs_nothing_about_them(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """A poll does not look for a frequency that the unit does not send.

    Before, every poll logged that CompressorFqy was not found (5.0.3).
    """
    unit.unsupported_props = {prop.value for prop in COMPRESSOR_PROPS}
    device, transport = await bind(unit)

    try:
        gree_logs.records.clear()
        await device.fetch_device_status()
        await device.fetch_device_status()
        assert not [line for line in gree_logs.messages() if "CompressorFqy" in line]
    finally:
        await transport.disconnect()


async def test_compressor_temperatures_that_answer_zero_are_dropped(
    bound: GreeDevice,
) -> None:
    """A unit that answers 0 for every compressor column keeps only the frequency.

    A temperature of 0 is not a value. The frequency is 0 while the compressor
    rests, so the column is kept, and the user decides with the feature
    Compressor Running. A 0 that was never above 0 is not "stopped".
    """
    for prop in COMPRESSOR_PROPS:
        if prop is GreeProp.SENSOR_COMPRESSOR_FREQUENCY:
            assert bound.supports_property(prop)
        else:
            assert not bound.supports_property(prop)
    assert bound.compressor_running is None


async def test_a_running_compressor_is_reported(unit: FakeGreeDevice) -> None:
    """Every column with a value is kept, and the offset of 40 comes off."""
    unit.values.update(COMPRESSOR_VALUES)
    device, transport = await bind(unit)

    try:
        for prop in COMPRESSOR_PROPS:
            assert device.supports_property(prop)
        assert device.has_compressor_data
        assert device.compressor_frequency == 58
        assert device.compressor_running is True
        assert device.compressor_temperature_c == 75
        assert device.indoor_coil_temperature_c == 8
        assert device.outdoor_coil_temperature_c == 45
    finally:
        await transport.disconnect()


async def test_a_stopped_compressor_at_bind_keeps_its_frequency(
    unit: FakeGreeDevice,
) -> None:
    """The frequency is 0 while the compressor rests, which is not "missing".

    The unit reports a compressor temperature, so it has telemetry. Its
    frequency is kept. A 0 is only trusted after the frequency was above 0
    once (issue 615), so the compressor is unknown at bind, running once it
    starts, and stopped when it rests again.
    """
    unit.values.update(
        {
            GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 0,
            GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 62,
        }
    )
    device, transport = await bind(unit)

    try:
        assert device.has_compressor_data
        assert device.compressor_frequency == 0
        assert not device.compressor_frequency_seen
        assert device.compressor_running is None
        assert device.supports_property(GreeProp.SENSOR_COMPRESSOR_TEMPERATURE)
        assert not device.supports_property(GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE)

        unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 40
        await device.fetch_device_status()
        assert device.compressor_frequency_seen
        assert device.compressor_running is True

        unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
        await device.fetch_device_status()
        assert device.compressor_running is False
    finally:
        await transport.disconnect()


async def test_a_frequency_that_stays_zero_is_not_trusted(
    unit: FakeGreeDevice,
) -> None:
    """Issue 615: some units answer CompressorFqy with 0, also while they heat.

    The unit is on in Heat (Pow 1, Mod 4) and its compressor temperature rises,
    but the frequency stays 0. A 0 that was never above 0 does not prove that
    the compressor rests, so the compressor is unknown and the action follows
    the mode. The frequency sensor still shows the 0 that the unit reports.
    """
    unit.values.update(
        {
            GreeProp.POWER.value: 1,
            GreeProp.OP_MODE.value: 4,
            GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 0,
            GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 47,
        }
    )
    device, transport = await bind(unit)

    try:
        assert device.has_compressor_data
        assert device.compressor_frequency == 0
        assert device.compressor_running is None

        for raw_c in (60, 74):
            unit.values[GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value] = raw_c
            await device.fetch_device_status()
            assert device.compressor_temperature_c == raw_c - 40
            assert device.compressor_frequency == 0
            assert not device.compressor_frequency_seen
            assert device.compressor_running is None
    finally:
        await transport.disconnect()


async def test_a_zero_frequency_without_a_temperature_is_kept(
    unit: FakeGreeDevice,
) -> None:
    """An answered frequency column is kept, with or without a temperature.

    Whether the unit really reports it is the choice of the user, with the
    feature Compressor Running. Until the frequency was above 0, the
    compressor is unknown.
    """
    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    device, transport = await bind(unit)

    try:
        assert device.has_compressor_data
        assert not device.supports_property(GreeProp.SENSOR_COMPRESSOR_TEMPERATURE)
        assert device.compressor_running is None
    finally:
        await transport.disconnect()


async def test_telemetry_temperatures_follow_the_room_sensor_offset(
    unit: FakeGreeDevice,
) -> None:
    """An undecided coil value takes the offset decision of the room sensor.

    48 fits the coil window with and without the offset. A room sensor at 20
    cannot have the offset (that would be -20 degrees), so 48 is 48.
    """
    unit.values.update(
        {
            GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: 20,
            GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: 48,
        }
    )
    device, transport = await bind(unit)

    try:
        assert device.indoors_temperature_c == 20
        assert device.indoor_coil_temperature_c == 48
    finally:
        await transport.disconnect()


async def test_the_indoor_coil_is_not_the_room_temperature(
    unit: FakeGreeDevice,
) -> None:
    """InEvaTem is the coil. The room temperature still comes from TemSen.

    The fake answers the frequency with 0, which was never above 0, so the
    compressor is unknown and the action follows the mode.
    """
    unit.values[GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value] = 48
    device, transport = await bind(unit)

    try:
        assert device.indoors_temperature_c == 21
        assert device.indoor_coil_temperature_c == 8
        assert device.compressor_running is None
    finally:
        await transport.disconnect()


async def test_push_sends_only_what_changed(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A push carries the pending values plus the forced beeper columns."""
    bound.set_power_mode(False)
    unit.reset_record()

    await bound.push_device_status()

    commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
    assert len(commands) == 1
    assert set(commands[0]["opt"]) == {
        GreeProp.POWER.value,
        GreeProp.BEEPER.value,
        GreeProp.BEEPER_NEW.value,
    }
    assert unit.values[GreeProp.POWER.value] == 0


async def test_push_without_a_change_sends_nothing(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Sending the value the unit already has is pointless."""
    unit.reset_record()

    await bound.push_device_status()

    assert [pack for pack in unit.packs if pack.get("t") == "cmd"] == []
    assert any("No changes in properties" in line for line in gree_logs.messages())


async def test_the_beeper_setting_is_forced_on_every_push(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A remote turns the beeper back on, so the component sends it every time."""
    bound.set_beeper(True)
    bound.set_power_mode(False)
    unit.reset_record()

    await bound.push_device_status()

    command = next(pack for pack in unit.packs if pack.get("t") == "cmd")
    values = dict(zip(command["opt"], command["p"], strict=True))
    assert values[GreeProp.BEEPER.value] == 0
    assert values[GreeProp.BEEPER_NEW.value] == 1
    assert bound.beeper is True


async def test_a_standalone_unit_confirms_a_command_on_the_first_read(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The read right after the command already shows the new value."""
    bound.set_power_mode(False)

    await bound.push_device_status()

    assert not bound.has_held_values
    assert bound.power_mode is False
    assert bound.gather_diagnostics()["state_held"] == {}


async def test_a_stale_read_after_a_command_keeps_the_sent_value(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """A VRF gateway answers from its cache for a while. The UI must not flip back."""
    bound = bound_sub_unit
    unit.stale_reads_after_cmd = 100
    bound.set_power_mode(False)

    await bound.push_device_status()

    assert unit.values[GreeProp.POWER.value] == 0
    assert bound.has_held_values
    assert bound.power_mode is False
    assert bound.gather_diagnostics()["state_held"] == {GreeProp.POWER.value: 0}

    await bound.fetch_device_status()

    assert bound.power_mode is False

    unit.catch_up()
    await bound.fetch_device_status()

    assert not bound.has_held_values
    assert bound.power_mode is False


async def test_a_command_the_unit_ignores_stays_held_until_the_ttl(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """The unit acknowledges but keeps its old value. That is never a confirmation.

    What happens when the TTL runs out is tested in test_device_state.py with a
    fake clock.
    """
    bound = bound_sub_unit
    unit.apply_commands = False
    bound.set_power_mode(False)

    await bound.push_device_status()

    assert unit.values[GreeProp.POWER.value] == 1
    assert bound.has_held_values
    assert bound.power_mode is False


async def test_a_unit_that_is_not_behind_a_gateway_is_never_held(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Only sub-units are held. Other units behave as before the hold existed."""
    assert not bound.is_sub_unit
    unit.stale_reads_after_cmd = 100
    bound.set_power_mode(False)

    await bound.push_device_status()

    assert not bound.has_held_values
    assert bound.power_mode is True
    assert any(
        "The read right after the command reports Pow=1, but 0 was sent" in line
        and "sub-unit: False" in line
        for line in gree_logs.messages()
    )


async def test_a_value_the_unit_corrects_shows_at_once(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A unit that refuses a value reports its own one, and the UI follows it.

    For example a swing mode the unit does not support: it answers with a valid
    one, and there is no hold that keeps the refused value on screen.
    """
    unit.apply_commands = False
    bound.set_power_mode(False)

    await bound.push_device_status()

    assert not bound.has_held_values
    assert bound.power_mode is True


async def test_a_poll_that_gets_no_answer_raises(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The coordinator needs to hear about it, so the entity goes unavailable."""
    unit.answer_status = False

    with pytest.raises(GreeConnectionError):
        await bound.fetch_device_status()


def command_values(unit: FakeGreeDevice) -> list[dict[str, int]]:
    """Return the values of every command the unit got, in order."""
    return [
        dict(zip(pack["opt"], pack["p"], strict=True))
        for pack in unit.packs
        if pack.get("t") == "cmd"
    ]


async def test_a_failed_command_leaves_nothing_pending(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The entities show what the unit reports, not the value that failed."""
    unit.silent_cmd_values = {GreeProp.POWER.value: {0}}
    bound.set_power_mode(False)

    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert bound.gather_diagnostics()["state_pending"] == {}
    assert bound.power_mode is True


async def test_a_failed_command_does_not_ride_along_in_the_next_one(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The next command only holds its own change, so it is not refused too.

    Seen in issue 633: once a command with Quiet failed, every later command
    still held Quiet and got no answer either.
    """
    unit.silent_cmd_values = {GreeProp.FEAT_QUIET_MODE.value: {1, 2}}
    bound.set_feature_quiet(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()
    unit.reset_record()

    bound.set_power_mode(False)
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert GreeProp.FEAT_QUIET_MODE.value not in commands[0]
    assert GreeProp.FEAT_TURBO_MODE.value not in commands[0]
    assert unit.values[GreeProp.POWER.value] == 0


async def test_a_value_set_while_a_command_fails_is_kept(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A newer value for the same prop is not the one that failed, so it stays."""
    unit.silent_cmd_values = {GreeProp.POWER.value: {0}}
    bound.set_power_mode(False)

    push = asyncio.create_task(bound.push_device_status())
    for _ in range(100):
        if command_values(unit):
            break
        await asyncio.sleep(0.01)
    assert command_values(unit), "the command never reached the unit"
    bound.set_power_mode(True)

    with pytest.raises(GreeConnectionError):
        await push

    assert bound.gather_diagnostics()["state_pending"] == {GreeProp.POWER.value: 1}


async def test_the_values_of_a_failed_command_can_be_sent_again(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The coordinator sends them again after it found a new IP address."""
    unit.silent_cmd_values = {GreeProp.POWER.value: {0}}
    bound.set_power_mode(False)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()
    unit.silent_cmd_values = {}
    unit.reset_record()

    bound.requeue_failed_values()
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert commands[0][GreeProp.POWER.value] == 0
    assert unit.values[GreeProp.POWER.value] == 0


async def test_unbind(unit: FakeGreeDevice, bound: GreeDevice) -> None:
    """After an unbind the device is no longer available."""
    await bound.unbind_device()

    assert not bound.is_bound
    assert not bound.available


async def test_diagnostics_redact_the_key(bound: GreeDevice) -> None:
    """Diagnostics are attached to issues, so no key may be in them."""
    data = bound.gather_diagnostics()

    assert data["info"]["key"] == "V1sT9[redacted]"
    assert DEFAULT_SESSION_KEY not in str(data)
    assert data["info"]["mac"] == DEFAULT_MAC
    assert data["state"]


#
# The status read at bind over the cloud
#
# The Gree cloud can send one reply two or three times, so a late copy of an
# earlier reply can answer the status read at bind (issue 649). Over MQTT the
# bind reads the status twice and keeps what either read answered.
#


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> FakeMqttBroker:
    """Put a fake Gree broker in place of `aiomqtt.Client`."""
    fake = FakeMqttBroker()
    monkeypatch.setattr(transport_mqtt.aiomqtt, "Client", fake.client)
    return fake


async def bind_over_mqtt(
    broker: FakeMqttBroker, unit: FakeGreeDevice, device: GreeDevice | None = None
) -> tuple[GreeDevice, GreeMqttTransport]:
    """Bind a device to the fake unit over the cloud."""
    broker.add(unit)
    mqtt = GreeMqttTransport(user_id="1", token="t", region=GreeRegion.EU, timeout=0.5)
    if device is None:
        device = GreeDevice(name="Study", mac_addr=unit.mac)
    try:
        await device.bind_with_transport(
            mqtt_controller_mac=unit.mac, mqtt_transport=mqtt
        )
    except BaseException:
        await mqtt.disconnect()
        raise
    return device, mqtt


def is_full_status_read(pack: dict[str, Any]) -> bool:
    """Tell the full status read from the column probe and the info read.

    The probe asks Pow and throw-away names, and the info read asks the info
    columns. Only the full read asks Mod.
    """
    return pack.get("t") == "status" and GreeProp.OP_MODE.value in pack["cols"]


def full_status_reads(unit: FakeGreeDevice) -> int:
    """Count the full status reads the unit got."""
    return sum(1 for pack in unit.packs if is_full_status_read(pack))


async def test_a_bind_over_udp_reads_the_status_once(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A LAN reply cannot be a late copy, so one read is enough."""
    assert full_status_reads(unit) == 1


async def test_a_bind_over_mqtt_reads_the_status_twice(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Over the cloud the second read covers a first read that got a copy."""
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert full_status_reads(unit) == 2
        assert device.supports_property(GreeProp.OP_MODE)
    finally:
        await mqtt.disconnect()


async def test_a_late_copy_at_bind_does_not_drop_the_props(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Issue 649: a copy of a probe reply answered the status read at bind.

    The copy names only Pow, which the read asked too, so the reply check
    takes it. The real reply comes after it and finds no request waiting.
    With one read, every prop but Pow was dropped at bind.
    """
    broker.send_before(
        is_full_status_read,
        {"t": "dat", "mac": unit.mac, "r": 200, "cols": ["Pow"], "dat": [0]},
    )
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert not broker.extra_replies
        assert device.supports_property(GreeProp.OP_MODE)
        assert device.supports_property(GreeProp.TARGET_TEMPERATURE_1)
        assert device.supports_property(GreeProp.SENSOR_INDOOR_TEMPERATURE_1)
        assert device.operation_mode == OperationMode.cool
        assert device.power_mode is True
    finally:
        await mqtt.disconnect()


def is_bus_voltage_read(pack: dict[str, Any]) -> bool:
    """Tell the busVol request of the info sweep, the last request before the status."""
    return pack.get("t") == "status" and pack.get("cols") == [InfoProp.BUS.value]


async def test_a_copy_of_an_empty_reply_at_bind_does_not_fail_the_bind(
    unit: FakeGreeDevice, broker: FakeMqttBroker, gree_logs: RecordingHandler
) -> None:
    """Replay of a gree_custom 5.0.9 log: the bind failed on a copy of an empty reply.

    One info column has no value, so the info is asked one column at a time.
    busVol comes last, and this unit does not know it, so its reply is empty.
    The cloud sends that reply again 7 ms after the full status read at bind.
    An empty reply names no column, so the reply check takes it. The cloud
    sends a reply up to three times, so here a copy reaches both status
    reads. Without the settle window, both reads took the copy and the bind
    failed with "returned no status values".

    With it, the first read holds the copy and takes the real reply. The
    second read holds its copy too. Its real reply is the same as the reply
    to the first read, so it is a possible copy as well. It replaces the held
    copy, because it came later, and the read takes it after the settle delay.
    """
    unit.valueless_props = {InfoProp.SERVER.value}
    unit.unsupported_props = {InfoProp.BUS.value}
    broker.send_copy_before(is_full_status_read, is_bus_voltage_read)
    broker.send_copy_before(is_full_status_read, is_bus_voltage_read)
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert not broker.extra_replies
        assert device.supports_property(GreeProp.POWER)
        assert device.supports_property(GreeProp.OP_MODE)
        assert device.supports_property(GreeProp.TARGET_TEMPERATURE_1)
        assert device.operation_mode == OperationMode.cool
        assert device.power_mode is True
        assert device.target_temperature == 21
    finally:
        await mqtt.disconnect()

    messages = gree_logs.messages()
    assert any("Holding MQTT response" in line for line in messages)
    assert any("instead of the held one" in line for line in messages)


async def test_a_late_bind_reply_copy_does_not_fail_the_first_probe(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Issue 649: the bind reply came twice, and the copy failed the first probe.

    The copy is encrypted with the generic key, as every bind reply. A failed
    first probe starts a search that sends more probes, each with X00.
    """
    broker.send_before(
        lambda pack: pack.get("t") == "status" and "X00" in pack["cols"],
        {"t": "bindok", "mac": unit.mac, "key": unit.session_key},
        generic_key=True,
    )
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert not broker.extra_replies
        probes = [
            pack
            for pack in unit.packs
            if pack.get("t") == "status" and "X00" in pack["cols"]
        ]
        assert len(probes) == 1
        assert device.supports_property(GreeProp.OP_MODE)
    finally:
        await mqtt.disconnect()


@pytest.mark.parametrize("error", [GreeConnectionError, GreeProtocolError])
async def test_a_failed_second_read_keeps_the_first_read(
    unit: FakeGreeDevice,
    broker: FakeMqttBroker,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
    error: type[Exception],
) -> None:
    """The second read only adds, so its failure does not fail the bind."""
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    api = device.api_client
    real_query_props = api.query_props
    full_reads = 0

    async def query_props(props: list[str], *args: Any, **kwargs: Any) -> Any:
        nonlocal full_reads
        if GreeProp.OP_MODE.value in props:
            full_reads += 1
            if full_reads == 2:
                raise error("no answer")
        return await real_query_props(props, *args, **kwargs)

    monkeypatch.setattr(api, "query_props", query_props)
    device, mqtt = await bind_over_mqtt(broker, unit, device)

    try:
        assert full_reads == 2
        assert device.is_bound
        assert device.supports_property(GreeProp.OP_MODE)
        assert device.supports_property(GreeProp.TARGET_TEMPERATURE_1)
    finally:
        await mqtt.disconnect()

    assert any("Second status read failed" in line for line in gree_logs.messages())
    # A tolerated failure is no error: no ERROR line from fetch_device_status.
    assert not any("Failed fetching" in line for line in gree_logs.messages())


#
# Feature rules
#


async def test_reading_the_simple_properties(bound: GreeDevice) -> None:
    """The plain values come straight from the state."""
    assert bound.operation_mode is OperationMode.cool
    assert bound.fan_speed is FanSpeed.auto
    assert bound.target_temperature == 21.0
    assert bound.target_temperature_unit is TemperatureUnits.C
    assert bound.has_hvac_error is False


async def test_setting_the_swing_modes(bound: GreeDevice) -> None:
    """Swing has no rules attached to it."""
    bound.set_vertical_swing_mode(VerticalSwingMode.full_swing)
    bound.set_horizontal_swing_mode(HorizontalSwingMode.left_center)

    assert bound.vertical_swing_mode is VerticalSwingMode.full_swing
    assert bound.horizontal_swing_mode is HorizontalSwingMode.left_center


async def test_the_target_temperature_in_celsius(bound: GreeDevice) -> None:
    """Half degrees are kept in a separate column, when the option is on."""
    bound.set_half_degrees(True)
    bound.set_target_temperature(22.5)

    assert bound.target_temperature == 22.5


async def test_the_target_temperature_in_fahrenheit(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Fahrenheit is whole degrees only, so a half degree is rounded and logged."""
    bound.set_target_temperature_unit(TemperatureUnits.F)
    bound.set_target_temperature(70.7)

    assert bound.target_temperature == 71
    assert any(
        "does not support floating Fahrenheit" in line for line in gree_logs.warnings()
    )


async def test_sleep_needs_cool_or_heat(bound: GreeDevice) -> None:
    """The unit refuses sleep in any other mode, so the component does too."""
    bound.set_operation_mode(OperationMode.fan)

    with pytest.raises(GreeSleepUnavailable):
        bound.set_feature_sleep(SleepMode.normal)


async def test_sleep_is_allowed_in_cool(bound: GreeDevice) -> None:
    """In Cool it works, and both sleep columns are set together."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_sleep(SleepMode.normal)

    assert bound.feature_sleep is SleepMode.normal


async def test_sleep_reports_disabled_when_the_two_columns_disagree(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Sleep lives in two columns. A unit can report them out of step."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_sleep(SleepMode.normal)
    bound.set_feature_sleep(SleepMode.disabled)

    assert bound.feature_sleep is SleepMode.disabled
    assert gree_logs.warnings() == []


async def test_turbo_needs_cool_or_heat(bound: GreeDevice) -> None:
    """Turbo is refused outside Cool and Heat."""
    bound.set_operation_mode(OperationMode.dry)

    with pytest.raises(GreeTurboUnavailable):
        bound.set_feature_turbo(True)


async def test_turbo_can_always_be_switched_off(bound: GreeDevice) -> None:
    """Switching a feature off is never refused."""
    bound.set_operation_mode(OperationMode.dry)
    bound.set_feature_turbo(False)

    assert bound.feature_turbo is False


async def test_energy_saving_needs_cool(bound: GreeDevice) -> None:
    """Energy saving only exists in Cool."""
    bound.set_operation_mode(OperationMode.heat)

    with pytest.raises(GreeEnergySavingUnavailable):
        bound.set_feature_energy_saving(True)


async def test_smart_heat_needs_heat(bound: GreeDevice) -> None:
    """Smart heat only exists in Heat."""
    bound.set_operation_mode(OperationMode.cool)

    with pytest.raises(GreeSmartHeatUnavailable):
        bound.set_feature_smart_heat(True)


async def test_energy_saving_switches_sleep_and_smart_heat_off(
    bound: GreeDevice,
) -> None:
    """The unit cannot run them together, so the component mirrors the remote."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_sleep(SleepMode.normal)

    bound.set_feature_energy_saving(True)

    assert bound.feature_energy_saving is True
    assert bound.feature_sleep is SleepMode.disabled
    assert bound.feature_smart_heat is False


async def test_smart_heat_switches_sleep_and_energy_saving_off(
    bound: GreeDevice,
) -> None:
    """The same rule from the other side."""
    bound.set_operation_mode(OperationMode.heat)
    bound.set_feature_sleep(SleepMode.normal)

    bound.set_feature_smart_heat(True)

    assert bound.feature_smart_heat is True
    assert bound.feature_sleep is SleepMode.disabled
    assert bound.feature_energy_saving is False


async def test_leaving_cool_switches_energy_saving_off(bound: GreeDevice) -> None:
    """A mode change cleans up the features that no longer apply."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_energy_saving(True)

    bound.set_operation_mode(OperationMode.fan)

    assert bound.feature_energy_saving is False


async def test_a_fan_speed_other_than_auto_switches_energy_saving_off(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Energy saving picks the fan speed itself, so a manual speed ends it."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_energy_saving(True)

    bound.set_fan_speed(FanSpeed.high)

    assert bound.feature_energy_saving is False
    assert any("Energy saving mode disabled" in line for line in gree_logs.messages())


async def test_humidity_control_needs_cool_or_dry(bound: GreeDevice) -> None:
    """Drying only makes sense in Cool and Dry."""
    bound.set_operation_mode(OperationMode.heat)

    with pytest.raises(GreeHumidityControlUnavailable):
        bound.set_feature_humidity_control(HumidityControlMode.target_dry)


async def test_smart_dry_needs_cool(bound: GreeDevice) -> None:
    """Smart dry is a Cool mode feature."""
    bound.set_operation_mode(OperationMode.dry)

    with pytest.raises(GreeSmartDryUnavailable):
        bound.set_feature_humidity_control(HumidityControlMode.smart_dry)


async def test_continuous_dry_needs_dry(bound: GreeDevice) -> None:
    """Continuous dry is a Dry mode feature."""
    bound.set_operation_mode(OperationMode.cool)

    with pytest.raises(GreeContinuousDryUnavailable):
        bound.set_feature_humidity_control(HumidityControlMode.continuous_dry)


async def test_target_dry_starts_at_the_lowest_value_for_the_mode(
    bound: GreeDevice,
) -> None:
    """In Cool the range starts at 40 percent, in Dry at 30."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)

    assert bound.feature_humidity_control is HumidityControlMode.target_dry
    assert bound.feature_humidity_control_target == 40


@pytest.mark.parametrize(
    ("mode", "humidity", "dwet"),
    [
        (OperationMode.cool, HumidityControlMode.smart_dry, 5),
        (OperationMode.dry, HumidityControlMode.continuous_dry, 3),
    ],
)
async def test_smart_and_continuous_send_the_lowest_target_of_the_mode(
    unit: FakeGreeDevice,
    bound: GreeDevice,
    mode: OperationMode,
    humidity: HumidityControlMode,
    dwet: int,
) -> None:
    """The Gree app sends 40 percent with smart and 30 with continuous."""
    bound.set_operation_mode(mode)
    bound.set_feature_humidity_control(humidity)
    await bound.push_device_status()

    assert unit.values[GreeProp.FEATURE_HUMIDITY_CONTROL.value] == humidity.value
    assert unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] == dwet


async def test_a_humidity_target_needs_target_dry(bound: GreeDevice) -> None:
    """The other dry modes pick their own target."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.smart_dry)

    with pytest.raises(GreeHumidityControlTargetUnavailable):
        bound.set_feature_humidity_control_target(60)


async def test_setting_a_humidity_target(bound: GreeDevice) -> None:
    """In target dry the percentage can be picked."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)

    bound.set_feature_humidity_control_target(60)

    assert bound.feature_humidity_control_target == 60


async def test_a_mode_change_switches_humidity_control_off(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Drying does not survive a move to a mode that cannot dry."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)

    bound.set_operation_mode(OperationMode.heat)

    assert bound.feature_humidity_control is HumidityControlMode.disabled
    assert any("Humidity control disabled" in line for line in gree_logs.messages())


async def test_the_plain_feature_switches(bound: GreeDevice) -> None:
    """These have no rules, they just go through to the state."""
    bound.set_feature_light(True)
    bound.set_feature_light_sensor(True)
    bound.set_feature_fresh_air(True)
    bound.set_feature_xfan(True)
    bound.set_feature_health(True)
    bound.set_feature_quiet(True)
    bound.set_feature_anti_direct_blow(True)

    assert bound.feature_light is True
    assert bound.feature_light_sensor is True
    assert bound.feature_fresh_air is True
    assert bound.feature_x_fan is True
    assert bound.feature_health is True
    assert bound.feature_quiet is True
    assert bound.feature_anti_direct_blow is True


@pytest.mark.parametrize(("on", "sent"), [(True, 2), (False, 0)])
async def test_quiet_is_sent_as_the_app_sends_it(
    unit: FakeGreeDevice, bound: GreeDevice, on: bool, sent: int
) -> None:
    """The Gree app sends Quiet 2. On some units Quiet 1 does not make the unit quiet (issue #491)."""
    if not on:
        # Start from Quiet on, so turning it off is a real change.
        unit.values[GreeProp.FEAT_QUIET_MODE.value] = 2
        await bound.fetch_device_status()
    unit.reset_record()

    bound.set_feature_quiet(on)
    await bound.push_device_status()

    command = next(pack for pack in unit.packs if pack.get("t") == "cmd")
    values = dict(zip(command["opt"], command["p"], strict=True))
    assert values[GreeProp.FEAT_QUIET_MODE.value] == sent
    assert GreeProp.FAN_SPEED.value not in values


@pytest.mark.parametrize(
    ("turn_on", "sent"),
    [("quiet", {"Quiet": 2, "Tur": 0}), ("turbo", {"Tur": 1, "Quiet": 0})],
)
async def test_quiet_and_turbo_exclude_each_other(
    unit: FakeGreeDevice, bound: GreeDevice, turn_on: str, sent: dict[str, int]
) -> None:
    """As in the Gree app, Quiet on turns Turbo off, and Turbo on turns Quiet off."""
    # Start with the other mode on.
    unit.values[GreeProp.FEAT_QUIET_MODE.value] = 2 if turn_on == "turbo" else 0
    unit.values[GreeProp.FEAT_TURBO_MODE.value] = 1 if turn_on == "quiet" else 0
    await bound.fetch_device_status()
    unit.reset_record()

    if turn_on == "quiet":
        bound.set_feature_quiet(True)
    else:
        bound.set_feature_turbo(True)
    await bound.push_device_status()

    command = next(pack for pack in unit.packs if pack.get("t") == "cmd")
    values = dict(zip(command["opt"], command["p"], strict=True))
    assert {key: values[key] for key in sent} == sent
    assert bound.feature_quiet is (turn_on == "quiet")
    assert bound.feature_turbo is (turn_on == "turbo")


async def test_quiet_off_leaves_turbo_alone(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Only switching a mode on clears the other one."""
    unit.values[GreeProp.FEAT_QUIET_MODE.value] = 0
    unit.values[GreeProp.FEAT_TURBO_MODE.value] = 1
    await bound.fetch_device_status()

    bound.set_feature_quiet(False)

    assert bound.feature_turbo is True


async def test_a_unit_that_answers_quiet_2_gets_one_command(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """No fallback when the unit answers: Quiet 2 in a single command."""
    unit.reset_record()

    bound.set_feature_quiet(True)
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert commands[0][GreeProp.FEAT_QUIET_MODE.value] == 2


async def test_a_unit_that_only_answers_quiet_1_gets_quiet_1(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """The unit of issue 633 never answers Quiet 2, but answers and takes 1."""
    unit.silent_cmd_values = {GreeProp.FEAT_QUIET_MODE.value: {2}}
    unit.reset_record()

    bound.set_feature_quiet(True)
    await bound.push_device_status()

    first, second = command_values(unit)
    assert first[GreeProp.FEAT_QUIET_MODE.value] == 2
    assert second[GreeProp.FEAT_QUIET_MODE.value] == 1
    # Only Quiet changes: Tur and the beeper columns go along as they were.
    quiet = GreeProp.FEAT_QUIET_MODE.value
    assert {k: v for k, v in first.items() if k != quiet} == {
        k: v for k, v in second.items() if k != quiet
    }
    assert unit.values[quiet] == 1
    assert bound.feature_quiet is True
    assert bound.gather_diagnostics()["state_pending"] == {}
    assert any("takes Quiet 1" in line for line in gree_logs.warnings())

    # The value is learned: the next time Quiet goes on, 1 goes in one command.
    bound.set_feature_quiet(False)
    await bound.push_device_status()
    unit.reset_record()

    bound.set_feature_quiet(True)
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert commands[0][quiet] == 1


async def test_quiet_1_without_an_answer_learns_nothing(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Both values go unanswered: the push fails and Quiet 2 stays."""
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {1, 2}}
    unit.reset_record()

    bound.set_feature_quiet(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2, 1]
    assert bound.gather_diagnostics()["state_pending"] == {}
    assert bound.feature_quiet is False

    # The fallback was tried once since the start, so it is not tried again.
    unit.reset_record()
    bound.set_feature_quiet(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]


async def test_quiet_1_that_the_unit_does_not_take_learns_nothing(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Quiet 1 is answered, but the read shows Quiet off: keep Quiet 2.

    The command was answered, so the push itself does not fail.
    """
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.read_only_props = {quiet}
    unit.reset_record()

    bound.set_feature_quiet(True)
    await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2, 1]
    assert bound.feature_quiet is False
    assert not any("takes Quiet 1" in line for line in gree_logs.warnings())

    unit.reset_record()
    bound.set_feature_quiet(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]


async def test_a_sub_unit_gets_no_quiet_fallback(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """The gateway answers the read from its cache, so it cannot confirm Quiet 1."""
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.reset_record()

    bound_sub_unit.set_feature_quiet(True)
    with pytest.raises(GreeConnectionError):
        await bound_sub_unit.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]


async def test_no_quiet_fallback_while_energy_saving_is_on(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The unit ignores Quiet in Energy Saving, so the read cannot confirm 1.

    The try runs once per start, so it must not be spent here: a later Quiet
    outside Energy Saving still gets the fallback.
    """
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.values[GreeProp.FEAT_ENERGY_SAVING.value] = 1
    await bound.fetch_device_status()
    unit.reset_record()

    bound.set_feature_quiet(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]

    unit.values[GreeProp.FEAT_ENERGY_SAVING.value] = 0
    await bound.fetch_device_status()
    unit.reset_record()

    bound.set_feature_quiet(True)
    await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2, 1]
    assert unit.values[quiet] == 1


@pytest.mark.parametrize(("reported", "quiet"), [(0, False), (1, True), (2, True)])
async def test_quiet_reads_as_on_for_any_value_but_0(
    reported: int, quiet: bool
) -> None:
    """Units report Quiet as 1 or 2, and both mean on.

    The value comes from a poll only. Right after a push the sent value is
    held, so a read then would not test the reported value.
    """
    unit = FakeGreeDevice()
    unit.values.update(LIVE_VALUES)
    unit.values[GreeProp.FEAT_QUIET_MODE.value] = reported
    await unit.start()
    device, transport = await bind(unit)

    try:
        assert device.feature_quiet is quiet
    finally:
        await transport.disconnect()
        unit.close()


async def test_target_dry_reads_back_as_target_dry(bound: GreeDevice) -> None:
    """Target dry is stored as 0 and disabled as 15, so a 0 must not read as off.

    Falling back on a falsy value here would report every drying device as
    disabled, and the humidity target could then never be set.
    """
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)

    assert bound.feature_humidity_control is HumidityControlMode.target_dry


async def test_the_same_humidity_mode_again_keeps_the_target(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Restore Entities sends the mode at each start. That must not reset Dwet."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)
    bound.set_feature_humidity_control_target(60)
    await bound.push_device_status()
    unit.reset_record()

    bound.set_feature_humidity_control(HumidityControlMode.target_dry)
    await bound.push_device_status()

    assert [pack for pack in unit.packs if pack.get("t") == "cmd"] == []
    assert bound.feature_humidity_control_target == 60
    assert unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] == 9


def report_humidity_control(
    unit: FakeGreeDevice, mode: OperationMode, humidity: HumidityControlMode, dwet: int
) -> None:
    """Make the fake unit report a mode, a humidity mode and a raw Dwet."""
    unit.values[GreeProp.OP_MODE.value] = mode.value
    unit.values[GreeProp.FEATURE_HUMIDITY_CONTROL.value] = humidity.value
    unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] = dwet


def target_dry_again(device: GreeDevice, mode: OperationMode) -> int:
    """Leave the mode and come back, then turn target dry on. Return the target.

    A mode change turns Humidity Control off, as the unit forgets the target.
    """
    other = OperationMode.dry if mode is OperationMode.cool else OperationMode.cool
    device.set_operation_mode(other)
    device.set_operation_mode(mode)
    device.set_feature_humidity_control(HumidityControlMode.target_dry)
    return device.feature_humidity_control_target


async def test_a_humidity_target_is_learned_from_a_read(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A target set with the remote comes back after a mode change."""
    report_humidity_control(unit, OperationMode.cool, HumidityControlMode.target_dry, 9)
    await bound.fetch_device_status()

    assert target_dry_again(bound, OperationMode.cool) == 60


async def test_a_humidity_target_that_was_set_is_recalled(bound: GreeDevice) -> None:
    """Target dry starts at the last target of the mode, not at the lowest."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)
    bound.set_feature_humidity_control_target(60)

    bound.set_operation_mode(OperationMode.heat)

    assert target_dry_again(bound, OperationMode.cool) == 60


async def test_each_mode_keeps_its_own_humidity_target(bound: GreeDevice) -> None:
    """Cool and Dry have different ranges, so each keeps its own target."""
    bound.set_operation_mode(OperationMode.cool)
    bound.set_feature_humidity_control(HumidityControlMode.target_dry)
    bound.set_feature_humidity_control_target(60)

    assert target_dry_again(bound, OperationMode.dry) == 30
    bound.set_feature_humidity_control_target(50)

    assert target_dry_again(bound, OperationMode.cool) == 60
    assert target_dry_again(bound, OperationMode.dry) == 50


async def test_a_remembered_humidity_target_is_kept_in_range(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Dry allows 30 to 70 percent, so a reported 80 comes back as 70."""
    report_humidity_control(unit, OperationMode.dry, HumidityControlMode.target_dry, 13)
    await bound.fetch_device_status()

    assert target_dry_again(bound, OperationMode.dry) == 70


async def test_no_humidity_target_is_learned_while_values_are_held(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """A read that may mix old and new values is not trusted."""
    bound = bound_sub_unit
    unit.apply_commands = False
    bound.set_power_mode(False)
    await bound.push_device_status()
    report_humidity_control(unit, OperationMode.cool, HumidityControlMode.target_dry, 9)

    await bound.fetch_device_status()

    assert bound.has_held_values
    assert target_dry_again(bound, OperationMode.cool) == 40


async def test_no_humidity_target_is_learned_in_smart_dry(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Smart dry reports a Dwet of its own, which is not a target of the user."""
    report_humidity_control(unit, OperationMode.cool, HumidityControlMode.smart_dry, 9)
    await bound.fetch_device_status()

    bound.set_feature_humidity_control(HumidityControlMode.target_dry)

    assert bound.feature_humidity_control_target == 40


#
# Firmware and the paths that need another transport
#


async def test_sleep_reports_normal_when_the_unit_says_on_without_a_type(
    gree_logs: RecordingHandler,
) -> None:
    """Sleep lives in two columns and a unit can report them out of step."""
    unit = FakeGreeDevice()
    unit.values.update(LIVE_VALUES)
    unit.values[GreeProp.FEAT_SLEEP_MODE.value] = 1
    unit.values[GreeProp.FEAT_SLEEP_MODE_TYPE.value] = SleepMode.disabled.value
    await unit.start()
    device, transport = await bind(unit)

    try:
        assert device.feature_sleep is SleepMode.normal
    finally:
        await transport.disconnect()
        unit.close()

    assert any(
        "Inconsistent Sleep mode properties" in line for line in gree_logs.warnings()
    )


async def test_sleep_reports_disabled_when_the_unit_says_off_with_a_type(
    gree_logs: RecordingHandler,
) -> None:
    """The other way round, the switch wins over the type."""
    unit = FakeGreeDevice()
    unit.values.update(LIVE_VALUES)
    unit.values[GreeProp.FEAT_SLEEP_MODE.value] = 0
    unit.values[GreeProp.FEAT_SLEEP_MODE_TYPE.value] = SleepMode.normal.value
    await unit.start()
    device, transport = await bind(unit)

    try:
        assert device.feature_sleep is SleepMode.disabled
    finally:
        await transport.disconnect()
        unit.close()

    assert any(
        "Inconsistent Sleep mode properties" in line for line in gree_logs.warnings()
    )


async def test_a_unit_that_binds_but_never_answers_a_status(
    unit: FakeGreeDevice, gree_logs: RecordingHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bind itself works, the first poll does not, so setup fails."""
    # Every column probe waits the full PROBE_TIMEOUT on a silent unit, which
    # is 5 seconds each in real life. The probe budget is not what this test is
    # about, so shorten it.
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    unit.answer_status = False
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.2)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeConnectionError):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )
    finally:
        await transport.disconnect()

    assert any("Failed fetching device" in line for line in gree_logs.messages())


async def test_an_mqtt_transport_without_a_controller_mac_is_skipped(
    gree_logs: RecordingHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a MAC there is nothing to address, so the attempt is dropped."""
    monkeypatch.setattr(transport_mqtt.aiomqtt, "Client", FakeMqttClient)
    mqtt = GreeMqttTransport(user_id="1", token="t", region=GreeRegion.EU)
    device = GreeDevice(name="Study", mac_addr=DEFAULT_MAC)

    with pytest.raises(GreeBindingError):
        await device.bind_with_transport(mqtt_transport=mqtt)

    assert any(
        "No controller MAC provided for MQTT transport" in line
        for line in gree_logs.messages()
    )


async def test_a_firmware_check_without_a_code_gives_nothing(
    gree_logs: RecordingHandler,
) -> None:
    """A device that never reported its hid cannot be checked."""
    device = GreeDevice(name="Study", mac_addr=DEFAULT_MAC)

    assert await device.check_fw_updates() == (False, None)
    assert any("firmware code is unknown" in line for line in gree_logs.messages())


async def test_a_firmware_check_finds_a_newer_version(
    bound: GreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3.80 is newer than the 3.75 this unit runs."""
    server = FakeGreeCloud(firmware_response={"r": 200, "ver": "3.80"})
    await server.start()
    monkeypatch.setitem(CLOUD_SERVERS, GreeRegion.EU, server.url)

    try:
        has_update, info = await bound.check_fw_updates()
    finally:
        await server.close()

    assert has_update is True
    assert info is not None
    assert info.version == "3.80"


async def test_a_firmware_check_on_the_latest_version(
    bound: GreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same version is not an update."""
    server = FakeGreeCloud(firmware_response={"r": 200, "ver": "3.75"})
    await server.start()
    monkeypatch.setitem(CLOUD_SERVERS, GreeRegion.EU, server.url)

    try:
        has_update, info = await bound.check_fw_updates()
    finally:
        await server.close()

    assert has_update is False
    assert info is not None


async def test_a_firmware_check_that_the_server_cannot_answer(
    bound: GreeDevice, monkeypatch: pytest.MonkeyPatch, gree_logs: RecordingHandler
) -> None:
    """An unknown firmware code is not an update either."""
    server = FakeGreeCloud(firmware_response={"r": 404})
    await server.start()
    monkeypatch.setitem(CLOUD_SERVERS, GreeRegion.EU, server.url)

    try:
        assert await bound.check_fw_updates() == (False, None)
    finally:
        await server.close()

    assert any("bad server request" in line for line in gree_logs.messages())


async def test_the_device_model_comes_from_the_info_columns(bound: GreeDevice) -> None:
    """The model is what the entity shows in the device registry."""
    assert bound.device_model_id == "32768 (1)"


#
# Auxiliary heat
#


async def test_auxiliary_heat_reads_the_reported_mode(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers AssHt keeps it, and 0 reads as off, not as missing."""
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = 0
    device, transport = await bind(unit)

    try:
        assert device.supports_property(GreeProp.FEAT_AUXILIARY_HEAT)
        assert device.feature_auxiliary_heat is AuxiliaryHeatMode.off
    finally:
        await transport.disconnect()


@pytest.mark.parametrize(
    ("mode", "wire_value"),
    [
        (AuxiliaryHeatMode.off, 0),
        (AuxiliaryHeatMode.always_on, 1),
        (AuxiliaryHeatMode.auto, 2),
    ],
)
async def test_each_auxiliary_heat_mode_sends_its_value(
    unit: FakeGreeDevice,
    mode: AuxiliaryHeatMode,
    wire_value: int,
) -> None:
    """The values are the ones 4.x sends, so a migrated unit acts the same."""
    # Start from another mode, so every mode is a change that gets sent.
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = (wire_value + 1) % 3
    device, transport = await bind(unit)

    try:
        unit.reset_record()
        device.set_feature_auxiliary_heat(mode)
        await device.push_device_status()

        commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
        assert len(commands) == 1
        sent = dict(zip(commands[0]["opt"], commands[0]["p"], strict=True))
        assert sent[GreeProp.FEAT_AUXILIARY_HEAT.value] == wire_value
        assert unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] == wire_value
        assert device.feature_auxiliary_heat is mode
    finally:
        await transport.disconnect()


async def test_a_unit_without_auxiliary_heat_drops_it(unit: FakeGreeDevice) -> None:
    """The first poll drops AssHt, so it is never polled or sent again."""
    unit.unsupported_props = {GreeProp.FEAT_AUXILIARY_HEAT.value}
    device, transport = await bind(unit)

    try:
        assert not device.supports_property(GreeProp.FEAT_AUXILIARY_HEAT)
        assert device.feature_auxiliary_heat is None

        unit.reset_record()
        await device.fetch_device_status()

        polled = [
            col
            for pack in unit.packs
            if pack.get("t") == "status"
            for col in pack["cols"]
        ]
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_AUXILIARY_HEAT.value not in polled
    finally:
        await transport.disconnect()


async def test_an_empty_auxiliary_heat_answer_drops_it(unit: FakeGreeDevice) -> None:
    """Some VRF gateways answer an empty string for a column they lack."""
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = ""
    device, transport = await bind(unit)

    try:
        assert not device.supports_property(GreeProp.FEAT_AUXILIARY_HEAT)
        assert device.feature_auxiliary_heat is None
    finally:
        await transport.disconnect()


@pytest.mark.parametrize(("on", "wire_value"), [(True, 1), (False, 0)])
async def test_the_uv_lamp_sends_uvccontrol(
    unit: FakeGreeDevice, on: bool, wire_value: int
) -> None:
    """A unit that answers UvcControl keeps it, and the switch writes 0 or 1."""
    # Start from the other state, so the write is a change that gets sent.
    unit.values[GreeProp.FEAT_UV_LAMP.value] = 1 - wire_value
    device, transport = await bind(unit)

    try:
        assert device.supports_property(GreeProp.FEAT_UV_LAMP)
        assert device.feature_uv_lamp is (not on)

        unit.reset_record()
        device.set_feature_uv_lamp(on)
        await device.push_device_status()

        commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
        assert len(commands) == 1
        sent = dict(zip(commands[0]["opt"], commands[0]["p"], strict=True))
        assert sent[GreeProp.FEAT_UV_LAMP.value] == wire_value
        assert unit.values[GreeProp.FEAT_UV_LAMP.value] == wire_value
        assert device.feature_uv_lamp is on
    finally:
        await transport.disconnect()


async def test_a_unit_without_a_uv_lamp_drops_it(unit: FakeGreeDevice) -> None:
    """The first poll drops UvcControl, so it is never polled again (issue 585)."""
    unit.unsupported_props = {GreeProp.FEAT_UV_LAMP.value}
    device, transport = await bind(unit)

    try:
        assert not device.supports_property(GreeProp.FEAT_UV_LAMP)

        unit.reset_record()
        await device.fetch_device_status()

        polled = [
            col
            for pack in unit.packs
            if pack.get("t") == "status"
            for col in pack["cols"]
        ]
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_UV_LAMP.value not in polled
    finally:
        await transport.disconnect()


async def test_an_unknown_auxiliary_heat_value_reads_as_no_mode(
    unit: FakeGreeDevice,
) -> None:
    """A model with other values shows no mode instead of failing the poll."""
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = 7
    device, transport = await bind(unit)

    try:
        assert device.supports_property(GreeProp.FEAT_AUXILIARY_HEAT)
        assert device.feature_auxiliary_heat is None
    finally:
        await transport.disconnect()


def test_auxiliary_heat_is_asked_only_once_in_a_full_sweep() -> None:
    """AssHt moved from the unknown props to the polled props, not into both."""
    assert GreeProp.FEAT_AUXILIARY_HEAT.value == "AssHt"
    assert "AssHt" not in {prop.value for prop in OtherProps}


#
# Capabilities: what the configured features need
#

# The features Energy Saving, Smart Heat and Beeper turned off
WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER: list[GreeProp] = [
    prop
    for prop in GreeProp
    if prop
    not in (
        GreeProp.FEAT_ENERGY_SAVING,
        GreeProp.FEAT_SMART_HEAT_8C,
        GreeProp.BEEPER,
        GreeProp.BEEPER_NEW,
    )
]

# The features Sleep and Energy Saving turned off
WITHOUT_SLEEP_ENERGY_SAVING: list[GreeProp] = [
    prop
    for prop in GreeProp
    if prop
    not in (
        GreeProp.FEAT_SLEEP_MODE,
        GreeProp.FEAT_SLEEP_MODE_TYPE,
        GreeProp.FEAT_ENERGY_SAVING,
    )
]

# The features Sleep and Smart Heat turned off
WITHOUT_SLEEP_SMART_HEAT: list[GreeProp] = [
    prop
    for prop in GreeProp
    if prop
    not in (
        GreeProp.FEAT_SLEEP_MODE,
        GreeProp.FEAT_SLEEP_MODE_TYPE,
        GreeProp.FEAT_SMART_HEAT_8C,
    )
]


async def bind_with(
    unit: FakeGreeDevice, capabilities: list[GreeProp]
) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind a device with the capabilities of its configured features."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac, capabilities=capabilities)
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    return device, transport


def status_columns(unit: FakeGreeDevice) -> set[str]:
    """Return every column the unit was asked for in a status request."""
    return {
        col for pack in unit.packs if pack.get("t") == "status" for col in pack["cols"]
    }


def command_columns(unit: FakeGreeDevice) -> set[str]:
    """Return every column the unit got in a command."""
    return {col for pack in unit.packs if pack.get("t") == "cmd" for col in pack["opt"]}


async def test_the_bind_asks_for_props_outside_the_capabilities(
    unit: FakeGreeDevice,
) -> None:
    """Detection runs on the full list, so a feature can be turned on later."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        asked = status_columns(unit)
        assert GreeProp.FEAT_ENERGY_SAVING.value in asked
        assert GreeProp.FEAT_SMART_HEAT_8C.value in asked

        assert device.detects_property(GreeProp.FEAT_ENERGY_SAVING)
        assert not device.supports_property(GreeProp.FEAT_ENERGY_SAVING)
        assert device.detects_property(GreeProp.BEEPER)
        assert not device.supports_property(GreeProp.BEEPER)
        assert device.supports_property(GreeProp.POWER)
    finally:
        await transport.disconnect()


async def test_a_poll_leaves_out_props_outside_the_capabilities(
    unit: FakeGreeDevice,
) -> None:
    """After the bind, only what the configured features need is polled."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        unit.reset_record()
        await device.fetch_device_status()

        polled = status_columns(unit)
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_SLEEP_MODE.value in polled
        assert GreeProp.FEAT_ENERGY_SAVING.value not in polled
        assert GreeProp.FEAT_SMART_HEAT_8C.value not in polled
    finally:
        await transport.disconnect()


async def test_the_capabilities_do_not_change_detection(
    unit: FakeGreeDevice,
) -> None:
    """A device with all props and one with few detect the same columns."""
    unit.unsupported_props = {GreeProp.FEAT_HEALTH.value}
    full, full_transport = await bind(unit)
    gated, gated_transport = await bind_with(
        unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER
    )

    try:
        assert not gated.detects_property(GreeProp.FEAT_HEALTH)
        for prop in GreeProp:
            assert gated.detects_property(prop) == full.detects_property(prop), prop
    finally:
        await full_transport.disconnect()
        await gated_transport.disconnect()


async def test_a_second_bind_keeps_the_gating_and_the_detection(
    unit: FakeGreeDevice,
) -> None:
    """A bind again on the same object still polls few props and detects all."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        await device.bind_with_transport(
            local_controller_mac=unit.mac, local_transport=transport
        )

        assert device.detects_property(GreeProp.FEAT_ENERGY_SAVING)
        assert device.detects_property(GreeProp.FEAT_SMART_HEAT_8C)
        assert not device.supports_property(GreeProp.FEAT_ENERGY_SAVING)

        unit.reset_record()
        await device.fetch_device_status()

        polled = status_columns(unit)
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_ENERGY_SAVING.value not in polled
    finally:
        await transport.disconnect()


async def test_push_leaves_out_the_beeper_when_its_feature_is_off(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Some units do not answer a command with the beeper columns (issue 633)."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        device.set_power_mode(False)
        unit.reset_record()

        await device.push_device_status()

        assert command_columns(unit) == {GreeProp.POWER.value}
        assert unit.values[GreeProp.POWER.value] == 0
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


async def test_push_sends_the_beeper_when_its_feature_is_on(
    unit: FakeGreeDevice,
) -> None:
    """With the beeper feature, the beeper columns go out with every command."""
    device, transport = await bind_with(unit, WITHOUT_SLEEP_ENERGY_SAVING)

    try:
        device.set_power_mode(False)
        unit.reset_record()

        await device.push_device_status()

        assert command_columns(unit) == {
            GreeProp.POWER.value,
            GreeProp.BEEPER.value,
            GreeProp.BEEPER_NEW.value,
        }
    finally:
        await transport.disconnect()


async def test_sleep_leaves_unsupported_features_alone(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Sleep on does not clear Energy Saving or Smart Heat when they are off."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        device.set_operation_mode(OperationMode.cool)
        device.set_feature_sleep(SleepMode.normal)
        unit.reset_record()

        await device.push_device_status()

        sent = command_columns(unit)
        assert GreeProp.FEAT_SLEEP_MODE.value in sent
        assert GreeProp.FEAT_ENERGY_SAVING.value not in sent
        assert GreeProp.FEAT_SMART_HEAT_8C.value not in sent
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


async def test_smart_heat_leaves_unsupported_features_alone(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Smart Heat on does not clear Sleep or Energy Saving when they are off."""
    device, transport = await bind_with(unit, WITHOUT_SLEEP_ENERGY_SAVING)

    try:
        device.set_operation_mode(OperationMode.heat)
        device.set_feature_smart_heat(True)

        assert device.feature_smart_heat is True
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


async def test_energy_saving_leaves_unsupported_features_alone(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Energy Saving on does not clear Sleep or Smart Heat when they are off."""
    device, transport = await bind_with(unit, WITHOUT_SLEEP_SMART_HEAT)

    try:
        device.set_operation_mode(OperationMode.cool)
        device.set_feature_energy_saving(True)

        assert device.feature_energy_saving is True
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()
