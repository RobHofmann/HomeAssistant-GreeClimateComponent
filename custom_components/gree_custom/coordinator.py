"""Data update coordinator for Gree integration."""

from datetime import datetime, timedelta
import logging
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .aiogree.api import OperationMode
from .aiogree.device import GreeDevice
from .aiogree.errors import GreeBindingError, GreeConnectionError
from .const import (
    CONF_DEVICE_OPTIONS,
    CONF_FEATURES,
    DEFAULT_SUPPORTED_FEATURES,
    DOMAIN,
    GATTR_COMPRESSOR_RUNNING,
    UNITS_GREE_TO_HA,
)
from .helpers import try_find_new_ip
from .setpoint_memory import SetpointMemory

_LOGGER = logging.getLogger(__name__)

# Seconds between a command and one extra poll, when the device did not confirm
# the command on the read right after it. A VRF gateway needs a moment to pass
# a command on to the indoor unit and to update its cached state.
FOLLOW_UP_REFRESH_DELAY = 2.0

# The repair issue for a unit with the feature Compressor Running whose
# frequency stays 0 (issue 615). The unit must cool or heat for this long,
# with the room at least COMPRESSOR_CHECK_DELTA_C away from the target, and
# without a frequency above 0 since the start. Near the target, a working
# compressor can rest for an hour, so that time does not count.
ISSUE_COMPRESSOR_FREQUENCY_ZERO = "compressor_frequency_zero"
COMPRESSOR_CHECK_TIME = timedelta(minutes=60)
COMPRESSOR_CHECK_DELTA_C = 2.0

# Home Assistant config entry where the runtime data are Gree coordinators keyed by normalized MAC addresses ("xxxxxxxxxxxx").
type GreeConfigEntry = ConfigEntry[dict[str, GreeCoordinator]]


