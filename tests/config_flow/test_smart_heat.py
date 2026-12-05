"""Smart Heat 8°C reflected on the climate entity (issue 621).

While Smart Heat 8°C (StHt) is on in Heat mode, the unit keeps its regular
SetTem value on the wire and regulates to 8 °C (46 °F). The climate entity
shows 8 °C (or 46 °F) and lowers min_temp to match, then goes back to the
regular target temperature and range when Smart Heat turns off.
"""

from custom_components.gree_custom.const import DOMAIN, GATTR_FEAT_SMART_HEAT_8C
from custom_components.gree_custom.coordinator import GreeCoordinator
from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    ATTR_MIN_TEMP,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    HVACMode,
)
from homeassistant.components.switch import (
    DOMAIN as SWITCH_DOMAIN,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, restore_state
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from tests.config_flow.conftest import MAC_A, GreeEnv, add_entry
from tests.fakes.device import FakeGreeDevice


async def add_heating_unit(
    hass: HomeAssistant,
    gree: GreeEnv,
    *,
    set_tem: int = 20,
    tem_rec: int = 0,
    tem_un: int = 0,
    st_ht: int = 0,
) -> tuple[FakeGreeDevice, ConfigEntry, GreeCoordinator]:
    """Add unit A in Heat mode with the given temperature and Smart Heat state."""
    fake = gree.devices[MAC_A]
    fake.values.update(
        {
            "Pow": 1,
            "Mod": 4,
            "WdSpd": 0,
            "SetTem": set_tem,
            "TemRec": tem_rec,
            "TemUn": tem_un,
            "StHt": st_ht,
        }
    )
    host = await gree.start_udp(fake)
    entry = await add_entry(hass, ["local"], [MAC_A], [host])
    return fake, entry, entry.runtime_data[MAC_A]


def entity_id_of(hass: HomeAssistant, platform: str, key: str) -> str:
    """Return the entity ID of unit A for the given platform and key."""
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{MAC_A}_{key}"
    )
    assert entity_id is not None, f"{platform}.{key}"
    return entity_id


