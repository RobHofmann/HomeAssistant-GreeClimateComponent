"""Tests for the options and the state of the Humidity Control select.

Home Assistant shows a select as unknown when its option is not in its list
(issue 591). These tests check the description against a bound device, so they
need no running Home Assistant.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

from collections.abc import AsyncIterator

import pytest

# select.py imports the protocol layer as custom_components.gree_custom.aiogree.
# The device must come from the same import, not the top level "aiogree" the
# protocol tests use: two imports are two copies, and their enums would not
# compare equal.
from custom_components.gree_custom.aiogree.api import (
    GreeProp,
    HumidityControlMode,
    OperationMode,
)
from custom_components.gree_custom.aiogree.device import GreeDevice
from custom_components.gree_custom.aiogree.transport_udp import GreeUdpTransport
from custom_components.gree_custom.const import GATTR_FEAT_HUMIDITY
from custom_components.gree_custom.select import SELECT_TYPES

from .fakes.device import FakeGreeDevice

HUMIDITY_CONTROL = next(d for d in SELECT_TYPES if d.key == GATTR_FEAT_HUMIDITY)

# Each humidity mode in the operation modes that allow it.
VALID_MODES = [
    (OperationMode.cool, HumidityControlMode.disabled),
    (OperationMode.cool, HumidityControlMode.target_dry),
    (OperationMode.cool, HumidityControlMode.smart_dry),
    (OperationMode.dry, HumidityControlMode.disabled),
    (OperationMode.dry, HumidityControlMode.target_dry),
    (OperationMode.dry, HumidityControlMode.continuous_dry),
]


@pytest.fixture
async def unit() -> AsyncIterator[FakeGreeDevice]:
    """Start a fake unit."""
    fake = FakeGreeDevice()
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
async def transport(unit: FakeGreeDevice) -> AsyncIterator[GreeUdpTransport]:
    """Open a transport that points at the fake unit."""
    shared = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    try:
        yield shared
    finally:
        await shared.disconnect()


async def bind(
    unit: FakeGreeDevice,
    transport: GreeUdpTransport,
    mode: OperationMode,
    humidity: HumidityControlMode,
) -> GreeDevice:
    """Bind a device to a unit that reports this mode and humidity mode.

    Dwet is 9 (60 percent). Dmod 0 with Dwet 0 would drop both columns.
    """
    unit.values[GreeProp.OP_MODE.value] = mode.value
    unit.values[GreeProp.FEATURE_HUMIDITY_CONTROL.value] = humidity.value
    unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] = 9
    device = GreeDevice(name="Zolderkamer", mac_addr=unit.mac)
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    return device


def options(device: GreeDevice) -> list[str]:
    """Return the options the select offers for this device."""
    assert HUMIDITY_CONTROL.options_func is not None
    return HUMIDITY_CONTROL.options_func(device)


@pytest.mark.parametrize(("mode", "humidity"), VALID_MODES)
async def test_the_humidity_mode_is_one_of_the_options(
    unit: FakeGreeDevice,
    transport: GreeUdpTransport,
    mode: OperationMode,
    humidity: HumidityControlMode,
) -> None:
    """The state is the option key, so Home Assistant does not show unknown."""
    device = await bind(unit, transport, mode, humidity)

    value = HUMIDITY_CONTROL.value_func(device)

    assert value == humidity.name
    assert value in options(device)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (OperationMode.cool, ["disabled", "target_dry", "smart_dry"]),
        (OperationMode.dry, ["disabled", "target_dry", "continuous_dry"]),
    ],
)
async def test_the_options_follow_the_operation_mode(
    unit: FakeGreeDevice,
    transport: GreeUdpTransport,
    mode: OperationMode,
    expected: list[str],
) -> None:
    """Smart is a Cool mode and Continuous a Dry mode, so the other is hidden."""
    device = await bind(unit, transport, mode, HumidityControlMode.disabled)

    assert options(device) == expected


@pytest.mark.parametrize(
    "mode", [OperationMode.auto, OperationMode.fan, OperationMode.heat]
)
async def test_other_modes_keep_every_option(
    unit: FakeGreeDevice, transport: GreeUdpTransport, mode: OperationMode
) -> None:
    """The select is unavailable there, but its state must stay valid."""
    device = await bind(unit, transport, mode, HumidityControlMode.disabled)

    assert options(device) == [member.name for member in HumidityControlMode]
    assert HUMIDITY_CONTROL.value_func(device) in options(device)


async def test_the_options_change_with_the_mode_without_a_new_read(
    unit: FakeGreeDevice, transport: GreeUdpTransport
) -> None:
    """The climate entity changes the mode, then the select reads the device."""
    device = await bind(
        unit, transport, OperationMode.cool, HumidityControlMode.disabled
    )

    device.set_operation_mode(OperationMode.dry)

    assert "continuous_dry" in options(device)
    assert "smart_dry" not in options(device)
