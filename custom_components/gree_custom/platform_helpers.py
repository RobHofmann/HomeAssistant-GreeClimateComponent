"""Helpers for the Gree integration."""

from collections.abc import Mapping, Sequence
import logging
from typing import Any, TypeVar

from .aiogree.api import GreeProp
from .aiogree.device import GreeDevice
from .const import (
    ATTR_FEATURES_TO_PROP_MAP,
    ATTR_SENSORS_TO_PROP_MAP,
    CONF_DEVICE_OPTIONS,
    CONF_FAN_MODES,
    CONF_FEATURES,
    CONF_HALF_DEGREES,
    CONF_HVAC_MODES,
    CONF_SWING_HORIZONTAL_MODES,
    CONF_SWING_MODES,
    CONF_TO_PROP_FEATURE_MAP,
    DEFAULT_SUPPORTED_FEATURES,
    GATTR_FEAT_AUXILIARY_HEAT,
    GATTR_FEAT_ENERGY_SAVING,
    GATTR_FEAT_HUMIDITY,
    GATTR_FEAT_QUIET_MODE,
    GATTR_FEAT_SLEEP_MODE,
    GATTR_FEAT_SMART_HEAT_8C,
    GATTR_FEAT_TURBO,
    GATTR_FEAT_XFAN,
)
from .entity import GreeEntityDescription

_LOGGER = logging.getLogger(__name__)


T = TypeVar("T", bound=GreeEntityDescription)

# The props each feature needs. Humidity Control also writes the target, Dwet.
_FEATURE_PROPS: dict[str, list[GreeProp]] = {
    **ATTR_FEATURES_TO_PROP_MAP,
    GATTR_FEAT_HUMIDITY: [
        *ATTR_FEATURES_TO_PROP_MAP[GATTR_FEAT_HUMIDITY],
        GreeProp.FEATURE_HUMIDITY_TARGET,
    ],
}

# Props that stay polled whatever the features. Every unit has Pow, and the
# zone feature only decides on the switch of a zone. The sensors are shown on
# what the device answers, also when a feature shares the column, such as the
# compressor frequency.
_NEVER_GATED_PROPS: frozenset[GreeProp] = frozenset(
    {GreeProp.POWER}
    | {prop for props in ATTR_SENSORS_TO_PROP_MAP.values() for prop in props}
)

_GATED_PROPS: frozenset[GreeProp] = (
    frozenset(prop for props in _FEATURE_PROPS.values() for prop in props)
    - _NEVER_GATED_PROPS
)

# The target temperature props that only the climate entity writes. StTem and
# StFahFlg stay: a zone has no climate entity and uses them for its own target.
_TARGET_TEMPERATURE_PROPS: frozenset[GreeProp] = frozenset(
    {
        GreeProp.TARGET_TEMPERATURE_1,
        GreeProp.TARGET_TEMPERATURE_BIT_1,
        GreeProp.TARGET_TEMPERATURE_HALF_C,
        GreeProp.TARGET_TEMPERATURE_TENTHS_C,
    }
)

# Features that read the operation mode. Sleep, Smart Heat 8C, Energy Saving
# and Humidity Control refuse to turn on in the wrong mode, Humidity Control and
# Auxiliary Heat are only available in some modes, and Auto X-Fan acts in Cool.
_FEATURES_THAT_READ_THE_MODE: frozenset[str] = frozenset(
    {
        GATTR_FEAT_HUMIDITY,
        GATTR_FEAT_AUXILIARY_HEAT,
        GATTR_FEAT_XFAN,
        GATTR_FEAT_SLEEP_MODE,
        GATTR_FEAT_SMART_HEAT_8C,
        GATTR_FEAT_ENERGY_SAVING,
    }
)


