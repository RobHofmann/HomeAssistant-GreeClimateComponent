"""Compressor telemetry and the HVAC action, inside a real Home Assistant.

A unit that reports the compressor columns gets three temperature sensors,
all disabled by default. Compressor Frequency, Compressor Running and idle
in the HVAC action also need the opt-in feature Compressor Running, because
some units answer the frequency with 0 at all times (issue 615). A unit that
does not report the columns gets none. When the feature is on and the
frequency stays 0 while the unit works, a repair issue asks the user to turn
the feature off. The outdoor temperature sensor is disabled for a new device,
and keeps its state for a device that already had it.
"""

from datetime import timedelta

import pytest

from custom_components.gree_custom.aiogree.api import GreeProp, OperationMode
from custom_components.gree_custom.climate import gree_hvac_action
from custom_components.gree_custom.const import (
    CONF_FEATURES,
    DOMAIN,
    GATTR_COMPRESSOR_RUNNING,
)
from custom_components.gree_custom.coordinator import (
    COMPRESSOR_CHECK_TIME,
    ISSUE_COMPRESSOR_FREQUENCY_ZERO,
    GreeCoordinator,
)
from homeassistant.components.climate import HVACAction, HVACMode  # pyright: ignore[reportPrivateImportUsage]
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from tests.config_flow.conftest import MAC_A, GreeEnv, add_entry

COMPRESSOR_KEYS = {
    "sensor": [
        "compressor_frequency",
        "compressor_temperature",
        "indoor_coil_temperature",
        "outdoor_coil_temperature",
    ],
    "binary_sensor": ["compressor_running"],
}

# The entities that also need the feature Compressor Running.
FEATURE_KEYS = {"compressor_frequency", "compressor_running"}

# The device options form with the feature Compressor Running ticked.
WITH_FEATURE = {MAC_A: {CONF_FEATURES: [GATTR_COMPRESSOR_RUNNING]}}

# Cool mode, compressor running. The temperatures carry the offset of 40.
COMPRESSOR_VALUES = {
    GreeProp.OP_MODE.value: 1,
    GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value: 52,
    GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 58,
    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 115,
    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: 48,
    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value: 85,
}


# The climate entity uses the native temperature API of Home Assistant
# 2026.11. On an older version, such as the test pin, it fails to load, so the
# action on the entity can only be checked there. gree_hvac_action() itself is
# checked on every version, below.
CLIMATE_LOADS = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11)


def registry_row(hass: HomeAssistant, platform: str, key: str) -> er.RegistryEntry:
    """Return the registry row of one entity of unit A."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{MAC_A}_{key}")
    assert entity_id is not None, key
    row = registry.async_get(entity_id)
    assert row is not None
    return row


def coordinator_of(entry: ConfigEntry) -> GreeCoordinator:
    """Return the coordinator of the only unit of an entry."""
    return next(iter(entry.runtime_data.values()))


async def poll(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """One poll, as the update interval does."""
    await coordinator_of(entry).async_refresh()
    await hass.async_block_till_done()


def age_the_check(entry: ConfigEntry, delta: timedelta) -> None:
    """Move the start of the compressor check back, as if time went by.

    A frozen clock would also stop the timeouts of the fake device, so the
    tests move the start instead.
    """
    coordinator = coordinator_of(entry)
    since = coordinator._compressor_check_since  # noqa: SLF001
    if since is not None:
        coordinator._compressor_check_since = since - delta  # noqa: SLF001


def compressor_issue(hass: HomeAssistant, entry: ConfigEntry) -> ir.IssueEntry | None:
    """Return the repair issue of unit A about a frequency that stays 0."""
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_COMPRESSOR_FREQUENCY_ZERO}_{entry.entry_id}_{MAC_A}"
    )


def assert_hvac_action(hass: HomeAssistant, action: HVACAction) -> None:
    """Check the hvac_action attribute of the climate entity of unit A."""
    if not CLIMATE_LOADS:
        return
    state = hass.states.get(registry_row(hass, "climate", "hvac").entity_id)
    assert state is not None
    assert state.attributes.get("hvac_action") == action


async def test_a_unit_with_compressor_data_gets_disabled_sensors(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """With the feature, every compressor entity exists, none enabled yet."""
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host], options=WITH_FEATURE)

    for platform, keys in COMPRESSOR_KEYS.items():
        for key in keys:
            row = registry_row(hass, platform, key)
            assert row.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
            assert row.entity_category is EntityCategory.DIAGNOSTIC, key

    outdoor = registry_row(hass, "sensor", "outdoor_temperature")
    assert outdoor.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registry_row(hass, "sensor", "indoor_temperature").disabled_by is None

    assert_hvac_action(hass, HVACAction.COOLING)


async def test_without_the_feature_the_frequency_is_not_used(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The feature is opt-in. Without it, no frequency entities and no idle."""
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    for platform, keys in COMPRESSOR_KEYS.items():
        for key in keys:
            entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{MAC_A}_{key}")
            if key in FEATURE_KEYS:
                assert entity_id is None, key
            else:
                assert entity_id is not None, key

    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    await poll(hass, entry)
    assert_hvac_action(hass, HVACAction.COOLING)


