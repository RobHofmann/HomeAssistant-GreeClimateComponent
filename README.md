# HomeAssistant-GreeClimateComponent

[![GitHub Release](https://img.shields.io/github/v/release/RobHofmann/HomeAssistant-GreeClimateComponent?sort=semver)](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/releases)
[![License](https://img.shields.io/github/license/RobHofmann/HomeAssistant-GreeClimateComponent)](LICENSE)
[![HACS](https://img.shields.io/badge/HACS-Default-orange.svg)](https://hacs.xyz)
[![Home Assistant](https://img.shields.io/badge/Compatible-Home_Assistant_2026.11+-blue.svg)](https://www.home-assistant.io)

[![Validate](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/actions/workflows/validate.yaml/badge.svg)](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/actions/workflows/validate.yaml)
[![Lint](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/actions/workflows/lint.yml/badge.svg)](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/actions/workflows/lint.yml)

Gree integration for Home Assistant. It controls Gree air conditioners, and the many brands that use the Gree protocol, over your local network or through the Gree cloud.

[![Join our Discord](https://img.shields.io/badge/Discord-Join%20the%20chat-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/JPcBkvRhTS)

## 📖 Documentation

**[Complete documentation](docs/README.md)**, in the `docs/` folder of this repository:

- **[👤 User documentation](docs/README.md#user-documentation)**: installation, configuration, entities, actions, troubleshooting
- **[🔧 Developer documentation](docs/README.md#developer-documentation)**: architecture, protocol, config entry, development

**Quick links:**
[Installation](docs/installation.md) · [Configuration](docs/configuration.md) · [Entities](docs/entities.md) · [Automation examples](docs/automation-examples.md) · [Troubleshooting](docs/troubleshooting.md) · [Supported devices](supported-devices.md) · [Releases](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/releases)

## ✨ Why this integration?

Home Assistant ships a `gree` integration that works on the local network only. This one goes further.

- **Local first, cloud when you need it.** Devices are controlled over UDP on your own network. The Gree cloud is there for devices you cannot reach, and to fetch device names and encryption keys during setup. See [connection methods](docs/connection-methods.md).
- **The features on the remote.** X-Fan, Health, UV Lamp, Sleep, 8°C Smart Heat, Power Save, Anti Direct Blow, Fresh Air, Humidity Control, display light and brightness, beeper, Turbo and Quiet. Each one is a switch, select or fan mode. See [entities](docs/entities.md).
- **Swing positions.** Twelve vertical and seven horizontal modes: fixed positions and partial swing ranges, not just on and off.
- **Sensors.** Indoor and outdoor temperature, humidity and fault detection, when the unit has them. An external sensor can replace the unit's own reading in the climate entity. That changes only what Home Assistant shows; the unit keeps using its own sensor.
- **Works across VLANs.** Add networks or hosts to the discovery, and they are probed with unicast. See [local discovery](docs/configuration.md#local-discovery).
- **VRF systems.** A controller with several indoor units is discovered and set up as separate devices.
- **Built for real firmware.** Both encryption versions, detected by itself. The request limit of each firmware is measured at bind time, so units that choke on large requests still work. A changed IP is picked up from DHCP or by rediscovery.
- **Set up your way.** A UI flow with reconfigure, or a `gree_custom:` block in YAML. See [configuration](docs/configuration.md).
- **Diagnostics.** A diagnostics download, repair issues, and two actions that read raw device properties. See [actions](docs/actions.md).

## 🚀 Quick start

### Step 1: install from the Marketplace

Since Home Assistant 2026.11, HACS is built in as the Marketplace. Click the button, or search for **Gree** in the Marketplace.

Coming from 4.x? Do not click **Update** on the 4.x download. See [Coming from a 4.x release](docs/installation.md#coming-from-a-4x-release) first: you can keep your entity IDs.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=RobHofmann&repository=HomeAssistant-GreeClimateComponent&category=integration)

1. Click **Download**.
2. Restart Home Assistant.

### Step 2: add the integration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=gree_custom)

Or by hand: **Settings** > **Devices & Services** > **Add Integration** > search for **Gree Climate**.

1. Pick **Local network**, **Gree Cloud account**, or both.
2. Pick the devices from the list.
3. Check the connection options and the features of each device. The defaults work for most units.

### Step 3: done

Your devices are under **Settings** > **Devices & Services** > **Gree Climate**. Each one has a climate entity, sensors and switches. See [entities](docs/entities.md) for what they do, and [automation examples](docs/automation-examples.md) for ideas.

📖 **[Full installation guide](docs/installation.md)** · **[Full configuration guide](docs/configuration.md)**

## ⚠️ Known limitations

- **HVAC action on multi-split units:** when one outdoor unit serves several indoor units, the unit only reports that the compressor runs, not for which indoor unit. So every indoor unit in Heat or Cool shows heating or cooling while only one of them works. See [entities](docs/entities.md).
- **HVAC action in Auto:** the unit does not report whether it heats or cools, so the action is unknown while the compressor runs. The room temperature cannot tell either, because a unit keeps working a few degrees past its target.

## ❓ Help and support

- 💬 **[Discord](https://discord.gg/JPcBkvRhTS)**: questions and chat with other users and the maintainers. Report bugs as a GitHub issue, not on Discord.
- 🔧 **[Troubleshooting](docs/troubleshooting.md)**: debug logging, repair issues, common errors, and how to report a bug
- 🔑 **[Encryption key](docs/encryption-key.md)**: when the integration cannot get the device key by itself
- 📋 **[Supported devices](supported-devices.md)**: units that are known to work, and how to add yours
- 🐛 **[Report an issue](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/issues/new/choose)**: read [Troubleshooting](docs/troubleshooting.md) first, it says what to include

## 🤝 Contributing

Contributions are welcome. Start with the [contributing guidelines](CONTRIBUTING.md) and the [developer documentation](docs/README.md#developer-documentation).

- **[Development](docs/development.md)**: the devcontainer, lint, the test suite, debug logs, releases
- **[Architecture](docs/architecture.md)**: where the code lives and how a device comes to life
- **[Protocol notes](docs/protocol.md)**: what real units do on the wire
- **[AGENTS.md](AGENTS.md)**: the entry point for coding agents

## 🤖 Development note

Most of this integration was written by hand. Recent work uses AI coding tools more and more, with every change reviewed by the maintainers. Portions of the code, the debugging and the documentation were produced that way. AI helps us move faster, but it can miss an edge case, so if you hit one, [open an issue](https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent/issues/new/choose).

Quality is guarded by Ruff, Pylint and Mypy, a pytest suite for the protocol layer, and tests against real units.

## 📄 License

This project is licensed under the GNU General Public License v3.0. See [LICENSE](LICENSE).

## 🙏 Credits

This project is based on the work of several contributors and projects:

- [greeclimate-js](https://github.com/davo22/greeclimate-js) - TypeScript library for controlling Gree-based mini-split air conditioning systems
- [greeclimate](https://github.com/davo22/greeclimate) - A fully async Python3 based package for controlling Gree based ACs and heat pumps
- [gree-remote](https://github.com/tomikaa87/gree-remote) - Gree air conditioner remote control protocol
- [greeclimate](https://github.com/cmroche/greeclimate) - Python package for controlling Gree based minisplit systems
- [gree-api-client](https://github.com/luc10/gree-api-client) - Python client for the Gree API
- [Home Assistant Developer Documentation](https://developers.home-assistant.io) - Official development guidelines and best practices
