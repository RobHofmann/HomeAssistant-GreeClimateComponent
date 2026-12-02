"""Gree climate integration init."""

# Standard library imports
from collections.abc import Mapping
import copy
import json
import logging
from typing import Any

from aiomqtt.exceptions import MqttConnectError

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CONF_TIMEOUT,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .aiogree.api import DeviceType
from .aiogree.cipher import EncryptionVersion
from .aiogree.device import GreeDevice
from .aiogree.errors import GreeConnectionError
from .aiogree.transport_mqtt import GreeMqttTransport
from .aiogree.transport_udp import GreeUdpTransport
from .config_schema import (
    CONFIG_SCHEMA as CONFIG_SCHEMA,
    options_without_temperature_step,
)

# Local imports
from .const import (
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
    CONF_HALF_DEGREES,
    CONF_MAC_CONTROLLER_CLOUD,
    CONF_MAC_CONTROLLER_LOCAL,
    CONF_MAX_ONLINE_ATTEMPTS,
    CONF_PREFER_CLOUD,
    CONF_RESTORE_STATES,
    CONF_SETPOINT_MEMORY,
    CONF_UID,
    CONFENTRY_ID_LOCAL_ONLY,
    CURRENT_CONF_MINOR_VERSION,
    CURRENT_CONF_VERSION,
    DEFAULT_CONNECTION_MAX_ATTEMPTS,
    DEFAULT_CONNECTION_TIMEOUT,
    DEFAULT_DEVICE_PORT,
    DEFAULT_DEVICE_UID,
    DEFAULT_DISABLE_AVAILABLE_CHECK,
    DEFAULT_ENCRYPTION_VERSION,
    DEFAULT_PREFER_CLOUD,
    DEFAULT_RESTORE_STATES,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SETPOINT_MEMORY,
    DEVICE_TYPE_AUTO,
    DOMAIN,
    ENCRYPTION_VERSION_AUTO,
    TO_REDACT,
)
from .coordinator import GreeConfigEntry, GreeCoordinator
from .helpers import (
    async_disconnect_transports,
    async_refresh_cloud_token,
    create_mqtt_transport,
    get_vrf_controller_mac,
    is_mqtt_auth_refusal,
    reconcile_vrf_controllers,
    try_find_new_ip,
)
from .migration import (
    async_migrate_legacy_registry,
    async_prepare_legacy_migration,
    async_remove_unprovided_entities,
    async_unload_legacy_entries,
)
from .services import async_setup_services
from .setpoint_memory import SetpointMemory, offers_setpoint_memory

