"""Cumulative energy sensor (ElcAll), inside a real Home Assistant.

A unit that answers ElcAll gets an enabled Energy sensor in kWh with state
class total_increasing, suitable for the Home Assistant Energy dashboard.
A value of 0 is valid for a new unit. A unit that leaves ElcAll out gets no
energy sensor.
"""

from custom_components.gree_custom.aiogree.api import GreeProp
from custom_components.gree_custom.const import DOMAIN, GATTR_ENERGY
from custom_components.gree_custom.coordinator import GreeCoordinator
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.config_flow.conftest import MAC_A, GreeEnv, add_entry


def coordinator_of(entry: ConfigEntry) -> GreeCoordinator:
    """Return the coordinator of the only unit of an entry."""
    return next(iter(entry.runtime_data.values()))


async def test_a_unit_with_energy_meter_gets_an_enabled_sensor(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit that reports ElcAll gets an enabled kWh sensor that updates on poll."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 2908
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_{GATTR_ENERGY}"
    )
    assert entity_id is not None

    row = registry.async_get(entity_id)
    assert row is not None
    assert row.disabled_by is None
    assert row.entity_category is None

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "290.8"
    assert state.attributes.get("device_class") == SensorDeviceClass.ENERGY
    assert state.attributes.get("state_class") == SensorStateClass.TOTAL_INCREASING
    assert state.attributes.get("unit_of_measurement") == UnitOfEnergy.KILO_WATT_HOUR

    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 2914
    await coordinator_of(entry).async_refresh()
    await hass.async_block_till_done()

    updated = hass.states.get(entity_id)
    assert updated is not None
    assert updated.state == "291.4"


async def test_a_new_unit_reporting_zero_energy_keeps_the_sensor(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A newly installed unit can report ElcAll=0 and still gets the sensor."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 0
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_{GATTR_ENERGY}"
    )
    assert entity_id is not None

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "0.0"


async def test_a_unit_without_energy_meter_gets_no_energy_sensor(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit that leaves ElcAll out and reports ElcEn=0 gets no energy sensor."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 0
    unit.unsupported_props.add(GreeProp.SENSOR_ENERGY_TOTAL.value)
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_{GATTR_ENERGY}"
    )
    assert entity_id is None


async def test_a_unit_with_elcen_only_creates_sensor_and_accepts_push(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit with ElcEn=1 gets the sensor even before the first ElcAll push."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
    unit.unsupported_props.add(GreeProp.SENSOR_ENERGY_TOTAL.value)
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_{GATTR_ENERGY}"
    )
    assert entity_id is not None

    initial = hass.states.get(entity_id)
    assert initial is not None
    assert initial.state == "unknown"

    coordinator = coordinator_of(entry)
    coordinator.device._device_pushed_status(  # noqa: SLF001
        {GreeProp.SENSOR_ENERGY_TOTAL.value: "2908"}
    )
    coordinator._device_pushed_status(  # noqa: SLF001
        {GreeProp.SENSOR_ENERGY_TOTAL.value: "2908"}
    )
    await hass.async_block_till_done()

    updated = hass.states.get(entity_id)
    assert updated is not None
    assert updated.state == "290.8"

    # Reload the entry without a new ElcAll push: RestoreSensor keeps 290.8
    # instead of dropping back to unknown, and a later push replaces it.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    restored = hass.states.get(entity_id)
    assert restored is not None
    assert restored.state == "290.8"

    reloaded_coordinator = coordinator_of(entry)
    reloaded_coordinator.device._device_pushed_status(  # noqa: SLF001
        {GreeProp.SENSOR_ENERGY_TOTAL.value: "2912"}
    )
    reloaded_coordinator._device_pushed_status(  # noqa: SLF001
        {GreeProp.SENSOR_ENERGY_TOTAL.value: "2912"}
    )
    await hass.async_block_till_done()

    after_push = hass.states.get(entity_id)
    assert after_push is not None
    assert after_push.state == "291.2"
