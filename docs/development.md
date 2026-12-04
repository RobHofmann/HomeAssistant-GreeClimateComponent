# Development

## Versions

- Python **3.14**. `.ruff.toml`, `mypy.ini` and `.pylintrc` all target 3.14.
- Home Assistant 2026.11 or newer. The climate entity uses the native temperature API (`native_temperature_unit`, `native_current_temperature`, `native_target_temperature`) that HA 2026.11 added. `hacs.json` states this floor for HACS installs. Python 3.14 is still needed; HA 2026.11 runs on it anyway.
- Python 3.14 syntax is used on purpose. Example: `except GreeConnectionError, GreeProtocolError:` without brackets is valid since PEP 758. Do not "fix" it.
- Check compile, lint and imports with a Python 3.14 interpreter. A local 3.13 gives false errors on the syntax above.

## Environment

Use the devcontainer. `CONTRIBUTING.md` has the steps. Inside it, the VS Code tasks do the work:

- `Run Home Assistant`: starts HA with this component. Restart it after every code change.
- `Ruff: check`, `Ruff: format`, `Pylint`, `Mypy`: run all of them before a PR. The configs match HA core.
- `HA: Check config`, `HA: Compile translations`.

## Testing

`tests/` holds a pytest suite for the protocol layer, and `tests/config_flow/`
holds tests for the config flow that run inside a real Home Assistant. One
`pytest` run does both. Run it from the repo root, on Linux:

```bash
pip install -r requirements_test.txt
pytest
```

It takes about 65 seconds: about 45 for the protocol tests and about 20 for
the config flow. The first install takes a few minutes, because
`requirements_test.txt` pins `pytest-homeassistant`, which brings one exact
Home Assistant release. Its version is that release: 2026.11.1 is Home
Assistant 2026.11.1. It also pins pytest and pytest-asyncio. Bump it on
purpose, in its own PR.

There are two requirement files:

- `requirements_dev.txt` lists the tools and libraries with no version pins.
  The devcontainer installs it after Home Assistant core from source, so the
  versions follow that core. `.devcontainer/setup-ha-core.sh` installs
  `pytest-homeassistant` from `.ha-core/packages/pytest-homeassistant`, right
  after the core, because the copy on PyPI pins one Home Assistant release and
  would replace the core. The task "Update Home Assistant to latest dev
  branch" runs the same script, so the two stay in step.
- `requirements_test.txt` adds the exact pins: `pytest-homeassistant` and
  Ruff. CI installs it, and so does a plain run outside the devcontainer.

The package is published from home-assistant/core, in
`packages/pytest-homeassistant`, one release for each Home Assistant release.
It replaces `pytest-homeassistant-custom-component`, which is deprecated and
stopped at Home Assistant 2026.10. That was below the 2026.11 floor of the
component. The climate entity uses the native temperature members that came
in 2026.11, so on 2026.10 no test could check it through Home Assistant.

`async_setup_entry` and `async_unload_entry` still return `bool`. Since 2026.11
they may return `None`, and `async_unload_entry` can use
`async_unload_platforms_or_raise`. That change is not made yet.

Without a local Python 3.14, run it in a throwaway container:

```bash
docker run --rm -v "$PWD:/src" -w /src python:3.14-slim sh -c \
  "python -m venv /venv && /venv/bin/pip install -q -r requirements_test.txt && /venv/bin/pytest -q"
```

Only the config flow tests:

```bash
pytest -q tests/config_flow
```

`pytest -n auto` needs `pytest-xdist`. There is also a `run-tests` skill for
coding agents in `.claude/skills/`, which runs the suite and the three linters
and says what to report.

### What it covers

