# Installation

## Requirements

- Home Assistant 2026.11 or newer. The climate entity uses the native temperature API that this release added.
- A Gree device that speaks the Gree protocol. Many brands use it. See [supported devices](../supported-devices.md) for units that are known to work.
- For local control: the device and Home Assistant on the same network, or a route between them that allows UDP port 7000.
- For cloud control: a Gree account with the device bound to it.

## Marketplace (recommended)

Since Home Assistant 2026.11, HACS is built into Home Assistant as the Marketplace. The integration is in its default list.

1. Open the Marketplace in Home Assistant.
2. Search for **Gree** and open the **Gree A/C** integration.
3. Download it.
4. Restart Home Assistant.

The Marketplace also offers updates when a new version is published.

## Manual

1. Download the repository.
2. Copy the folder `custom_components/gree_custom` into the `custom_components` folder of your Home Assistant config directory. Create `custom_components` if it does not exist.
3. Restart Home Assistant.

The folder name must stay `gree_custom`. Home Assistant matches the folder name with the `domain` in `manifest.json` and refuses to load the integration when they differ.

## Setting up the device Wi-Fi

The device must be on your Wi-Fi network before Home Assistant can find it. The normal way is one of the official apps:

- [Gree+ Android App](https://play.google.com/store/apps/details?id=com.gree.greeplus)
- [Gree+ iOS App](https://apps.apple.com/app/gree/id1167857672)
- [EWPE Smart Android App](https://play.google.com/store/apps/details?id=com.gree.ewpesmart)
- [EWPE Smart iOS App](https://apps.apple.com/app/ewpe-smart/id1189467454)

To set up the Wi-Fi without an app, see the guide in [gree-hvac-mqtt-bridge](https://github.com/arthurkrupa/gree-hvac-mqtt-bridge#configuring-hvac-wifi).

## Coming from a 4.x release

Releases 4.x used the domain `gree`. This version uses the domain `gree_custom`, because Home Assistant ships its own `gree` integration and the two cannot share a name.

**Do not click Update on the 4.x download.** The Marketplace does not update a download to a release with another domain. It refuses with a message that the repository changed its domain from `gree` to `gree_custom`.

There are two ways to come over:

- [Move your devices](#move-your-devices) (recommended). You install this version by hand next to 4.x, and your devices move by themselves. Their entity IDs, areas, names and history stay. At the end, the Marketplace manages the integration again.
- [Start again](#start-again). You remove 4.x completely and set this version up as new. The entity IDs can change, and you set areas and names again.

After either way, read [What changes](#what-changes).

### Move your devices

This works when 4.x came from the Marketplace, and when you installed 4.x by hand. Make a full backup of Home Assistant first.

1. Download the source code zip of the latest 5.x release from the [releases page](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/releases). The page also lists 4.0.x releases, so check the number. The zip must contain the folder `custom_components/gree_custom`. Do not use the code of the `master` branch.
2. Copy its folder `custom_components/gree_custom` next to the 4.x folder `custom_components/gree`, and restart Home Assistant. The devices move at that start. If you came from a 4.x release older than the last one, nothing happens yet. Then go to **Settings** > **Devices & Services** > **Add Integration**, pick **Gree A/C**, and the move starts.
3. A repair issue asks you to delete the folder `custom_components/gree`. Delete it and restart. The old 4.x entries stay, disabled. A second repair issue, **Remove the old Gree 4.x config entries**, lets you remove them.
4. If you used a `gree:` block in `configuration.yaml`, it keeps working for now. A repair issue shows the `gree_custom:` block that replaces it. See [Legacy gree: block](configuration.md#legacy-gree-block).
5. If 4.x came from the Marketplace, download **Gree A/C** in the Marketplace again, as in [Marketplace](#marketplace-recommended). Do this only after step 3, so after the folder `custom_components/gree` is gone and Home Assistant has restarted. At that start, the Marketplace sees that the 4.x files are gone and stops counting 4.x as installed. The download then goes into `custom_components/gree_custom`, and the Marketplace offers updates again.
6. Check your automations, scripts and dashboards for swing modes. See [Swing mode names](#swing-mode-names).

### Start again

Before you start, write down what you need: the devices, their names and areas, and the automations, scripts and dashboards that use them.

1. Go to **Settings** > **Devices & Services**, open **Gree A/C** (the 4.x integration has the same name), and delete every entry.
2. If you have a `gree:` block in `configuration.yaml`, comment it out.
3. Remove the 4.x download in the Marketplace.
4. Restart Home Assistant.
5. Download **Gree A/C** in the Marketplace, as in [Marketplace](#marketplace-recommended).
6. Restart Home Assistant.
7. Set the integration up: [configuration.md](configuration.md). If you used a `gree:` block, write a `gree_custom:` block instead. See [YAML configuration](configuration.md#yaml-configuration).
8. Check your automations, scripts and dashboards. The entity IDs of this version can differ from the 4.x entity IDs. Areas and names must be set again.

### What changes

- The number entity for the temperature step and the selects for the external sensors are gone. Their values become the options **Use half-degrees °C**, **External Temperature Sensor** and **External Humidity Sensor**. A whole step such as 2 has no match: the step now follows the unit.
- Switches for features your unit does not have are not created. 4.x created them for every unit.
- `temp_sensor_offset` is gone. This version detects the offset itself.
- The swing modes have other names. See [Swing mode names](#swing-mode-names).
- There are new entities, such as the indoor temperature sensor.

### Swing mode names

When your devices move, their stored swing mode lists get the new names. Each 4.x name maps to the name that sends the same value to the unit, so the louvers move as before. Automations, scripts and dashboards that name a swing mode do not change by themselves. Replace the old names there.

| Value | 4.x swing mode | Swing mode in this version |
|---|---|---|
| 0 | `default` | `default` |
| 1 | `swing_full` | `full_swing` |
| 2 | `fixed_upmost` | `fixed_upper` |
| 3 | `fixed_middle_up` | `fixed_upper_middle` |
| 4 | `fixed_middle` | `fixed_middle` |
| 5 | `fixed_middle_low` | `fixed_lower_middle` |
| 6 | `fixed_lowest` | `fixed_lower` |
| 7 | `swing_downmost` | `swing_upper` |
| 8 | `swing_middle_low` | `swing_upper_middle` |
| 9 | `swing_middle` | `swing_middle` |
| 10 | `swing_middle_up` | `swing_lower_middle` |
| 11 | `swing_upmost` | `swing_lower` |

| Value | 4.x horizontal swing mode | Horizontal swing mode in this version |
|---|---|---|
| 0 | `default` | `default` |
| 1 | `swing_full` | `full_swing` |
| 2 | `fixed_leftmost` | `left` |
| 3 | `fixed_middle_left` | `left_center` |
| 4 | `fixed_middle` | `center` |
| 5 | `fixed_middle_right` | `right_center` |
| 6 | `fixed_rightmost` | `right` |

## Next step

Set the integration up: [configuration.md](configuration.md).
