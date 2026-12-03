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
    CONF_FEATURES,
    CONF_TO_PROP_FEATURE_MAP,
    DEFAULT_SUPPORTED_FEATURES,
    GATTR_FEAT_HUMIDITY,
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
    on. A prop that two features share is kept when either one is on.
    """
    configured_features: list[str] = device_config.get(CONF_DEVICE_OPTIONS, {}).get(
        CONF_FEATURES, DEFAULT_SUPPORTED_FEATURES
    )

    wanted = {
        prop
        for feature in configured_features
        for prop in _FEATURE_PROPS.get(feature, [])
    }

    return [prop for prop in GreeProp if prop not in _GATED_PROPS or prop in wanted]
