"""Tests for the `legacy_entries` repair (migration.py and repairs.py).

After a move from 4.x, the old config entries stay disabled so the user can go
back. When the 4.x folder is gone, a fixable repair issue offers to remove
them. Only a disabled 4.x entry whose device is in an entry of this
integration, and that no `gree:` YAML device still needs, may go. An enabled
entry, an entry of a device that did not move, and an entry of the built-in
`gree` integration stay.
"""

from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry, MockModule, mock_integration

from custom_components.gree_custom import migration, repairs
from custom_components.gree_custom.const import CONF_CLOUD, CONF_DEVICES, DOMAIN
from homeassistant.components.repairs import issue_handler, repairs_flow_manager
from homeassistant.components.repairs.const import DOMAIN as REPAIRS_DOMAIN
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

# The 4.x manifest, as `async_legacy_folder_present` reads it.
LEGACY_MANIFEST = {
    "domain": migration.LEGACY_DOMAIN,
    "documentation": "https://github.com/RobHofmann/HomeAssistant-GreeClimateComponent",
}

MAC_MOVED = "aabbccddee01"
MAC_MOVED_ENABLED = "aabbccddee02"
MAC_NOT_MOVED = "aabbccddee03"


def legacy_entry(entry_id: str, mac: str, *, disabled: bool) -> MockConfigEntry:
    """Return a 4.x entry of one device."""
    return MockConfigEntry(
        domain=migration.LEGACY_DOMAIN,
        entry_id=entry_id,
        title=entry_id,
        unique_id=mac,
        data={"name": entry_id, "host": "127.0.0.1", "mac": mac, "port": 7000},
        disabled_by=ConfigEntryDisabler.USER if disabled else None,
    )


@pytest.fixture
def entries(hass: HomeAssistant) -> dict[str, MockConfigEntry]:
    """Add the 4.x entries, a built-in `gree` entry and one entry of ours.

    The MAC of OLD_A has the colons of a 4.x entry; the check must clean it.
    A mock `gree` integration stands in for the 4.x component. Removing an
    entry loads its integration, and the built-in `gree` needs a library
    that the tests do not install.
    """
    mock_integration(hass, MockModule(migration.LEGACY_DOMAIN), built_in=False)
    added = {
        "OLD_A": legacy_entry("OLD_A", "aa:bb:cc:dd:ee:01", disabled=True),
        "OLD_B": legacy_entry("OLD_B", MAC_MOVED_ENABLED, disabled=False),
        "OLD_C": legacy_entry("OLD_C", MAC_NOT_MOVED, disabled=True),
        "CORE": MockConfigEntry(
            domain=migration.LEGACY_DOMAIN, entry_id="CORE", title="CORE", data={}
        ),
        "NEW": MockConfigEntry(
            domain=DOMAIN,
            entry_id="NEW",
            unique_id="local_only",
            data={
                CONF_CLOUD: None,
                CONF_DEVICES: {
                    mac: {"connection": {"local": {"host": "127.0.0.1"}}}
                    for mac in (MAC_MOVED, MAC_MOVED_ENABLED)
                },
            },
        ),
    }
    for entry in added.values():
        entry.add_to_hass(hass)
    return added