def supported_descriptions(
    descriptions: Sequence[T],
    device: GreeDevice,
    device_config: dict[str, Any] | None = None,
) -> list[T]:
    """Return the supported feature descriptions for a device.

    Args:
        descriptions: `GreeEntityDescription` list of entity descriptions.
        device: The device to check for property support,
        device_config: Device configuration. If omitted, all ``descriptions`` are used.

    """
    configured_features: list[str] | None = (
        device_config.get(CONF_DEVICE_OPTIONS, {}).get(
            CONF_FEATURES, DEFAULT_SUPPORTED_FEATURES
        )
        if device_config is not None
        else None
    )

    supported: list[T] = []

    for description in descriptions:
        feature = entity_feature_key(description)

        if not description.device_filter(device):
            continue

        if (
            configured_features is not None
            and not description.auto_device_support
            and feature not in configured_features
        ):
            continue

        props: list[GreeProp] = CONF_TO_PROP_FEATURE_MAP.get(feature, [])
        if props and any(device.supports_property(p) for p in props):
            supported.append(description)

    return supported


def entity_feature_key(entity_description: GreeEntityDescription) -> str:
    """Return the correct feature key for an entity description."""
    # This is needed because the description dataclasses don't allow methods/properties
    return entity_description.feature_key_override or entity_description.key


def device_capabilities(device_config: Mapping[str, Any]) -> list[GreeProp]:
    """Return the props a device polls and writes, from its configured features.

    That is every prop, except the props of a feature the user did not turn
    on, and the props of a climate option that the user left empty. A prop
    that two features share is kept when either one is on.
    """
    options: Mapping[str, Any] = device_config.get(CONF_DEVICE_OPTIONS, {})
    configured_features: list[str] = options.get(
        CONF_FEATURES, DEFAULT_SUPPORTED_FEATURES
    )

    wanted = {
        prop
        for feature in configured_features
        for prop in _FEATURE_PROPS.get(feature, [])
    }

    left_out = _climate_option_props_left_out(options, configured_features)

    return [
        prop
        for prop in GreeProp
        if (prop not in _GATED_PROPS or prop in wanted) and prop not in left_out
    ]


def _climate_option_props_left_out(
    options: Mapping[str, Any], configured_features: list[str]
) -> set[GreeProp]:
    """Return the props of the climate options that the user left empty.

    An option that is not set keeps its props: the climate entity then uses
    its default list, which is never empty.
    """
    left_out: set[GreeProp] = set()

    # Without HVAC modes there is no climate entity, so nothing sets the mode
    # or the target temperature. Some features still read the mode, to know
    # when they are available or when to act.
    if CONF_HVAC_MODES in options and not options[CONF_HVAC_MODES]:
        left_out |= _TARGET_TEMPERATURE_PROPS
        if not set(configured_features) & _FEATURES_THAT_READ_THE_MODE:
            left_out.add(GreeProp.OP_MODE)

    if CONF_FAN_MODES in options:
        fan_modes: list[str] = options[CONF_FAN_MODES]
        if not fan_modes:
            left_out.add(GreeProp.FAN_SPEED)
        if GATTR_FEAT_QUIET_MODE not in fan_modes:
            left_out.add(GreeProp.FEAT_QUIET_MODE)
        if GATTR_FEAT_TURBO not in fan_modes:
            left_out.add(GreeProp.FEAT_TURBO_MODE)

    # Add0.5 and Add0.1 only carry half degrees Celsius. TemRec stays: it is
    # also the bit for whole degrees Fahrenheit. Without the key a zone uses
    # half degrees by default, and the device type is not known here.
    if CONF_HALF_DEGREES in options and not options[CONF_HALF_DEGREES]:
        left_out |= {
            GreeProp.TARGET_TEMPERATURE_HALF_C,
            GreeProp.TARGET_TEMPERATURE_TENTHS_C,
        }

    if CONF_SWING_MODES in options and not options[CONF_SWING_MODES]:
        left_out.add(GreeProp.SWING_VERTICAL)

    if (
        CONF_SWING_HORIZONTAL_MODES in options
        and not options[CONF_SWING_HORIZONTAL_MODES]
    ):
        left_out.add(GreeProp.SWING_HORIZONTAL)

    return left_out