ISSUE_DEVICE_CONNECTION_FAILED = "device_connection_failed"
ISSUE_YAML_IMPORT_FAILED = "yaml_import_failed"
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.HUMIDIFIER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Gree component."""

    async_setup_services(hass)

    # Bring over a 4.x setup, then set up the YAML entries
    items = await async_prepare_legacy_migration(
        hass, config, list(config.get(DOMAIN, []))
    )
    for gree_config in items:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "import"},
                data=gree_config,
            )
        )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: GreeConfigEntry) -> bool:  # noqa: C901
    """Set up Gree from a config entry."""

    # The title of a cloud entry holds the email, so log the unique id: the
    # user id of the account, or local_only.
    _LOGGER.info("Setup entry '%s': %s", entry.entry_id, entry.unique_id)
    _LOGGER.debug(
        "Setup entry '%s': data=%s",
        entry.entry_id,
        json.dumps(async_redact_data(entry.data, TO_REDACT)),
    )

    conf = entry.data
    if conf is None or not conf[CONF_DEVICES]:
        _LOGGER.info("No devices configured in entry %s", entry.unique_id)
        return True

    cloud_conf = conf.get(CONF_CLOUD) or {}
    # The stored token is refreshed at most once per setup
    token_refreshed = False
    device_configs: dict[str, Any] = conf[CONF_DEVICES]
    coordinators: dict[str, GreeCoordinator] = {}
    mqtt_transport: GreeMqttTransport | None = None
    local_transports: dict[str, GreeUdpTransport] = {}

    cleanup_device_connection_issues(hass, entry.entry_id, set(device_configs.keys()))

    # Stop the 4.x entries of these devices, so only one client talks to a unit
    await async_unload_legacy_entries(hass, entry)

    for mac, dev_config in device_configs.items():
        connection = dev_config.get(CONF_DEVICE_CONNECTION)
        options = dev_config.get(CONF_DEVICE_OPTIONS)
        if not connection or not options:
            _LOGGER.error("Bad data for device %s", mac)
            continue

        name = options.get(CONF_NAME)
        _LOGGER.debug("Creating device %s: %s", mac, name)

        connection_local = connection.get(CONF_DEVICE_CONNECTION_LOCAL, {})
        connection_cloud = connection.get(CONF_DEVICE_CONNECTION_CLOUD, {})

        mac_controller_local = connection_local.get(CONF_MAC_CONTROLLER_LOCAL)
        mac_controller_cloud = connection_cloud.get(CONF_MAC_CONTROLLER_CLOUD)

        if not mac_controller_local and not mac_controller_cloud:
            _LOGGER.error("Bad data for device %s. No controller MAC", mac)
            continue

        host = connection_local.get(CONF_HOST)
        port = connection_local.get(CONF_PORT, DEFAULT_DEVICE_PORT)
        uid = connection.get(CONF_UID, cloud_conf.get(CONF_UID, DEFAULT_DEVICE_UID))
        disable_available_check = connection.get(
            CONF_DISABLE_AVAILABLE_CHECK, DEFAULT_DISABLE_AVAILABLE_CHECK
        )
        max_online_attempts = connection_local.get(
            CONF_MAX_ONLINE_ATTEMPTS, DEFAULT_CONNECTION_MAX_ATTEMPTS
        )
        timeout = connection_local.get(CONF_TIMEOUT, DEFAULT_CONNECTION_TIMEOUT)
        scan_interval = connection.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        prefer_cloud = connection_cloud.get(CONF_PREFER_CLOUD, DEFAULT_PREFER_CLOUD)
        preferred_encryption_key = connection.get(CONF_ENCRYPTION_KEY)
        encryption_version_value = connection_local.get(
            CONF_ENCRYPTION_VERSION, DEFAULT_ENCRYPTION_VERSION
        )
        preferred_local_version = (
            None
            if encryption_version_value == ENCRYPTION_VERSION_AUTO
            else EncryptionVersion(int(encryption_version_value))
        )
        if host and port and mac_controller_local:
            if mac_controller_local not in local_transports:
                local_transports[mac_controller_local] = GreeUdpTransport(
                    ip_addr=host,
                    port=port,
                    max_retries=max_online_attempts,
                    timeout=timeout,
                )

        if mac_controller_cloud and cloud_conf and not mqtt_transport:
            _LOGGER.debug(
                "Creating MQTT transport for user %s", cloud_conf.get(CONF_UID)
            )

            mqtt_transport = create_mqtt_transport(cloud_conf)
            if mqtt_transport is None:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="no_account_info"
                )

        device = GreeDevice(
            name=name,
            mac_addr=mac,
            preferred_encryption_key=preferred_encryption_key,
            user_id=uid,
        )
        half_degrees = options.get(CONF_HALF_DEGREES)
        device.set_half_degrees(None if half_degrees is None else bool(half_degrees))
        device_type = options.get(CONF_DEVICE_TYPE, DEVICE_TYPE_AUTO)
        device.set_device_type_choice(
            None if device_type == DEVICE_TYPE_AUTO else DeviceType(device_type)
        )

        local_transport = (
            None if prefer_cloud else local_transports.get(mac_controller_local)
        )

        try:
            try:
                await device.bind_with_transport(
                    preferred_local_version=preferred_local_version,
                    local_controller_mac=mac_controller_local,
                    local_transport=local_transport,
                    mqtt_controller_mac=mac_controller_cloud,
                    mqtt_transport=mqtt_transport,
                )
            except MqttConnectError as err:
                if token_refreshed or not is_mqtt_auth_refusal(err):
                    raise

                # The stored token is no longer valid, log in again once
                token_refreshed = True
                cloud_conf = await _async_refresh_entry_token(hass, entry, cloud_conf)
                await async_disconnect_transports([mqtt_transport])
                mqtt_transport = create_mqtt_transport(cloud_conf)

                # The local transport failed already, so only MQTT is retried
                await device.bind_with_transport(
                    preferred_local_version=preferred_local_version,
                    local_controller_mac=mac_controller_local,
                    local_transport=None,
                    mqtt_controller_mac=mac_controller_cloud,
                    mqtt_transport=mqtt_transport,
                )
        except ConfigEntryAuthFailed:
            raise
        except MqttConnectError as err:
            # The broker's reason, so a user log shows why the login failed
            _LOGGER.warning(
                "Gree Cloud refused the MQTT connection for entry '%s': %s",
                entry.title,
                err,
            )
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="bad_credentials"
            ) from err
        except GreeConnectionError:
            if not await try_find_new_ip(hass, device, entry):
                _LOGGER.exception("Error setting up device %s", mac)
                create_device_connection_issue(hass, entry.entry_id, mac, name)
        except Exception as err:
            _LOGGER.exception("Error setting up device %s", mac)
            create_device_connection_issue(hass, entry.entry_id, mac, name)
            raise ConfigEntryNotReady from err
        else:
            delete_device_connection_issue(hass, entry.entry_id, mac)

            coordinators[mac] = GreeCoordinator(
                hass=hass,
                config_entry=entry,
                scan_interval=scan_interval,
                check_availability=not disable_available_check,
                restore_states=options.get(CONF_RESTORE_STATES, DEFAULT_RESTORE_STATES),
                device_config=dev_config,
                device=device,
            )
            await coordinators[device.mac_address].async_config_entry_first_refresh()

            _LOGGER.debug("Setup entry '%s': Bound to device %s", entry.entry_id, mac)

    # Clear MQTT Transport if not used
    if mqtt_transport and not any(
        (c.device.is_bound and isinstance(c.device.transport, GreeMqttTransport))
        for c in coordinators.values()
    ):
        await mqtt_transport.disconnect()

    entry.runtime_data = {}
    entry.runtime_data = coordinators

    _setup_setpoint_memory(coordinators)

    # Move the 4.x registry rows before the entities are created
    moved = await async_migrate_legacy_registry(hass, entry)

    # Create the VRF controller devices before their sub-units
    reconcile_vrf_controllers(hass, entry, device_configs, link_sub_units=False)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async_remove_unprovided_entities(hass, entry, moved)

    # The sub-unit devices exist now, link them to their controller
    reconcile_vrf_controllers(hass, entry, device_configs)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: GreeConfigEntry) -> bool:
    """Bring an entry of an older minor version up to date.

    Minor version 2 replaced the device option target_temp_step with
    half_degrees. An entry of another major version is refused, as Home
    Assistant did before this function existed.
    """
    if entry.version != CURRENT_CONF_VERSION:
        _LOGGER.error(
            "Entry '%s' has version %s, this release only reads version %s",
            entry.title,
            entry.version,
            CURRENT_CONF_VERSION,
        )
        return False

    if entry.minor_version < 2:
        data = copy.deepcopy(dict(entry.data))
        for dev_config in data.get(CONF_DEVICES, {}).values():
            options = dev_config.get(CONF_DEVICE_OPTIONS)
            if options is not None:
                dev_config[CONF_DEVICE_OPTIONS] = options_without_temperature_step(
                    options
                )
        hass.config_entries.async_update_entry(
            entry, data=data, minor_version=CURRENT_CONF_MINOR_VERSION
        )
        _LOGGER.info(
            "Entry '%s': the temperature step option is now Use half-degrees °C",
            entry.title,
        )

    return True


async def _async_refresh_entry_token(
    hass: HomeAssistant, entry: GreeConfigEntry, cloud_conf: Mapping[str, Any]
) -> dict[str, Any]:
    """Log in with the stored account and store the new token in the entry.

    The token is stored right after the login, because the login made the
    old token invalid. Raises ConfigEntryAuthFailed when the login fails.
    """
    try:
        new_cloud_conf = await async_refresh_cloud_token(cloud_conf, entry.title)
    except Exception as err:
        _LOGGER.warning(
            "Gree Cloud login with the stored account failed for entry '%s': %s",
            entry.title,
            err,
        )
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="bad_credentials"
        ) from err

    # This integration has no update listener, so this does not reload
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_CLOUD: new_cloud_conf}
    )
    return new_cloud_conf


def _setup_setpoint_memory(coordinators: dict[str, GreeCoordinator]) -> None:
    """Give the units with the setpoint_memory option a memory.

    The ducted unit of a zone controller shares it with its zones, as the wall
    panel does: they learn into it, and its mode change sets them. See
    setpoint_memory.py.
    """
    for coordinator in coordinators.values():
        device = coordinator.device
        if not offers_setpoint_memory(device) or not coordinator.device_config.get(
            CONF_DEVICE_OPTIONS, {}
        ).get(CONF_SETPOINT_MEMORY, DEFAULT_SETPOINT_MEMORY):
            continue

        coordinator.setpoint_memory = SetpointMemory()
        coordinator.zone_coordinators = [
            zone
            for zone in coordinators.values()
            if zone.device.device_type is DeviceType.ZONE
            and zone.device.mac_address_controller == device.mac_address_controller
        ]
        for zone in coordinator.zone_coordinators:
            zone.setpoint_memory = coordinator.setpoint_memory


async def async_unload_entry(hass: HomeAssistant, entry: GreeConfigEntry) -> bool:
    """Unload a config entry and close its connections.

    Every reload sets up new transports, so the old ones must close here.
    The coordinators unbind their devices first. Home Assistant calls their
    shutdown again after this, which then does nothing.
    """
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    # An entry without devices sets no runtime data
    coordinators: dict[str, GreeCoordinator] = getattr(entry, "runtime_data", {})
    transports = [c.device.transport for c in coordinators.values()]

    for coordinator in coordinators.values():
        try:
            await coordinator.async_shutdown()
        except Exception:
            _LOGGER.exception(
                "Error unbinding device %s", coordinator.device.mac_address
            )

    await async_disconnect_transports(transports)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: GreeConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Remove a device from a config entry."""

    # A controller has no config of its own, it goes with its last sub-unit
    if get_vrf_controller_mac(device_entry) is not None:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="remove_vrf_controller"
        )

    # Find MAC address for this device (from identifiers)
    mac: str | None = next(
        (
            identifier
            for domain, identifier in device_entry.identifiers
            if domain == DOMAIN
        ),
        None,
    )

    if mac is None:
        return False

    runtime_data: GreeCoordinator | None = config_entry.runtime_data.pop(mac, None)

    if not runtime_data:
        return False

    await runtime_data.async_shutdown()

    data: dict[str, Any] = dict(config_entry.data)
    device_configs: dict[str, Any] = data.get(CONF_DEVICES, {})
    new_device_configs = {k: v for k, v in device_configs.items() if k != mac}

    if len(new_device_configs) == len(device_configs):
        # Nothing to remove
        return False

    data[CONF_DEVICES] = new_device_configs

    device_registry = dr.async_get(hass)
    device_registry.async_remove_device(device_entry.id)

    if new_device_configs:
        # There are still other devices, update the entry
        updated = hass.config_entries.async_update_entry(config_entry, data=data)
        # Remove the controller at once when this was its last sub-unit
        reconcile_vrf_controllers(hass, config_entry, new_device_configs)
        return updated

    # No other devices, remove the entry if local
    if config_entry.unique_id == CONFENTRY_ID_LOCAL_ONLY:
        await hass.config_entries.async_remove(config_entry.entry_id)

    return True