@pytest.fixture
def legacy_folder(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """Control whether the 4.x folder is installed. It starts removed."""
    folder = {"present": False}

    def read_manifest(_path: str) -> dict[str, Any] | None:
        return LEGACY_MANIFEST if folder["present"] else None

    monkeypatch.setattr(migration, "_read_legacy_manifest", read_manifest)
    return folder


def legacy_ids(hass: HomeAssistant) -> list[str]:
    """Return the IDs of the `gree` entries that are left."""
    return sorted(
        entry.entry_id
        for entry in hass.config_entries.async_entries(migration.LEGACY_DOMAIN)
    )


def entries_issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    """Return the `legacy_entries` issue, if it is raised."""
    return ir.async_get(hass).async_get_issue(DOMAIN, migration.ISSUE_LEGACY_ENTRIES)


async def start_fix_flow(hass: HomeAssistant) -> dict[str, Any]:
    """Start the fix flow of the issue, as the Repairs panel does."""
    # The repairs component also needs http, which starts a web server. Set up
    # only its flow manager, the same way `repairs.async_setup` does.
    hass.data[REPAIRS_DOMAIN] = {}
    issue_handler.async_setup(hass)
    # The manager uses the repairs platform only of a loaded integration.
    hass.config.components.add(DOMAIN)
    manager = repairs_flow_manager(hass)
    assert manager is not None
    result = await manager.async_init(
        DOMAIN, data={"issue_id": migration.ISSUE_LEGACY_ENTRIES}
    )
    return dict(result)


@pytest.mark.usefixtures("entries")
async def test_no_issue_while_the_4x_folder_is_installed(hass: HomeAssistant) -> None:
    """With the folder there, the user can still go back, so nothing goes."""
    state = migration.LegacyMigration(folder_present=True)

    migration._async_update_entries_issue(hass, state)  # noqa: SLF001

    assert entries_issue(hass) is None
    assert migration._removable_legacy_entries(hass, state, True) == []  # noqa: SLF001


@pytest.mark.usefixtures("entries")
async def test_no_issue_while_yaml_needs_the_old_entry(hass: HomeAssistant) -> None:
    """A UI device that is only kept because of its old entry keeps that entry."""
    state = migration.LegacyMigration(
        folder_present=False, macs_needing_old_entry={MAC_MOVED}
    )

    migration._async_update_entries_issue(hass, state)  # noqa: SLF001

    assert entries_issue(hass) is None


@pytest.mark.usefixtures("entries")
async def test_the_issue_offers_only_the_disabled_moved_entry(
    hass: HomeAssistant,
) -> None:
    """The enabled entry, the device that did not move and the built-in entry stay."""
    state = migration.LegacyMigration(folder_present=False)

    migration._async_update_entries_issue(hass, state)  # noqa: SLF001

    issue = entries_issue(hass)
    assert issue is not None
    assert issue.is_fixable
    removable = migration._removable_legacy_entries(hass, state, False)  # noqa: SLF001
    assert [entry.entry_id for entry in removable] == ["OLD_A"]


@pytest.mark.usefixtures("entries", "legacy_folder")
async def test_the_fix_flow_removes_only_the_eligible_entry(
    hass: HomeAssistant,
) -> None:
    """Nothing goes before the user confirms. After that only OLD_A is gone."""
    state = migration.LegacyMigration(folder_present=False)
    hass.data[migration.DATA_LEGACY_MIGRATION] = state
    migration._async_update_entries_issue(hass, state)  # noqa: SLF001

    result = await start_fix_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    manager = repairs_flow_manager(hass)
    assert manager is not None
    flow = manager._progress[result["flow_id"]]  # noqa: SLF001
    assert isinstance(flow, repairs.LegacyEntriesRepairFlow)
    assert legacy_ids(hass) == ["CORE", "OLD_A", "OLD_B", "OLD_C"]

    result = dict(await manager.async_configure(result["flow_id"], {}))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert legacy_ids(hass) == ["CORE", "OLD_B", "OLD_C"]
    assert [entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)] == [
        "NEW"
    ]
    assert entries_issue(hass) is None


@pytest.mark.usefixtures("entries")
async def test_a_folder_that_came_back_keeps_the_entries(
    hass: HomeAssistant, legacy_folder: dict[str, bool]
) -> None:
    """The flow checks the folder again when the user confirms."""
    state = migration.LegacyMigration(folder_present=False)
    hass.data[migration.DATA_LEGACY_MIGRATION] = state
    migration._async_update_entries_issue(hass, state)  # noqa: SLF001
    result = await start_fix_flow(hass)

    legacy_folder["present"] = True
    manager = repairs_flow_manager(hass)
    assert manager is not None
    result = dict(await manager.async_configure(result["flow_id"], {}))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert legacy_ids(hass) == ["CORE", "OLD_A", "OLD_B", "OLD_C"]
    assert entries_issue(hass) is None


async def test_an_unknown_issue_has_no_fix_flow(hass: HomeAssistant) -> None:
    """Only `legacy_entries` is fixable, so any other ID is a bug."""
    with pytest.raises(ValueError, match="Unknown repair issue"):
        await repairs.async_create_fix_flow(hass, "legacy_folder", None)
