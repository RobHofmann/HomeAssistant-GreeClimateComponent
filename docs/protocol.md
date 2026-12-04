# Protocol notes

Facts about how Gree devices behave on the wire. Most of these are not visible from the code, and several were learned from real units. Where a fact comes from one specific unit, it says so.

## Encryption

- V1 is AES-128 ECB. Binding uses the generic key `GREE_GENERIC_DEVICE_KEY_ECB`. The device answers the bind with its own key. All later packs use that key.
- V2 is AES-128 GCM with a fixed IV (`GCM_IV`) and a `tag` field in the packet.
- `EncryptionVersion.V1 = 1`, `V2 = 2`. In config, `"0"` means auto detect: try V1, then V2.
- V2 is only used locally. Over MQTT (cloud) the device always uses V1.
- So a bind over MQTT tries V1 only, with no fallback to V2 (`bind_fallback` is False on `GreeMqttTransport`). The bind goes to the Gree relay server, not to the unit, and the relay server uses V1 for every unit. A V2 attempt would only cost a timeout. A bind never tries one version twice: every attempt uses the generic key of its version, and the device key is only compared after the bind. With the fallback (UDP), the given version comes first, then the other one.
- A device silently drops any pack it cannot decrypt. No reply is the normal sign of a wrong key, not an error message.

## Requests and batching

