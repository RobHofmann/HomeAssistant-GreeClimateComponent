"""Schemas for the Gree integration.

`CONFIG_SCHEMA` validates the `gree_custom:` block in `configuration.yaml`,
fills the defaults and hands one item per config entry to the import flow.
The rest of the module holds the form schemas that the config flow shows.
"""

from collections.abc import Mapping
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import probatio
else:
    try:
        import probatio
    except ImportError:
        import voluptuous as probatio

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorDeviceClass
from homeassistant.const import (
    CONF_DISCOVERY,
    CONF_EMAIL,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_REGION,
    CONF_SCAN_INTERVAL,
    CONF_TIMEOUT,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .aiogree.api import DeviceType, GreeDiscoveredDevice, GreeProp
from .aiogree.cipher import EncryptionVersion
from .aiogree.cloud_api import GreeRegion
from .aiogree.device import GreeDevice
from .aiogree.helpers import gree_extract_macs
from .const import (
    ATTR_EXTERNAL_HUMIDITY_SENSOR,
    ATTR_EXTERNAL_TEMPERATURE_SENSOR,
    ATTR_FEATURES_TO_PROP_MAP,
    CONF_CLOUD,
    CONF_DEVICE_CONNECTION,
    CONF_DEVICE_CONNECTION_CLOUD,
    CONF_DEVICE_CONNECTION_LOCAL,
    CONF_DEVICE_OPTIONS,
    CONF_DEVICE_TYPE,
    CONF_DEVICES,
    CONF_DISABLE_AVAILABLE_CHECK,
    CONF_ENCRYPTION_KEY,
    CONF_ENCRYPTION_VERSION,
    CONF_EXTRA_SCAN_HOSTS,
    CONF_EXTRA_SCAN_NETWORKS,
    CONF_FAN_MODES,
    CONF_FEATURES,
    CONF_HALF_DEGREES,
    CONF_HVAC_MODES,
    CONF_MAC_CONTROLLER_CLOUD,
    CONF_MAC_CONTROLLER_LOCAL,
    CONF_MAX_ONLINE_ATTEMPTS,
    CONF_PREFER_CLOUD,
    CONF_RESTORE_STATES,
    CONF_SETPOINT_MEMORY,
    CONF_SWING_HORIZONTAL_MODES,
    CONF_SWING_MODES,
    CONF_TEMPERATURE_STEP,
    CONF_UID,
    DEFAULT_CONNECTION_MAX_ATTEMPTS,
    DEFAULT_CONNECTION_TIMEOUT,
    DEFAULT_DEVICE_PORT,
    DEFAULT_DEVICE_UID,
    DEFAULT_DISABLE_AVAILABLE_CHECK,
    DEFAULT_ENCRYPTION_KEY,
    DEFAULT_ENCRYPTION_VERSION,
    DEFAULT_FAN_MODES,
    DEFAULT_HVAC_MODES,
    DEFAULT_PREFER_CLOUD,
    DEFAULT_RESTORE_STATES,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SETPOINT_MEMORY,
    DEFAULT_SWING_HORIZONTAL_MODES,
    DEFAULT_SWING_MODES,
    DEVICE_TYPE_AUTO,
    DEVICE_TYPE_OPTIONS,
    DOMAIN,
    ENCRYPTION_VERSION_AUTO,
    GATTR_FEAT_HUMIDITY,
    GATTR_FEAT_QUIET_MODE,
    GATTR_FEAT_TURBO,
    MIN_SCAN_INTERVAL,
    OPT_IN_FEATURES,
    ZONE_ONLY_FEATURES,
)
from .helpers import get_entity_ids_from_unique_ids
from .setpoint_memory import offers_setpoint_memory

_LOGGER = logging.getLogger(__name__)

HEX_CHARACTERS = "0123456789abcdef"
VALID_MAC_LENGTHS = (12, 14)

VALID_ENCRYPTION_VERSIONS = [
    ENCRYPTION_VERSION_AUTO,
    *(str(version.value) for version in EncryptionVersion),
]
VALID_HVAC_MODES = [str(mode) for mode in DEFAULT_HVAC_MODES]
VALID_FAN_MODES = [*DEFAULT_FAN_MODES, GATTR_FEAT_TURBO, GATTR_FEAT_QUIET_MODE]
VALID_FEATURES = list(ATTR_FEATURES_TO_PROP_MAP)

MIN_TARGET_TEMP_STEP = 0.5
MAX_TARGET_TEMP_STEP = 5


def _clean_mac(value: Any, field: str) -> str:
    """Strip the separators from a MAC address and check that it is valid."""
    mac = str(value).replace(":", "").replace("-", "").strip().lower()

    if len(mac) not in VALID_MAC_LENGTHS or any(c not in HEX_CHARACTERS for c in mac):
        raise probatio.Invalid(
            f"{field} must be a MAC address of 12 or 14 hex characters "
            f"without separators, got '{value}'"
        )

    return mac


def _mac_controller_local(value: Any) -> str:
    """Validate the MAC address of the local controller."""
    return _clean_mac(value, CONF_MAC_CONTROLLER_LOCAL)


def _mac_controller_cloud(value: Any) -> str:
    """Validate the MAC address of the cloud controller."""
    return _clean_mac(value, CONF_MAC_CONTROLLER_CLOUD)


def _encryption_version(value: Any) -> str:
    """Validate the encryption version and return it as a string."""
    version = str(value)

    if version not in VALID_ENCRYPTION_VERSIONS:
        raise probatio.Invalid(
            f"{CONF_ENCRYPTION_VERSION} must be one of "
            f"{VALID_ENCRYPTION_VERSIONS}, got '{value}'"
        )

    return version


def _target_temp_step(value: Any) -> float:
    """Validate the target temperature step and return it as a float."""
    step = probatio.Coerce(float)(value)

    if step < MIN_TARGET_TEMP_STEP or step > MAX_TARGET_TEMP_STEP:
        raise probatio.Invalid(
            f"{CONF_TEMPERATURE_STEP} must be between "
            f"{MIN_TARGET_TEMP_STEP} and {MAX_TARGET_TEMP_STEP}, got {step}"
        )

    if step * 2 != int(step * 2):
        raise probatio.Invalid(
            f"{CONF_TEMPERATURE_STEP} must be a multiple of 0.5, got {step}"
        )

    return step


def half_degrees_from_temp_step(step: float) -> bool:
    """Tell if an old temperature step means "Use half-degrees °C".

    A step that is not a whole number, such as 0.5, can only reach half
    degrees. A whole step, such as 2, has no match and becomes off.
    """
    return not float(step).is_integer()


def options_without_temperature_step(options: Mapping[str, Any]) -> dict[str, Any]:
    """Replace the old target_temp_step option with half_degrees.

    An option half_degrees that is already there wins. The step itself is
    gone: the climate entity now takes its step from the unit and from
    half_degrees.
    """
    converted = dict(options)
    if CONF_TEMPERATURE_STEP not in converted:
        return converted

    step = converted.pop(CONF_TEMPERATURE_STEP)
    if CONF_HALF_DEGREES not in converted and half_degrees_from_temp_step(step):
        converted[CONF_HALF_DEGREES] = True
    return converted


def _yaml_temperature_step(options: dict[str, Any]) -> dict[str, Any]:
    """Accept target_temp_step in YAML, and turn it into half_degrees."""
    if CONF_TEMPERATURE_STEP not in options:
        return options

    _LOGGER.warning(
        "%s: target_temp_step is replaced by half_degrees: true or false. It"
        " still works for now, but please change your YAML",
        options.get(CONF_NAME),
    )
    return options_without_temperature_step(options)


CLOUD_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_EMAIL): cv.string,
        probatio.Required(CONF_PASSWORD): cv.string,
        probatio.Required(CONF_REGION): probatio.In(
            [region.value for region in GreeRegion]
        ),
    }
)

