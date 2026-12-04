# Architecture

Everything lives under `custom_components/gree_custom/`. There are two layers. The protocol layer (`aiogree/`) knows the device and nothing about Home Assistant. The Home Assistant layer knows entities and config entries and calls into `aiogree/`.

## Protocol layer, `aiogree/`

No Home Assistant imports here.

| File | What it does |
|---|---|
| `api.py` | Wire protocol. `GreeProp`, `InfoProp` and `OtherProps` enums, pack builders, status and command requests, discovery, `StatusResult`. |
| `cipher.py` | `CipherV1` (AES-128 ECB) and `CipherV2` (AES-128 GCM). `EncryptionVersion` enum. |
| `transport.py` | `GreeBaseTransport` and `BindingInfo`. Shared request and listener logic. `request_json()` encrypts, sends, decrypts. Owns the binding: one `BindingInfo` (key, version, cipher) per controller MAC, shared by every device of that controller, see [protocol.md](protocol.md#one-bind-per-controller). `add_device()` and `remove_device()` track which devices use it. |
| `transport_udp.py` | Local UDP transport. Port 7000. A new socket per request, one request at a time, retries with backoff. |
| `transport_mqtt.py` | Gree Cloud MQTT transport, one broker per region. |
| `cloud_api.py` | Gree Cloud REST login and device list, one host per region. |
| `device.py` | `GreeDevice`. Binds, fetches info and status, pushes changes, exposes typed properties. |
| `device_api_client.py` | `DeviceApiClient`. Holds the transport and the controller MAC of one device. Binds through the transport and reads the key and cipher from it, so it does not keep its own. Runs the property queries. |
| `device_state.py` | `DeviceState`. Raw values, pending values, info values, which props are polled. |
| `helpers.py` | Encrypt and decrypt packs, temperature math, `TempOffsetResolver`, `redact_str`, `chunked`. |
| `const.py` | Protocol constants: `MAX_PACK_SIZE`, `MIN_PACK_PROPS`, `STATUS_CANARY_PROP`, `PROBE_TIMEOUT`, `STATUS_CANARY_PROP_MAX_REQUESTS`, temperature and humidity ranges. |
| `errors.py` | Exceptions. `GreeConnectionError` means no answer. `GreeProtocolError` means a bad answer. `GreeBindingError` means the key exchange failed. |

## Home Assistant layer

| File | What it does |
|---|---|
| `__init__.py` | Entry setup. Builds transports and devices, binds them, starts one `GreeCoordinator` per device. Creates and links the VRF controller devices, see [VRF controller device](#vrf-controller-device). |
| `coordinator.py` | `GreeCoordinator`. Polls on `scan_interval` and listens for status pushed by the device. Polls again every 2 s after a command while the device has not confirmed it, until the hold ends. |
| `setpoint_memory.py` | `SetpointMemory`. The target temperature of a device per mode, stored with its unit per device MAC. Used unless the `setpoint_memory` option is off: by the ducted unit of a zone controller for its zones, so a mode change works like one on the wall panel, and by a standalone or VRF unit for itself. The coordinators feed it after every read and send what it sets, and the climate entity keeps it in its restore state. It does no I/O and imports nothing from Home Assistant. See [protocol.md](protocol.md#target-temperatures-per-mode). |
| `config_flow.py` | Setup, reconfigure, reauth and YAML import flows. Local discovery, cloud login, device picker, per device options. Reconfigure is a menu over the same steps, see [config-entry.md](config-entry.md#reconfigure). `async_step_import` turns one validated YAML item into a config entry. |
| `config_schema.py` | `CONFIG_SCHEMA` for the `gree_custom:` block in `configuration.yaml`. Validates the YAML, normalizes the MAC addresses and fills the defaults. It also holds the form schemas that the config flow shows. |
| `migration.py` | Moves a 4.x setup (domain `gree`) to this integration: config entries, the `gree:` YAML block, and the device and entity registry rows. See [config-entry.md](config-entry.md#migration-from-4x). |
| `climate.py`, `switch.py`, `sensor.py`, `binary_sensor.py`, `number.py`, `select.py` | Entity platforms. |
| `entity.py`, `platform_helpers.py` | Base entity, availability logic, shared helpers. |
| `repairs.py` | Fix flow for the `legacy_entries` repair issue, which removes the disabled 4.x entries. |
| `services.py`, `services.yaml` | Services `get_prop_values` and `get_prop_values_all`. |
| `diagnostics.py` | Diagnostics download for the entry and for a device. Redacts keys and passwords. |
| `helpers.py` | Discovery addresses, IP recovery, config entry lookups, and `reconcile_vrf_controllers()`. |
| `const.py` | Config keys, defaults, mode maps, `CURRENT_CONF_VERSION`. |

Also in the repo root: `supported-devices.md`, `manual-configuration.yaml`, `hacs.json`.

## Discovery

Discovery runs before any device object exists, and it has its own path.

- `gree_discover_devices_local()` sends a `scan` broadcast and reads whatever
  answers inside the listen window. The window is a plain sleep, so it always
  takes the full timeout.
- `gree_discover_device_local()` scans one host.
- A host that answers with `subCnt` above zero is a VRF gateway. It is bound,
  asked for its sub-device list, and then left out of the result itself. Only
  the units behind it are returned. The list request has three forms, see
  [protocol.md](protocol.md#vrf-gateways).
- `gree_discover_devices_local()` handles the scan replies side by side, so
  one slow gateway does not hold up the others.

Both functions build their own `GreeUdpTransport` and neither closes it. The
socket opens on the first request and is closed again when the function returns,
because `asyncio_dgram` closes it in `__del__`. Measured over 12 discovery runs
in a row, the number of open file descriptors stayed flat, so nothing builds up.
An explicit `disconnect()` would still be clearer, because this leans on
reference counting rather than on the code saying what it means.

## How a device comes to life

`GreeDevice.bind_with_transport()` runs these steps in order:

1. Bind. Try the local transport first, then MQTT. Binding is the key exchange, see [protocol.md](protocol.md#encryption). Right after the key exchange, `probe_device_limits()` measures how many columns one status request may carry on this firmware, see [protocol.md](protocol.md#requests-and-batching).
2. `fetch_device_info()`. Asks for the `InfoProp` columns (MAC, name, model, firmware). If the reply has fewer values than columns, it asks again for one column per request, see [protocol.md](protocol.md#requests-and-batching).
3. `fetch_device_status()`. Asks for all polled `GreeProp` columns. The request is split into batches, see [protocol.md](protocol.md#requests-and-batching). Over MQTT the status is read a second time and both reads are merged, because the cloud can answer the first read with a late copy of an earlier reply. See [protocol.md](protocol.md#cloud).
4. `_remove_unsupported_props()`. Any prop the device did not return is removed from polling for the life of the object. If the device returned nothing at all, this raises `GreeProtocolError` instead, so setup fails and Home Assistant retries later. Where one value has several columns (the sensors, and the target temperature, its bit and the unit), it keeps one column per group and saves it on the device, which then reads and writes only that column. See [protocol.md](protocol.md#temperature). The compressor telemetry temperatures are only kept when they are not 0. The compressor frequency is kept when the unit answers it, also at 0, see [protocol.md](protocol.md#compressor-telemetry).
5. `DeviceState.apply_capabilities()`, at the end of step 4. It records what the device answered as the detected set, then drops from the poll list every prop that is not in the capabilities. See [Detection and capabilities](#detection-and-capabilities).

After that the coordinator calls `fetch_device_status()` every `scan_interval` seconds (default 60).

Entities are only created for props the device supports. A device with few features gets few entities. That is by design.

## VRF controller device

The indoor units behind one local VRF gateway are grouped under a controller device in the device registry. The device page of the gateway then shows the units under **Connected devices**.

- A sub-unit is a device whose `connection.local.mac_controller_local` is set and differs from its own MAC. The runtime `mac_address_controller` is not used, because for MQTT it comes from the cloud MAC.
- Every local controller MAC with at least one sub-unit gets one controller device. Its identifier is `(gree_custom, "controller_<mac>")`, its model is `VRF gateway`, and its name comes from the `vrf_controller` device translation.
- A zone controller gets the same controller device, with model `Zone controller` and the `zone_controller` translation. The `device_type` of a bound sub-unit decides which. With no bound sub-unit the registry keeps the last known model and name, and a new device gets the VRF label.
- The controller has no entities. Its `connections` hold the gateway MAC. Discovery never returns the gateway itself as a device, so no other device of this integration has that MAC.
- Its `sw_version` and `hw_version` come from the first bound sub-unit, because the firmware belongs to the WiFi module of the gateway. With no bound sub-unit the registry keeps the last known values.
- A cloud-only VRF has no local controller MAC, so it gets no controller device yet.

`reconcile_vrf_controllers()` in `helpers.py` does the work. Entry setup calls it twice. The first call, before the platforms are set up, creates the wanted controllers and removes the ones without a sub-unit. A wanted controller is never removed and created again, so its device id, user name and area survive a restart. The second call, after the platforms are set up, links each sub-unit with `async_update_device(via_device_id=...)`. The sub-unit devices only exist once their entities are added.

The link is set from setup code with `async_update_device(via_device_id=...)`, and not through `DeviceInfo`. This was needed while the floor was 2026.3, because there `DeviceInfo` only had `via_device`, a tuple. With the 2026.11 floor that reason is gone, so the link can move to `DeviceInfo` (`via_device_id`) or `ChildDeviceInfo` later. The sub-units are looked up in `async_entries_for_config_entry()`, because `async_get_device()` is deprecated in 2026.9. That call works on every version.

A user cannot delete the controller. `async_remove_config_entry_device()` raises the `remove_vrf_controller` error for it. After a sub-unit is deleted, the reconcile runs with the new device list, so a controller without sub-units goes away at once. The device diagnostics of a controller list the diagnostics of its sub-units.

## State model

State lives in `DeviceState`, one per device.

- `raw` is what the device last reported, as integers.
- `pending` is what we want to send next. `set()` writes here. Reads check `pending` first, then `held`, then `raw`.
- `held` is what was sent in the last commands to a VRF sub-unit and is not confirmed by the gateway yet. A hold ends when the device reports the sent value, or after 8 s. See [protocol.md](protocol.md#stale-state-after-a-command).
- `push_device_status()` sends the pending values in one command, moves them to `held`, and then refreshes `raw`.
- When the command fails, `push_device_status()` drops the sent values from `pending` and raises. The entities then show what the unit reports, and the failed values do not ride along in the next command (issue 633). A value set while the command was on its way is newer, so it stays (`DeviceState.drop_pending()`).
- `info` holds the `InfoProp` values as strings.
- `unknown` holds columns the device sent that we do not know. They show up in diagnostics.
- `supports(prop)` is true only if the prop is in `raw` and in the capability list. The beeper is never in `raw`, so it only needs the capability list.
- `detects(prop)` is true if the device answered the prop at bind, whatever the capability list. The beeper is always detected.
- `polled_properties` is the list that goes out on every poll. It only shrinks.

## Detection and capabilities

A device polls and writes only the props that its configured features and climate options need.

- The capability list comes from `device_capabilities()` in `platform_helpers.py`. It is every `GreeProp`, minus the props of the features in `ATTR_FEATURES_TO_PROP_MAP` that the user did not turn on. `Dwet` belongs to Humidity Control, together with `Dmod`. A prop that two features share, such as `Lig`, is kept when either one is on.
- The climate options leave out more props, but only when the option is set and empty. An option that is not set keeps its props, because the climate entity then uses its default list.
  - No HVAC modes: there is no climate entity, so `SetTem`, `TemRec`, `Add0.5` and `Add0.1` are left out. `Mod` is left out too, unless a feature that reads the mode is on: Sleep, Smart Heat 8°C, Energy Saving and Humidity Control check the mode before they turn on, Auxiliary Heat is only available in some modes, and Auto X-Fan acts in Cool. `StTem` and `StFahFlg` stay, because a zone uses them.
  - No fan modes: `WdSpd`, `Quiet` and `Tur` are left out. Without Quiet or Turbo in the list, `Quiet` or `Tur` is left out. A zone controller has turbo as a fan speed, so `WdSpd` stays while the list has any mode.
  - No vertical swing modes: `SwUpDn`. No horizontal swing modes: `SwingLfRig`.
  - Half degrees off: `Add0.5` and `Add0.1`. `TemRec` stays, because it is also the bit for whole degrees Fahrenheit. When the option is not set, both columns stay, because a zone then uses half degrees. The options form shows the field on `detects_half_degrees`, which ignores the capabilities.
- Some props are never left out: `Pow`, which the zone feature maps to, and every prop in `ATTR_SENSORS_TO_PROP_MAP`, such as `CompressorFqy`. The temperature units are in no feature and no option, so they stay too.
- Entry setup passes the list to `GreeDevice`. The config flow does not, so a device bound in the flow keeps every prop.
- Detection does not use the list. The bind asks for the full poll list and prunes on what the device answered. Only after that does `apply_capabilities()` take the other props out of the poll list.
- A second bind of the same object keeps the detection of the props outside the list, because it can no longer see them.
- `GreeDevice.supports_property()` uses the list, and decides on the entities and on what is written. `GreeDevice.detects_property()` does not. The options form uses it for the features field, the climate options and setpoint memory, because Edit device reuses the running device to skip a bind. A feature the user turned off, or an option left empty, is still offered there.
- A change of the features or the options reloads the entry, which builds the device again with the new list.
- The beeper columns are only sent with the beeper feature. The three features Sleep, Smart Heat 8°C and Energy Saving turn each other off, but only the ones the device supports. So no column outside the list is sent. Some units do not answer a command that holds the beeper columns or `StHt` (issue 633).

## Availability

An entity is available when the last coordinator poll succeeded and the device client reports itself available. One missed poll makes the entity unavailable until the next good poll. `disable_available_check` in the device options turns this off, and the entity is then always available.

`max_online_attempts` in the local connection options sets how many times one UDP request is retried. It does not set how many polls may fail in a row.

## Recovery

When a poll fails with `GreeConnectionError`, the coordinator runs `try_find_new_ip()`. That does a discovery broadcast, and if the device's MAC shows up with a new IP, the config entry is updated and the poll is retried once. A failed command is retried the same way: `GreeCoordinator.push_device_status()` first calls `GreeDevice.requeue_failed_values()`, because the failed push dropped its values from `pending`.