async def poll(hass: HomeAssistant, coordinator: GreeCoordinator) -> None:
    """Run one coordinator poll and wait for entity state updates."""
    await coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_smart_heat_switch_updates_climate_temperature_in_celsius(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Turning Smart Heat 8°C on shows 8 °C on the climate entity, off restores 20 °C."""
    fake, _, _ = await add_heating_unit(hass, gree, set_tem=20)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")
    switch_id = entity_id_of(hass, SWITCH_DOMAIN, GATTR_FEAT_SMART_HEAT_8C)

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 20.0
    assert state.attributes[ATTR_MIN_TEMP] == 16.0

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: switch_id},
        blocking=True,
    )
    assert fake.values["StHt"] == 1
    assert fake.values["SetTem"] == 20

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 8.0
    assert state.attributes[ATTR_MIN_TEMP] == 8.0

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: switch_id},
        blocking=True,
    )
    assert fake.values["StHt"] == 0

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 20.0
    assert state.attributes[ATTR_MIN_TEMP] == 16.0


async def test_smart_heat_polled_from_device_at_minimum_setpoint(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit reporting SetTem=16 and StHt=1 shows 8 °C instead of staying at 16 °C."""
    fake, _, coordinator = await add_heating_unit(hass, gree, set_tem=16, st_ht=1)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 8.0
    assert state.attributes[ATTR_MIN_TEMP] == 8.0

    await poll(hass, coordinator)
    await poll(hass, coordinator)
    assert coordinator.setpoint_memory is not None
    assert coordinator.setpoint_memory.data[MAC_A]["heat"] == {
        "temperature": 16.0,
        "unit": "C",
    }

    fake.values["StHt"] = 0
    await poll(hass, coordinator)

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 16.0
    assert state.attributes[ATTR_MIN_TEMP] == 16.0


async def test_smart_heat_shows_46_in_fahrenheit(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """In Fahrenheit, Smart Heat shows 46 °F and restores 68 °F and min_temp 61 °F."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await add_heating_unit(hass, gree, set_tem=20, tem_rec=0, tem_un=1, st_ht=0)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")
    switch_id = entity_id_of(hass, SWITCH_DOMAIN, GATTR_FEAT_SMART_HEAT_8C)

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 68
    assert state.attributes[ATTR_MIN_TEMP] == 61

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: switch_id},
        blocking=True,
    )

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 46
    assert state.attributes[ATTR_MIN_TEMP] == 46

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: switch_id},
        blocking=True,
    )

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 68
    assert state.attributes[ATTR_MIN_TEMP] == 61


async def test_manual_fan_speed_cancels_smart_heat_and_restores_temperature(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Changing the fan speed away from auto turns Smart Heat off and restores 22 °C."""
    fake, _, _ = await add_heating_unit(hass, gree, set_tem=22, st_ht=1)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 8.0

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_FAN_MODE,
        {ATTR_ENTITY_ID: climate_id, ATTR_FAN_MODE: "low"},
        blocking=True,
    )

    assert fake.values["StHt"] == 0
    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 22.0
    assert state.attributes[ATTR_MIN_TEMP] == 16.0


async def test_switching_hvac_mode_cancels_smart_heat_and_restores_range(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Changing HVAC mode from Heat to Cool turns Smart Heat off and restores range."""
    fake, _, _ = await add_heating_unit(hass, gree, set_tem=23, st_ht=1)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 8.0
    assert state.attributes[ATTR_MIN_TEMP] == 8.0

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_HVAC_MODE,
        {ATTR_ENTITY_ID: climate_id, ATTR_HVAC_MODE: HVACMode.COOL},
        blocking=True,
    )

    assert fake.values["StHt"] == 0
    assert fake.values["Mod"] == 1
    state = hass.states.get(climate_id)
    assert state is not None
    assert state.state == HVACMode.COOL
    assert state.attributes[ATTR_TEMPERATURE] == 23.0
    assert state.attributes[ATTR_MIN_TEMP] == 16.0


async def test_smart_heat_shows_46_in_fahrenheit_for_celsius_only_unit(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A Celsius unit on a Fahrenheit Home Assistant converts 8 °C to 46 °F."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await add_heating_unit(hass, gree, set_tem=20, tem_rec=0, tem_un=0, st_ht=1)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")
    switch_id = entity_id_of(hass, SWITCH_DOMAIN, GATTR_FEAT_SMART_HEAT_8C)

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 46
    assert state.attributes[ATTR_MIN_TEMP] == 46

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: switch_id},
        blocking=True,
    )

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 68
    assert state.attributes[ATTR_MIN_TEMP] == 61


async def test_restart_with_smart_heat_state_preserves_regular_setpoint(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Restoring a state saved at 8 °C must not clamp the unit's regular SetTem to 16."""
    fake, entry, _ = await add_heating_unit(hass, gree, set_tem=22, st_ht=1)
    climate_id = entity_id_of(hass, CLIMATE_DOMAIN, "hvac")
    switch_id = entity_id_of(hass, SWITCH_DOMAIN, GATTR_FEAT_SMART_HEAT_8C)

    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 8.0

    restored = restore_state.async_get(hass)
    await restored.async_dump_states()
    assert await hass.config_entries.async_unload(entry.entry_id)

    # Smart Heat was turned off with the remote while Home Assistant was down.
    fake.values["StHt"] = 0
    await restored.async_load()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # The switch restores StHt=1, and SetTem stays 22 rather than clamped to 16.
    assert fake.values["SetTem"] == 22
    assert fake.values["StHt"] == 1
    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 8.0
    assert state.attributes[ATTR_MIN_TEMP] == 8.0

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: switch_id},
        blocking=True,
    )
    state = hass.states.get(climate_id)
    assert state is not None
    assert state.attributes[ATTR_TEMPERATURE] == 22.0
    assert state.attributes[ATTR_MIN_TEMP] == 16.0
