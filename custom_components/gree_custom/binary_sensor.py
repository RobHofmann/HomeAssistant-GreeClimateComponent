"""Gree Binary Sensor Entity for Home Assistant."""

from collections.abc import Callable
import logging
from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .aiogree.api import DeviceType
from .aiogree.device import GreeDevice
from .const import GATTR_COMPRESSOR_RUNNING, GATTR_FAULTS, GATTR_WATER_TANK_FULL
from .coordinator import GreeConfigEntry, GreeCoordinator
from .entity import GreeEntity, GreeEntityDescription
from .platform_helpers import supported_descriptions

_LOGGER = logging.getLogger(__name__)


class GreeBinarySensorDescription(
    GreeEntityDescription, BinarySensorEntityDescription, frozen_or_thawed=True
):
    """Description of a Gree binary sensor."""

    value_func: Callable[[GreeDevice], bool | None]


SENSOR_TYPES: list[GreeBinarySensorDescription] = [
    GreeBinarySensorDescription(
        key=GATTR_FAULTS,
        translation_key=GATTR_FAULTS,
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_func=lambda device: device.has_hvac_error,
        auto_device_support=True,
    ),
    # Created only when the user turns on the opt-in feature Compressor
    # Running and the unit reports the compressor frequency. Some units
    # answer the column with 0 at all times (issue 615). Disabled by default
    # like the other compressor sensors.
    GreeBinarySensorDescription(
        key=GATTR_COMPRESSOR_RUNNING,
        translation_key=GATTR_COMPRESSOR_RUNNING,
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_func=lambda device: device.compressor_running,
    ),
    GreeBinarySensorDescription(
        key=GATTR_WATER_TANK_FULL,
        translation_key=GATTR_WATER_TANK_FULL,
        device_filter=lambda device: device.device_type is DeviceType.DEHUMIDIFIER,
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_func=lambda device: device.water_tank_full,
        auto_device_support=True,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensors from a config entry."""

    _LOGGER.debug("Setting up Binary Sensor Entities")

    entities: list[GreeBinarySensor] = []

    for coordinator in entry.runtime_data.values():
        descriptions = supported_descriptions(
            SENSOR_TYPES,
            coordinator.device,
            coordinator.device_config,
        )

        _LOGGER.debug(
            "Adding Binary Sensor Entities for device '%s': %s",
            coordinator.device.mac_address,
            [d.key for d in descriptions],
        )

        entities.extend(
            [
                GreeBinarySensor(
                    description, coordinator, coordinator.check_availability
                )
                for description in descriptions
            ]
        )

    async_add_entities(entities)


class GreeBinarySensor(GreeEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Defines a Gree Binary Sensor entity."""

    entity_description: GreeBinarySensorDescription

    def __init__(
        self,
        description: GreeBinarySensorDescription,
        coordinator: GreeCoordinator,
        check_availability: bool = True,
    ) -> None:
        """Initialize binary sensor."""
        super().__init__(
            description,
            coordinator,
            restore_state=False,
            check_availability=check_availability,
        )

        self.entity_description = description  # pyright: ignore[reportIncompatibleVariableOverride]
        _LOGGER.debug(
            "Initialized binary sensor: %s (check_availability=%s)",
            self.unique_id,
            self.check_availability,
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the state of the sensor."""
        return self.entity_description.value_func(self.device)