CONNECTION_LOCAL_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_MAC_CONTROLLER_LOCAL): _mac_controller_local,
        probatio.Required(CONF_HOST): cv.string,
        probatio.Optional(CONF_PORT, default=DEFAULT_DEVICE_PORT): cv.port,
        probatio.Optional(
            CONF_TIMEOUT, default=DEFAULT_CONNECTION_TIMEOUT
        ): cv.positive_int,
        probatio.Optional(
            CONF_ENCRYPTION_VERSION, default=DEFAULT_ENCRYPTION_VERSION
        ): _encryption_version,
        probatio.Optional(
            CONF_MAX_ONLINE_ATTEMPTS, default=DEFAULT_CONNECTION_MAX_ATTEMPTS
        ): cv.positive_int,
    }
)

CONNECTION_CLOUD_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_PREFER_CLOUD, default=DEFAULT_PREFER_CLOUD): cv.boolean,
        probatio.Optional(CONF_MAC_CONTROLLER_CLOUD): _mac_controller_cloud,
    }
)

CONNECTION_SCHEMA = probatio.Schema(
    {
        probatio.Optional(
            CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
        ): probatio.All(probatio.Coerce(int), probatio.Range(min=MIN_SCAN_INTERVAL)),
        probatio.Optional(
            CONF_DISABLE_AVAILABLE_CHECK, default=DEFAULT_DISABLE_AVAILABLE_CHECK
        ): cv.boolean,
        probatio.Optional(
            CONF_ENCRYPTION_KEY, default=DEFAULT_ENCRYPTION_KEY
        ): cv.string,
        probatio.Optional(CONF_UID, default=DEFAULT_DEVICE_UID): cv.positive_int,
        probatio.Optional(CONF_DEVICE_CONNECTION_LOCAL): CONNECTION_LOCAL_SCHEMA,
        probatio.Optional(CONF_DEVICE_CONNECTION_CLOUD): CONNECTION_CLOUD_SCHEMA,
    }
)