- Every request is one UDP datagram with a JSON envelope and an encrypted `pack`. `transport.request_json()` does the encrypt, send, receive, decrypt.
- Status requests are split into batches in `gree_get_status()`. A batch closes when it would pass `MAX_PACK_SIZE` (512 bytes before encryption) or the column limit passed in as `max_props`, whichever comes first.
- Some firmwares cap the number of columns per request. `U-CS532Z(LT)V3.75` answers 29 columns, returns an empty result for 30, and stops replying at 31 or more. Pack size and the names of the columns play no role: `Pow` repeated 30 times in a 258 byte packet fails the same way.
- The limit differs per firmware, so `DeviceApiClient.probe_device_limits()` measures it once, right after binding. A probe asks for `STATUS_CANARY_PROP` (`Pow`, which every unit answers) plus distinct throw-away names (`X00`, `X01`, ...). Distinct names matter: a device may merge repeated names before it counts them. Each probe is one request with one attempt and `PROBE_TIMEOUT` (5 s), so a unit that goes silent on a too large request does not stall the bind.
- A probe passes when `Pow` comes back and no column with an empty name comes back. Anything else fails: no reply, an empty result, or an error. The empty name is how some firmwares mark a request they had to cut short (seen: 65 columns asked, 64 answered plus one column named `""`).
- The first probe asks for as many columns as the default poll has (`POLLED_PROPS`, 40 today: every `GreeProp` except the two beeper props). Passing that probe means no limit affects anything the component sends; it does not mean the device has no limit at all. The bind always asks for this full list, so the probe size fits; later polls only hold the props of the configured features, see [architecture.md](architecture.md#detection-and-capabilities). If it passes there is no limit worth keeping and `max_props` stays `None`. If it fails, a binary search between `MIN_PACK_PROPS` and the first failing size minus one looks for the largest size that still passes. If even `MIN_PACK_PROPS` fails, the limit is set to `MIN_PACK_PROPS` and one warning is logged; the device is most likely answering nothing at all, which the empty status guard in `GreeDevice` then catches.
- The result lives on the client and is reset on unbind, so a rebind measures again. Cost: one tiny request on a device without a limit, about five on a device with one. A probe that gets no reply costs 5 s.
- A unit can have both limits at once. The `U-CS532Z(LT)V3.75` unit caps at 29 columns and also stops replying at about 800 bytes in one packet, which matches the "about 760 bytes unencrypted" note above `MAX_PACK_SIZE`. The 512 byte cap keeps normal polls far below the size limit; the measured column limit handles the other one.
- To measure a unit, run `tools/probe_status_limit.py --host <ip>` from the repo root. It sends `Pow` repeated N times (growing count, tiny packets) and then 10 columns with padded names (growing bytes, fixed count), each as exactly one packet, and prints where each run first fails. See [development.md](development.md#tools).
- A device may return fewer columns than asked. That is normal. The missing columns are reported in `StatusResult.missing_props`. Because of this, values and columns can only be matched inside one response, never across responses.
- A device may return `r=200` with empty `cols` and `dat`. That means "no data", not "nothing is supported". `_remove_unsupported_props()` raises `GreeProtocolError` when the very first status comes back empty, so setup fails and retries instead of leaving a device with nothing to poll.
- Some props are never answered at all, not even with an empty result. The request times out and the device is fine right after. Seen on one firmware: `ElcDatDte`, `ElcDatHor`, `ElcDatMth`. This is why the diagnostic services pass `max_attempts=1` (one timeout per ignored prop instead of timeout x retries). It is also why `query_props()` with `error_as_missing` checks the device after a request that gets no answer (`GreeConnectionError`). It sends one canary request for `STATUS_CANARY_PROP` (`Pow`), with at most `STATUS_CANARY_PROP_MAX_REQUESTS` (2) attempts of `PROBE_TIMEOUT` (5 s) each. If the canary gets no answer, the device stopped talking and the error is raised. If the canary is answered, the props of the failed request are reported missing and the sweep goes on. Other errors, such as a bad answer, skip the canary and also report the props as missing.
- A normal poll does not use `error_as_missing`, so it sends no canary. A request that gets no answer raises at once and marks the device unavailable. A canary there would only add up to 10 s and a warning to every poll of a unit that is switched off.
- A command reply (`t: res`) echoes `opt` and `p`, and can also hold `val`. A VRF gateway puts `None` in `val` for a prop it does not know (seen in issue 545: `Buzzer_ON_OFF` and `BuzzerCtrl`), while it does set the other props. `gree_set_status()` only checks that `val` has the same length as `p`, so `None` there does not fail the command.
- Request rate is not a problem. 600 back-to-back single-prop requests were answered without a drop.
- The device does not type its values. `InfoProp` values can come back as `int` (seen: `ModelType` as `32768`) while others are `str`. `gree_process_status_pack()` casts every column and value to `str` for that reason.
- A device may name more columns than it sends values for. Seen on a GCM unit (Smart One, firmware V2.11) for the `InfoProp` request: `cols=10`, `dat=9`. The values are matched to the names by position, so a gap moves every value after it to the wrong name. `gree_process_status_pack()` raises `GreeProtocolError` ("Malformed response") for that reason and does not guess. `fetch_device_info()` then asks for the info columns again, one column per request, with `error_as_missing` and `max_attempts=1`. A column without a value comes back alone with an empty `dat`, and is reported missing.

## Temperature

- `SetTem` is a whole number of degrees. `TemRec` adds the half degree.
- The target temperature, its bit and the unit each come in two columns, in order of preference: `SetTem` and `StTem` (`TARGET_TEMPERATURE_1` and `_2`), `TemRec` and `StFahFlg` (`TARGET_TEMPERATURE_BIT_1` and `_2`), `TemUn` and `TemUnit` (`TARGET_TEMPERATURE_UNIT_1` and `_2`). Like the sensor groups, `_remove_unsupported_props()` keeps the first column of each group that the device answers, and the device reads and writes only that one. 0 is a valid value in all three groups (`StTem` 0 is 16 °C), so only a column the device does not answer counts as missing (`missing_value=-1`).
- The bit is only sent to a device that answers one. That was already so: `DeviceState.set()` drops a column the device did not answer, so a device without a bit gets whole degrees either way. `set_target_temperature()` now leaves it out by itself, so the `is unsupported` error is no longer logged.
- Some devices report sensor temperatures with a +40 offset. `TempOffsetResolver` in `aiogree/helpers.py` detects this from the values it sees. It keeps the lowest and highest raw value until the next start, and decides when one of the two readings puts them outside a window of plausible values (plus a margin of 2). Until then it is undecided.
  - The room sensor (`TemSen` or `EnvTem`) uses the window -15 to 40 °C. While undecided (raw 23 to 42), it assumes no offset. Some units send `TemSen` in plain °C: issue 246, fixed in PR 248, and tomikaa87/gree-remote#31 (newer firmware without the offset). With "assume offset", such a unit at 25 °C would show -15 °C.
  - The outdoor sensor (`TemsSenOut` or `OutEnvTem`) uses the window -40 to 60 °C (`OUTDOOR_TEMPERATURE_WINDOW_C` in `device.py`). -40 is the lowest value the offset can carry (raw 0), so a raw 0 does not decide. 60 covers a sensor in full sun. So only raw values above 62 (offset) or below -2 (no offset) decide. While undecided, the outdoor sensor follows the decision of the room sensor, and assumes the offset when the room sensor is undecided too. This is the same rule as for the compressor and coil temperatures below. Before, the outdoor sensor used the room window and assumed no offset, so raw 39 showed 39 °C instead of -1 °C (reported on PR 587). The Gree app always takes 40 off `TemSen` and `TemsSenOut`.
  - The room decision is read through `GreeDevice._room_has_offset()`, which evaluates the room value first. Each sensor entity reads its own property, so the outdoor or a coil value can come first in a poll.
- Fahrenheit uses the protocol's own lookup table, not a formula.
- The room temperature comes from `TemSen` or `EnvTem`, in that order, and the outdoor temperature from `TemsSenOut` or `OutEnvTem` (issue 592). `_remove_unsupported_props()` keeps the first column of each pair that answers a value other than 0.
  - Many units answer both room columns. In Fan, Cool and Off with another mode selected, the two are equal. With Heat selected, `TemSen` reads about 3 °C below `EnvTem`, also while the unit is off. Reports on issue 592 show this on several firmwares (V2.11, V1.45).
  - The unit regulates on `TemSen`: in Heat, the compressor slows down when `TemSen` reaches the target, while `EnvTem` is still 3 °C above it. The Gree app shows `TemSen`, and 4.x used it too. With `EnvTem`, the room shown in Home Assistant stayed 3 °C above the target while the unit idled.
  - `TemSen` is not always closer to the room. While the unit heats, it matched a reference sensor in the room on one unit, and `EnvTem` did on another unit. With Heat selected and the unit off, `TemSen` read about 2 °C low. On some units `EnvTem` did not move and was equal to `SetTem` + 40. There is no option to pick the column: the integration shows what the unit regulates on.
  - The outdoor pair was equal in every report. `TemsSenOut` comes first to follow the Gree app.
  - Humidity keeps its order, `DwatSen` then `HumSen`. In Heat, `DwatSen` is the mode-corrected value (about 8 % above `HumSen`), so it goes with `TemSen`.
  - `InEvaTem` used to be the second room column, but it is the coil of the indoor unit, not the room (issue 556).

### Compressor telemetry

- Some units report four extra columns: `CompressorFqy` (compressor frequency, in Hz), `CompressorTem` (compressor temperature), `InEvaTem` (indoor coil) and `OutEvaTem` (outdoor coil). They are `SENSOR_COMPRESSOR_*` and `SENSOR_*_COIL_TEMPERATURE` in `GreeProp`. The dev unit (`U-CS532Z(LT)V3.75`) leaves all four out of its reply.
- The rule (from the maintainers in issue 556): a column counts only when the unit answers it with a value other than 0. `_remove_unsupported_props()` drops each temperature column that is missing or 0.
- `CompressorFqy` is 0 while the compressor rests, so a 0 at bind does not mean the unit lacks it. The column is kept when the unit answers it, also at 0. "Has compressor data" (`GreeDevice.has_compressor_data`) means that `CompressorFqy` was kept.
- Some units report `CompressorTem` but answer `CompressorFqy` with 0 at all times, also while the compressor runs (issue 615, ModelType 2168684544). Before issue 615 was fixed, a 0 frequency was kept when the unit reported `CompressorTem`, so these units showed idle for ever. So the frequency is now the opt-in feature Compressor Running (`GATTR_COMPRESSOR_RUNNING`, in `OPT_IN_FEATURES`). Without it, Home Assistant creates no Compressor Frequency or Compressor Running entity, and `GreeCoordinator.compressor_running` returns None, so the action follows the mode.
- With the feature on, `GreeDevice.compressor_running` only trusts a 0 as "stopped" after the frequency was above 0 at least once since the bind. Until then it returns None (unknown), and the action follows the mode. The flag (`compressor_frequency_seen`) is set from every polled and pushed status. The cost: a unit that really rests at bind shows the action of its mode, not idle, until its compressor starts once. After a restart, this starts again.
- With the feature on, the coordinator checks the frequency (`GreeCoordinator._check_compressor_frequency()`). When the compressor should run for 60 minutes in a row (`COMPRESSOR_CHECK_TIME`), and its frequency was never above 0 since the start, it raises the repair issue `compressor_frequency_zero`. The compressor should run when the unit is on in Cool with the room at least 2 °C above the target, or in Heat with the room at least 2 °C below it (`COMPRESSOR_CHECK_DELTA_C`). Near the target, a working compressor can rest for an hour, so that time does not count (from the review of PR 619). Other modes do not count. Without a room temperature from the unit, the check does not run: no warning is better than a false one. The issue asks the user to turn the feature off. A frequency above 0 removes it. The issue is also removed at every start, because the check starts again.
- The temperatures are always in Celsius (confirmed by the maintainers). Whether they carry the offset of 40 is not certain, so `TempOffsetResolver` detects it, as for `TemSen` and `OutEnvTem`. Each column has its own resolver, with a wider window of plausible values (`TELEMETRY_TEMPERATURE_WINDOWS_C` in `device.py`), because a coil runs far below or above the room and a compressor gets hot. A wide window leaves many values undecided (48 is 48 or 8 °C). While undecided, these columns follow the room sensor: when the room resolver has decided, its answer is used, because a unit whose room sensor has the offset most likely has it here too. When the room sensor is undecided as well, the offset is assumed (`assume_offset=True`). The outdoor sensor uses the same rule with its own window; the room sensor keeps "no offset" while undecided (see Temperature above).
- One report said `OutEnvTem` and `CompressorTem` are always in Fahrenheit, whatever `TemUn` says (davo22/homeassistant-gree-cloud PR 28). The test there could not tell Fahrenheit from Celsius plus 40: both ignore `TemUn`. The maintainers confirm Celsius.
- `hvac_action` comes from `gree_hvac_action()` in `climate.py`. Without compressor data it follows the HVAC mode: Cool is cooling, Heat is heating, Dry is drying, Fan only is fan, Off is off. With compressor data and the feature Compressor Running on, a stopped compressor is idle in Cool, Heat, Dry and Auto. A frequency that was never above 0 since the bind does not count as stopped (see above). Fan only never needs the compressor, so it stays fan. Auto with a running compressor, or without compressor data, has no action (unknown): the unit does not report whether it cools or heats. The room and target temperature are not used, because a unit keeps working a few degrees past its target (from the maintainers): a heating unit can be well above its target, so a comparison would show idle or even cooling. On a multi-split, one outdoor unit serves several indoor units and the protocol only says that the compressor runs, not for which indoor unit, so every indoor unit in Heat or Cool shows the action of its mode.

## Quiet

- The component writes `Quiet` 2 to turn Quiet on and 0 to turn it off, as the Gree app does. Many units ignore `Quiet` 1 (issue #491). The value is `QUIET_ON` in `aiogree/api.py`.
- On read, any value other than 0 means Quiet is on. Units report 1 or 2. A user report suggests that on some remotes 1 is "auto quiet" and 2 is "quiet now", but this is not confirmed.
- Choosing Quiet does not send `WdSpd`. The app sends only `Quiet`, and a unit that supports Quiet sets `WdSpd` 1 by itself, with `Quiet` 1 and 2 alike.
- Quiet and Turbo exclude each other, as in the app. `set_feature_quiet(True)` sends `Tur` 0, and `set_feature_turbo(True)` sends `Quiet` 0, each only when the unit has that column. Turning one off leaves the other as it is.
- A unit that answers 1 after a write of 2 keeps the hold until `HELD_VALUE_TTL` runs out. Both values read as on, so the user sees no difference.

## Auxiliary heat

- `AssHt` (`FEAT_AUXILIARY_HEAT`) holds the mode of the electric heater: 0 off, 1 always on, 2 auto. These values were checked against the Gree+ app on one unit, in 4.x PR #539. Other models may use other values. A value outside 0 to 2 reads as no mode.
- 4.x asked for `AssHt` once before it added it to the poll, because 4.x matched values to columns by position, and a unit that left the column out shifted every value after it. Here no probe is needed: values are matched by name inside one response, and the first poll drops the column on a unit that does not answer it. A gateway that answers an empty string is dropped too, because the value is not a number.

### Half degrees Celsius

Units carry the half degree in different columns. Seen so far:

- The bit (`TemRec`, or `StFahFlg` on a zone). In Fahrenheit it picks the value from the table, see below. Many units take it as the half degree in Celsius.
- `Add0.5` (`TARGET_TEMPERATURE_HALF_C`), 0 or 1. Seen on a split unit that ignores `TemRec` writes (PR 537).
- `Add0.1` (`TARGET_TEMPERATURE_TENTHS_C`), a tenths digit 0 to 9. The unit rounds it to the nearest half degree: 1 gives .0, 3 gives .5, 8 carries into `SetTem`. Seen on a GR-Gcloud VRF gateway, which answers `TemRec` with `""` and makes `Add0.5` follow `Add0.1` (PR 568).

Answering a column is no proof that the unit uses it. One unit answers all three with 0 but does not support all of them (issue 569). So no single preferred column works for every known unit, and the code writes all of them:

- `Add0.5` and `Add0.1` are normal `GreeProp` columns. They are polled, and the first poll drops them on a unit that does not answer them (an empty answer counts as not answered).
- `set_target_temperature()` writes every half degree column the unit answers, in the same command as `SetTem`. A half degree in Celsius is the bit 1, `Add0.5` 1 and `Add0.1` 5. A whole degree is 0 in all of them, so a half degree set with a remote is cleared. In Fahrenheit the bit comes from the table and `Add0.5` and `Add0.1` are 0.
- `target_temperature` reads a half degree in Celsius when any answered column is not 0. A column the unit ignores reads 0, so it does no harm. In Fahrenheit only the bit is read.
- `GreeDevice.set_half_degrees()` is the user option "Use half-degrees °C" (`half_degrees` in the device options). Without a stored choice, `default_half_degrees` decides: on for a zone of a zone controller, which takes the half degree in `StFahFlg`, and off for every other unit. Off, Celsius goes to the nearest whole degree, with a half going up (22.5 gives 23). The read side does not change, so a half degree set with a remote still shows.
- `supports_half_degrees` is true when the unit answers one of the columns. The options form only offers the checkbox then. `target_temperature_step` is 0.5 in Celsius with the option on, and 1 otherwise. The climate entity and the zone number take their step from it.
- No retry loop: nothing resends a value the unit did not take. A sub-unit holds the sent values for at most `HELD_VALUE_TTL`, see [Stale state after a command](#stale-state-after-a-command), then shows what the unit reports. A column the unit ignores is only sent again with the next temperature command. `has_pending_updates` compares with the reported value, so it does not cause a push by itself.
- A unit can store a column it ignores. Measured on `U-CS532Z(LT)V3.75`, whose remote only has whole degrees: it answers `TemRec`, `Add0.5` and `Add0.1` with 0. After 22.5 is sent, it keeps `TemRec` 1 and `Add0.5` 1 and sets `Add0.1` back to 0 itself. Its display shows 22. A whole degree clears all three again. So on such a unit, with the option on, Home Assistant shows 22.5 while the unit most likely runs at 22. The read side cannot tell, because the unit reports the half itself. This is why the option is off by default and the user docs say to turn it on only when the remote or the Gree app has half degrees. When the option goes off again, the stored half stays until Home Assistant sends the next whole degree. It is still not tested whether the unit of PR 537 accepts `TemRec` 1 together with `Add0.5` 1.

### Temperature unit

`TemUn` (or `TemUnit`) switches the unit between Celsius and Fahrenheit, but `SetTem` is always whole degrees Celsius. Only the bit picks the Fahrenheit degree from the table. So `supports_temperature_unit_change` needs the unit column and a bit column. Without a bit the unit is Celsius only: `target_temperature_unit` is always Celsius, and the **Temperature Units** select is not created. Home Assistant converts the value for a user who shows Fahrenheit. The AC unit of a zone controller is the exception: it has no bit of its own (it drops `StFahFlg`, see [Zone controllers](#zone-controllers)), but its `TemUnit` switches the whole system and the zones do have the bit.

## UV lamp

- `UvcControl` (`FEAT_UV_LAMP`) turns the UV lamp on (1) or off (0). It is separate from `Health` (cold plasma). On a Gree Smart One unit (issue 585), the remote button cycles plasma, UV, both and off, and the Gree+ app shows the two as separate controls.
- A unit without a UV lamp can leave the column out: the dev unit (`U-CS532Z(LT)V3.75`) does. The first poll then drops it, and no switch is created.
- The reporter of issue 585 saw a delay of 10 to 20 s before the unit showed the change, but only with a separate test script that bound again for every command. Through the integration the change was not tested yet.

## Humidity control

- `Dmod` (`FEATURE_HUMIDITY_CONTROL`) is the mode: 15 off, 0 target humidity, 1 continuous (Dry only), 2 smart (Cool only). `Dwet` (`FEATURE_HUMIDITY_TARGET`) is the target: percentage = 5 x `Dwet` + 15. Cool allows 40 to 80 %, Dry 30 to 70 %. In smart and continuous the component sends the lowest target of the mode, as the Gree app does: `Dwet` 5 (40 %) for smart in Cool, `Dwet` 3 (30 %) for continuous in Dry.
- `set_feature_humidity_control()` sends nothing when the unit already has the mode. Restore Entities sends the mode at each start, and sending target humidity again would reset `Dwet` to the lowest value.
- `GreeDevice` remembers the last raw `Dwet` of target humidity for Cool and for Dry, in memory only. It learns from `set_feature_humidity_control_target()` and from a read in Cool or Dry with `Dmod` 0, but not while values wait to be sent or confirmed. Turning target humidity on sends the remembered value of the mode, kept in its range, or the lowest value. The Humidity Control select offers only the modes of the current operation mode.

## Discovery and network

- Local discovery is a plain text `{"t": "scan"}` UDP broadcast. The device answers with a `dev` pack encrypted with the generic key.
- Most devices put a `cid` in that `dev` pack. Some do not (seen: a Gree LE60-13/GH zone controller), so `DeviceScanInfoResponse` must not require it. Nothing reads it.
- `extra_scan_networks` and `extra_scan_hosts` exist for devices on another subnet, where a broadcast does not reach. Those are probed with unicast.
- A device that does not answer the scan cannot be bound. Setup retries the scan with the normal transport retries.

## VRF gateways

A VRF gateway is one WiFi module (seen: GR-Gcloud, firmware V3.2.M) with several indoor units behind it. It answers the scan with `subCnt` above zero. Discovery binds it with the normal bind and then asks it for the list of its units.

### One bind per controller

A transport binds once per controller MAC, not once per device. It keeps the result, a `BindingInfo` with the key, the encryption version and the cipher, in `bound_controllers`. Every device of that controller on the same transport uses it, so the sub-units of one gateway share one key and the second sub-unit sends no bind request. `connections` holds, per controller MAC, the device MACs that use the transport. The push listeners are kept per device MAC.

- `rebind(force_bind=True)` on any device of the controller binds again and replaces the `BindingInfo` for all of them. This is how a new key after a key rotation reaches every sub-unit.
- When the last device of a controller leaves the transport, its `BindingInfo` is dropped. The next device of that controller binds again.

### One socket per request

A VRF gateway can answer only the first request it gets from a client port. Seen in issue 545: on a new socket the gateway answered in about 25 ms, and the next request on the same socket never got an answer. So `GreeUdpTransport.request()` closes its socket after every answer, and the next request opens a new one with a new port. The 4.x line did the same. Before this, every second request waited for the full timeout and was then sent again. The sub-units of one gateway share one transport, so they waited for each other and polls ran late. The column probe at bind was fooled too: it measured the socket, not the unit. The normal open and close of a socket per request writes no log line, so a debug log is not filled on every poll. Only a reset after an error, an IP change or a disconnect logs `Resetting stream`.

### The sub-device list request

There are three forms of the request. Different WiFi module firmwares answer different forms, and some gateways return a different subset of units in each form. All three were seen on real hardware in PR 507 of the 4.x line.

| Form (`SubListForm`) | Envelope `t`, `i` | Pack | Key, request and reply |
|---|---|---|---|
| `device-key` | `pack`, `0` | `{"mac": <gw>, "t": "subList", "i": 0}` | the bound device key |
| `generic-key` | `subList`, `1` | `{"mac": <gw>, "i": 1}` | the generic key |
| `subDev` | `pack`, `0` | `{"cid": <gw>, "i": 0, "mac": <gw>, "t": "subDev"}` | the bound device key |

- The `generic-key` form is answered with the generic key, as a scan or a bind is, so its request uses the generic key too. The other two forms use the bound device key both ways. A GR-Gcloud V3.2.M gateway ignores the request pack of the `generic-key` form: a pack encrypted with the device key, with the generic key and with a random key all got the same answer, readable with the generic key (probe in PR 507). No gateway is known that reads the pack of this form.
- The `subDev` form is for older W06 class modules (seen: `362001067012+U-W06AV30.bin`, ver `V1.1.0.0`). They do not answer `subList` at all.
- With V1, `_get_sub_devices_list()` sends all three forms in the order of the table and joins the lists by `mac`, in the order the units were first seen. On the GR-Gcloud V3.2.M gateway from PR 507 the counts were device key 4, generic key 3, subDev 4, joined 4. One debug line per gateway shows the count per form and the joined count.
- With V2 (GCM) only the `device-key` form is sent. It is the only form known to work with V2.
- The list is at the top level of the reply on some firmwares and inside the pack on others. Both are read.
- A form that gets no answer, or an answer that cannot be decrypted or holds no list, is skipped. Each form uses the retries and the timeout of the transport. With the discovery defaults (2 attempts, 2 s) a silent form costs about 4.5 s, so a gateway that answers only the last form takes about 9 s longer.
- If no form answers, one warning is logged and the gateway gives no units. Discovery of the other devices goes on. If the joined list has another length than `subCnt`, a warning says so.
- Before this, the request was one hybrid form: envelope `subList` with `i: 0` and the pack of the `generic-key` form, with the reply read with the device key. It was never confirmed on hardware, and it is no longer sent.
- Discovery handles the scan replies side by side (`asyncio.gather`), so gateways do not wait for each other. Each gateway gets its own `GreeUdpTransport`, which uses a connected socket, so a reply from one gateway cannot reach the request of another.

### Stale state after a command

A gateway keeps a cached copy of the state of every indoor unit. For a few seconds after a command it can answer a status request from that cache, with the old values. Without a guard, the UI would jump back to the old value.

- After a successful command to a sub-unit, `push_device_status()` calls `DeviceState.hold()` with the values it sent. While a prop is held, `get()` returns the sent value instead of the reported one.
- A hold ends when the device reports the sent value. That check uses the value the device reported, never the held value.
- A hold also ends after `HELD_VALUE_TTL` (8 s) seconds. After that the reported value wins, so a command the device rejected is not shown for ever.
- Props that are not polled, like the beeper, are not held, because they are never reported.
- Only sub-units are held (`GreeDevice.is_sub_unit`, true when the device MAC differs from the controller MAC). The stale cache was only seen on VRF gateways. A standalone unit is not held, because a hold has a cost there: when the unit corrects a value it cannot take, for example a swing mode it does not support, it reports its own value, and a hold would keep the refused value on screen for up to 8 s.
- If a standalone unit or the MQTT transport turns out to cache as well, the UI shows the old value for a moment after a command, as it did before the hold existed. For every device, `push_device_status()` logs at debug level when the read right after a command does not report the sent value, with the transport and whether it is a sub-unit. That line is how to find out, before the hold is extended.
- While a hold is open after a command, the coordinator polls again every 2 s (`FOLLOW_UP_REFRESH_DELAY`), so the UI shows the confirmed value soon instead of at the next scan interval. The polls stop when the device confirms, or with the first poll after the hold ends. That poll shows what the device really reports, so a rejected command is visible within about 8 s. A standalone unit is never held, so it gets no extra poll.

## Zone controllers

A zone controller (seen: LE60-13/GH with a ME31-00/C13 WiFi module, firmware `362001062617+U-W05SAV1.27.bin`) drives the dampers of a ducted unit. It answers the scan like a VRF gateway, with `subCnt` above zero, so discovery handles it the same way. Its sub-units are not indoor units, though.

- The scan reply has no `cid`, see [Discovery and network](#discovery-and-network).
- It answers only the `subDev` form of the sub-device list. Every unit in the list is called `zone`. The ducted unit has model id `5000` and MAC suffix `00`. The zones have model id `5001` and suffixes `01` to `08`. Discovery names them `AC unit` and `Zone 1`, `Zone 2` and so on, from the name of the controller in the scan reply and the MAC suffix. The model ids are not used.
- A sub-unit answers the info request with the name of the controller, which starts with `GR-ZCntrlr` (`ZONE_CONTROLLER_NAME_PREFIX`), and with the model id of the controller (`3017`), not its own. After the info fetch, `GreeDevice._detect_device_type()` sets `device_type` for every device: `ac_unit` for a unit that is not a sub-unit, `zone_controller` for sub-unit `00` (`ZONE_CONTROLLER_AC_UNIT_SUFFIX`) of a zone controller, `zone` for its other sub-units, and `vrf_unit` for any other sub-unit.
- The name prefix, the MAC suffix of the ducted unit and the model ids come from the WiFi module, not from the units: they are fixed in its firmware (v1.21, v1.27 and v1.28 checked). So they are the same for every controller with this module. The Braemar LE60 uses the same module, so it should show the same values (not tested). Only the two zone controller types (`ZONE_CONTROLLER_TYPES`) change behaviour, and only where the columns cannot tell: the mode numbers, turbo, the `StTem` of the ducted unit, and which entities a sub-unit gets.
- The ducted unit answers `Pow`, `Mod`, `WdSpd`, `AllErr` and `TemUnit`, and `StTem` and `StFahFlg` always as 0. That looks the same as a zone set to 16 °C, so the ducted unit drops those two after its first poll. `Pow` of the ducted unit is the power of the whole system. The zones keep their own `Pow` while it is off, and get it back when it is turned on. No sub-unit answers `SetTem`, `TemRec`, `TemUn` or `Add0.5`.
- `Mod` uses its own numbers: 1 Cool, 2 Heat, 3 Dry, 4 Fan, 5 Auto (`ZONE_CONTROLLER_MODES`). Read with the normal numbers, Fan shows as Heat and Auto raises. `operation_mode` and `set_operation_mode()` convert for every unit with a zone role.
- There is no `Tur` column. Turbo is `WdSpd` 6, only in Cool and Heat. Dry forces `WdSpd` 1.
- A zone answers `Pow` (the damper), `StTem` and `StFahFlg` (its target temperature), `TemUnit`, and a copy of `Mod` and `WdSpd` of the ducted unit. `StTem` is the temperature in degrees Celsius minus 16 (`TARGET_TEMPERATURE_OFFSETS`), so 0 to 14 for 16 to 30 degrees. The controller itself also answers `StTem1` to `StTem8`, without the bit.
- The unit of temperature is `TemUnit` (0 °C, 1 °F), not `TemUn`. Every unit answers it. Written to the ducted unit, the controller and the wall panel switch, and the zones follow. `StTem` + 16 and `StFahFlg` work like `SetTem` and `TemRec` of a normal unit. In °C the bit is read as the half degree, like `TemRec`: the controller keeps `StTem` 2 with bit 1 (18.5 °C), while the wall panel shows only whole degrees (18). In °F it is the same table as `TemRec`. Seen on the panel: 64 °F is `StTem` 2 with bit 0, 66 °F is 3 with 0, 67 °F is 3 with 1, 70 °F is 5 with 1. When only `StTem` is sent, the controller keeps the old bit, so `set_target_temperature()` sends both.
- The columns come from what a device answers. `StTem`, `StFahFlg` and `TemUnit` are in the default poll, and the first poll drops them on a unit that does not answer them, like any other column. They are the second column of their group (see [Temperature](#temperature)), so a device that answers `SetTem`, `TemRec` or `TemUn` keeps using those, and every other unit works as before.
- In a Gree Cloud account the controller is listed as the gateway (12-character MAC, empty `pmac`, mid `50`) and each sub-unit (`pmac` is the gateway MAC, mid `5000` or `5001`), all with the same key. `_filter_duplicate_devices_complete()` leaves out a listed device that other devices point to with their `pmac`, and keeps its sub-units. `gree_discover_devices_cloud()` uses the `pmac` of a sub-unit as its MQTT controller MAC only when it is also the first 12 characters of the sub-unit MAC, as here; what `pmac` holds for a VRF is not known yet. The WiFi module has no MQTT client, only Gree's older TCP cloud, so the sub-units are controlled locally. With both discovery methods, each one is offered once, with the name from the Gree app.
- The full list of columns is a table in the WiFi module firmware. There is no column for the room temperature of a zone, in any released firmware, so it cannot be shown.
- The status column limit measured by `probe_device_limits()` is 29. Requests far above the limit (about 40 columns and more) made the module reboot.

### Target temperatures per mode

The wall panel remembers the target temperature of every zone per mode. When the mode is changed on the panel, it sets them again. A `Mod` change over WiFi does not: the zones keep the values of the old mode. `SetpointMemory` in `setpoint_memory.py`, in the Home Assistant layer, keeps the same memory:

- The ducted unit has the memory, and shares it with its zones, as the wall panel sets every zone. The device option `setpoint_memory` of the ducted unit, on by default, turns it off.
- It learns from every read of a zone: `GreeCoordinator._update_data()` calls `learn()` after each read, and nothing else does. A zone reports its mode and its target temperature in one reply, so the two belong together. A value is stored when the zone reported the same mode on the read before, so a read in the middle of a mode change on the panel is not stored under the wrong mode. A closed zone learns too: a zone's `Pow` is its damper, not the power of the unit.
- Before the climate entity of the ducted unit changes the mode, it refreshes the coordinators of the zones, so the old mode keeps a value changed on the panel since the last poll. After the change, `apply()` sets the stored value of the new mode on each zone, and the zone's coordinator sends it. A mode with no stored values changes nothing. The memory itself does no I/O.
- It stores `GreeDevice.target_temperature` with its unit, keyed by device MAC and mode: `{"<zone mac>": {"heat": {"temperature": 19.5, "unit": "C"}}}`. Through `set_target_temperature()`, every target in range comes back as the same temperature, with its bit: `StFahFlg` next to `StTem` for a zone. In °C these are also the same columns. In °F, three values come back with the other encoding of the same °F. A value stored in the other unit is converted.
- A standalone or VRF unit with a target temperature uses a memory for itself, with the same option. A unit learns only while it is on: an off unit keeps a mode and a target that are not in use. On a mode change from Home Assistant, its coordinator reads the unit once more, so a change made with the remote since the last poll is kept. Then `apply()` sets the stored target without sending it, and it goes out in the same command as the new mode. A target given with the mode, as `climate.set_temperature` does with `hvac_mode`, is set instead of the stored one, in the same command. Nothing is recalled into Auto, where the unit ignores the target temperature.
- The climate entity keeps the memory in its restore state, the climate entity of the ducted unit for its zones. Home Assistant saves it every 15 minutes, on a stop, and when the entity is removed, for example on a reload. It is restored whether or not `restore_states` is on.

## MAC addresses

MACs are written in lower case with no separators. Talking to a device needs two MACs: the device MAC (the unit to control) and the controller MAC (the unit that manages it).

- Normal units: both MACs are the same.
- VRF units, local (UDP): the device MAC is 14 characters, a normal 12 character MAC plus 2 characters, and comes from discovery. The controller MAC is a normal 12 character MAC.
- VRF units, cloud (MQTT): the device MAC is the same 14 character value. The controller MAC is the first 12 characters of it.

## Cloud

- Login and device list go over HTTPS to a regional `*grih.gree.com` host. Control goes over MQTT to the matching `mqtt-*.gree.com` broker. Both are picked from `GreeRegion`.
- The MQTT transport sends each request once. There are no retries at the transport level.
- All devices of one account share one MQTT connection, and the cloud often answers late. So `GreeMqttTransport.request()` only takes a response on the topic of the device it asked (issue 622). A plain unit answers on `response/<controller>`. A sub-unit answers on `response/<controller>/<device>`. Which topic a sub-unit uses for each kind of request is not verified, so `response/<controller>` is also taken for it. For a bind, which goes to the controller, `DeviceApiClient` passes the MAC of the device, so a sub-unit takes both topics there too. Topics are compared per segment, ignoring upper and lower case. A response on any other topic is logged at debug level and dropped, also when no request waits.
- Each controller has its own request lock. Requests to different controllers run in parallel, so a unit that does not answer only delays its own requests. Requests to one controller and its sub-units wait for each other, because they may all answer on `response/<controller>`.
- The cloud can send one response two or three times. For a `status` or `cmd` request, `request_json()` passes a check from `make_reply_check()`. The check rejects a reply whose `cols` or `opt` name an item this request did not ask for. It also rejects a reply of the other type: a command reply (`t` is `res`) while a status request waits, or a status reply (`t` is `dat`) while a command waits. Such a reply is a copy of an earlier one, so the request keeps waiting. Fewer items, no list, or a reply that cannot be decrypted count as a match. A copy whose items are a subset of the new request is not caught. A bind gets no check, but over MQTT it is one V1 request, so no V2 attempt waits behind it for a late V1 reply.
- Pushed status arrives on a `status` topic and goes through the same `gree_process_status_pack()` as polled status.
