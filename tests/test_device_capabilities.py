"""Tests for `device_capabilities`, the props a device polls and writes.

A device only polls and writes the props that its configured features need
(issue 609). Some units do not answer a command that holds the beeper columns
or StHt (issue 633), so turning a feature off must keep its columns out.

Several props are shared or belong to more than one map in const.py. A wrong
rule here drops a prop that a sensor, the climate entity or a zone needs, and
nothing else would show it.
"""

from custom_components.gree_custom.aiogree.api import GreeProp
from custom_components.gree_custom.const import (
    ATTR_FEATURES_TO_PROP_MAP,
    ATTR_SENSORS_TO_PROP_MAP,
    CONF_DEVICE_OPTIONS,
    CONF_FEATURES,
    DEFAULT_SUPPORTED_FEATURES,
    GATTR_BEEPER,
    GATTR_COMPRESSOR_RUNNING,
    GATTR_FEAT_HUMIDITY,
    GATTR_FEAT_LIGHT,
    GATTR_FEAT_SENSOR_LIGHT,
    GATTR_ZONE,
)
from custom_components.gree_custom.platform_helpers import device_capabilities

# The props a feature can take out of the poll list
FEATURE_ONLY_PROPS: set[GreeProp] = {
    GreeProp.BEEPER,
    GreeProp.BEEPER_NEW,
    GreeProp.FEAT_FRESH_AIR,
    GreeProp.FEAT_XFAN,
    GreeProp.FEAT_SLEEP_MODE,
    GreeProp.FEAT_SLEEP_MODE_TYPE,
    GreeProp.FEAT_SMART_HEAT_8C,
    GreeProp.FEAT_LIGHT,
    GreeProp.FEAT_SENSOR_LIGHT,
    GreeProp.FEAT_HEALTH,
    GreeProp.FEAT_UV_LAMP,
    GreeProp.FEAT_ANTI_DIRECT_BLOW,
    GreeProp.FEAT_ENERGY_SAVING,
    GreeProp.FEATURE_HUMIDITY_CONTROL,
    GreeProp.FEATURE_HUMIDITY_TARGET,
    GreeProp.FEAT_AUXILIARY_HEAT,
}


def capabilities(features: list[str]) -> set[GreeProp]:
    """Return the capabilities of a device with these features turned on."""
    return set(device_capabilities({CONF_DEVICE_OPTIONS: {CONF_FEATURES: features}}))


def test_every_feature_on_keeps_every_prop() -> None:
    """With all features on, nothing is left out."""
    assert capabilities(list(ATTR_FEATURES_TO_PROP_MAP)) == set(GreeProp)


def test_no_feature_on_leaves_out_only_the_feature_props() -> None:
    """With no feature on, exactly the props that only a feature uses are left out."""
    assert set(GreeProp) - capabilities([]) == FEATURE_ONLY_PROPS


def test_power_is_never_left_out() -> None:
    """The zone feature maps to Pow, and only a zone has that feature.

    The flow strips the zone feature from every other device, so Pow must stay.
    """
    assert GreeProp.POWER in capabilities([])
    assert GreeProp.POWER in capabilities(
        [f for f in DEFAULT_SUPPORTED_FEATURES if f != GATTR_ZONE]
    )


def test_compressor_frequency_stays_without_compressor_running() -> None:
    """Compressor Running is opt-in, but the frequency column is a sensor too."""
    assert GATTR_COMPRESSOR_RUNNING not in DEFAULT_SUPPORTED_FEATURES
    assert GreeProp.SENSOR_COMPRESSOR_FREQUENCY in capabilities([])
    assert GreeProp.SENSOR_COMPRESSOR_FREQUENCY in capabilities(
        DEFAULT_SUPPORTED_FEATURES
    )


def test_the_light_column_stays_with_either_light_feature() -> None:
    """Lights and Light Sensor share Lig, so either one keeps it."""
    lights_only = capabilities([GATTR_FEAT_LIGHT])
    assert GreeProp.FEAT_LIGHT in lights_only
    assert GreeProp.FEAT_SENSOR_LIGHT not in lights_only

    sensor_only = capabilities([GATTR_FEAT_SENSOR_LIGHT])
    assert GreeProp.FEAT_LIGHT in sensor_only
    assert GreeProp.FEAT_SENSOR_LIGHT in sensor_only

    assert GreeProp.FEAT_LIGHT not in capabilities([])


def test_sensors_units_and_climate_props_are_never_left_out() -> None:
    """Props that no feature turns off stay, also with no feature on."""
    kept = capabilities([])

    for props in ATTR_SENSORS_TO_PROP_MAP.values():
        assert set(props) <= kept

    assert {
        GreeProp.OP_MODE,
        GreeProp.FAN_SPEED,
        GreeProp.SWING_HORIZONTAL,
        GreeProp.SWING_VERTICAL,
        GreeProp.TARGET_TEMPERATURE_1,
        GreeProp.TARGET_TEMPERATURE_2,
        GreeProp.TARGET_TEMPERATURE_BIT_1,
        GreeProp.TARGET_TEMPERATURE_BIT_2,
        GreeProp.TARGET_TEMPERATURE_HALF_C,
        GreeProp.TARGET_TEMPERATURE_TENTHS_C,
        GreeProp.TARGET_TEMPERATURE_UNIT_1,
        GreeProp.TARGET_TEMPERATURE_UNIT_2,
        GreeProp.FEAT_QUIET_MODE,
        GreeProp.FEAT_TURBO_MODE,
    } <= kept


def test_beeper_off_leaves_out_both_beeper_columns() -> None:
    """Some units do not answer a command with the beeper columns (issue 633)."""
    with_beeper = capabilities(DEFAULT_SUPPORTED_FEATURES)
    assert GreeProp.BEEPER in with_beeper
    assert GreeProp.BEEPER_NEW in with_beeper

    without_beeper = capabilities(
        [f for f in DEFAULT_SUPPORTED_FEATURES if f != GATTR_BEEPER]
    )
    assert GreeProp.BEEPER not in without_beeper
    assert GreeProp.BEEPER_NEW not in without_beeper


def test_humidity_control_keeps_its_target() -> None:
    """Humidity Control writes Dmod and Dwet together."""
    kept = capabilities([GATTR_FEAT_HUMIDITY])

    assert GreeProp.FEATURE_HUMIDITY_CONTROL in kept
    assert GreeProp.FEATURE_HUMIDITY_TARGET in kept


def test_no_features_key_uses_the_default_features() -> None:
    """An entry without a saved features list gets the default features.

    The defaults do not hold Humidity Control or Auxiliary Heat, so a YAML or
    migrated entry does not poll Dmod, Dwet or AssHt.
    """
    default = capabilities(DEFAULT_SUPPORTED_FEATURES)

    assert set(device_capabilities({CONF_DEVICE_OPTIONS: {}})) == default
    assert set(device_capabilities({})) == default

    assert GreeProp.BEEPER in default
    assert GreeProp.FEATURE_HUMIDITY_CONTROL not in default
    assert GreeProp.FEATURE_HUMIDITY_TARGET not in default
    assert GreeProp.FEAT_AUXILIARY_HEAT not in default
