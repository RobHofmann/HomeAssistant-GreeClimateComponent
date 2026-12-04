"""Cumulative energy sensor (ElcAll), inside a real Home Assistant.

A unit that answers ElcAll gets an enabled Energy sensor in kWh with state
class total_increasing, suitable for the Home Assistant Energy dashboard.
A value of 0 is valid for a new unit that has a meter (ElcEn=1). A unit that
leaves ElcAll out, or answers 0 for it without ElcEn=1, gets no energy sensor.
A unit that sends ElcAll only in pushes gets the sensor over the cloud, where
pushes arrive, and not over UDP.
"""

from custom_components.gree_custom.aiogree.api import GreeProp
from custom_components.gree_custom.const import DOMAIN, GATTR_ENERGY
from custom_components.gree_custom.coordinator import GreeCoordinator
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.config_flow.conftest import MAC_A, MAC_B, GreeEnv, add_entry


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
    """A newly installed unit with a meter reports ElcAll=0 and gets the sensor."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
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


async def test_a_unit_answering_zero_for_both_gets_no_energy_sensor(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit without a meter that answers ElcEn=0 and ElcAll=0 gets no sensor."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 0
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 0
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_{GATTR_ENERGY}"
    )
    assert entity_id is None


async def test_a_local_unit_with_elcen_only_gets_no_energy_sensor(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Over UDP no ElcAll push arrives, so the sensor would stay unknown for ever."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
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
    """A cloud unit with ElcEn=1 gets the sensor before the first ElcAll push."""
    unit = gree.devices[MAC_B]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
    unit.unsupported_props.add(GreeProp.SENSOR_ENERGY_TOTAL.value)
    entry = await add_entry(hass, ["cloud"], [MAC_B])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_B}_{GATTR_ENERGY}"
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

    # Reload the entry without a new ElcAll push: the restored state keeps 290.8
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

    # A reading that goes missing (a negative ElcAll is ignored) keeps the
    # last reported value. It does not fall back to the restored 290.8: a
    # total_increasing sensor must not go down.
    reloaded_coordinator.device._device_pushed_status(  # noqa: SLF001
        {GreeProp.SENSOR_ENERGY_TOTAL.value: "-1"}
    )
    reloaded_coordinator._device_pushed_status(  # noqa: SLF001
        {GreeProp.SENSOR_ENERGY_TOTAL.value: "-1"}
    )
    await hass.async_block_till_done()

    after_missing = hass.states.get(entity_id)
    assert after_missing is not None
    assert after_missing.state == "291.2"


async def test_a_state_in_another_unit_is_not_restored(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The restored state is in the unit of the user, so only kWh is taken back."""
    unit = gree.devices[MAC_B]
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
    unit.unsupported_props.add(GreeProp.SENSOR_ENERGY_TOTAL.value)
    entry = await add_entry(hass, ["cloud"], [MAC_B])

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_B}_{GATTR_ENERGY}"
    )
    assert entity_id is not None

    push = {GreeProp.SENSOR_ENERGY_TOTAL.value: "2908"}
    coordinator = coordinator_of(entry)
    coordinator.device._device_pushed_status(push)  # noqa: SLF001
    coordinator._device_pushed_status(push)  # noqa: SLF001
    await hass.async_block_till_done()

    # The user shows the sensor in Wh, so its state is now 290800.
    registry.async_update_entity_options(
        entity_id, "sensor", {"unit_of_measurement": UnitOfEnergy.WATT_HOUR}
    )
    await hass.async_block_till_done()
    in_wh = hass.states.get(entity_id)
    assert in_wh is not None
    assert float(in_wh.state) == 290800

    # A reload must not read 290800 back as kWh. Without a push the sensor
    # is unknown, and the next push sets it again.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    restored = hass.states.get(entity_id)
    assert restored is not None
    assert restored.state == "unknown"

    push = {GreeProp.SENSOR_ENERGY_TOTAL.value: "2912"}
    reloaded_coordinator = coordinator_of(entry)
    reloaded_coordinator.device._device_pushed_status(push)  # noqa: SLF001
    reloaded_coordinator._device_pushed_status(push)  # noqa: SLF001
    await hass.async_block_till_done()

    after_push = hass.states.get(entity_id)
    assert after_push is not None
    assert float(after_push.state) == 291200
