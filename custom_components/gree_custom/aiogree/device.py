"""Contains the API to interface with the Gree device."""

from collections.abc import Mapping
import logging
import math
from typing import Any

from aiomqtt import MqttError
from packaging.version import Version

from .api import (
    QUIET_ON,
    QUIET_ON_FALLBACK,
    TARGET_TEMPERATURE_OFFSETS,
    ZONE_CONTROLLER_AC_UNIT_SUFFIX,
    ZONE_CONTROLLER_FAN_TURBO,
    ZONE_CONTROLLER_MODES,
    ZONE_CONTROLLER_MODES_TO_RAW,
    ZONE_CONTROLLER_NAME_PREFIX,
    ZONE_CONTROLLER_TYPES,
    AuxiliaryHeatMode,
    DeviceType,
    EncryptionVersion,
    FanSpeed,
    GreeProp,
    HorizontalSwingMode,
    HumidityControlMode,
    InfoProp,
    OperationMode,
    SleepMode,
    StatusResult,
    TemperatureUnits,
    VerticalSwingMode,
    extract_fw_version,
)
from .cloud_api import FirmwareInfoResponse, GreeRegion, gree_get_latest_firmware_info
from .const import (
    DEFAULT_DEVICE_USERID,
    MAX_HUM_COOL_P,
    MAX_HUM_DRY_P,
    MIN_HUM_COOL_P,
    MIN_HUM_DRY_P,
)
from .device_api_client import DeviceApiClient
from .device_state import DeviceState
from .errors import (
    GreeBindingError,
    GreeConnectionError,
    GreeContinuousDryUnavailable,
    GreeEnergySavingUnavailable,
    GreeError,
    GreeHumidityControlTargetUnavailable,
    GreeHumidityControlUnavailable,
    GreeProtocolError,
    GreeSleepUnavailable,
    GreeSmartDryUnavailable,
    GreeSmartHeatUnavailable,
    GreeTurboUnavailable,
)
from .helpers import (
    TempOffsetResolver,
    gree_get_target_humidity_p,
    gree_get_target_humidity_prop_from_p,
    gree_get_target_temp_props_from_c,
    gree_get_target_temp_props_from_f,
    gree_get_target_temperature_c,
    gree_get_target_temperature_f,
    redact_str,
)
from .transport import GreeBaseTransport
from .transport_mqtt import GreeMqttTransport
from .transport_udp import GreeUdpTransport

_LOGGER = logging.getLogger(__name__)

# The outdoor, compressor and coil temperatures. Like the room sensor, they
# may carry an offset of 40, which is detected from the values seen
# (TempOffsetResolver). The window is the plausible range in Celsius for each
# sensor. It is wider than the room window, because the outdoor air, a coil and
# the compressor go far below or above the room. A wide window leaves many
# values undecided, for example 48 is 48 or 8 degrees. While undecided, these
# sensors follow the room sensor: a unit whose room sensor has the offset most
# likely has it here too. When the room sensor is undecided as well, the offset
# is assumed. The room sensor itself assumes no offset while undecided, because
# some units send TemSen without it (issue 246). See docs/protocol.md.
TELEMETRY_TEMPERATURE_WINDOWS_C: dict[GreeProp, tuple[float, float]] = {
    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE: (-30.0, 120.0),
    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE: (-10.0, 70.0),
    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE: (-35.0, 70.0),
}

# The outdoor air. The resolver keeps the lowest and highest value until the
# next start, so one value outside the window decides for good. The window is
# wide, so that only a value that cannot be real decides. -40 is the lowest
# value that the offset can carry (raw 0), so a raw 0 stays undecided. 60
# covers a sensor in full sun on a hot day. The offset is then only decided by
# a raw value above 62 (above 22 degrees on a unit with the offset), and "no
# offset" only by a raw value below -2.
OUTDOOR_TEMPERATURE_WINDOW_C: tuple[float, float] = (-40.0, 60.0)