OPTIONS_SCHEMA = probatio.All(
    probatio.Schema(
        {
            probatio.Required(CONF_NAME): cv.string,
            probatio.Optional(CONF_DEVICE_TYPE): probatio.In(DEVICE_TYPE_OPTIONS),
            probatio.Optional(CONF_HVAC_MODES): probatio.All(
                cv.ensure_list, [probatio.In(VALID_HVAC_MODES)]
            ),
            probatio.Optional(CONF_FAN_MODES): probatio.All(
                cv.ensure_list, [probatio.In(VALID_FAN_MODES)]
            ),
            probatio.Optional(CONF_SWING_MODES): probatio.All(
                cv.ensure_list, [probatio.In(DEFAULT_SWING_MODES)]
            ),
            probatio.Optional(CONF_SWING_HORIZONTAL_MODES): probatio.All(
                cv.ensure_list, [probatio.In(DEFAULT_SWING_HORIZONTAL_MODES)]
            ),
            probatio.Optional(CONF_FEATURES): probatio.All(
                cv.ensure_list, [probatio.In(VALID_FEATURES)]
            ),
            # Replaced by half_degrees, still accepted, see _yaml_temperature_step
            probatio.Optional(CONF_TEMPERATURE_STEP): _target_temp_step,
            probatio.Optional(CONF_HALF_DEGREES): cv.boolean,
            probatio.Optional(ATTR_EXTERNAL_TEMPERATURE_SENSOR): cv.entity_id,
            probatio.Optional(ATTR_EXTERNAL_HUMIDITY_SENSOR): cv.entity_id,
            probatio.Optional(
                CONF_RESTORE_STATES, default=DEFAULT_RESTORE_STATES
            ): cv.boolean,
            probatio.Optional(
                CONF_SETPOINT_MEMORY, default=DEFAULT_SETPOINT_MEMORY
            ): cv.boolean,
        }
    ),
    _yaml_temperature_step,
)


def _add_connection_block(value: Any) -> dict[str, Any]:
    """Give a device an empty connection block when it has none."""
    if not isinstance(value, dict):
        raise probatio.Invalid("a device must be a mapping")

    if value.get(CONF_DEVICE_CONNECTION) is None:
        return {**value, CONF_DEVICE_CONNECTION: {}}

    return value


DEVICE_SCHEMA = probatio.All(
    _add_connection_block,
    probatio.Schema(
        {
            probatio.Required(CONF_DEVICE_CONNECTION): CONNECTION_SCHEMA,
            probatio.Required(CONF_DEVICE_OPTIONS): OPTIONS_SCHEMA,
        }
    ),
)