def _device_issue_id(config_entry_id: str, device_id: str) -> str:
    return f"{ISSUE_DEVICE_CONNECTION_FAILED}_{config_entry_id}_{device_id}"


def create_device_connection_issue(
    hass: HomeAssistant,
    config_entry_id: str,
    device_id: str,
    device_name: str,
) -> None:
    """Create device connection issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _device_issue_id(config_entry_id, device_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_DEVICE_CONNECTION_FAILED,
        translation_placeholders={
            "device": device_name,
        },
    )


def delete_device_connection_issue(
    hass: HomeAssistant,
    config_entry_id: str,
    device_id: str,
) -> None:
    """Delete device connection issue."""
    ir.async_delete_issue(
        hass,
        DOMAIN,
        _device_issue_id(config_entry_id, device_id),
    )


def _yaml_import_issue_id(item_id: str) -> str:
    return f"{ISSUE_YAML_IMPORT_FAILED}_{item_id}"


def create_yaml_import_issue(
    hass: HomeAssistant,
    item_id: str,
    reason: str,
) -> None:
    """Create a YAML import issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _yaml_import_issue_id(item_id),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_YAML_IMPORT_FAILED,
        translation_placeholders={
            "item": item_id,
            "reason": reason,
        },
    )


def delete_yaml_import_issue(
    hass: HomeAssistant,
    item_id: str,
) -> None:
    """Delete a YAML import issue."""
    ir.async_delete_issue(
        hass,
        DOMAIN,
        _yaml_import_issue_id(item_id),
    )


def cleanup_device_connection_issues(
    hass: HomeAssistant,
    config_entry_id: str,
    configured_device_ids: set[str],
) -> None:
    """Cleanup all device connection issues for a given ConfigEntry which are not in its configuration."""
    registry = ir.async_get(hass)
    prefix = f"{ISSUE_DEVICE_CONNECTION_FAILED}_{config_entry_id}_"

    # Loop over a copy, the delete below changes the dict
    for domain, issue_id in list(registry.issues):
        if domain != DOMAIN or not issue_id.startswith(prefix):
            continue

        device_id = issue_id.removeprefix(prefix)

        if device_id not in configured_device_ids:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
