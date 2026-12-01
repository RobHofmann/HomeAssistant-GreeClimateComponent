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

**An update in place is not possible.** The Marketplace does not update a download to a release with another domain. It also does not remove the 4.x download while Gree 4.x entries still exist. So you remove 4.x completely, and then set this version up as new.

Before you start, write down what you need: the devices, their names and areas, and the automations, scripts and dashboards that use them.

1. Go to **Settings** > **Devices & Services**, open **Gree A/C** (the 4.x integration has the same name), and delete every entry.
2. If you have a `gree:` block in `configuration.yaml`, comment it out.
3. Remove the 4.x download in the Marketplace.
4. Restart Home Assistant.
5. Download **Gree A/C** in the Marketplace, as in [Marketplace](#marketplace-recommended).
6. Restart Home Assistant.
7. Set the integration up: [configuration.md](configuration.md). If you used a `gree:` block, write a `gree_custom:` block instead. See [YAML configuration](configuration.md#yaml-configuration).
8. Check your automations, scripts and dashboards. The entity IDs of this version can differ from the 4.x entity IDs. Areas and names must be set again.

What changes:

- The number entity for the temperature step and the selects for the external sensors are gone. Their values become the options **Use half-degrees °C**, **External Temperature Sensor** and **External Humidity Sensor**. A whole step such as 2 has no match: the step now follows the unit.
- Switches for features your unit does not have are not created. 4.x created them for every unit.
- `temp_sensor_offset` is gone. This version detects the offset itself.
- The swing modes have other names.
- There are new entities, such as the indoor temperature sensor.

### Manual install

With a manual install, the Marketplace is not involved, and your devices can move by themselves. Their entity IDs, areas, names and history then stay.

1. Copy `custom_components/gree_custom` next to the 4.x folder `custom_components/gree`, and restart Home Assistant. The devices move at that start. If you came from a 4.x release older than the last one, nothing happens yet. Then go to **Settings** > **Devices & Services** > **Add Integration**, pick **Gree A/C**, and the move starts.
2. A repair issue asks you to delete the folder `custom_components/gree`. Delete it and restart. The old 4.x entries stay, disabled. A second repair issue, **Remove the old Gree 4.x config entries**, lets you remove them.
3. If you used a `gree:` block in `configuration.yaml`, it keeps working for now. A repair issue shows the `gree_custom:` block that replaces it. See [Legacy gree: block](configuration.md#legacy-gree-block).

## Going back to 4.x

Going back to 4.x through the Marketplace means setting 4.x up again, for the same reason as above.

1. Delete every **Gree A/C** entry under **Settings** > **Devices & Services**.
2. If you have a `gree_custom:` block in `configuration.yaml`, comment it out.
3. Remove the download in the Marketplace, and restart Home Assistant.
4. Install the 4.x line. Its releases are 4.0.18 and later, from the `v4` branch.
5. Restart Home Assistant and set 4.x up again.

With a manual install, and the disabled 4.x entries still there, 4.x can move your devices back with their entity IDs. This needs 4.0.12 or later. Install it, delete the folder `custom_components/gree_custom`, and comment out a `gree_custom:` block. Then un-comment your `gree:` block, or enable one of the disabled Gree 4.x entries, and restart. The steps behind this are in [config-entry.md](config-entry.md#migration-from-4x).

## Next step

Set the integration up: [configuration.md](configuration.md).