def _finish_devices(value: dict[str, Any]) -> dict[str, Any]:
    """Re-key the devices on the normalized MAC and fill the controller MACs.

    The key goes through `gree_extract_macs()`, the same function discovery
    uses, so it accepts separators, upper case, a VRF main device MAC that
    ends in `00`, and the `<mac>@<controller mac>` form for a VRF sub-device.
    A given `mac_controller_local` or `mac_controller_cloud` wins over the
    derived value.
    """
    devices: dict[str, Any] = {}

    for raw_key, device in value.items():
        mac, mac_controller = gree_extract_macs(str(raw_key))
        _clean_mac(mac, "device MAC address")

        if mac in devices:
            raise probatio.Invalid(f"device {mac} is listed more than once")

        connection = dict(device[CONF_DEVICE_CONNECTION])

        local = connection.get(CONF_DEVICE_CONNECTION_LOCAL)
        if local is None:
            connection[CONF_DEVICE_CONNECTION_LOCAL] = {}
        else:
            local = {CONF_MAC_CONTROLLER_LOCAL: mac_controller, **local}
            if len(local[CONF_MAC_CONTROLLER_LOCAL]) != 12:
                raise probatio.Invalid(
                    f"device {mac} is a VRF sub-device and its local controller "
                    "is another unit. Write the key as '<mac>@<controller mac>' "
                    f"or set {CONF_DEVICE_CONNECTION}.{CONF_DEVICE_CONNECTION_LOCAL}."
                    f"{CONF_MAC_CONTROLLER_LOCAL} to the 12 character MAC of the "
                    "unit that holds the network connection"
                )
            connection[CONF_DEVICE_CONNECTION_LOCAL] = local

        cloud = connection.get(CONF_DEVICE_CONNECTION_CLOUD)
        if cloud is None:
            connection[CONF_DEVICE_CONNECTION_CLOUD] = {
                CONF_PREFER_CLOUD: DEFAULT_PREFER_CLOUD,
                CONF_MAC_CONTROLLER_CLOUD: "",
            }
        else:
            connection[CONF_DEVICE_CONNECTION_CLOUD] = {
                CONF_MAC_CONTROLLER_CLOUD: mac_controller,
                **cloud,
            }

        devices[mac] = {**device, CONF_DEVICE_CONNECTION: connection}

    return devices


def _validate_item(value: dict[str, Any]) -> dict[str, Any]:
    """Check that every device of one item can be reached."""
    devices: dict[str, Any] = value[CONF_DEVICES]

    if not devices:
        raise probatio.Invalid(f"{CONF_DEVICES} must hold at least one device")

    has_account = value.get(CONF_CLOUD) is not None

    for mac, device in devices.items():
        connection = device[CONF_DEVICE_CONNECTION]
        has_local = bool(connection[CONF_DEVICE_CONNECTION_LOCAL].get(CONF_HOST))
        has_cloud = bool(
            connection[CONF_DEVICE_CONNECTION_CLOUD].get(CONF_MAC_CONTROLLER_CLOUD)
        )

        if not has_local and not (has_account and has_cloud):
            raise probatio.Invalid(
                f"device {mac} cannot be reached: it needs a "
                f"{CONF_DEVICE_CONNECTION}.{CONF_DEVICE_CONNECTION_LOCAL} block, "
                f"or a top level {CONF_CLOUD} account plus a "
                f"{CONF_DEVICE_CONNECTION}.{CONF_DEVICE_CONNECTION_CLOUD} block"
            )

    return value


