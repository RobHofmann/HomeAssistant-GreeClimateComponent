"""Auto on a zone controller, through a real Home Assistant.

In Auto the controller sets the target temperature of every zone itself and
puts back a value sent meanwhile. So the zone number is unavailable in Auto,
and a switch to Auto sends no stored targets to the zones. See
docs/protocol.md.
"""

import pytest

from custom_components.gree_custom.coordinator import GreeCoordinator
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.config_flow.conftest import GreeEnv, add_entry
from tests.fakes.zone import FakeZoneController

AUTO = 5


async def add_controller(
    hass: HomeAssistant, gree: GreeEnv, controller: FakeZoneController | None = None
) -> tuple[FakeZoneController, ConfigEntry, list[GreeCoordinator]]:
    """Add the ducted unit and the four zones of a fake zone controller in Fan."""
    controller = controller or FakeZoneController()
    gree.devices["zone_controller"] = controller
    host = await gree.start_udp(controller)
    entry = await add_entry(
        hass, ["local"], [controller.ac_unit, *controller.zone_macs], [host]
    )
    return controller, entry, list(entry.runtime_data.values())


async def poll_all(hass: HomeAssistant, coordinators: list[GreeCoordinator]) -> None:
    """One poll of every unit, as the update interval does."""
    for coordinator in coordinators:
        await coordinator.async_refresh()
    await hass.async_block_till_done()


def entity_of(hass: HomeAssistant, entry: ConfigEntry, domain: str, mac: str) -> str:
    """Return the entity id of the entity of a domain on one unit."""
    return next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == domain and e.unique_id.startswith(mac)
    )


def zone_targets(
    hass: HomeAssistant, entry: ConfigEntry, controller: FakeZoneController
) -> list[str]:
    """Return the state of the Target Temperature number of every zone."""
    return [
        hass.states.get(entity_of(hass, entry, NUMBER_DOMAIN, zone)).state
        for zone in controller.zone_macs
    ]


async def test_the_zone_target_is_unavailable_in_auto(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Like the other entities that only exist in some modes."""
    controller, entry, coordinators = await add_controller(hass, gree)
    assert zone_targets(hass, entry, controller) == ["18.0"] * 4

    for unit in controller.units.values():
        unit["Mod"] = AUTO
    await poll_all(hass, coordinators)

    assert zone_targets(hass, entry, controller) == [STATE_UNAVAILABLE] * 4


@pytest.mark.parametrize("mode", [1, 2, 3, 4])
async def test_the_zone_target_is_available_in_the_other_modes(
    hass: HomeAssistant, gree: GreeEnv, mode: int
) -> None:
    """Cool, Heat, Dry and Fan."""
    controller, entry, coordinators = await add_controller(hass, gree)

    for unit in controller.units.values():
        unit["Mod"] = mode
    await poll_all(hass, coordinators)

    assert zone_targets(hass, entry, controller) == ["18.0"] * 4


async def test_a_zone_that_reports_no_mode_keeps_its_target(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Only a reported Auto counts, not the Auto that operation_mode falls back to."""
    controller = FakeZoneController()
    for zone in controller.zone_macs:
        del controller.units[zone]["Mod"]
    controller, entry, coordinators = await add_controller(hass, gree, controller)

    controller.units[controller.ac_unit]["Mod"] = AUTO
    await poll_all(hass, coordinators)

    assert zone_targets(hass, entry, controller) == ["18.0"] * 4


async def test_a_switch_to_auto_sends_nothing_to_the_zones(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A value stored for Auto by an older version is not sent, and Auto is not learned."""
    controller, entry, coordinators = await add_controller(hass, gree)
    ac_unit = next(
        c for c in coordinators if c.device.mac_address == controller.ac_unit
    )
    memory = ac_unit.setpoint_memory
    assert memory is not None
    first, second = controller.zone_macs[:2]
    memory.restore({first: {"auto": {"temperature": 25.0, "unit": "C"}}})
    await poll_all(hass, coordinators)
    await poll_all(hass, coordinators)
    controller.reset_record()

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        "set_hvac_mode",
        {
            ATTR_ENTITY_ID: entity_of(hass, entry, CLIMATE_DOMAIN, controller.ac_unit),
            "hvac_mode": "auto",
        },
        blocking=True,
    )

    assert controller.units[controller.ac_unit]["Mod"] == AUTO
    assert controller.units[first]["StTem"] + 16 == 18
    assert not any(
        pack.get("t") == "cmd" and pack.get("sub") in controller.zone_macs
        for pack in controller.packs
    )

    # The controller sets its own targets in Auto: they are not learned
    for zone in controller.zone_macs:
        controller.units[zone]["StTem"] = 20 - 16
    await poll_all(hass, coordinators)
    await poll_all(hass, coordinators)

    assert "auto" not in memory.data.get(second, {})


async def test_a_switch_from_auto_sends_the_stored_targets(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The zones still report Auto until their next read. The recall still goes out."""
    controller, entry, coordinators = await add_controller(hass, gree)
    ac_unit = next(
        c for c in coordinators if c.device.mac_address == controller.ac_unit
    )
    memory = ac_unit.setpoint_memory
    assert memory is not None
    memory.restore(
        {
            zone: {"heat": {"temperature": temperature, "unit": "C"}}
            for zone, temperature in zip(
                controller.zone_macs, [21.0, 19.0, 17.0, 22.0], strict=True
            )
        }
    )
    for unit in controller.units.values():
        unit["Mod"] = AUTO
    for zone in controller.zone_macs:
        controller.units[zone]["StTem"] = 20 - 16
    await poll_all(hass, coordinators)
    await poll_all(hass, coordinators)
    assert zone_targets(hass, entry, controller) == [STATE_UNAVAILABLE] * 4

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        "set_hvac_mode",
        {
            ATTR_ENTITY_ID: entity_of(hass, entry, CLIMATE_DOMAIN, controller.ac_unit),
            "hvac_mode": "heat",
        },
        blocking=True,
    )

    assert controller.units[controller.ac_unit]["Mod"] == 2
    assert [controller.units[z]["StTem"] + 16 for z in controller.zone_macs] == [
        21,
        19,
        17,
        22,
    ]

    # Back once the zones report the new mode
    await poll_all(hass, coordinators)

    assert zone_targets(hass, entry, controller) == ["21.0", "19.0", "17.0", "22.0"]