| File | Covers |
|---|---|
| `test_cipher.py` | V1 and V2, round trips, recorded vectors, the tag check, the JSON trim |
| `test_payloads.py` | The pack builders, `gree_extract_macs`, `redact_str`, `chunked` |
| `test_helpers.py` | Temperature and humidity math, `TempOffsetResolver`, pack wrapping |
| `test_transport_udp.py` | Retries, backoff, the split of a command when batching is off |
| `test_transport_mqtt.py` | Topics, matching a response to its request, the reply check against late copies, the settle window for a reply that is the same as a recent one (the real reply wins, also against a copy from two requests back, the held one after the delay, none held after the window, no late completion after a timeout, cancel or disconnect), pushed status, a cloud bind that sends one V1 request |
| `test_discovery_local.py` | Scan, silence, several devices, the listen window, broken replies |
| `test_discovery_vrf.py` | A gateway with sub-devices: the three request forms, joining their lists, both reply shapes, gateways side by side |
| `test_discovery_merge.py` | Cloud discovery and merging it with the local list |
| `test_cloud_api.py` | Login, homes, devices, duplicates, firmware info |
| `test_device_state.py` | Reads, pending values, held values and their TTL, what counts as supported, pruning |
| `test_device_api_client.py` | Bind and its log levels, the column probe, diagnostic sweeps and the canary, listeners, one bind shared by the sub-units of a controller |
| `test_device.py` | The poll cycle, the second status read at bind over the cloud, a copy of an empty info sweep reply at bind (replay of a 5.0.9 log), and the rules between features |
| `config_flow/test_setup.py` | The user flow with cloud and LAN, closing it after the login, the YAML import and why it refuses reconfigure, reauth after the broker refuses the token |
| `config_flow/test_reconfigure.py` | The reconfigure menu: finish at once, rediscover with and without new units, edit with and without a new bind, remove, a local-only entry, a VRF host change, closing the flow after a login |
| `config_flow/test_registry_lookup.py` | `get_device_by_identifier` finds only the device of its own config entry |
| `config_flow/test_compressor.py` | Compressor entities with and without compressor data and with and without the feature Compressor Running, disabled by default and in the Diagnostic category, the outdoor sensor of a new and an existing device, `hvac_action`, the repair issue `compressor_frequency_zero` |
| `config_flow/test_auto_switches.py` | Auto Display Light and Auto X-Fan switches: restoring or turning them off leaves the unit's Display Light and X-Fan unchanged |
| `config_flow/test_energy.py` | Cumulative energy sensor (`ElcAll`): created and enabled when reported (at 0 only with `ElcEn=1`), updated on poll, omitted when the unit does not answer `ElcAll` or answers 0 without `ElcEn=1`, a pushed `ElcAll` over the cloud and no sensor for the same unit over UDP, restored over a reload but not from a state in another unit, never falling back to an older value |
| `config_flow/test_translations.py` | Every config flow key, exception and sensor name has a text in every language; every language has exactly the keys and placeholders of `en` |
| `config_flow/test_config_schema.py` | The `gree_custom:` YAML schema: the shipped `manual-configuration.yaml`, the defaults of a minimal device, the VRF MAC forms, and the blocks it refuses |
| `config_flow/test_migration_convert.py` | The 4.x to 5.0 conversion in `migration.py`: defaults left out, swing modes by wire value, the VRF key, the unique ID map and the generated YAML block |
| `config_flow/test_legacy_entries_repair.py` | The repair issue `legacy_entries` and its fix flow: which disabled 4.x entries it offers and removes, and which it keeps (an enabled entry, a device that did not move, an entry a YAML device needs, the built-in `gree` entry, an installed 4.x folder) |

782 tests in all, protocol and config flow together (HA 2026.11.1, December 2026). The protocol tests cover about 94 percent of `aiogree/`.
One config flow test is a strict `xfail`: it shows a known defect and starts to
fail as soon as the defect is fixed, so the marker gets removed with the fix.
Check the coverage of the day with:

```bash
pytest --cov=aiogree --cov-report=term-missing
```

That needs `pytest-cov`, which is not a dependency of the suite.

### What is not covered yet

