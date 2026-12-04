# Entities

Every device gets one climate entity and a set of sensors, switches, selects and numbers. Which ones you get depends on three things:

1. **What the unit answers.** At setup, the integration asks the device for every property it knows. A property the device does not return is dropped. An entity is only created when the device answers the properties behind it. A unit with few features gets few entities.
2. **What you enabled.** The **Device Features and Modes** option decides which optional switches and selects are created. See [configuration.md](configuration.md#device-features).
3. **The current mode.** Some features only exist in some HVAC modes. The entity then shows as unavailable in the other modes.

A VRF system also gets a **VRF gateway** device for its WiFi gateway. It has no entities. Its device page lists the indoor units under **Connected devices**. You cannot delete it. Delete its indoor units, and the gateway device goes away with the last one. You can rename it and give it an area. A VRF that is only added through the cloud gets no gateway device yet. A zone controller gets the same kind of device, called **Zone controller**, with its AC unit and zones under **Connected devices**.

Home Assistant chooses the entity IDs, not the integration. By default it builds them from the device name and the translated entity name. A device named `Living Room AC` in an English Home Assistant then gets `climate.living_room_ac` and `switch.living_room_ac_x_fan`. That default depends on your language and on your Home Assistant version, and you can change any ID yourself. Copy the IDs from the device page instead of guessing them. The examples below use `climate.your_ac`.

## Climate

The main entity. Its name is the device name.

| Part | What it does |
|---|---|
| HVAC mode | Auto, Cool, Dry, Fan only, Heat, Off. You choose the list at setup. Off turns the unit off, every other mode turns it on. |
| Target temperature | 16 to 30 degrees C, or 61 to 86 degrees F. Available when Heat, Cool or Auto is in the mode list and the unit has a target temperature. The step is 0.5 in Celsius when **Use half-degrees °C** is on, and 1 otherwise. With the option off, a half degree sent by an automation goes up to the next whole degree. A half degree set with the remote still shows as it is. In Auto mode the unit uses its own factory setting, so a temperature sent with Auto is ignored and logged as a warning. |
| Current temperature | The unit's room sensor, converted to the unit's temperature scale. Replaced by the **External Temperature Sensor** when one is set, also converted to the unit's scale. That changes only what Home Assistant shows; the unit keeps regulating on its own sensor. |
| Current humidity | The unit's humidity sensor, when it has one. Replaced by the **External Humidity Sensor** when one is set. Display only, like the temperature. |
| Fan mode | Auto, Low, Medium-Low, Medium, Medium-High, High, plus Turbo and Quiet when the unit has them. See below. |
| Swing mode | Vertical positions and swing ranges, when the unit has vertical swing. |
| Horizontal swing mode | Horizontal positions and swing ranges, when the unit has them. |
| HVAC action | What the unit does now. Without compressor data it follows the HVAC mode: cooling, heating, drying, fan or off. With the feature Compressor Running on, a stopped compressor shows idle, but only after the compressor was seen running once since the start. Some units always report 0, so before that the action follows the mode. In Auto the unit does not tell whether it cools or heats, so the action is unknown while it runs. See the notes below the table. |

**Multi-split units:** when one outdoor unit serves several indoor units, the unit only reports that the compressor runs, not for which indoor unit. So all indoor units in Heat or Cool show heating or cooling while only one of them works.

**Why the room temperature is not used:** a unit keeps working a few degrees past its target (for example heating to 25 or 26 with a target of 22). So a room above the target does not mean the unit is idle, and in Auto it does not tell whether the unit heats or cools.

Extra attribute: `current_outside_temperature`, the outdoor sensor value in the unit's temperature scale, when the unit has an outdoor sensor. Read it with `{{ state_attr('climate.your_ac', 'current_outside_temperature') }}`. Since Home Assistant 2026.11 the climate entity also has a `temperature_unit` attribute, which Home Assistant itself adds.

### Target temperature per mode

With the option **Remember Target Temperature per Mode** on, the climate entity remembers the target temperature of each mode. When you change the mode from Home Assistant, it sets the remembered target of the new mode in the same command. It learns from what the unit reports, so a change made with the remote is remembered too. A mode it has not seen yet keeps the current target. Auto is left out, because the unit uses its own setting there. The option is on by default.

### Turbo and Quiet

Turbo and Quiet are not fan speeds on the unit but separate features. The integration shows them as fan modes because that is how the remote presents them.

- **Turbo** runs the fan at its maximum. Only in Cool and Heat mode. Selecting it in another mode fails with a message.
- **Quiet** runs the fan at its most quiet speed. The integration turns it on the same way as the Gree app. The fan mode shows Quiet whenever the unit reports Quiet as on, also when you turned it on with the remote.
- The unit ignores both while Power Save or Smart Heat 8°C is on. The integration logs that and leaves the setting for when those are turned off.
- Turbo and Quiet exclude each other, as in the Gree app: turning one on turns the other off.
- Selecting a normal speed turns Turbo and Quiet off.

### Temperature scale

The unit has its own temperature scale, Celsius or Fahrenheit, which you change with the **Temperature Units** select. The climate entity follows the unit, and Home Assistant converts to your display units. Fahrenheit values come from the unit's own lookup table, not from a formula. That table needs `TemRec` or `StFahFlg`, so a unit without them is Celsius only: it gets no select, and Home Assistant converts to Fahrenheit for you.

## Zone controller

A zone controller (for example the Gree LE60-13/GH) has one ducted unit and up to eight zones behind one WiFi module. Discovery finds the ducted unit as **AC unit** and the zones as **Zone 1**, **Zone 2** and so on. Add all of them.

A zone controller is controlled locally. Add it with local discovery, or with both discovery methods: then the AC unit and the zones get the names they have in the Gree app. A cloud-only setup cannot control it, because its WiFi module (ME31-00/C13) uses an older Gree cloud protocol, not MQTT.

- The **AC unit** gets the climate entity. Its HVAC mode and fan mode work as above. Turbo is a fan speed of this unit, in Cool and Heat only. It has no target temperature and no room temperature: the zones have their own target temperature, and the controller does not report the room temperatures of the zones. Turning the AC unit off turns the whole system off. The zones keep their own setting and get it back when the system is turned on again. Its **Temperature Units** select switches the whole controller, the wall panel included, between °C and °F. The zones follow at their next update.
- Each **zone** gets no climate entity, because a zone has no mode of its own. It gets:

| Entity | What it does |
|---|---|
| Switch with the name of the zone | Opens and closes the zone. It is the **Zone Switch** feature, so you can leave it out. Do that for a zone that must always stay open: turning such a zone off is refused by the controller or turns the whole system off. |
| Target Temperature | The target temperature of the zone, in the unit of the controller: 16 to 30 °C, in half degrees when **Use half-degrees °C** is on, or 61 to 86 °F in whole degrees. Home Assistant shows it in your own unit. The wall panel shows only whole degrees in °C, so it shows 18 for 18.5. |

The wall panel remembers the target temperature of every zone for each mode, and sets them again when you change the mode on the panel. A mode change from Home Assistant does the same: the integration learns the values of each mode from what the zones report, and sends them when you change the mode of the AC unit. A mode the integration has not seen yet keeps the values the zones have. It covers every zone, as the panel does. To turn it off, turn off **Remember Target Temperature per Mode** in the options of the AC unit.

## Sensors

Created when the unit has the sensor. Some are disabled by default: enable them on the device page.

| Entity | Unit | Enabled by default | Meaning |
|---|---|---|---|
| Indoor Temperature | °C | yes | The room temperature the unit measures. |
| Outdoor Temperature | °C | no, for a device added from 5.0 on | The outdoor unit's temperature sensor. A device that already had this sensor keeps it as it was. |
| Indoor Humidity | % | yes | The room humidity the unit measures. |
| Energy | kWh | yes | Cumulative energy consumption reported by the unit (`ElcAll`). Compatible with the Home Assistant Energy dashboard. |
| Compressor Frequency | Hz | no | How fast the compressor runs. 0 while it rests. Needs the feature Compressor Running. Some units always report 0, also while the compressor runs. |
| Compressor Temperature | °C | no | The temperature of the compressor. |
| Indoor Coil Temperature | °C | no | The temperature of the coil in the indoor unit. |
| Outdoor Coil Temperature | °C | no | The temperature of the coil in the outdoor unit. |

The three temperature sensors only exist when the unit reports them with a value other than 0. Compressor Frequency and Compressor Running only exist when you tick the feature **Compressor Running** in **Device Features and Modes**, and the unit answers the frequency, also at 0. The feature is off for a new device: some units always report a frequency of 0, also while the compressor runs. When the feature is on and the frequency stays 0 while the unit cools or heats for 60 minutes, with the room at least 2 °C away from the target, a repair issue asks you to turn the feature off. A unit that does not report the room temperature never gets this warning. Many units do not report any of these columns over the local connection. The temperatures are in Celsius, see [protocol.md](protocol.md#compressor-telemetry).

The four compressor and coil sensors are in the Diagnostic category. The area card of Home Assistant averages every temperature sensor in an area that has no category, so a coil or compressor temperature would pull the room temperature far off. Outdoor Temperature has no category. If you enable it, set the temperature sensor of the area in the area settings, and the area card uses only that sensor.

Some units report temperatures with an offset of 40. The integration detects that from the values it sees and corrects it. Most outdoor values fit both readings, so the outdoor sensor follows what the integration found for the room sensor. When that is not clear yet, the outdoor sensor assumes the offset.

## Binary sensor

| Entity | Meaning |
|---|---|
| Fault Detection | On when the unit reports a fault. Diagnostic category. Created when the unit reports the fault property. |
| Compressor Running | On while the compressor runs. Unknown until the compressor was seen running once since the start, because some units always report a frequency of 0. Diagnostic category. Created when you tick the feature Compressor Running and the unit reports its compressor frequency. Disabled by default. |

## Switches

Each switch needs its feature enabled in **Device Features and Modes**, and the unit must answer the property behind it.

| Switch | Feature | Available in | What it does |
|---|---|---|---|
| Fresh Air | Fresh Air | every mode | Opens the fresh air valve on units that have one. |
| X-Fan | X-Fan | Cool, Dry | Keeps the fan running for a while after the unit turns off, to dry the coil and prevent condensation. |
| Sleep | Sleep | Cool, Heat | Sleep mode: the unit changes the temperature slowly during the night. Turning it on turns Power Save and Smart Heat 8°C off. |
| Smart Heat 8ºC | 8ºC Smart Heat | Heat | Keeps the room at 8°C to prevent frost when nobody is home. Turning it on turns Sleep and Power Save off. The unit ignores the temperature and fan settings while it is on. |
| Health | Health | every mode | Health mode, also called cold plasma or ionizer. |
| UV Lamp | UV Lamp | every mode | Turns the UV lamp on or off, on units that have one. This is a separate function from Health. Only created when the unit answers the `UvcControl` property. |
| Anti Direct Blow | Anti Direct Blow | every mode | Moves the deflector so the air does not blow straight at people. |
| Power Save | Energy Saving | Cool | Energy saving mode. Turning it on turns Sleep and Smart Heat 8°C off. The unit ignores the temperature and fan settings while it is on. |
| Display Light | Display Light | every mode | The display and indicator lights on the unit. Configuration category. |
| Display Auto Brightness | Display Auto Brightness | when Display Light is on | Lets the light sensor dim the display. Configuration category. |
| Beeper | Beeper | always | Whether the unit beeps when it receives a command. This is a flag the integration adds to every command, not a state that is read from the unit. Always available, even when the unit is offline. With the Beeper feature turned off, there is no switch and the flag is not sent at all, so the unit keeps its own setting. A press on the remote can then turn the beep back on. Turn the feature off for a unit that does not react to commands with the flag (issue 633). |

Two switches are integration features. They do not exist on the unit and their state is kept by Home Assistant. Both are in the configuration category.

| Switch | What it does |
|---|---|
| Auto X-Fan | Turns X-Fan on when you switch to Cool or Dry, and off in other modes. Needs the X-Fan feature. |
| Auto Display Light | Turns the display light on when the unit turns on, and off when it turns off. Needs the Display Light feature. |

## Selects

| Select | Feature | Available in | Options |
|---|---|---|---|
| Temperature Units | none, created when the unit answers `TemUn` and also `TemRec` or `StFahFlg`, or on the AC unit of a zone controller | every mode | ºC, ºF. Changes the scale of the unit itself. Configuration category. |
| Humidity Control | Humidity Control | Cool, Dry | In Cool: Off, Target humidity, Smart. In Dry: Off, Target humidity, Continuous. The list follows the mode of the unit. An option of the other mode, sent from a script or automation, fails with a message. The option keys for automations are `disabled`, `target_dry`, `smart_dry` and `continuous_dry`. |
| Auxiliary Heat | Auxiliary Heat, off by default | Heat, Auto | Off, Always On, Auto. Controls the electric heater of the unit. Auto lets the unit decide when to use it. Shows unknown when the unit reports a value that is not one of these three. |

## Numbers

| Number | Feature | Available in | Range |
|---|---|---|---|
| Humidity Control Target | Humidity Control | Cool or Dry, with Humidity Control on Target humidity | 40 to 80 % in Cool, 30 to 70 % in Dry, steps of 5. The integration remembers the last target of Cool and of Dry until Home Assistant restarts. When you choose Target humidity again in that mode, it sends that target. Without one, it starts at the lowest value of the mode. |

## Availability

An entity is available when the last poll succeeded and the device reports itself as reachable. One failed poll makes the entities unavailable until the next good poll. A poll fails when every retry fails, so with the defaults that takes up to 3 attempts of 10 seconds.

With **Disable Available Check** on, the entities stay available whatever the device does. Use that when a device drops packets often and you prefer stale values over unavailable entities. Commands still fail when the device does not answer.

Mode dependent entities, such as X-Fan or Power Save, are unavailable outside their modes even when the device is reachable. The Beeper switch is always available, when the Beeper feature is on.

## Restoring state after a restart

With **Restore Entities** on, which is the default, the integration sends the last known Home Assistant state to the device when it starts. That covers the climate entity (mode, fan, swing and target temperature), the feature switches, and the Humidity Control and Auxiliary Heat selects. When the unit already has the restored Humidity Control mode, nothing is sent, so the unit keeps its target humidity. Turn it off when Home Assistant should take over what the device is doing at that moment. That is useful when you also use the remote.

Three switches are always restored, whatever the option says: Beeper, Auto X-Fan and Auto Display Light. Their state lives in Home Assistant and not on the unit.

Sensors and the Temperature Units select are not restored. They show the device values as soon as the first poll comes in. The Energy sensor is the exception: it restores its last known Home Assistant value across restarts until the unit sends a new reading (it never writes to the unit). If the sensor was set to show another unit than kWh, the value is not restored and the sensor is unknown until the next reading. A select that was unavailable when Home Assistant stopped, because the unit was in another mode, is not restored either.

## Polling and pushed updates

The integration polls the device every **Scan Interval** seconds, 60 by default. A change you make in Home Assistant is sent right away and followed by a refresh, so the entities update within a second or two. A change made with the remote shows up at the next poll, or sooner when the device pushes its status, which cloud connected devices do.
