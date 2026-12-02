"""Support for Gree select entities (e.g., external temperature sensor selection)."""

from collections.abc import Callable
import logging
from typing import override

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .aiogree.api import (
    AuxiliaryHeatMode,
    DeviceType,
    HumidityControlMode,
    OperationMode,
    TemperatureUnits,
)
from .aiogree.device import GreeDevice
from .aiogree.errors import (
    GreeContinuousDryUnavailable,
    GreeHumidityControlUnavailable,
    GreeSmartDryUnavailable,
)
from .const import (
    DOMAIN,
    GATTR_FEAT_AUXILIARY_HEAT,
    GATTR_FEAT_HUMIDITY,
    GATTR_TEMP_UNITS,
)
from .coordinator import GreeConfigEntry, GreeCoordinator
from .entity import GreeEntity, GreeEntityDescription
from .platform_helpers import supported_descriptions

_LOGGER = logging.getLogger(__name__)


class GreeSelectDescription(
    GreeEntityDescription, SelectEntityDescription, frozen_or_thawed=True
):
    """Description of a Gree switch."""

    options_func: Callable[[GreeDevice], list[str]] | None = None
    value_func: Callable[[GreeDevice], str | None]
    set_func: Callable[[GreeDevice, str], None]
    updates_device: bool = True


def _humidity_control_options(device: GreeDevice) -> list[str]:
    """Return the Humidity Control modes of the current operation mode.

    Smart only works in Cool and Continuous only in Dry. In the other modes
    the select is unavailable, so it keeps every mode and its state stays valid.
    """
    hidden: HumidityControlMode | None
    match device.operation_mode:
        case OperationMode.cool:
            hidden = HumidityControlMode.continuous_dry
        case OperationMode.dry:
            hidden = HumidityControlMode.smart_dry
        case _:
            hidden = None

    return [member.name for member in HumidityControlMode if member is not hidden]


def _set_humidity_control_mode(device: GreeDevice, mode: str) -> None:
    try:
        device.set_feature_humidity_control(HumidityControlMode[mode])

    except GreeHumidityControlUnavailable as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="humidity_mode_unavailable"
        ) from err

    except GreeSmartDryUnavailable as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="smart_dry_unavailable"
        ) from err

    except GreeContinuousDryUnavailable as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="continuous_dry_unavailable"
        ) from err


SELECT_TYPES: list[GreeSelectDescription] = [
    GreeSelectDescription(
        auto_device_support=True,
        key=GATTR_TEMP_UNITS,
        translation_key=GATTR_TEMP_UNITS,
        # Every sub-unit of a zone controller answers TemUnit, but they share
        # one unit, set on the ducted unit. So the zones get no select.
        # A unit without a bit column is Celsius only.
        device_filter=lambda device: (
            device.device_type is not DeviceType.ZONE
            and device.supports_temperature_unit_change
        ),
        entity_category=EntityCategory.CONFIG,
        options=[f"º{member.name}" for member in TemperatureUnits],
        value_func=lambda device: f"º{device.target_temperature_unit.name}",
        set_func=lambda device, value: device.set_target_temperature_unit(
            TemperatureUnits[value.replace("º", "")]
        ),
        updates_device=True,
    ),
    GreeSelectDescription(
        key=GATTR_FEAT_HUMIDITY,
        translation_key=GATTR_FEAT_HUMIDITY,
        options=[member.name for member in HumidityControlMode],
        options_func=_humidity_control_options,
        value_func=lambda device: device.feature_humidity_control.name,
        set_func=_set_humidity_control_mode,
        additional_available_func=lambda device: (
            device.operation_mode in (OperationMode.cool, OperationMode.dry)
        ),
        updates_device=True,
    ),
    GreeSelectDescription(
        key=GATTR_FEAT_AUXILIARY_HEAT,
        translation_key=GATTR_FEAT_AUXILIARY_HEAT,
        options=[member.name for member in AuxiliaryHeatMode],
        value_func=lambda device: (
            mode.name if (mode := device.feature_auxiliary_heat) is not None else None
        ),
        set_func=lambda device, value: device.set_feature_auxiliary_heat(
            AuxiliaryHeatMode[value]
        ),
        additional_available_func=lambda device: (
            device.operation_mode in (OperationMode.heat, OperationMode.auto)
        ),
        updates_device=True,
    ),
]