class GreeCoordinator(DataUpdateCoordinator[None]):
    """Gree device coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: GreeConfigEntry,
        scan_interval: int,
        check_availability: bool,
        restore_states: bool,
        device_config: dict[str, Any],
        device: GreeDevice,
    ) -> None:
        """Initialize the coordinator for a Gree device."""
        super().__init__(
            hass,
            _LOGGER,
            name="Gree Coordinator " + device.unique_id,
            config_entry=config_entry,
            update_interval=timedelta(seconds=scan_interval),
            always_update=True,
            setup_method=self._setup,
            update_method=self._update_data,
        )

        self.check_availability: bool = check_availability
        self.restore_states: bool = restore_states
        self.device_config: dict[str, Any] = device_config
        self.device: GreeDevice = device
        self._feature_auto_xfan: bool = False
        self._feature_auto_light: bool = False
        self._unsub_follow_up_refresh: CALLBACK_TYPE | None = None
        self._is_shut_down: bool = False
        # The memory of the target temperatures per mode, on a unit with the
        # setpoint_memory option. The ducted unit of a zone controller shares
        # its memory with its zones, which learn into it.
        self.setpoint_memory: SetpointMemory | None = None
        self.zone_coordinators: list[GreeCoordinator] = []
        # The opt-in feature Compressor Running, see compressor_running.
        self.compressor_feature: bool = GATTR_COMPRESSOR_RUNNING in device_config.get(
            CONF_DEVICE_OPTIONS, {}
        ).get(CONF_FEATURES, DEFAULT_SUPPORTED_FEATURES)
        # Since when the compressor should run, see _compressor_should_run,
        # while its frequency was never above 0. None when that is not the
        # case.
        self._compressor_check_since: datetime | None = None
        self._compressor_issue_open: bool = False

    async def _setup(self) -> None:
        """Bind to the device before the first coordinator refresh.

        This is called automatically by
        `coordinator.async_config_entry_first_refresh()` and performs
        one-time initialization required before regular updates begin.
        """
        self.device.api_client.add_status_listener(self._device_pushed_status)
        # await self.device.bind()
        # We shouldn't arrive here without a bind successfully performed elsewhere

        # A frequency above 0 is only known since this start, so an issue of
        # an earlier start, or of a feature that is now off, must be proved
        # again.
        ir.async_delete_issue(self.hass, DOMAIN, self._compressor_issue_id)

    def _device_pushed_status(self, status: dict[str, str]) -> None:
        _LOGGER.debug("[%s] Got data pushed from the device", self.device.unique_id)
        self.async_update_listeners()

    @override
    async def async_shutdown(self) -> None:
        """Clean up the coordinator and Gree device resources.

        Entry unload calls this before it closes the transports, and Home
        Assistant calls it again from the entry's unload callbacks. Only the
        first call does the work.
        """
        if self._is_shut_down:
            return
        self._is_shut_down = True

        self._cancel_follow_up_refresh()
        self.device.api_client.remove_status_listener(self._device_pushed_status)

        try:
            await self.device.unbind_device()
        finally:
            await super().async_shutdown()

    async def _update_data(self) -> None:
        """Update the device with he latest state.

        If communication fails due to a connection error, the coordinator
        attempts to discover the device's new IP address and retries the
        request once before reporting the update as failed.
        """
        try:
            await self.device.fetch_device_status()

        except GreeConnectionError as err:
            if not self.config_entry or not await try_find_new_ip(
                self.hass, self.device, self.config_entry
            ):
                raise UpdateFailed("Error getting state from device") from err

            # retry once after IP recovery
            try:
                await self.device.fetch_device_status()
            except Exception as err_inner:
                raise UpdateFailed("Error getting state from device") from err_inner

        except GreeBindingError as err:
            _LOGGER.exception("Failed to initiate Gree device")
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="device_bind_failed",
                translation_placeholders={"mac": self.device.mac_address},
            ) from err

        except Exception as err:
            _LOGGER.exception("Error getting state from device")
            raise UpdateFailed("Error getting state from device") from err

        # Here and only here: each call is then one new read of the device.
        if self.setpoint_memory is not None:
            self.setpoint_memory.learn(self.device)

        self._check_compressor_frequency()

    @property
    def compressor_running(self) -> bool | None:
        """Return True while the compressor runs, None when that is not known.

        Not known when the user did not turn on the feature Compressor
        Running: some units answer the frequency with 0 at all times (issue
        615). The HVAC action then follows the HVAC mode.
        """
        if not self.compressor_feature:
            return None
        return self.device.compressor_running

    @property
    def _compressor_issue_id(self) -> str:
        entry_id = self.config_entry.entry_id if self.config_entry else ""
        return f"{ISSUE_COMPRESSOR_FREQUENCY_ZERO}_{entry_id}_{self.device.mac_address}"

    def _check_compressor_frequency(self) -> None:
        """Tell the user when the feature Compressor Running looks wrong.

        When the compressor should run for COMPRESSOR_CHECK_TIME in a row,
        and its frequency was never above 0 since the start, the unit most
        likely does not report it. A repair issue then asks the user to turn
        the feature off. A frequency above 0 removes the issue.
        """
        if not self.compressor_feature or not self.device.has_compressor_data:
            return

        if self.device.compressor_frequency_seen:
            self._compressor_check_since = None
            if self._compressor_issue_open:
                self._compressor_issue_open = False
                ir.async_delete_issue(self.hass, DOMAIN, self._compressor_issue_id)
            return

        if not self._compressor_should_run():
            self._compressor_check_since = None
            return

        now = dt_util.utcnow()
        if self._compressor_check_since is None:
            self._compressor_check_since = now
            return

        if (
            not self._compressor_issue_open
            and now - self._compressor_check_since >= COMPRESSOR_CHECK_TIME
        ):
            self._compressor_issue_open = True
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._compressor_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_COMPRESSOR_FREQUENCY_ZERO,
                translation_placeholders={
                    "device": self.device_config.get(CONF_DEVICE_OPTIONS, {}).get(
                        CONF_NAME, self.device.mac_address
                    ),
                    "minutes": str(int(COMPRESSOR_CHECK_TIME.total_seconds() // 60)),
                    "delta": f"{COMPRESSOR_CHECK_DELTA_C:g}",
                },
            )

    def _compressor_should_run(self) -> bool:
        """Return True when the compressor of a working unit cannot rest.

        In Cool the room is at least COMPRESSOR_CHECK_DELTA_C above the
        target, in Heat at least that much below it. Other modes have no
        clear need for the compressor. Without a room or target temperature
        this is never True: no warning is better than a false one.
        """
        device = self.device
        if not device.power_mode:
            return False

        room_c = device.indoors_temperature_c
        target = device.target_temperature
        if room_c is None or target is None:
            return False

        target_c = TemperatureConverter.convert(
            target,
            UNITS_GREE_TO_HA[device.target_temperature_unit],
            UnitOfTemperature.CELSIUS,
        )
        if device.operation_mode == OperationMode.cool:
            return room_c - target_c >= COMPRESSOR_CHECK_DELTA_C
        if device.operation_mode == OperationMode.heat:
            return target_c - room_c >= COMPRESSOR_CHECK_DELTA_C
        return False

    async def push_device_status(self) -> None:
        """Push the current transient state to the device.

        If communication fails because the device IP has changed, attempt
        to rediscover the device and retry the request once.
        """
        try:
            await self.device.push_device_status()
        except GreeConnectionError:
            if not self.config_entry or not await try_find_new_ip(
                self.hass, self.device, self.config_entry
            ):
                raise  # propagate original error if recovery fails

            # retry once after recovering IP. The failed push dropped its
            # values from pending, so put them back first.
            self.device.requeue_failed_values()
            await self.device.push_device_status()

        self._schedule_follow_up_refresh()

    def _schedule_follow_up_refresh(self) -> None:
        """Poll again shortly after a command the device did not confirm yet.

        The read right after a command can still show the old state on a VRF
        gateway. The sent values are held meanwhile, see `DeviceState.hold()`.
        This extra poll lets the device confirm them within a few seconds
        instead of at the next scan interval. A standalone unit confirms on
        the first read, so it never gets this extra poll.

        `async_refresh()` is used instead of `async_request_refresh()`,
        because the request debouncer would push a second request within its
        cooldown back to 10 seconds.
        """
        if self._unsub_follow_up_refresh is not None:
            return

        if not self.device.has_held_values:
            return

        self._unsub_follow_up_refresh = async_call_later(
            self.hass, FOLLOW_UP_REFRESH_DELAY, self._async_follow_up_refresh
        )

    async def _async_follow_up_refresh(self, _now: datetime) -> None:
        """Run the follow-up poll, and plan the next one while values are held.

        The polls repeat until the device confirms the sent values or their
        hold ends. The poll after the hold ends shows what the device really
        reports, so a rejected command is not shown until the next scan
        interval.
        """
        self._unsub_follow_up_refresh = None
        await self.async_refresh()
        self._schedule_follow_up_refresh()

    def _cancel_follow_up_refresh(self) -> None:
        """Cancel a follow-up poll that has not run yet."""
        if self._unsub_follow_up_refresh is not None:
            self._unsub_follow_up_refresh()
            self._unsub_follow_up_refresh = None

    def get_coordinator_diagnostics(self) -> dict[str, Any]:
        """Return diagnostic information for the coordinator.

        Includes device diagnostics along with coordinator-specific
        configuration and feature flags.
        """
        data = self.device.gather_diagnostics()
        data["coordinator_props"] = {
            "auto_light": self.feature_auto_light,
            "auto_xfan": self.feature_auto_xfan,
        }

        return data

    @property
    def feature_auto_light(self) -> bool:
        """Returns the state of the Auto Display Light Feature."""
        return self._feature_auto_light

    def set_feature_auto_light(self, value: bool) -> None:
        """Set the state of the Auto Display Light Feature."""
        self._feature_auto_light = value

        # Only drive the device display light when Auto Display Light is on.
        # Turning it off, or restoring False on startup, leaves the unit's
        # display light as it is.
        if not value:
            return

        desired_light = self.device.power_mode
        if self.device.feature_light != desired_light:
            self.device.set_feature_light(desired_light)
            self.hass.async_create_task(self._push_status_and_refresh())

    @property
    def feature_auto_xfan(self) -> bool:
        """Returns the state of the Auto X-Fan Feature."""
        return self._feature_auto_xfan

    def set_feature_auto_xfan(self, value: bool) -> None:
        """Set the state of the Auto X-Fan Feature."""
        self._feature_auto_xfan = value

        # Only drive X-Fan when Auto X-Fan is on. Turning it off, or restoring
        # False on startup, leaves the unit's X-Fan as it is.
        if not value:
            return

        if (
            self.device.operation_mode == OperationMode.cool
            and not self.device.feature_x_fan
        ):
            self.device.set_feature_xfan(True)
            self.hass.async_create_task(self._push_status_and_refresh())

    async def _push_status_and_refresh(self) -> None:
        await self.push_device_status()
        await self.async_request_refresh()
