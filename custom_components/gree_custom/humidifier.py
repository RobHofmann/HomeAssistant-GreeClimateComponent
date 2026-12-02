"""Gree Dehumidifier Entity for Home Assistant."""

import logging
from typing import Any, override

from homeassistant.components.humidifier import (
    ATTR_HUMIDITY,
    ATTR_MODE,
    HumidifierAction,
    HumidifierDeviceClass,
    HumidifierEntity,
    HumidifierEntityDescription,
    HumidifierEntityFeature,
)
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .aiogree.api import DehumidifierMode, DeviceType
from .aiogree.const import HUM_STEP_P, MAX_HUM_DEHUMIDIFIER_P, MIN_HUM_DEHUMIDIFIER_P
from .const import DOMAIN, GATTR_DEHUMIDIFIER
from .coordinator import GreeConfigEntry, GreeCoordinator
from .entity import GreeEntity, GreeEntityDescription

_LOGGER = logging.getLogger(__name__)


class GreeHumidifierDescription(
    GreeEntityDescription, HumidifierEntityDescription, frozen_or_thawed=True
):
    """Description of a Gree Humidifier entity."""


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up dehumidifiers from a config entry."""

    _LOGGER.debug("Setting up Humidifier Entities")

    entities: list[GreeDehumidifier] = []

    for coordinator in entry.runtime_data.values():
        if coordinator.device.device_type is not DeviceType.DEHUMIDIFIER:
            continue

        _LOGGER.debug(
            "Adding Humidifier Entity for device '%s'",
            coordinator.device.mac_address,
        )

        entities.append(
            GreeDehumidifier(
                GreeHumidifierDescription(
                    key=GATTR_DEHUMIDIFIER,
                    translation_key=GATTR_DEHUMIDIFIER,
                    device_class=HumidifierDeviceClass.DEHUMIDIFIER,
                ),
                coordinator,
                restore_state=coordinator.restore_states,
                check_availability=coordinator.check_availability,
            )
        )

    async_add_entities(entities)


class GreeDehumidifier(GreeEntity, HumidifierEntity, RestoreEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Dehumidifier Entity."""

    entity_description: GreeHumidifierDescription

    _attr_min_humidity = MIN_HUM_DEHUMIDIFIER_P
    _attr_max_humidity = MAX_HUM_DEHUMIDIFIER_P
    _attr_target_humidity_step = HUM_STEP_P

    def __init__(
        self,
        description: GreeHumidifierDescription,
        coordinator: GreeCoordinator,
        restore_state: bool = True,
        check_availability: bool = True,
    ) -> None:
        """Initialize the Gree Dehumidifier entity."""
        super().__init__(description, coordinator, restore_state, check_availability)

        self.entity_description = description
        self._attr_name = None

        self._attr_supported_features = HumidifierEntityFeature.MODES
        self._attr_available_modes = [mode.name for mode in DehumidifierMode]

        _LOGGER.debug(
            "Initialized humidifier: %s (check_availability=%s)",
            self.unique_id,
            self.check_availability,
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return true if the device is on."""
        return self.device.power_mode

    @property
    @override
    def action(self) -> HumidifierAction | None:
        """Return what the device is doing now."""
        return (
            HumidifierAction.DRYING if self.device.power_mode else HumidifierAction.OFF
        )

    @property
    @override
    def mode(self) -> str | None:
        """Return the current mode."""
        mode = self.device.dehumidifier_mode
        return mode.name if mode is not None else None

    @property
    @override
    def target_humidity(self) -> float | None:
        """Return the target humidity."""
        return self.device.target_humidity

    @property
    @override
    def current_humidity(self) -> float | None:
        """Return the current humidity."""
        return self.device.humidity

    @override
    async def async_added_to_hass(self) -> None:
        """When this entity is added to hass."""
        await super().async_added_to_hass()

        if not self.restore_state:
            return

        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return

        _LOGGER.debug("Restoring state for %s:\n%s", self.unique_id, last_state)

        try:
            self.device.set_power_mode(last_state.state == STATE_ON)

            last_mode = last_state.attributes.get(ATTR_MODE)
            if last_mode in DehumidifierMode.__members__:
                self.device.set_dehumidifier_mode(DehumidifierMode[last_mode])

            last_humidity = last_state.attributes.get(ATTR_HUMIDITY)
            if isinstance(last_humidity, (int, float)):
                self.device.set_target_humidity(int(last_humidity))

            await self.coordinator.push_device_status()
        except Exception:
            _LOGGER.exception("Failed to restore the state of %s", self.unique_id)

    async def _async_apply(self) -> None:
        """Send the pending values to the device and refresh."""
        if not self.available:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="entity_unavailable"
            )

        try:
            await self.coordinator.push_device_status()

            self.coordinator.async_update_listeners()
        except Exception as err:
            _LOGGER.exception("Error sending the dehumidifier state")
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="generic"
            ) from err

        finally:
            await self.coordinator.async_request_refresh()

        self.async_write_ha_state()

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on."""
        _LOGGER.debug("turn_on(%s)", self.device.unique_id)
        self.device.set_power_mode(True)
        await self._async_apply()

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        _LOGGER.debug("turn_off(%s)", self.device.unique_id)
        self.device.set_power_mode(False)
        await self._async_apply()

    @override
    async def async_set_humidity(self, humidity: int) -> None:
        """Set the target humidity."""
        _LOGGER.debug("set_humidity(%s, %s)", self.device.unique_id, humidity)
        self.device.set_target_humidity(humidity)
        await self._async_apply()

    @override
    async def async_set_mode(self, mode: str) -> None:
        """Set the mode."""
        _LOGGER.debug("set_mode(%s, %s)", self.device.unique_id, mode)
        self.device.set_dehumidifier_mode(DehumidifierMode[mode])
        await self._async_apply()
