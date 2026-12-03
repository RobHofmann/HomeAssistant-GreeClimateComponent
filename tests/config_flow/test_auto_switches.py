"""Auto Display Light and Auto X-Fan switches, inside a real Home Assistant.

Both switches are always restored on startup, even when Restore Entities is
off. Restoring them as off (or turning them off) must leave the device's own
Display Light and X-Fan state untouched.
"""

from custom_components.gree_custom.aiogree.api import GreeProp, OperationMode
from custom_components.gree_custom.const import (
    ATTR_AUTO_LIGHT,
    ATTR_AUTO_XFAN,
    CONF_RESTORE_STATES,
    DOMAIN,
    GATTR_FEAT_LIGHT,
    GATTR_FEAT_XFAN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.config_flow.conftest import MAC_A, GreeEnv, add_entry


def entity_id_for(hass: HomeAssistant, key: str) -> str:
    """Return the switch entity_id of unit A for one feature key."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{MAC_A}_{key}"
    )
    assert entity_id is not None, key
    return entity_id


async def test_reloading_with_auto_switches_off_keeps_light_and_xfan_on(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Restoring Auto Display Light and Auto X-Fan as off must not turn off Lig or Blo."""
    unit = gree.devices[MAC_A]
    unit.values.update(
        {
            GreeProp.POWER.value: 1,
            GreeProp.OP_MODE.value: OperationMode.cool.value,
            GreeProp.FEAT_LIGHT.value: 1,
            GreeProp.FEAT_XFAN.value: 1,
        }
    )
    host = await gree.start_udp(unit)
    entry = await add_entry(
        hass,
        ["local"],
        [MAC_A],
        [host],
        options={MAC_A: {CONF_RESTORE_STATES: False}},
    )

    light_id = entity_id_for(hass, GATTR_FEAT_LIGHT)
    xfan_id = entity_id_for(hass, GATTR_FEAT_XFAN)
    auto_light_id = entity_id_for(hass, ATTR_AUTO_LIGHT)
    auto_xfan_id = entity_id_for(hass, ATTR_AUTO_XFAN)

    assert hass.states.get(auto_light_id).state == "off"  # type: ignore[union-attr]
    assert hass.states.get(auto_xfan_id).state == "off"  # type: ignore[union-attr]
    assert hass.states.get(light_id).state == "on"  # type: ignore[union-attr]
    assert hass.states.get(xfan_id).state == "on"  # type: ignore[union-attr]

    # Reload the entry: both auto switches restore as "off", which must not
    # send Lig=0 or Blo=0 to the device.
    unit.reset_record()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
    assert commands == []
    assert unit.values[GreeProp.FEAT_LIGHT.value] == 1
    assert unit.values[GreeProp.FEAT_XFAN.value] == 1
    assert hass.states.get(light_id).state == "on"  # type: ignore[union-attr]
    assert hass.states.get(xfan_id).state == "on"  # type: ignore[union-attr]


async def test_turning_auto_display_light_on_and_off(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Turning Auto Display Light on syncs the light; turning it off leaves the light alone."""
    unit = gree.devices[MAC_A]
    unit.values.update({GreeProp.POWER.value: 1, GreeProp.FEAT_LIGHT.value: 0})
    host = await gree.start_udp(unit)
    await add_entry(
        hass,
        ["local"],
        [MAC_A],
        [host],
        options={MAC_A: {CONF_RESTORE_STATES: False}},
    )

    light_id = entity_id_for(hass, GATTR_FEAT_LIGHT)
    auto_light_id = entity_id_for(hass, ATTR_AUTO_LIGHT)

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": auto_light_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert unit.values[GreeProp.FEAT_LIGHT.value] == 1
    assert hass.states.get(light_id).state == "on"  # type: ignore[union-attr]

    unit.reset_record()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": auto_light_id}, blocking=True
    )
    await hass.async_block_till_done()

    commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
    assert commands == []
    assert unit.values[GreeProp.FEAT_LIGHT.value] == 1
    assert hass.states.get(light_id).state == "on"  # type: ignore[union-attr]


async def test_turning_auto_xfan_on_and_off(hass: HomeAssistant, gree: GreeEnv) -> None:
    """Turning Auto X-Fan on in Cool turns X-Fan on; turning it off leaves X-Fan alone."""
    unit = gree.devices[MAC_A]
    unit.values.update(
        {
            GreeProp.POWER.value: 1,
            GreeProp.OP_MODE.value: OperationMode.cool.value,
            GreeProp.FEAT_XFAN.value: 0,
        }
    )
    host = await gree.start_udp(unit)
    await add_entry(
        hass,
        ["local"],
        [MAC_A],
        [host],
        options={MAC_A: {CONF_RESTORE_STATES: False}},
    )

    xfan_id = entity_id_for(hass, GATTR_FEAT_XFAN)
    auto_xfan_id = entity_id_for(hass, ATTR_AUTO_XFAN)

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": auto_xfan_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert unit.values[GreeProp.FEAT_XFAN.value] == 1
    assert hass.states.get(xfan_id).state == "on"  # type: ignore[union-attr]

    unit.reset_record()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": auto_xfan_id}, blocking=True
    )
    await hass.async_block_till_done()

    commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
    assert commands == []
    assert unit.values[GreeProp.FEAT_XFAN.value] == 1
    assert hass.states.get(xfan_id).state == "on"  # type: ignore[union-attr]