async def test_a_stopped_compressor_shows_idle_after_it_ran(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """With the feature, a 0 after a value above 0 means the compressor rests."""
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host], options=WITH_FEATURE)
    assert_hvac_action(hass, HVACAction.COOLING)

    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    await poll(hass, entry)
    assert_hvac_action(hass, HVACAction.IDLE)


async def test_a_frequency_never_above_zero_does_not_show_idle(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The unit is on in Cool and its frequency is 0 since the bind.

    Some units always answer 0 (issue 615), so a 0 that was never above 0 does
    not prove that the compressor rests. The action follows the mode, also
    with the feature on.
    """
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host], options=WITH_FEATURE)

    assert registry_row(hass, "binary_sensor", "compressor_running")
    assert_hvac_action(hass, HVACAction.COOLING)


# The fake unit has a room temperature of 21 degrees Celsius.
@pytest.mark.parametrize(
    ("mode", "target"),
    [
        (OperationMode.cool, 19),
        (OperationMode.heat, 23),
    ],
)
async def test_a_frequency_that_stays_zero_raises_a_repair_issue(
    hass: HomeAssistant, gree: GreeEnv, mode: OperationMode, target: int
) -> None:
    """Issue 615: the compressor should run for the check time, but reads 0.

    The room is 2 degrees from the target, in the direction of the mode. The
    issue asks the user to turn the feature off. It goes away when the
    frequency goes above 0.
    """
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    unit.values[GreeProp.OP_MODE.value] = mode.value
    unit.values[GreeProp.TARGET_TEMPERATURE_1.value] = target
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host], options=WITH_FEATURE)

    age_the_check(entry, COMPRESSOR_CHECK_TIME - timedelta(minutes=1))
    await poll(hass, entry)
    assert compressor_issue(hass, entry) is None

    age_the_check(entry, timedelta(minutes=2))
    await poll(hass, entry)
    issue = compressor_issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == ISSUE_COMPRESSOR_FREQUENCY_ZERO
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["minutes"] == "60"
    assert issue.translation_placeholders["delta"] == "2"

    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 40
    await poll(hass, entry)
    assert compressor_issue(hass, entry) is None


# The fake unit has a room temperature of 21 degrees Celsius.
@pytest.mark.parametrize(
    ("values", "unsupported"),
    [
        pytest.param({GreeProp.POWER.value: 0}, set(), id="off"),
        pytest.param(
            {GreeProp.OP_MODE.value: OperationMode.dry.value}, set(), id="dry"
        ),
        pytest.param(
            {GreeProp.TARGET_TEMPERATURE_1.value: 20}, set(), id="cool_near_target"
        ),
        pytest.param(
            {
                GreeProp.OP_MODE.value: OperationMode.heat.value,
                GreeProp.TARGET_TEMPERATURE_1.value: 22,
            },
            set(),
            id="heat_near_target",
        ),
        pytest.param(
            {
                GreeProp.OP_MODE.value: OperationMode.heat.value,
                GreeProp.TARGET_TEMPERATURE_1.value: 16,
            },
            set(),
            id="heat_above_target",
        ),
        pytest.param(
            {GreeProp.TARGET_TEMPERATURE_1.value: 16},
            {
                GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value,
                GreeProp.SENSOR_INDOOR_TEMPERATURE_2.value,
            },
            id="no_room_temperature",
        ),
    ],
)
async def test_the_check_waits_when_the_compressor_may_rest(
    hass: HomeAssistant,
    gree: GreeEnv,
    values: dict[str, int],
    unsupported: set[str],
) -> None:
    """The check only counts time in which the compressor cannot rest.

    Off, Dry, a room near the target, a room on the other side of the target,
    or no room temperature: a working compressor can rest, or the
    integration cannot tell, so the check does not start.
    """
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    unit.values.update(values)
    unit.unsupported_props = unsupported
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host], options=WITH_FEATURE)

    await poll(hass, entry)
    assert coordinator_of(entry)._compressor_check_since is None  # noqa: SLF001
    assert compressor_issue(hass, entry) is None


async def test_without_the_feature_there_is_no_repair_issue(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The check only runs for a unit with the feature on."""
    unit = gree.devices[MAC_A]
    unit.values.update(COMPRESSOR_VALUES)
    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    host = await gree.start_udp(unit)
    entry = await add_entry(hass, ["local"], [MAC_A], [host])

    await poll(hass, entry)
    assert coordinator_of(entry)._compressor_check_since is None  # noqa: SLF001
    assert compressor_issue(hass, entry) is None


async def test_a_unit_without_compressor_data_gets_no_compressor_entities(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The dev unit leaves the columns out. The action follows the mode."""
    unit = gree.devices[MAC_A]
    unit.values[GreeProp.OP_MODE.value] = 1
    unit.unsupported_props = {
        GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value,
        GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value,
        GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value,
        GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value,
    }
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host])

    registry = er.async_get(hass)
    for platform, keys in COMPRESSOR_KEYS.items():
        for key in keys:
            assert (
                registry.async_get_entity_id(platform, DOMAIN, f"{MAC_A}_{key}") is None
            ), key

    assert_hvac_action(hass, HVACAction.COOLING)


async def test_an_existing_outdoor_sensor_stays_enabled(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Only a new device gets the outdoor sensor disabled."""
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, f"{MAC_A}_outdoor_temperature", suggested_object_id="buiten"
    )

    unit = gree.devices[MAC_A]
    unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 52
    host = await gree.start_udp(unit)
    await add_entry(hass, ["local"], [MAC_A], [host])

    row = registry_row(hass, "sensor", "outdoor_temperature")
    assert row.disabled_by is None
    assert hass.states.get(row.entity_id) is not None


@pytest.mark.parametrize(
    ("mode", "running", "action"),
    [
        (HVACMode.OFF, None, HVACAction.OFF),
        (HVACMode.OFF, True, HVACAction.OFF),
        (HVACMode.COOL, None, HVACAction.COOLING),
        (HVACMode.COOL, True, HVACAction.COOLING),
        (HVACMode.COOL, False, HVACAction.IDLE),
        (HVACMode.HEAT, None, HVACAction.HEATING),
        (HVACMode.HEAT, True, HVACAction.HEATING),
        (HVACMode.HEAT, False, HVACAction.IDLE),
        (HVACMode.DRY, None, HVACAction.DRYING),
        (HVACMode.DRY, True, HVACAction.DRYING),
        (HVACMode.DRY, False, HVACAction.IDLE),
        (HVACMode.FAN_ONLY, None, HVACAction.FAN),
        (HVACMode.FAN_ONLY, False, HVACAction.FAN),
        (HVACMode.AUTO, None, None),
        (HVACMode.AUTO, True, None),
        (HVACMode.AUTO, False, HVACAction.IDLE),
    ],
)
def test_hvac_action(
    mode: HVACMode, running: bool | None, action: HVACAction | None
) -> None:
    """Without compressor data the mode decides, with it idle is told apart."""
    assert gree_hvac_action(mode, running) == action