def restores_state(description: GreeSelectDescription, restore_states: bool) -> bool:
    """Return whether a select sends its last state to the device at start.

    Humidity Control and Auxiliary Heat are functions of the unit, so they
    follow the Restore Entities option like the switches. The temperature unit
    is a setting of the unit itself and is never restored.
    """
    return restore_states and description.key != GATTR_TEMP_UNITS


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switches from a config entry."""

    _LOGGER.debug("Setting up Select Entities")

    entities: list[GreeSelect] = []

    for coordinator in entry.runtime_data.values():
        descriptions = supported_descriptions(
            SELECT_TYPES,
            coordinator.device,
            coordinator.device_config,
        )

        _LOGGER.debug(
            "Adding Select Entities for device '%s': %s",
            coordinator.device.mac_address,
            [d.key for d in descriptions],
        )

        entities.extend(
            GreeSelect(
                description,
                coordinator,
                restores_state(description, coordinator.restore_states),
                coordinator.check_availability,
            )
            for description in descriptions
        )

    async_add_entities(entities)


class GreeSelect(GreeEntity, SelectEntity, RestoreEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """A Gree select entity."""

    entity_description: GreeSelectDescription

    def __init__(
        self,
        description: GreeSelectDescription,
        coordinator: GreeCoordinator,
        restore_state: bool = True,
        check_availability: bool = True,
    ) -> None:
        """Initialize select."""
        super().__init__(description, coordinator, restore_state, check_availability)

        self.entity_description = description  # pyright: ignore[reportIncompatibleVariableOverride]

        self._attr_current_option = self.entity_description.value_func(self.device)
        _LOGGER.debug(
            "Initialized select: %s (check_availability=%s) Options: %s",
            self.unique_id,
            self.check_availability,
            self.options,
        )

    @property
    @override
    def options(self) -> list[str]:
        """Return the options, worked out from the device at each read.

        A property and not _attr_options, because the options of Humidity
        Control follow the operation mode. This keeps them in step with
        current_option, also when the climate entity changes the mode.
        """
        if self.entity_description.options_func:
            return self.entity_description.options_func(self.device)

        return self.entity_description.options or ["None"]

    @property
    @override
    def current_option(self) -> str | None:
        """Return the selected entity option to represent the entity state."""
        return self.entity_description.value_func(self.device)

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        _LOGGER.debug(
            "async_select_option(%s, %s, %s -> %s)",
            self.device.unique_id,
            self.entity_description.key,
            self.current_option,
            option,
        )

        try:
            self.entity_description.set_func(self.device, option)

            if self.entity_description.updates_device:
                await self.coordinator.push_device_status()

            # notify coordinator listeners of state change so that dependent entities are updated immediately
            self.coordinator.async_update_listeners()

            await self.coordinator.async_request_refresh()
        except HomeAssistantError:
            # Already says what went wrong, such as a mode that is not allowed.
            raise
        except Exception as err:
            _LOGGER.debug(
                "Error in async_select_option(%s, %s, %s -> %s)",
                self.device.unique_id,
                self.entity_description.key,
                self.current_option,
                option,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="generic"
            ) from err

        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added."""
        await super().async_added_to_hass()

        # Restore last HA state to device if applicable
        if self.restore_state:
            last_state = await self.async_get_last_state()
            if last_state is not None:
                _LOGGER.debug(
                    "Restoring state for %s: %s", self.unique_id, last_state.state
                )
                if last_state.state not in ("unknown", "unavailable"):
                    try:
                        self.entity_description.set_func(self.device, last_state.state)

                        if self.entity_description.updates_device:
                            await self.coordinator.push_device_status()

                        self._attr_current_option = last_state.state
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.error(
                            "Failed to restore state for %s: %s",
                            self.entity_id,
                            repr(err),
                        )