def _validate_items(value: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Check that the items do not share an entry."""
    local_only_items = 0
    emails: set[str] = set()

    for item in value:
        cloud = item.get(CONF_CLOUD)

        if cloud is None:
            local_only_items += 1
            if local_only_items > 1:
                raise probatio.Invalid(
                    f"only one item may leave out the {CONF_CLOUD} block, "
                    "because all local-only devices share one config entry"
                )
            continue

        email = cloud[CONF_EMAIL]
        if email in emails:
            raise probatio.Invalid(
                f"the {CONF_CLOUD} account {email} is used by more than one item"
            )
        emails.add(email)

    return value


ITEM_SCHEMA = probatio.All(
    probatio.Schema(
        {
            probatio.Optional(CONF_CLOUD): CLOUD_SCHEMA,
            probatio.Required(CONF_DEVICES): probatio.All(
                {str: DEVICE_SCHEMA},
                _finish_devices,
            ),
        }
    ),
    _validate_item,
)

CONFIG_SCHEMA = probatio.Schema(
    {DOMAIN: probatio.All(cv.ensure_list, [ITEM_SCHEMA], _validate_items)},
    extra=probatio.ALLOW_EXTRA,
)


# Forms for the config flow

SETUP_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_DISCOVERY, default=["cloud", "local"]): SelectSelector(
            SelectSelectorConfig(
                options=["cloud", "local"],
                multiple=True,
                translation_key=CONF_DISCOVERY,
            )
        )
    }
)


def setup_cloud_schema(defaults_values: dict | None = None) -> probatio.Schema:
    """Build the form that asks for the Gree cloud account."""
    defaults = defaults_values or {}

    return probatio.Schema(
        {
            probatio.Required(
                CONF_EMAIL,
                default=defaults.get(CONF_EMAIL, ""),
            ): str,
            probatio.Required(
                CONF_PASSWORD,
                default=defaults.get(CONF_PASSWORD, ""),
            ): str,
            probatio.Required(
                CONF_REGION,
                default=defaults.get(CONF_REGION),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[region.value for region in GreeRegion],
                    multiple=False,
                )
            ),
        }
    )


def setup_local_schema(default_values: dict | None = None) -> probatio.Schema:
    """Build the form that asks for extra networks and hosts to scan."""
    defaults = default_values or {}

    return probatio.Schema(
        {
            probatio.Optional(
                CONF_EXTRA_SCAN_NETWORKS,
                description={
                    "suggested_value": defaults.get(CONF_EXTRA_SCAN_NETWORKS, [])
                },
            ): TextSelector(TextSelectorConfig(multiple=True, multiline=False)),
            probatio.Optional(
                CONF_EXTRA_SCAN_HOSTS,
                description={
                    "suggested_value": defaults.get(CONF_EXTRA_SCAN_HOSTS, [])
                },
            ): TextSelector(TextSelectorConfig(multiple=True, multiline=False)),
        }
    )


def setup_picker_schema(
    default: list[str] | str,
    options: dict[str, GreeDiscoveredDevice],
    multiple: bool = True,
) -> probatio.Schema:
    """Build the form that lets the user pick devices.

    With `multiple` set to False it shows a radio list to pick one device.
    """
    config = SelectSelectorConfig(
        options=[
            SelectOptionDict(value=m, label=d.friendly_name) for m, d in options.items()
        ],
        multiple=multiple,
    )
    if not multiple:
        config["mode"] = SelectSelectorMode.LIST

    return probatio.Schema(
        {probatio.Required(CONF_DEVICES, default=default): SelectSelector(config)}
    )


def setup_device_connection_options_schema(
    device_info: GreeDiscoveredDevice, default_values: dict | None = None
) -> probatio.Schema:
    """Build the form that asks how to connect to one device."""
    defaults: dict = default_values or {}
    defaults_local = defaults.get(CONF_DEVICE_CONNECTION_LOCAL, {})
    defaults_cloud = defaults.get(CONF_DEVICE_CONNECTION_CLOUD, {})

    return probatio.Schema(
        {
            probatio.Required(
                CONF_SCAN_INTERVAL,
                default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): probatio.All(
                probatio.Coerce(int), probatio.Range(min=MIN_SCAN_INTERVAL)
            ),
            probatio.Required(
                CONF_DISABLE_AVAILABLE_CHECK,
                default=defaults.get(
                    CONF_DISABLE_AVAILABLE_CHECK,
                    DEFAULT_DISABLE_AVAILABLE_CHECK,
                ),
            ): cv.boolean,
            probatio.Optional(
                CONF_ENCRYPTION_KEY,
                default=(
                    defaults.get(CONF_ENCRYPTION_KEY)
                    or device_info.key
                    or DEFAULT_ENCRYPTION_KEY
                ),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            probatio.Required(
                CONF_UID,
                default=defaults.get(CONF_UID, device_info.user_id),
            ): cv.positive_int,
            probatio.Required(CONF_DEVICE_CONNECTION_LOCAL): section(
                probatio.Schema(
                    {
                        probatio.Optional(
                            CONF_MAC_CONTROLLER_LOCAL,
                            default=(
                                defaults_local.get(CONF_MAC_CONTROLLER_LOCAL)
                                or device_info.mac_controller_local
                            ),
                        ): str,
                        probatio.Optional(
                            CONF_HOST,
                            default=(
                                defaults_local.get(CONF_HOST) or device_info.host or ""
                            ),
                        ): str,
                        probatio.Optional(
                            CONF_PORT,
                            default=(
                                defaults_local.get(CONF_PORT)
                                or device_info.port
                                or DEFAULT_DEVICE_PORT
                            ),
                        ): cv.port,
                        probatio.Required(
                            CONF_TIMEOUT,
                            default=defaults_local.get(
                                CONF_TIMEOUT, DEFAULT_CONNECTION_TIMEOUT
                            ),
                        ): cv.positive_int,
                        probatio.Required(
                            CONF_ENCRYPTION_VERSION,
                            default=defaults_local.get(
                                CONF_ENCRYPTION_VERSION, DEFAULT_ENCRYPTION_VERSION
                            ),
                        ): SelectSelector(
                            SelectSelectorConfig(
                                translation_key=CONF_ENCRYPTION_VERSION,
                                options=[
                                    ENCRYPTION_VERSION_AUTO,
                                    *(
                                        str(version.value)
                                        for version in EncryptionVersion
                                    ),
                                ],
                                mode=SelectSelectorMode.DROPDOWN,
                            )
                        ),
                        probatio.Required(
                            CONF_MAX_ONLINE_ATTEMPTS,
                            default=defaults_local.get(
                                CONF_MAX_ONLINE_ATTEMPTS,
                                DEFAULT_CONNECTION_MAX_ATTEMPTS,
                            ),
                        ): cv.positive_int,
                    }
                )
            ),
            probatio.Required(CONF_DEVICE_CONNECTION_CLOUD): section(
                probatio.Schema(
                    {
                        probatio.Required(
                            CONF_PREFER_CLOUD,
                            default=defaults_cloud.get(
                                CONF_PREFER_CLOUD,
                                DEFAULT_PREFER_CLOUD,
                            ),
                        ): cv.boolean,
                        probatio.Optional(
                            CONF_MAC_CONTROLLER_CLOUD,
                            default=defaults_cloud.get(CONF_MAC_CONTROLLER_CLOUD)
                            or device_info.mac_controller_mqtt,
                        ): str,
                    }
                )
            ),
        }
    )


def setup_device_options_schema(  # noqa: C901
    hass: HomeAssistant, device: GreeDevice, default_values: Mapping | None
) -> probatio.Schema:
    """Build the form that asks for the options of one device."""
    defaults = default_values or {}

    schema: dict = {}
    schema.update(
        {
            probatio.Required(
                CONF_NAME,
                default=defaults.get(CONF_NAME, device.name),
            ): str
        }
    )

    # A zone has no climate entity, so the climate options mean nothing there.
    is_zone = device.device_type is DeviceType.ZONE
    is_dehumidifier = device.device_type is DeviceType.DEHUMIDIFIER
    has_climate = not is_zone and not is_dehumidifier

    if device.device_type in (DeviceType.AC_UNIT, DeviceType.DEHUMIDIFIER):
        schema.update(
            {
                probatio.Required(
                    CONF_DEVICE_TYPE,
                    default=defaults.get(CONF_DEVICE_TYPE, DEVICE_TYPE_AUTO),
                ): SelectSelector(
                    config=SelectSelectorConfig(
                        options=DEVICE_TYPE_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_DEVICE_TYPE,
                    )
                ),
            }
        )

    if device.supports_property(GreeProp.OP_MODE) and has_climate:
        schema.update(
            {
                probatio.Optional(
                    CONF_HVAC_MODES,
                    default=defaults.get(CONF_HVAC_MODES, DEFAULT_HVAC_MODES),
                ): SelectSelector(
                    config=SelectSelectorConfig(
                        options=DEFAULT_HVAC_MODES,
                        multiple=True,
                        translation_key=CONF_HVAC_MODES,
                    )
                ),
            }
        )

    fan_mapping = {
        GreeProp.FAN_SPEED: DEFAULT_FAN_MODES,
        GreeProp.FEAT_TURBO_MODE: [GATTR_FEAT_TURBO],
        GreeProp.FEAT_QUIET_MODE: [GATTR_FEAT_QUIET_MODE],
    }
    valid_fan_modes: list[str] = []
    for prop, modes in fan_mapping.items():
        if device.supports_property(prop) and has_climate:
            valid_fan_modes.extend(modes)

    if valid_fan_modes:
        schema.update(
            {
                probatio.Optional(
                    CONF_FAN_MODES,
                    default=defaults.get(CONF_FAN_MODES, valid_fan_modes),
                ): SelectSelector(
                    config=SelectSelectorConfig(
                        options=valid_fan_modes,
                        multiple=True,
                        translation_key=CONF_FAN_MODES,
                    )
                ),
            }
        )

    if device.supports_property(GreeProp.SWING_VERTICAL) and not is_dehumidifier:
        schema.update(
            {
                probatio.Optional(
                    CONF_SWING_MODES,
                    default=defaults.get(CONF_SWING_MODES, DEFAULT_SWING_MODES),
                ): SelectSelector(
                    config=SelectSelectorConfig(
                        options=DEFAULT_SWING_MODES,
                        multiple=True,
                        translation_key=CONF_SWING_MODES,
                    )
                ),
            }
        )

    if device.supports_property(GreeProp.SWING_HORIZONTAL) and not is_dehumidifier:
        schema.update(
            {
                probatio.Optional(
                    CONF_SWING_HORIZONTAL_MODES,
                    default=defaults.get(
                        CONF_SWING_HORIZONTAL_MODES, DEFAULT_SWING_HORIZONTAL_MODES
                    ),
                ): SelectSelector(
                    config=SelectSelectorConfig(
                        options=DEFAULT_SWING_HORIZONTAL_MODES,
                        multiple=True,
                        translation_key=CONF_SWING_HORIZONTAL_MODES,
                    )
                ),
            }
        )

    valid_features = []
    for feat, props in ATTR_FEATURES_TO_PROP_MAP.items():
        if feat in ZONE_ONLY_FEATURES and not is_zone:
            continue
        if feat == GATTR_FEAT_HUMIDITY and is_dehumidifier:
            continue
        if all(device.supports_property(p) for p in props):
            valid_features.append(feat)

    if valid_features:
        schema.update(
            {
                probatio.Optional(
                    CONF_FEATURES,
                    # Defaults copied from another device may hold features
                    # this one does not have. A new device starts without the
                    # opt-in features.
                    default=[
                        feature
                        for feature in defaults.get(
                            CONF_FEATURES,
                            [f for f in valid_features if f not in OPT_IN_FEATURES],
                        )
                        if feature in valid_features
                    ],
                ): SelectSelector(
                    config=SelectSelectorConfig(
                        options=valid_features,
                        multiple=True,
                        translation_key=CONF_FEATURES,
                    )
                )
            }
        )

    # Only for a unit that answers a half degree column: TemRec, StFahFlg,
    # Add0.5 or Add0.1. Answering is no proof of support, so it stays a choice.
    # On by default for a zone, see GreeDevice.default_half_degrees.
    if device.supports_half_degrees:
        schema.update(
            {
                probatio.Required(
                    CONF_HALF_DEGREES,
                    default=defaults.get(
                        CONF_HALF_DEGREES, device.default_half_degrees
                    ),
                ): cv.boolean
            }
        )

    schema.update(
        {
            probatio.Optional(
                ATTR_EXTERNAL_TEMPERATURE_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        ATTR_EXTERNAL_TEMPERATURE_SENSOR, ""
                    )
                },
            ): EntitySelector(
                config=EntitySelectorConfig(
                    domain=SENSOR_DOMAIN,
                    device_class=SensorDeviceClass.TEMPERATURE,
                    multiple=False,
                    exclude_entities=get_entity_ids_from_unique_ids(
                        hass,
                        SENSOR_DOMAIN,
                        [
                            f"{device.mac_address}_indoor_temperature",
                            f"{device.mac_address}_outdoor_temperature",
                        ],
                    ),
                )
            ),
            probatio.Optional(
                ATTR_EXTERNAL_HUMIDITY_SENSOR,
                description={
                    "suggested_value": defaults.get(ATTR_EXTERNAL_HUMIDITY_SENSOR, "")
                },
            ): EntitySelector(
                config=EntitySelectorConfig(
                    domain=SENSOR_DOMAIN,
                    device_class=SensorDeviceClass.HUMIDITY,
                    multiple=False,
                    exclude_entities=get_entity_ids_from_unique_ids(
                        hass,
                        SENSOR_DOMAIN,
                        [
                            f"{device.mac_address}_room_humidity",
                        ],
                    ),
                )
            ),
            probatio.Required(
                CONF_RESTORE_STATES,
                default=defaults.get(CONF_RESTORE_STATES, DEFAULT_RESTORE_STATES),
            ): cv.boolean,
        }
    )

    # On the ducted unit of a zone controller it is for all of its zones
    if offers_setpoint_memory(device):
        schema.update(
            {
                probatio.Required(
                    CONF_SETPOINT_MEMORY,
                    default=defaults.get(CONF_SETPOINT_MEMORY, DEFAULT_SETPOINT_MEMORY),
                ): cv.boolean,
            }
        )

    return probatio.Schema(schema)