The entities, the poll cycle of the coordinator, the services, the DHCP step
and the migration steps from 4.x that move entities and entries (the conversion
of the config and the removal of old entries by the repair are covered). The config flow tests set entries up and unload
them, so the entities are created, but no test checks what they show.

So a green suite does not mean a change is safe. Say in the PR what else you
tested.

### The config flow tests

They use
[pytest-homeassistant](https://github.com/home-assistant/core/tree/dev/packages/pytest-homeassistant),
which ships Home Assistant's own test plugins: the `hass` fixture, the flow
manager, the config entries and the registries. The `hass` fixture loads the
component from `custom_components/` by default.
`tests/config_flow/conftest.py` says per piece what is real:

- The Gree Cloud is `FakeGreeCloud` on real HTTP. Only the server address of
  the region is changed, so the login and the device list run the real client.
- MQTT is `FakeMqttBroker`, in place of `aiomqtt.Client`. It hands each request
  to a `FakeGreeDevice`, so a bind over the cloud runs the real protocol. It can
  refuse the login, which is how the reauth test starts.
- LAN units are `FakeGreeDevice` and `FakeVrfGateway` on real UDP, on port 7000
  of their own address in `127.0.0.0/8`. The flow finds them through its extra
  hosts field, which is the real unicast scan.
- The broadcast is switched off, because the test host has no LAN and a
  broadcast would leave the machine. `helpers._get_hass_broadcast_addr` is the
  only function of the component that is replaced.
- The flow forms are filled the way the frontend fills them: every field
  starts at its default or suggested value, and a test names only what it
  changes (`submit()` in the conftest).

Every test checks resource hygiene. It counts the cloud logins, and it checks
that the only MQTT clients and UDP sockets still open belong to a loaded
entry. When a test ends, the `gree` fixture unloads every entry, and then
nothing may stay open.

The plugin applies Home Assistant's test rules to the whole run, also to the
protocol tests: it blocks sockets, fails a test that leaves a task or a timer
behind, and runs the event loop in debug mode. The `loopback_sockets` fixture
in `tests/conftest.py` allows sockets on `127.0.0.0/8` again, and nowhere else,
so a test that tries to reach a real Gree server still fails.

Code in a test file runs with Home Assistant's strictest deprecation rules,
because it is not an integration. A deprecated call such as
`device_registry.async_get_device` raises there, while the component itself
only logs it. Use calls that exist in both the pinned release and the floor in
`hacs.json`, for example `dr.async_entries_for_config_entry`.

### How the fakes work

The fakes bind a real UDP socket on loopback and answer real packets. Nothing
about the transport is replaced, so retries, timeouts, the stream reset and the
decrypt path all run as they do in the field. A mocked transport would test
none of that.

- `tests/fakes/device.py` has `FakeGreeDevice`. It answers `scan`, `bind`,
  `status` and `cmd` over UDP, and it records every request.
- `tests/fakes/vrf.py` has `FakeVrfGateway`. It adds `subCnt` to the scan reply
  and answers the sub-device list, at the top level or inside a pack. `forms`
  picks which of the three request forms it answers, each with its own units.
- `tests/fakes/cloud.py` has `FakeGreeCloud`. It serves the cloud REST API over
  real HTTP, with the same encryption the app uses.
- `tests/fakes/transport.py` has `FakePushTransport`. It answers from a
  `FakeGreeDevice` without a socket, for the paths UDP does not have.
- `tests/fakes/mqtt.py` has `FakeMqttClient`. This is the one place where the
  wire is replaced, because MQTT needs a broker. Everything above the broker is
  still the shipped code. `FakeMqttBroker` in the same file answers each
  request with a `FakeGreeDevice`, and can refuse the login. Its
  `send_before()` sends an extra reply once, right before the reply to the
  first request that matches. That is how the cloud delivers a late copy of an
  earlier reply. `send_before()` encrypts a dict again, so its reply need not
  be the same string as a real one. `send_copy_before()` sends an earlier
  reply of the device again, byte for byte, from `sent_replies`. Use it where
  the copy must have the same encrypted `pack`, as for the settle window of
  the transport. `FakeMqttBroker` calls the device directly, so the keywords
  that work on the UDP socket, such as `reply_delay` and `ignore_first`, do
  nothing over MQTT.

A new failure mode is a new keyword on `FakeGreeDevice`, not a new class. The
ones that exist are `answer_scan`, `answer_bind`, `scan_delay`, `reply_delay`,
`max_columns`, `silent_above`, `unsupported_props`, `ignored_props`, `ignore_first`, `drop_after`, `raw_reply`,
`reply_key`, `answer_status`, `scan_info`, `stale_reads_after_cmd` and
`apply_commands`. There is also `rotate_key()`, for a device that hands out a
new session key, and `catch_up()`, which ends the stale reads at once.

The fake encrypts with the component's own cipher. That is a trade-off: it
keeps the fake short and gives V2 for free, but a bug in the cipher could
cancel itself out. `test_cipher.py` uses recorded vectors for that reason.

Failure modes worth covering when you touch the protocol layer: both encryption
versions, a device that returns fewer columns than asked, a device that returns
nothing, a device with a column limit, a device that never answers a specific
prop, and a device that goes quiet part way.

### Things that cost time

- **Ports.** Discovery has no port argument, so it always uses 7000. Tests that
  go through discovery bind their own address out of `127.0.0.0/8` instead,
  which is why they need Linux. The transport tests use an ephemeral port on
  `127.0.0.1` and run anywhere.
- **The listen window.** `async_udp_broadcast_request` sleeps for the whole
  timeout. Discovery does not stop early when it has heard from everyone, so a
  test with a 5 second window takes 5 seconds. Keep windows short.
- **Retries.** A full failure costs a few seconds. Pass `max_retries=1` in a
  test that is not about retrying.
- **The column probe.** A probe waits `PROBE_TIMEOUT` (5 seconds) on a unit
  that says nothing, and a bind runs up to six of them. Shorten it with
  `monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)` in a test
  about a silent unit.
- **The MQTT settle window.** The fake device sends the same reply to the same
  request, so a bind over `FakeMqttBroker` holds a reply a few times. The
  autouse fixture `fast_mqtt_settle` in `tests/conftest.py` sets
  `_SETTLE_DELAY` to 0.05 s. The config flow tests import the component as a
  second copy of the module, so their env fixture sets it there too. A test
  about the wait itself sets its own `_SETTLE_DELAY` or `_COPY_WINDOW`.
- **Log assertions.** The `gree_logs` fixture records log lines and any line
  that cannot be formatted. Standard logging swallows a formatting error, so a
  test that only reads the text of a log line would miss it. The fixture is
  autouse, so every test checks it.

### Tests and Home Assistant's own rules

Home Assistant's [testing guidelines](https://developers.home-assistant.io/docs/development_testing)
are written for core integrations. What applies here:

- pytest with `asyncio_mode = auto`, which is what core and the custom
  component plugin both use.
- A pylint warning you cannot avoid gets a `# pylint: disable=` comment with a
  reason, not a change to the shared config.
- Assert through the public interface. Here that is the protocol functions in
  `aiogree/api.py`, not the private state of a transport.
- Snapshot tests with syrupy are not used. The replies are small and a plain
  assert says more.

One rule does not carry over. Core moves the clock instead of sleeping. These
tests drive a real socket, so the packet has to really arrive and the sleeps
are real. That is the cost of testing the transport as it ships.

## Tools

`tools/` holds small command line scripts that use the protocol layer directly. They run outside Home Assistant, from the repo root, with any Python 3.14 that has `asyncio_dgram` and `cryptography` (the devcontainer does).

- `probe_status_limit.py --host <ip>`: finds the status request limits of one unit. It binds the unit, then sends `Pow` repeated N times (growing column count) and 10 padded columns (growing byte size), each as exactly one packet, and prints where each run first fails. Use it before you file or answer a report about a unit that shows only default values, and paste the output in the issue. Details on why this matters are in [protocol.md](protocol.md#requests-and-batching).

## Debug logs

```yaml
logger:
  logs:
    custom_components.gree_custom: debug
```

Inside Home Assistant the logger name is `custom_components.gree_custom.*`. If you import `aiogree` directly in a script, the logger name is `gree_custom.aiogree.*` instead.

Debug level logs every pack in both directions, about 50 lines a minute per device. Keys are redacted, but do not leave it on in a normal install.

## Secrets in logs

Never log an encryption key, cloud password or token in clear text.

- Use `redact_str()` from `aiogree/helpers.py` for single values.
- Use `async_redact_data()` with `encryption_key` and `password` for dicts. `__init__.py`, `config_flow.py` and `diagnostics.py` already do this. Follow the same pattern.
- Do not add new `_LOGGER` lines that print packs before redaction.

## Translations

- `translations/` holds every language that ships. `en.json` is the source.
- Every file has exactly the keys of `en.json`, with the same placeholders such as `{mac}`. A test checks this, so a new key in `en.json` needs a text in every file.
- `pt.json` is Portuguese from Portugal, not Brazilian Portuguese. Brazilian texts go in `pt-BR.json`.
- `nl` and `pt` are kept by the maintainers. The other languages started from the 4.x translations; the texts that 4.x did not have are a first proposal. Improve them with a PR.
- For a new key, write the English text, then add a proposal in every other file. A native speaker can correct it later.

## Versions and releases

- The version lives in `manifest.json` and nowhere else.
- The maintainers own the version. Releases are cut with the workflows in `.github/workflows/`, which bump `manifest.json` and publish the release. Do not change the version in a normal PR unless a maintainer asks for it.
- Pre-release versions look like `5.0.0-alpha.107`. They are not tags or GitHub releases, so an exact pre-release cannot always be checked out again later.

## CI

`lint.yml` runs `ruff check` and `ruff format --check` on every push and PR.

Ruff is pinned to one exact version, in `lint.yml` and in `requirements_test.txt`. Keep the two the same. The devcontainer does not use that pin, so its Ruff can be newer than the one in CI. New Ruff releases change rules: 0.16 and 0.17 want opposite forms of the same import, so no code passes both. Bump the pin in its own PR and run `ruff check --fix .` with the new version in that PR.

`validate.yaml` runs three jobs on every push and PR:

- **Hassfest** and **HACS** validation. Neither imports or compiles the Python.
- **Tests**: `pytest` on Python 3.14, on an Ubuntu runner. It runs the protocol
  tests and the config flow tests, so a syntax error or a broken import in
  the component fails the build. The install of Home Assistant takes a few
  minutes of the job.

CI does not run pylint or mypy. They need the Home Assistant core checkout in
`.ha-core`, which only the devcontainer has. Run both yourself before you push.

## Link an issue to a pull request

Write `/link #123` as a comment on a pull request. `link-issue.yml` then adds
`Fixes #123` to the description, so GitHub shows the issue under
"Development" and closes it when the pull request is merged into `master`.
Linking by hand needs write access; this command also works for the triage
role, so a reviewer can link an issue on someone else's pull request.

- Only people with the triage role or higher can use it. For anyone else the
  workflow does nothing and does not reply.
- The first line must be exactly `/link 123` or `/link #123`. The number must
  be an open or closed issue in this repository, not a pull request.
- The workflow replies with what it did. For a pull request into another
  branch than `master` it still adds the line, but GitHub does not link or
  close the issue by itself. Link it by hand under "Development".
- To remove the link, edit the description and delete the `Fixes` line.
  Only the author and people with write access can do that.

The workflow never checks out or runs code from the pull request, because an
`issue_comment` workflow runs with this repository's token, also on pull
requests from forks.