class GreeDevice:
    """Representation of a Gree device."""

    def __init__(
        self,
        name: str,
        mac_addr: str,
        preferred_encryption_key: str | None = None,
        user_id: int = DEFAULT_DEVICE_USERID,
        capabilities: list[GreeProp] | None = None,
    ) -> None:
        """Initialize the Gree device."""

        _LOGGER.info(
            "[%s] Initializing the GREE Device API",
            mac_addr,
        )

        self._name: str = name

        self._mac_addr = mac_addr

        self._preferred_encryption_key: str | None = preferred_encryption_key

        self._capabilities: list[GreeProp] = capabilities or list(GreeProp)

        self._temp_processor_indoors: TempOffsetResolver | None = None
        self._temp_processor_outdoors: TempOffsetResolver | None = None
        # One resolver per telemetry temperature, because each keeps its own
        # lowest and highest value.
        self._temp_processors_telemetry: dict[GreeProp, TempOffsetResolver] = {
            prop: TempOffsetResolver(
                indoor_min=low, indoor_max=high, assume_offset=True
            )
            for prop, (low, high) in TELEMETRY_TEMPERATURE_WINDOWS_C.items()
        }
        self._beeper = False

        # The value that turns Quiet on, and whether QUIET_ON_FALLBACK was
        # tried. Kept in memory only, so each start tries again (issue 633).
        # See _quiet_fallback_applies.
        self._quiet_on_value: int = QUIET_ON
        self._quiet_fallback_tried: bool = False

        # The values of the last push that failed, for requeue_failed_values.
        self._failed_values: dict[GreeProp, int] = {}

        self._firmware_version: str | None = None
        self._firmware_code: str | None = None
        self._firmware_protocol_version: str = ""

        self._device_type: DeviceType = DeviceType.AC_UNIT

        # The column of each group that the device answers, see
        # _remove_unsupported_props. None until the first bind, or when the
        # device answers none of them.
        self._indoor_temp_sensor_prop: GreeProp | None = None
        self._outdoor_temp_sensor_prop: GreeProp | None = None
        self._humidity_sensor_prop: GreeProp | None = None
        self._target_temp_prop: GreeProp | None = None
        self._target_temp_bit_prop: GreeProp | None = None
        self._temp_unit_prop: GreeProp | None = None

        # True once the compressor frequency was above 0, see
        # compressor_running. Some units always answer 0 (issue 615).
        self._compressor_frequency_seen: bool = False

        # The user option "Use half-degrees °C". None when the user made no
        # choice: see default_half_degrees.
        self._half_degrees: bool | None = None

        # The last raw Dwet seen in target_dry, per operation mode. See
        # _remember_humidity_target.
        self._humidity_targets: dict[OperationMode, int] = {}

        self._state = DeviceState(
            device_id=self.unique_id, capabilities=self._capabilities
        )

        self._api = DeviceApiClient(
            mac=self._mac_addr,
            userid=user_id,
        )

    async def bind_with_transport(
        self,
        preferred_local_version: EncryptionVersion | None = None,
        local_controller_mac: str | None = None,
        local_transport: GreeUdpTransport | None = None,
        mqtt_controller_mac: str | None = None,
        mqtt_transport: GreeMqttTransport | None = None,
    ) -> None:
        """Bind the device to a new transport. It will try local transport first and then MQTT."""
        await self._api.unbind()

        if not local_transport and not mqtt_transport:
            raise GreeBindingError(
                f"No transport provided for {self._mac_addr} to bind with"
            )

        attempts: list[tuple[GreeBaseTransport, str, EncryptionVersion | None]] = []

        if local_transport:
            if not local_controller_mac:
                _LOGGER.error("No controller MAC provided for local transport")
            else:
                attempts.append(
                    (local_transport, local_controller_mac, preferred_local_version)
                )

        if mqtt_transport:
            if not mqtt_controller_mac:
                _LOGGER.error("No controller MAC provided for MQTT transport")
            else:
                attempts.append(
                    (mqtt_transport, mqtt_controller_mac, EncryptionVersion.V1)
                )

        error: Exception = GreeBindingError(
            f"Could not perform binding with {self._mac_addr} with any transport"
        )

        for transport, mac_controller, version in attempts:
            await self._api.set_transport(transport)
            try:
                await self._api.bind(
                    controller_mac=mac_controller,
                    preferred_version=version,
                    preferred_key=self._preferred_encryption_key,
                )

            except GreeError as err:
                error = err
                await self._api.unbind()
                _LOGGER.warning(
                    "[%s] Failed binding via %s",
                    self.unique_id,
                    transport,
                    exc_info=True,
                )
            except MqttError as err:
                error = err
                await self._api.unbind()
                _LOGGER.warning(
                    "[%s] Failed binding via %s",
                    self.unique_id,
                    transport,
                    exc_info=True,
                )
            else:
                self._api.add_status_listener(self._device_pushed_status)

                # Fetch initial information after sucessful bind
                await self.fetch_device_info()
                self._detect_device_type()
                await self._fetch_bind_status()
                self._remove_unsupported_props()
                return

        raise error

    def _device_pushed_status(self, status: dict[str, str]) -> None:
        _LOGGER.debug("[%s] Got data pushed from the device", self.unique_id)
        self._process_new_state(status)

    def _process_new_state(self, status: dict[str, str]) -> None:
        """Take a polled or pushed status, and note a frequency above 0."""
        self._state.process_new_state(status)
        # compressor_frequency is None when the unit does not send the column,
        # so a unit without it does not log a missing value on every poll.
        if (self.compressor_frequency or 0) > 0:
            self._compressor_frequency_seen = True

        self._learn_humidity_target(status)

    def _detect_device_type(self) -> None:
        """Find out what kind of device this is.

        A unit that is not a sub-unit is a standalone unit. A sub-unit of a
        zone controller answers the info request with the name of the zone
        controller, and its MAC suffix tells the ducted unit from the zones.
        Every other sub-unit is a VRF indoor unit.

        The columns a device uses come from what it answers. The type is only
        used where the columns cannot tell: the mode numbers and turbo of a
        zone controller, the StTem of its ducted unit, which is always 0, and
        which entities a sub-unit gets.
        """
        name = self._state.info.get(InfoProp.DEVICE_NAME, "")
        if not self.is_sub_unit:
            self._device_type = DeviceType.AC_UNIT
        elif not name.startswith(ZONE_CONTROLLER_NAME_PREFIX):
            self._device_type = DeviceType.VRF_UNIT
        elif self._mac_addr.endswith(ZONE_CONTROLLER_AC_UNIT_SUFFIX):
            self._device_type = DeviceType.ZONE_CONTROLLER
        else:
            self._device_type = DeviceType.ZONE

        _LOGGER.debug("[%s] Device type: %s", self.unique_id, self._device_type)

    async def unbind_device(self) -> None:
        """Properly disconnect the device from transport."""
        if not self._api.bound:
            return

        try:
            await self._api.unbind()
        except GreeConnectionError:
            raise

        except Exception as err:
            raise GreeBindingError(
                f"Problem unbinding {self._mac_addr} in {self.transport}"
            ) from err

    async def fetch_device_info(self) -> None:
        """Update the device info state fields."""

        _LOGGER.debug(
            "[%s:%s] Trying to get device info",
            self.unique_id,
            self.transport,
        )

        try:
            props = [prop.value for prop in InfoProp]
            try:
                result = await self._api.query_props(props, len(props))
            except GreeProtocolError as err:
                # Some GCM units name more info columns than they send values
                # for (seen: cols=10, dat=9). The values cannot be matched to
                # the names, so ask one column at a time. A column without a
                # value is then reported as missing. A unit that stops
                # answering still raises GreeConnectionError.
                _LOGGER.warning(
                    "[%s:%s] Device info reply could not be read (%s). Asking for each column on its own",
                    self.unique_id,
                    self.transport,
                    err,
                )
                result = await self._api.query_props(
                    props, 1, error_as_missing=True, max_attempts=1
                )

        except GreeConnectionError, GreeProtocolError:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device info",
                self.unique_id,
                self.transport,
            )
            raise

        except Exception as err:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device info",
                self.unique_id,
                self.transport,
            )
            raise GreeProtocolError(
                f"Failed fetching device info for {self._mac_addr} via {self.transport}"
            ) from err

        else:
            _LOGGER.debug(
                "[%s:%s] Got device info: %s",
                self.unique_id,
                self.transport,
                result.prop_values,
            )

            self._state.process_new_state(result.prop_values)

            _LOGGER.debug(self._state.info)

            self._firmware_protocol_version = self._state.info.get(
                InfoProp.PROTOCOL_VERSION, ""
            ).lstrip("V")

            self._firmware_version, self._firmware_code = extract_fw_version(
                self._state.info.get(InfoProp.HID, "")
            )

    async def fetch_device_status(self, first_fetch: bool = False) -> None:
        """Get the device status (async)."""
        _LOGGER.debug(
            "[%s:%s] Trying to get status",
            self.unique_id,
            self.transport,
        )

        try:
            result = await self._api.query_props(
                [prop.value for prop in self._state.polled_properties],
                len(self._state.polled_properties),
                error_as_missing=first_fetch,
            )

            _LOGGER.debug(
                "[%s:%s] Got device status: %s",
                self.unique_id,
                self.transport,
                result.prop_values,
            )

            self._process_new_state(result.prop_values)

        except GreeConnectionError, GreeProtocolError:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device status",
                self.unique_id,
                self.transport,
            )
            raise

        except Exception as err:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device status",
                self.unique_id,
                self.transport,
            )
            raise GreeError(f"Error getting {self._mac_addr} status") from err

    async def _fetch_bind_status(self) -> None:
        """Read the status that the prune at bind works on.

        Over a transport that can deliver a late copy of an earlier reply, the
        status is read twice. See _fetch_device_status_again.
        """
        await self.fetch_device_status(first_fetch=True)
        if self.transport is not None and self.transport.repeats_replies:
            await self._fetch_device_status_again()

    async def _fetch_device_status_again(self) -> None:
        """Read the status a second time at bind and merge it into the first read.

        The Gree cloud can answer the first read with a late copy of an earlier
        reply, such as the one column reply of the column probe. The prune after
        the bind would then drop every prop that copy left out. This read is
        merged into the first, so a prop is only dropped when both reads miss
        it. See docs/protocol.md, section Cloud.

        A failure here is not an error: the bind goes on with the first read
        only, as it did without this read. So it is logged at debug level.
        """
        try:
            result = await self._api.query_props(
                [prop.value for prop in self._state.polled_properties],
                len(self._state.polled_properties),
                error_as_missing=True,
            )
        except (GreeConnectionError, GreeProtocolError) as err:
            _LOGGER.debug(
                "[%s:%s] Second status read failed, using the first read only: %s",
                self.unique_id,
                self.transport,
                err,
            )
            return

        _LOGGER.debug(
            "[%s:%s] Got device status again: %s",
            self.unique_id,
            self.transport,
            result.prop_values,
        )
        self._process_new_state(result.prop_values)

    async def push_device_status(self) -> None:
        """Send the new local device state to the device and updates local state if successfull."""

        _LOGGER.debug(
            "[%s:%s] Trying to set status",
            self.unique_id,
            self.transport,
        )

        # If there is no change in the properties, do nothing
        if not self._state.has_pending_updates:
            _LOGGER.info(
                "[%s] No changes in properties, skipping update to device",
                self.unique_id,
            )
            self._state.clear_pending()
            return

        # Theoretically, the device saves the beeper value when the property is sent with others,
        # however remote commands overwrite the value to enable the beeper, so here we force our state.
        # Only with the beeper feature: some units do not answer a command
        # that holds these columns (issue 633).
        if self.supports_property(GreeProp.BEEPER):
            self._state.set(GreeProp.BEEPER, 0 if self._beeper else 1)
        if self.supports_property(GreeProp.BEEPER_NEW):
            self._state.set(GreeProp.BEEPER_NEW, 1 if self._beeper else 0)

        sent = dict(self._state.pending)
        try:
            try:
                applied = await self._send_values(sent)
            except Exception:
                # Kept in pending, the values would show as set, and they would
                # ride along in every later command and make it fail too
                # (issue 633). A value set while the command was on its way
                # stays.
                self._state.drop_pending(sent)
                self._failed_values = sent
                raise

            _LOGGER.debug("[%s:%s] Device status set", self.unique_id, self.transport)
            # A VRF gateway answers the read below from its cache, with the old
            # state of the indoor unit. So for a sub-unit, keep showing what was
            # sent until the gateway reports it. Other units are not held: a
            # value the unit corrects, for example an unsupported swing mode,
            # then shows at once.
            if self.is_sub_unit:
                self._state.hold(applied)
            self._state.drop_pending(sent)
            self._failed_values = {}

            await self.fetch_device_status()
            if applied is not sent:
                self._learn_quiet_value()
            self._log_unconfirmed_values(applied)

        except GreeConnectionError, GreeProtocolError:
            _LOGGER.exception(
                "[%s:%s] Failed pushing device device status",
                self.unique_id,
                self.transport,
            )
            raise

        except Exception as err:
            _LOGGER.exception(
                "[%s:%s] Failed pushing device device status",
                self.unique_id,
                self.transport,
            )
            raise GreeError(f"Error setting device {self._mac_addr} status") from err

    async def _send_values(self, sent: dict[GreeProp, int]) -> dict[GreeProp, int]:
        """Send the values in one command.

        Returns the values of the command the unit answered. That is `sent`
        itself, or a copy with Quiet QUIET_ON_FALLBACK, see
        _quiet_fallback_applies.
        """
        try:
            await self._api.set_props({k.value: v for k, v in sent.items()})
        except GreeConnectionError:
            if not self._quiet_fallback_applies(sent):
                raise
        else:
            return sent

        self._quiet_fallback_tried = True
        retry = {**sent, GreeProp.FEAT_QUIET_MODE: QUIET_ON_FALLBACK}
        _LOGGER.info(
            "[%s:%s] No answer to a command with Quiet %d. Sending it again with Quiet %d",
            self.unique_id,
            self.transport,
            QUIET_ON,
            QUIET_ON_FALLBACK,
        )
        await self._api.set_props({k.value: v for k, v in retry.items()})
        return retry

    def _quiet_fallback_applies(self, sent: Mapping[GreeProp, int]) -> bool:
        """Return True when a command without an answer is worth a Quiet 1 try.

        Some units never answer a command with Quiet 2, but answer and take
        Quiet 1 (issue 633). The try costs a second full set of retries, so it
        runs at most once per start: the unit must still answer a status read,
        or it is offline and not refusing Quiet. A sub-unit is left out,
        because its read comes from the gateway cache and cannot confirm
        Quiet 1. So is a unit in Energy Saving or Smart Heat: it ignores Quiet,
        so the read cannot confirm Quiet 1 and the one try would be wasted.
        """
        return (
            sent.get(GreeProp.FEAT_QUIET_MODE) == QUIET_ON
            and not self._quiet_fallback_tried
            and not self.is_sub_unit
            and not (self.feature_energy_saving or self.feature_smart_heat)
            and self.available
        )

    def _learn_quiet_value(self) -> None:
        """Keep Quiet QUIET_ON_FALLBACK when the read after it shows Quiet on."""
        if self._state.raw.get(GreeProp.FEAT_QUIET_MODE, 0):
            self._quiet_on_value = QUIET_ON_FALLBACK
            _LOGGER.warning(
                "[%s] The unit does not answer a command with Quiet %d, but takes Quiet %d. Using %d to turn Quiet on until the integration starts again",
                self.unique_id,
                QUIET_ON,
                QUIET_ON_FALLBACK,
                QUIET_ON_FALLBACK,
            )
            return

        _LOGGER.info(
            "[%s] The unit answered Quiet %d, but reports Quiet off. Keeping Quiet %d",
            self.unique_id,
            QUIET_ON_FALLBACK,
            QUIET_ON,
        )

    def requeue_failed_values(self) -> None:
        """Put the values of the last failed push back in pending.

        A failed push drops its values from pending. The coordinator calls this
        before it sends again to a new IP address. A value set since the
        failure is newer, so it stays.
        """
        self._state.restore_pending(self._failed_values)
        self._failed_values = {}

    def _remove_unsupported_props(self) -> None:
        """Remove unsupported properties from the list to update."""

        # An empty status is a failed request, not proof that nothing is supported.
        # Pruning on it would leave the device with no properties to poll for good.
        if self._state.polled_properties and not self._state.raw:
            raise GreeProtocolError(
                f"Device '{self._mac_addr}' returned no status values, cannot detect supported properties"
            )

        # Remove all unsupported properties
        self._state.invalidate_missing_properties()

        # Sensors should also be invalidated if their values are not expected (=0)
        self._indoor_temp_sensor_prop = self._state.invalidate_missing_property_group(
            [
                GreeProp.SENSOR_INDOOR_TEMPERATURE_1,
                GreeProp.SENSOR_INDOOR_TEMPERATURE_2,
            ]
        )

        self._outdoor_temp_sensor_prop = self._state.invalidate_missing_property_group(
            [
                GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1,
                GreeProp.SENSOR_OUTSIDE_TEMPERATURE_2,
            ]
        )

        self._humidity_sensor_prop = self._state.invalidate_missing_property_group(
            [
                GreeProp.SENSOR_HUMIDITY_1,
                GreeProp.SENSOR_HUMIDITY_2,
            ]
        )

        # Compressor telemetry. A unit without it leaves the columns out or
        # answers 0, so a temperature is only kept when it is not 0.
        for prop in TELEMETRY_TEMPERATURE_WINDOWS_C:
            self._state.invalidate_missing_property_group([prop])

        # The frequency is kept when the unit answers the column, also at 0:
        # it is 0 while the compressor rests, so a 0 at bind does not prove
        # that the unit has no frequency. Some units answer 0 at all times
        # (issue 615). So the user turns the frequency on as a feature, and
        # compressor_running only trusts a 0 after a value above 0.

        # The ducted unit of a zone controller answers StTem and StFahFlg too,
        # always with 0, the same as a zone set to 16 degrees Celsius. It has
        # no target temperature of its own, each zone has one.
        if self._device_type is DeviceType.ZONE_CONTROLLER:
            for prop in (
                GreeProp.TARGET_TEMPERATURE_2,
                GreeProp.TARGET_TEMPERATURE_BIT_2,
            ):
                if prop in self._state.polled_properties:
                    self._state.remove(prop)

        # 0 is a valid value in these groups: StTem 0 is 16 degrees Celsius,
        # the bits are 0 or 1, and unit 0 is Celsius. So only a column that
        # the device does not answer is missing.
        self._target_temp_prop = self._state.invalidate_missing_property_group(
            [GreeProp.TARGET_TEMPERATURE_1, GreeProp.TARGET_TEMPERATURE_2],
            missing_value=-1,
        )

        self._target_temp_bit_prop = self._state.invalidate_missing_property_group(
            [GreeProp.TARGET_TEMPERATURE_BIT_1, GreeProp.TARGET_TEMPERATURE_BIT_2],
            missing_value=-1,
        )

        self._temp_unit_prop = self._state.invalidate_missing_property_group(
            [GreeProp.TARGET_TEMPERATURE_UNIT_1, GreeProp.TARGET_TEMPERATURE_UNIT_2],
            missing_value=-1,
        )

        # As far as it is known, both values at 0 is not a valid combination.
        if (
            GreeProp.FEATURE_HUMIDITY_CONTROL in self._state.polled_properties
            and self._state.get(GreeProp.FEATURE_HUMIDITY_CONTROL, 0) == 0
            and self._state.get(GreeProp.FEATURE_HUMIDITY_TARGET, 0) == 0
        ):
            self._state.remove(GreeProp.FEATURE_HUMIDITY_CONTROL)
            self._state.remove(GreeProp.FEATURE_HUMIDITY_TARGET)

        # Last, so detection is done on the full poll list. Some units do not
        # answer a command that holds certain columns (issue 633), so a column
        # that no configured feature needs is neither polled nor written.
        self._state.apply_capabilities()

    def gather_diagnostics(self) -> dict[str, Any]:
        """Return diagnostic info for the device."""
        data: dict[str, Any] = {}

        info = {
            "transport": str(self._api.transport),
            "mac": self.mac_address,
            "mac_controller": self.mac_address_controller,
            "device_type": self._device_type.value,
            "name": self.name,
            "fw": self.firmware_version,
            "is_bound": self._api.bound,
            "is_available": self._api.available,
            "beeper": self.beeper,
            "encryption": str(self._api.encryption_version),
            "key": redact_str(self._api.encryption_key),
        }

        data["info"] = info
        data["state_info"] = dict(self._state.info)
        data["state"] = {str(k): v for k, v in self._state.raw.items()}
        data["state_pending"] = {str(k): v for k, v in self._state.pending.items()}
        data["state_held"] = {str(k): v for k, v in self._state.held.items()}
        data["state_unknown"] = {str(k): v for k, v in self._state.unknown.items()}

        return data

    async def query_props(
        self,
        props: list[str],
        request_batch: int = 1,
        error_as_missing: bool = False,
        max_attempts: int | None = None,
    ) -> StatusResult:
        """Query the value of the given props."""
        return await self._api.query_props(
            props, request_batch, error_as_missing, max_attempts
        )

    async def query_props_all(
        self,
        request_batch: int = 1,
        error_as_missing: bool = False,
        max_attempts: int | None = None,
    ) -> StatusResult:
        """Query all possible props."""
        return await self._api.query_all_props(
            request_batch, error_as_missing, max_attempts
        )

    async def set_props(self, values: Mapping[str, int]) -> None:
        """Allow setting generic property value set to the device.

        Caution: Don't set random property status.
        """
        return await self._api.set_props(values)

    def supports_property(self, property: GreeProp) -> bool:
        """Return True if the device endpoint supports the property."""
        # A zone controller has turbo as a fan speed, not as its own column.
        if (
            property is GreeProp.FEAT_TURBO_MODE
            and self._device_type is DeviceType.ZONE_CONTROLLER
        ):
            return self._state.supports(GreeProp.FAN_SPEED)

        # We consider a property as unsupported if it is not present in the raw state list
        # This assumes that the full state is fetched at least once before this method is called
        return self._state.supports(property)

    def detects_property(self, property: GreeProp) -> bool:
        """Return True if the device answered the property at bind.

        Unlike supports_property(), this ignores the capabilities. The options
        form uses it, so a feature the user turned off is still offered.
        """
        if (
            property is GreeProp.FEAT_TURBO_MODE
            and self._device_type is DeviceType.ZONE_CONTROLLER
        ):
            return self._state.detects(GreeProp.FAN_SPEED)

        return self._state.detects(property)

    async def check_fw_updates(self) -> tuple[bool, FirmwareInfoResponse | None]:
        """Check for device updates. Returns the latest firmware info if possible."""
        if not self._firmware_code:
            _LOGGER.error(
                "Unable to retrieve firmware because firmware code is unknown"
            )
            return False, None

        latest_fw = await gree_get_latest_firmware_info(
            GreeRegion.EU, self._firmware_code
        )

        if not latest_fw:
            _LOGGER.error("Unable to retrieve firmware because of a bad server request")
            return False, None

        if not self._firmware_version:
            _LOGGER.error(
                "Unable to assess because current firmware version is unknown"
            )
            return False, latest_fw

        if not latest_fw.version:
            _LOGGER.error("Unable to assess because latest firmware version is unknown")
            return False, latest_fw

        return Version(self._firmware_version) < Version(latest_fw.version), latest_fw

    @property
    def transport(self) -> GreeBaseTransport | None:
        """The Transport assigned to the device."""
        return self._api.transport

    async def set_transport(self, transport: GreeBaseTransport) -> None:
        """Update the transport used by the device for communication."""
        await self._api.set_transport(transport)
        await self._api.rebind()

    @property
    def api_client(self) -> DeviceApiClient:
        """Clinet to interface with the device API."""
        return self._api

    @property
    def name(self) -> str:
        """Friendly name of the device."""
        return self._name

    @property
    def encryption_key(self) -> str | None:
        """Encryption key of the device."""
        return self._api.encryption_key

    @property
    def encryption_version(self) -> EncryptionVersion | None:
        """Return the encryption version of the device."""
        return self._api.encryption_version

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the device (MAC)."""
        return self._mac_addr

    @property
    def mac_address(self) -> str:
        """Return the main MAC address of the device."""
        return self._mac_addr

    @property
    def mac_address_controller(self) -> str:
        """Return the secondary MAC address of the device. For non VRF is the same as MAC otherwise is the MAC of the main controller (same as MAC for the main device)."""
        return self._api.controller_mac

    @property
    def firmware_version(self) -> str | None:
        """Returns the firmware version."""
        fw_str = ""

        if self._firmware_version:
            fw_str += f"{self._firmware_version} "

        if self._firmware_protocol_version.strip():
            fw_str += f"(Protocol: {self._firmware_protocol_version}) "

        return fw_str.strip() or None

    @property
    def firmware_code(self) -> str | None:
        "Code for the firmware WIFI module."
        code: str = self._firmware_code or ""
        if isinstance(self.transport, GreeUdpTransport):
            code += " (UDP)"
        else:
            code += " (MQTT)"
        return code.strip()

    @property
    def device_model_id(self) -> str:
        """The model of the unit."""
        mt = self._state.info.get(InfoProp.MODEL_TYPE, "")
        v = self._state.info.get(InfoProp.VENDER, "")
        model = ""
        if mt.strip():
            model += mt
        if v.strip() and model.strip():
            model += f" ({v})"
        return model

    @property
    def available(self) -> bool:
        """Return True if the device is bound and last connection was successful."""
        return self._api.bound and self._api.available

    def _log_unconfirmed_values(self, sent: Mapping[GreeProp, int]) -> None:
        """Log sent values that the read right after the command does not show.

        This runs for every device, held or not. It shows in the field which
        devices and transports answer with an old or a corrected value.
        """
        for prop, value in sent.items():
            reported = self._state.raw.get(prop)
            if reported is not None and reported != value:
                _LOGGER.debug(
                    "[%s:%s] The read right after the command reports %s=%d, but %d was sent (sub-unit: %s)",
                    self.unique_id,
                    self.transport,
                    prop,
                    reported,
                    value,
                    self.is_sub_unit,
                )

    @property
    def is_sub_unit(self) -> bool:
        """Return True if the device is an indoor unit behind a VRF gateway."""
        return self.mac_address != self.mac_address_controller

    @property
    def device_type(self) -> DeviceType:
        """Return what kind of device this is. Known after the first bind."""
        return self._device_type

    @property
    def has_held_values(self) -> bool:
        """Return True if sent values still wait for the device to confirm them."""
        return bool(self._state.held)

    @property
    def is_bound(self) -> bool:
        """Return True if the device is bound."""
        return self._api.bound

    @property
    def has_hvac_error(self) -> bool:
        """Return if there is an error with the device."""
        return self._state.get_bool(GreeProp.SENSOR_FAULT)

    @property
    def beeper(self) -> bool:
        """Return True if the device beeper is enabled."""
        return self._beeper

    def set_beeper(self, value: bool) -> None:
        """Set the device beeper state."""
        self._beeper = value

    @property
    def indoors_temperature_c(self) -> int | None:
        """Return the current temperature if available."""
        if self._temp_processor_indoors is None:
            self._temp_processor_indoors = TempOffsetResolver()

        if self._indoor_temp_sensor_prop is None:
            return None

        raw_c = self._state.get(self._indoor_temp_sensor_prop)
        return (
            int(self._temp_processor_indoors.evaluate(raw_c))
            if raw_c is not None
            else None
        )

    @property
    def outdoors_temperature_c(self) -> int | None:
        """Return the current outside temperature if available."""

        if self._temp_processor_outdoors is None:
            low, high = OUTDOOR_TEMPERATURE_WINDOW_C
            self._temp_processor_outdoors = TempOffsetResolver(
                indoor_min=low, indoor_max=high, assume_offset=True
            )

        if self._outdoor_temp_sensor_prop is None:
            return None

        raw_c = self._state.get(self._outdoor_temp_sensor_prop)
        return (
            int(
                self._temp_processor_outdoors.evaluate(
                    raw_c, assume_offset=self._room_has_offset()
                )
            )
            if raw_c is not None
            else None
        )

    def _room_has_offset(self) -> bool | None:
        """Return the offset decision of the room sensor, or None if undecided.

        The room temperature is read first, so its resolver has seen the latest
        value. Each sensor entity reads its own property, so the outdoor or a
        coil value can be read before the room value in a poll.
        """
        _ = self.indoors_temperature_c
        if self._temp_processor_indoors is None:
            return None
        return self._temp_processor_indoors.has_offset

    @property
    def humidity(self) -> int | None:
        """Return the current humidity if available."""

        if self._humidity_sensor_prop is None:
            return None

        return self._state.get(self._humidity_sensor_prop)

    @property
    def has_compressor_data(self) -> bool:
        """Return True if the device answers the compressor frequency column."""
        return self._state.supports(GreeProp.SENSOR_COMPRESSOR_FREQUENCY)

    @property
    def compressor_frequency_seen(self) -> bool:
        """Return True if the frequency was above 0 since the bind."""
        return self._compressor_frequency_seen

    @property
    def compressor_frequency(self) -> int | None:
        """Return the compressor frequency in Hz, 0 while it is stopped."""
        if not self.has_compressor_data:
            return None
        return self._state.get(GreeProp.SENSOR_COMPRESSOR_FREQUENCY)

    @property
    def compressor_running(self) -> bool | None:
        """Return True while the compressor runs, None when that is not known.

        It is not known without compressor data, and also while the frequency
        was never above 0: some units answer 0 even while the compressor runs
        (issue 615). A 0 is only trusted as "stopped" after a value above 0.
        """
        frequency = self.compressor_frequency
        if frequency is None:
            return None
        if frequency > 0:
            return True
        return False if self._compressor_frequency_seen else None

    def _telemetry_temperature_c(self, prop: GreeProp) -> int | None:
        """Return a compressor or coil temperature in Celsius if available."""
        if not self._state.supports(prop):
            return None

        raw_c = self._state.get(prop)
        if raw_c is None:
            return None

        return int(
            self._temp_processors_telemetry[prop].evaluate(
                raw_c, assume_offset=self._room_has_offset()
            )
        )

    @property
    def compressor_temperature_c(self) -> int | None:
        """Return the compressor temperature if available."""
        return self._telemetry_temperature_c(GreeProp.SENSOR_COMPRESSOR_TEMPERATURE)

    @property
    def indoor_coil_temperature_c(self) -> int | None:
        """Return the indoor unit coil temperature if available."""
        return self._telemetry_temperature_c(GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE)

    @property
    def outdoor_coil_temperature_c(self) -> int | None:
        """Return the outdoor unit coil temperature if available."""
        return self._telemetry_temperature_c(GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE)

    @property
    def power_mode(self) -> bool:
        """Return the current power mode."""
        return self._state.get_bool(GreeProp.POWER)

    def set_power_mode(self, value: bool) -> None:
        """Set the device power mode."""
        self._state.set_bool(GreeProp.POWER, value)

    @property
    def operation_mode(self) -> OperationMode:
        """Return the current operation mode."""
        if self._device_type in ZONE_CONTROLLER_TYPES:
            return ZONE_CONTROLLER_MODES.get(
                self._state.get(GreeProp.OP_MODE) or 0, OperationMode.auto
            )

        return OperationMode(
            self._state.get(GreeProp.OP_MODE) or OperationMode.auto.value
        )

    def set_operation_mode(self, mode: OperationMode) -> None:
        """Set the device operation mode."""

        # Force disable Humidity Control
        if self.feature_humidity_control != HumidityControlMode.disabled:
            _LOGGER.info(
                "[%s] Humidity control disabled due to operation mode change to %s",
                self.unique_id,
                mode,
            )
            self.set_feature_humidity_control(HumidityControlMode.disabled)

        # Disable Energy Saver when changing to modes that are not Cool
        if mode != OperationMode.cool and self.feature_energy_saving:
            self.set_feature_energy_saving(False)

        # Disable Smart Heat when changing to modes that are not Hear
        if mode != OperationMode.heat and self.feature_smart_heat:
            self.set_feature_smart_heat(False)

        if self._device_type in ZONE_CONTROLLER_TYPES:
            # Turbo is a fan speed here, and only Cool and Heat have it.
            if self.feature_turbo and mode not in (
                OperationMode.cool,
                OperationMode.heat,
            ):
                self.set_feature_turbo(False)
            self._state.set(GreeProp.OP_MODE, ZONE_CONTROLLER_MODES_TO_RAW[mode])
            return

        self._state.set(GreeProp.OP_MODE, mode)

    @property
    def fan_speed(self) -> FanSpeed:
        """Return the current fan speed."""
        raw = self._state.get(GreeProp.FAN_SPEED) or FanSpeed.auto.value
        if (
            self._device_type in ZONE_CONTROLLER_TYPES
            and raw == ZONE_CONTROLLER_FAN_TURBO
        ):
            # Turbo is reported through `feature_turbo`.
            return FanSpeed.high
        return FanSpeed(raw)

    def set_fan_speed(self, speed: FanSpeed) -> None:
        """Set the device fan speed mode.

        Setting a fan speed other than 'Auto' will deactivate Energy Saving and Smart Heat features.
        """

        if speed is not FanSpeed.auto and self.feature_energy_saving:
            self.set_feature_energy_saving(False)
            _LOGGER.info(
                "[%s] Energy saving mode disabled because of fan mode setting",
                self.unique_id,
            )

        if speed is not FanSpeed.auto and self.feature_smart_heat:
            self.set_feature_smart_heat(False)
            _LOGGER.info(
                "[%s] Smart Heat mode disabled because of fan mode setting",
                self.unique_id,
            )

        self._state.set(GreeProp.FAN_SPEED, speed)

    @property
    def vertical_swing_mode(self) -> VerticalSwingMode:
        """Return the current vertical swing setting."""
        return VerticalSwingMode(
            self._state.get(GreeProp.SWING_VERTICAL) or VerticalSwingMode.default.value
        )

    def set_vertical_swing_mode(self, swing_mode: VerticalSwingMode) -> None:
        """Set the device vertical swing mode."""
        self._state.set(GreeProp.SWING_VERTICAL, swing_mode)

    @property
    def horizontal_swing_mode(self) -> HorizontalSwingMode:
        """Return the current horizontal swing setting."""
        return HorizontalSwingMode(
            self._state.get(GreeProp.SWING_HORIZONTAL)
            or HorizontalSwingMode.default.value
        )

    def set_horizontal_swing_mode(self, swing_mode: HorizontalSwingMode) -> None:
        """Set the device horizontal swing mode."""
        self._state.set(GreeProp.SWING_HORIZONTAL, swing_mode)

    @property
    def supports_temperature_unit_change(self) -> bool:
        """Return True if the unit can be switched between Celsius and Fahrenheit.

        The target temperature column is always Celsius. Only the bit column
        tells the Fahrenheit degrees apart, so a unit without a bit is Celsius
        only. The ducted unit of a zone controller is the exception: it has no
        target temperature and no bit of its own, but its unit column sets the
        unit of the whole system, and the zones do have the bit.
        """
        if self._temp_unit_prop is None:
            return False
        return (
            self._target_temp_bit_prop is not None
            or self._device_type is DeviceType.ZONE_CONTROLLER
        )

    @property
    def target_temperature_unit(self) -> TemperatureUnits:
        """Return the units of the target temperature.

        Celsius when the unit cannot change units, see
        supports_temperature_unit_change.
        """
        if self._temp_unit_prop is None or not self.supports_temperature_unit_change:
            return TemperatureUnits.C
        return TemperatureUnits(
            self._state.get(self._temp_unit_prop) or TemperatureUnits.C.value
        )

    def set_target_temperature_unit(self, units: TemperatureUnits) -> None:
        """Set the units of the target temperature."""
        if self._temp_unit_prop is None or not self.supports_temperature_unit_change:
            _LOGGER.warning(
                "[%s] The device cannot change its temperature unit", self.unique_id
            )
            return
        self._state.set(self._temp_unit_prop, units)

    @property
    def has_target_temperature_bit(self) -> bool:
        """Return True if the device answers a bit for the target temperature.

        Only then can it hold every whole degree in Fahrenheit.
        """
        return self._target_temp_bit_prop is not None

    def _half_degree_props(self) -> list[GreeProp]:
        """Return the half degree columns the device answers.

        These are the bit column (TemRec or StFahFlg), Add0.5 and Add0.1.
        Answering a column is no proof that the unit uses it: some units
        answer all three with 0. So all of them are written together, and
        the unit takes the one it knows.
        """
        props = [
            prop
            for prop in (
                GreeProp.TARGET_TEMPERATURE_HALF_C,
                GreeProp.TARGET_TEMPERATURE_TENTHS_C,
            )
            if self._state.supports(prop)
        ]
        if self._target_temp_bit_prop is not None:
            props.insert(0, self._target_temp_bit_prop)
        return props

    @property
    def supports_half_degrees(self) -> bool:
        """Return True if the unit answers a column for half degrees Celsius."""
        return self._target_temp_prop is not None and bool(self._half_degree_props())

    @property
    def detects_half_degrees(self) -> bool:
        """Return True if the unit answered a column for half degrees at bind.

        Unlike supports_half_degrees, this ignores the capabilities. The
        options form uses it: with the option off, Add0.5 and Add0.1 are not
        polled, and the user must still be able to turn the option on.
        """
        return self._target_temp_prop is not None and (
            self._target_temp_bit_prop is not None
            or any(
                self.detects_property(prop)
                for prop in (
                    GreeProp.TARGET_TEMPERATURE_HALF_C,
                    GreeProp.TARGET_TEMPERATURE_TENTHS_C,
                )
            )
        )

    @property
    def half_degrees(self) -> bool:
        """Return True if half degrees Celsius are used.

        This needs the user option and a unit that answers a half degree
        column. Fahrenheit is always in whole degrees.
        """
        choice = self._half_degrees
        if choice is None:
            choice = self.default_half_degrees
        return choice and self.supports_half_degrees

    @property
    def default_half_degrees(self) -> bool:
        """Return the option "Use half-degrees °C" when the user made no choice.

        On for a zone of a zone controller: its only half degree column is
        StFahFlg, which the zones take, and before the option existed zones
        always used half degrees. Off for every other unit, because some
        answer a half degree column and still take only whole degrees.
        """
        return self.device_type is DeviceType.ZONE

    def set_half_degrees(self, value: bool | None) -> None:
        """Set the user option "Use half-degrees °C". None means no choice."""
        self._half_degrees = value

    @property
    def target_temperature_step(self) -> float:
        """Return the step of the target temperature, in its unit."""
        if self.target_temperature_unit is TemperatureUnits.C and self.half_degrees:
            return 0.5
        return 1.0

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature in target_temperature_unit.

        In Celsius the value is a half degree when any answered half degree
        column is set. A column the unit ignores reads 0, so it does no harm.
        In Fahrenheit the bit picks the value from the table, and the other
        columns are not used. None until the device is read, or when it has
        no target temperature.
        """
        if self._target_temp_prop is None:
            return None

        raw = self._state.get(self._target_temp_prop)
        if raw is None:
            return None

        raw_c = raw + TARGET_TEMPERATURE_OFFSETS.get(self._target_temp_prop, 0)

        if self.target_temperature_unit == TemperatureUnits.F:
            bit = 0
            if self._target_temp_bit_prop is not None:
                bit = self._state.get(self._target_temp_bit_prop) or 0
            return gree_get_target_temperature_f(raw_c, bit)

        half = any(self._state.get(prop) for prop in self._half_degree_props())
        return gree_get_target_temperature_c(raw_c, 1 if half else 0)

    def set_target_temperature(self, value: float) -> None:
        """Set the target temperature in target_temperature_unit.

        Celsius goes to the nearest half degree when half_degrees is on, and
        to the nearest whole degree when it is off. Fahrenheit goes to whole
        degrees. Every answered half degree column is sent along, also as 0
        for a whole degree, so a half degree set with a remote is cleared:
        the bit as 1, Add0.5 as 1 and Add0.1 as 5 for a half degree in
        Celsius. In Fahrenheit the bit comes from the table and the Celsius
        only columns are 0. A zone needs the bit, because it keeps the old
        bit when only StTem is sent.
        """
        if self._target_temp_prop is None:
            _LOGGER.warning("[%s] The device has no target temperature", self.unique_id)
            return

        fahrenheit = self.target_temperature_unit == TemperatureUnits.F
        if fahrenheit:
            if not value.is_integer():
                _LOGGER.warning(
                    "The Gree API does not support floating Fahrenheit values, the applied value will be: %.2f -> %d",
                    value,
                    round(value),
                )
            raw_c, bit = gree_get_target_temp_props_from_f(round(value))
        elif self.half_degrees:
            raw_c, bit = gree_get_target_temp_props_from_c(value)
        else:
            # Round a half up, so 22.5 goes to 23, not to 22 as round() does
            raw_c, bit = gree_get_target_temp_props_from_c(math.floor(value + 0.5))

        offset = TARGET_TEMPERATURE_OFFSETS.get(self._target_temp_prop, 0)
        props = {self._target_temp_prop: raw_c - offset}
        for prop in self._half_degree_props():
            if prop is self._target_temp_bit_prop:
                props[prop] = bit
            elif fahrenheit:
                props[prop] = 0
            elif prop is GreeProp.TARGET_TEMPERATURE_TENTHS_C:
                props[prop] = 5 * bit
            else:
                props[prop] = bit
        self._state.update(props)

        if self.feature_smart_heat or self.feature_energy_saving:
            _LOGGER.info(
                "[%s] Temperature set, but being ignored while smart heat or energy saving modes are enabled",
                self.unique_id,
            )

    @property
    def feature_light_sensor(self) -> bool:
        """Return the light sensor state."""
        return self._state.get_bool(GreeProp.FEAT_SENSOR_LIGHT)

    def set_feature_light_sensor(self, value: bool) -> None:
        """Set the light sensor state."""
        self._state.set_bool(GreeProp.FEAT_SENSOR_LIGHT, value)

    @property
    def feature_fresh_air(self) -> bool:
        """Return the fresh air mode state."""
        return self._state.get_bool(GreeProp.FEAT_FRESH_AIR)

    def set_feature_fresh_air(self, value: bool) -> None:
        """Set the fresh air mode state."""
        self._state.set_bool(GreeProp.FEAT_FRESH_AIR, value)

    @property
    def feature_x_fan(self) -> bool:
        """Return the x-fan mode state."""
        return self._state.get_bool(GreeProp.FEAT_XFAN)

    def set_feature_xfan(self, value: bool) -> None:
        """Set the x-fan mode state."""
        self._state.set_bool(GreeProp.FEAT_XFAN, value)

    @property
    def feature_health(self) -> bool:
        """Return the health mode state."""
        return self._state.get_bool(GreeProp.FEAT_HEALTH)

    def set_feature_health(self, value: bool) -> None:
        """Set the health mode state."""
        self._state.set_bool(GreeProp.FEAT_HEALTH, value)

    @property
    def feature_uv_lamp(self) -> bool:
        """Return the UV lamp state."""
        return self._state.get_bool(GreeProp.FEAT_UV_LAMP)

    def set_feature_uv_lamp(self, value: bool) -> None:
        """Set the UV lamp state."""
        self._state.set_bool(GreeProp.FEAT_UV_LAMP, value)

    @property
    def feature_sleep(self) -> SleepMode:
        """Return the sleep mode state."""

        sleep_enabled = self._state.get_bool(GreeProp.FEAT_SLEEP_MODE)
        mode = SleepMode(
            self._state.get(GreeProp.FEAT_SLEEP_MODE_TYPE) or SleepMode.disabled.value
        )

        if sleep_enabled and mode is SleepMode.disabled:
            _LOGGER.warning(
                "[%s] Inconsistent Sleep mode properties. Mode enabled and type disabled",
                self.unique_id,
            )
            return SleepMode.normal

        if not sleep_enabled and mode is not SleepMode.disabled:
            _LOGGER.warning(
                "[%s] Inconsistent Sleep mode properties. Mode disabled and type enabled",
                self.unique_id,
            )
            return SleepMode.disabled

        return mode

    def set_feature_sleep(self, mode: SleepMode) -> None:
        """Set the sleep mode state.

        This feature is only available under `Cool` or `Heat` modes.
        This feature is incompatible with `Power Saving` and `Smart Heat`, and will force disable them if activated.
        """

        if mode is not SleepMode.disabled and self.operation_mode not in (
            OperationMode.cool,
            OperationMode.heat,
        ):
            raise GreeSleepUnavailable("Sleep is only available in Cool and Heat")

        # Mirror the remote/app functionality. Only for a feature the device
        # supports, so no column outside the configured features is sent.
        if mode is not SleepMode.disabled:
            if self.supports_property(GreeProp.FEAT_ENERGY_SAVING):
                self.set_feature_energy_saving(False)
            if self.supports_property(GreeProp.FEAT_SMART_HEAT_8C):
                self.set_feature_smart_heat(False)

        self._state.update(
            {
                GreeProp.FEAT_SLEEP_MODE: (1 if mode is not SleepMode.disabled else 0),
                GreeProp.FEAT_SLEEP_MODE_TYPE: mode.value,
            }
        )

    @property
    def feature_light(self) -> bool:
        """Return the light state."""
        return self._state.get_bool(GreeProp.FEAT_LIGHT)

    def set_feature_light(self, value: bool) -> None:
        """Set the light state."""
        self._state.set_bool(GreeProp.FEAT_LIGHT, value)

    @property
    def feature_quiet(self) -> bool:
        """Return the quiet mode state.

        Any value other than 0 means Quiet is on. Units report 1 or 2.
        """
        return self._state.get_bool(GreeProp.FEAT_QUIET_MODE)

    def set_feature_quiet(self, value: bool) -> None:
        """Set the quiet mode state.

        This mode is ignored until Energy Saving or Smart Heat features are disabled.
        """

        # The Gree app sends 2, not 1. On some units Quiet 1 does not make the
        # unit quiet (issue #491), so do not change this back to set_bool(). A unit that
        # never answers Quiet 2 gets 1 once it took it (issue 633).
        self._state.set(GreeProp.FEAT_QUIET_MODE, self._quiet_on_value if value else 0)

        # Quiet and Turbo exclude each other, as in the Gree app: Quiet on turns
        # Turbo off. Only for a unit that has Turbo, so no unknown column is sent.
        if value and self.supports_property(GreeProp.FEAT_TURBO_MODE):
            self.set_feature_turbo(False)

        if value and (self.feature_energy_saving or self.feature_smart_heat):
            _LOGGER.info(
                "[%s] Quiet mode set, but being ignored while smart heat or energy saving modes are enabled",
                self.unique_id,
            )

    @property
    def feature_turbo(self) -> bool:
        """Return the turbo mode state."""
        if self._device_type in ZONE_CONTROLLER_TYPES:
            return self._state.get(GreeProp.FAN_SPEED) == ZONE_CONTROLLER_FAN_TURBO
        return self._state.get_bool(GreeProp.FEAT_TURBO_MODE)

    def set_feature_turbo(self, value: bool) -> None:
        """Set the turbo mode state.

        This mode is only availabe under `Cool` or `Heat` modes.
        This mode is ignored until Energy Saving or Smart Heat features are disabled.
        """

        if value and self.operation_mode not in (
            OperationMode.cool,
            OperationMode.heat,
        ):
            raise GreeTurboUnavailable(
                "Turbo mode is only available under Cool or Heat modes"
            )

        # Turbo on turns Quiet off, as in the Gree app.
        if value and self.supports_property(GreeProp.FEAT_QUIET_MODE):
            self._state.set(GreeProp.FEAT_QUIET_MODE, 0)

        if self._device_type in ZONE_CONTROLLER_TYPES:
            # A zone controller has no turbo column. Turbo is fan speed 6, and
            # leaving it goes back to the highest normal speed.
            if value:
                self._state.set(GreeProp.FAN_SPEED, ZONE_CONTROLLER_FAN_TURBO)
            elif self.feature_turbo:
                self._state.set(GreeProp.FAN_SPEED, FanSpeed.high)
            return

        self._state.set_bool(GreeProp.FEAT_TURBO_MODE, value)

        if value and (self.feature_energy_saving or self.feature_smart_heat):
            _LOGGER.info(
                "[%s] Turbo mode set, but being ignored while smart heat or energy saving modes are enabled",
                self.unique_id,
            )

    @property
    def feature_smart_heat(self) -> bool:
        """Return the smart heat (8ºC / anti-freeze) mode state."""
        return self._state.get_bool(GreeProp.FEAT_SMART_HEAT_8C)

    def set_feature_smart_heat(self, value: bool) -> None:
        """Set the smart heat (8ºC / anti-freeze) mode state.

        This mode is only availabe under `Heat` mode.
        This feature is incompatible with `Sleep` and `Energy Saving`, and will force disable them if activated.
        The device will ignore the temperature and fan settings.
        """

        if value and self.operation_mode is not OperationMode.heat:
            raise GreeSmartHeatUnavailable(
                "Smart Heat mode is only available under Heat mode"
            )

        # Mirror physical behaviour. Only for a feature the device supports,
        # so no column outside the configured features is sent.
        if value:
            if self.supports_property(GreeProp.FEAT_SLEEP_MODE):
                self.set_feature_sleep(SleepMode.disabled)
            if self.supports_property(GreeProp.FEAT_ENERGY_SAVING):
                self.set_feature_energy_saving(False)

        self._state.set_bool(GreeProp.FEAT_SMART_HEAT_8C, value)

    @property
    def feature_energy_saving(self) -> bool:
        """Return the energy saving mode state."""
        return self._state.get_bool(GreeProp.FEAT_ENERGY_SAVING)

    def set_feature_energy_saving(self, value: bool) -> None:
        """Set the energy saving mode state.

        This feature is only available under `Cool` mode.
        This feature is incompatible with `Sleep` and `Smart Heat`, and will force disable them if activated.
        The device will ignore the temperature and fan settings.
        """

        if value and self.operation_mode is not OperationMode.cool:
            raise GreeEnergySavingUnavailable(
                "Energy saving is only available under Cool mode."
            )

        # Mirror the remote/app functionality. Only for a feature the device
        # supports, so no column outside the configured features is sent.
        if value:
            if self.supports_property(GreeProp.FEAT_SLEEP_MODE):
                self.set_feature_sleep(SleepMode.disabled)
            if self.supports_property(GreeProp.FEAT_SMART_HEAT_8C):
                self.set_feature_smart_heat(False)

        self._state.set_bool(GreeProp.FEAT_ENERGY_SAVING, value)

    @property
    def feature_anti_direct_blow(self) -> bool:
        """Return the anti direct blow mode state."""
        return self._state.get_bool(GreeProp.FEAT_ANTI_DIRECT_BLOW)

    def set_feature_anti_direct_blow(self, value: bool) -> None:
        """Set the anti direct blow mode state."""
        self._state.set_bool(GreeProp.FEAT_ANTI_DIRECT_BLOW, value)

    @property
    def feature_auxiliary_heat(self) -> AuxiliaryHeatMode | None:
        """Return the auxiliary electric heating mode.

        Returns None when the device reports no value, or a value that is not
        a known mode.
        """
        raw_value = self._state.get(GreeProp.FEAT_AUXILIARY_HEAT)

        if raw_value is None or raw_value not in AuxiliaryHeatMode:
            return None

        return AuxiliaryHeatMode(raw_value)

    def set_feature_auxiliary_heat(self, mode: AuxiliaryHeatMode) -> None:
        """Set the auxiliary electric heating mode."""
        self._state.set(GreeProp.FEAT_AUXILIARY_HEAT, mode.value)

    @property
    def feature_humidity_control(self) -> HumidityControlMode:
        """Returns the current humidity control mode."""

        # HumidityControlMode.target_dry is 0 and disabled is 15, so a missing
        # value has to be told apart from a real 0. Falling back with "or" would
        # read every target_dry device as disabled.
        raw_value = self._state.get(GreeProp.FEATURE_HUMIDITY_CONTROL)

        if raw_value is None:
            return HumidityControlMode.disabled

        return HumidityControlMode(raw_value)

    def set_feature_humidity_control(self, mode: HumidityControlMode) -> None:
        """Set the Humidy Control mode.

        `HumidityControlMode.smart_dry` is only available under `Cool` mode.
        `HumidityControlMode.continuous_dry`  is only available under `Dry` mode.
        """

        if mode != HumidityControlMode.disabled and self.operation_mode not in (
            OperationMode.cool,
            OperationMode.dry,
        ):
            raise GreeHumidityControlUnavailable(
                "Humidity Control is only available in Cool and Dry modes"
            )

        if (
            mode == HumidityControlMode.smart_dry
            and self.operation_mode is not OperationMode.cool
        ):
            raise GreeSmartDryUnavailable(
                "Smart Dry is only available in Cool operation mode"
            )

        if (
            mode is HumidityControlMode.continuous_dry
            and self.operation_mode is not OperationMode.dry
        ):
            raise GreeContinuousDryUnavailable(
                "Continuous Dry is only available in Dry operation mode"
            )

        # Sending the same mode again would reset Dwet to the lowest value and
        # lose the target of the user. Restore Entities does this at each start.
        if mode is self.feature_humidity_control:
            return

        match mode:
            case HumidityControlMode.disabled:
                target = 0

            case HumidityControlMode.target_dry:
                target = self._recall_humidity_target()

            case HumidityControlMode.smart_dry | HumidityControlMode.continuous_dry:
                # The Gree app sends the lowest target of the mode: 40 % (Dwet
                # 5) for smart in Cool, 30 % (Dwet 3) for continuous in Dry.
                low, high = self._humidity_target_range()
                target = gree_get_target_humidity_prop_from_p(low, low, high)

        self._state.update(
            {
                GreeProp.FEATURE_HUMIDITY_CONTROL: mode.value,
                GreeProp.FEATURE_HUMIDITY_TARGET: target,
            }
        )

    @property
    def feature_humidity_control_target(self) -> int:
        """Return the current set target humidity value."""

        raw_value: int | None = self._state.get(GreeProp.FEATURE_HUMIDITY_TARGET, 0)
        return gree_get_target_humidity_p(raw_value or 0)

    def set_feature_humidity_control_target(
        self, humidity_target_percentage: int
    ) -> None:
        """Set the target humidity percentage (in multiples of 5).

        Cool mode range: 40-80.
        Dry mode range: 30-70.
        """

        if self.feature_humidity_control is not HumidityControlMode.target_dry:
            raise GreeHumidityControlTargetUnavailable(
                "Humidity Control with a target humidity is only available in Normal Dry mode"
            )

        if self.operation_mode == OperationMode.cool:
            target = gree_get_target_humidity_prop_from_p(
                humidity_target_percentage, MIN_HUM_COOL_P, MAX_HUM_COOL_P
            )
        else:
            target = gree_get_target_humidity_prop_from_p(
                humidity_target_percentage, MIN_HUM_DRY_P, MAX_HUM_DRY_P
            )

        self._state.set(GreeProp.FEATURE_HUMIDITY_TARGET, target)
        self._remember_humidity_target(self.operation_mode, target)

    def _humidity_target_range(self) -> tuple[int, int]:
        """Return the lowest and highest target percentage of the current mode."""
        if self.operation_mode == OperationMode.cool:
            return MIN_HUM_COOL_P, MAX_HUM_COOL_P
        return MIN_HUM_DRY_P, MAX_HUM_DRY_P

    # The target humidity per mode. Turning Humidity Control off sends Dwet 0,
    # and a mode change turns it off, so target_dry would always start at the
    # lowest value. The integration keeps the last target of Cool and of Dry
    # in memory, until Home Assistant restarts.

    def _remember_humidity_target(self, mode: OperationMode, raw_value: int) -> None:
        """Keep the raw Dwet of target_dry for Cool or Dry."""
        if mode in (OperationMode.cool, OperationMode.dry):
            self._humidity_targets[mode] = raw_value

    def _learn_humidity_target(self, status: Mapping[str, Any]) -> None:
        """Remember a target the unit reports in target_dry.

        In smart and continuous Dwet is not a target of the user, so only
        target_dry counts.
        Values that wait to be sent or confirmed may mix two modes, so a status
        is skipped then.
        """
        if (
            GreeProp.FEATURE_HUMIDITY_TARGET not in status
            or self._state.pending
            or self.has_held_values
            or self._state.get(GreeProp.FEATURE_HUMIDITY_CONTROL)
            != HumidityControlMode.target_dry.value
            or (raw_value := self._state.get(GreeProp.FEATURE_HUMIDITY_TARGET)) is None
        ):
            return

        try:
            mode = self.operation_mode
        except ValueError:
            # An unknown mode must not make the poll fail.
            return

        self._remember_humidity_target(mode, raw_value)

    def _recall_humidity_target(self) -> int:
        """Return the raw Dwet to send when target_dry is turned on.

        That is the last target of the current mode, kept in the range of the
        mode, or the lowest value of the mode when there is none.
        """
        low, high = self._humidity_target_range()
        raw_value = self._humidity_targets.get(self.operation_mode)
        percentage = low if raw_value is None else gree_get_target_humidity_p(raw_value)
        return gree_get_target_humidity_prop_from_p(percentage, low, high)
