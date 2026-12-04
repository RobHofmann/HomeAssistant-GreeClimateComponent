"""Tests for the `gree_custom:` YAML schema (CONFIG_SCHEMA in config_schema.py).

A user writes this block by hand, and the import runs it at every start. So
the schema must accept every form the documentation shows, fill in the same
defaults as the config flow, and refuse a block that can never work. The
shipped example `manual-configuration.yaml` must pass as it is.

The keys are written as a user writes them, not through the constants, so a
renamed constant cannot hide a change of the YAML keys.

The temperature step and half degrees are covered in test_half_degrees.py.
"""

from pathlib import Path
from typing import Any, cast

import pytest

from custom_components.gree_custom import config_schema
from custom_components.gree_custom.config_schema import CONFIG_SCHEMA
from homeassistant.util.yaml import parse_yaml

EXAMPLE_FILE = Path(__file__).parents[2] / "manual-configuration.yaml"

LOCAL = {"local": {"host": "192.168.1.100"}}
CLOUD = {"email": "user@server.com", "password": "secret", "region": "Europe"}


def device(
    connection: dict[str, Any] | None = None, options: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build one device block."""
    block: dict[str, Any] = {"options": {"name": "AC", **(options or {})}}
    if connection is not None:
        block["connection"] = connection
    return block


def item(
    devices: dict[str, Any], cloud: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build one item of the gree_custom list."""
    conf: dict[str, Any] = {"devices": devices}
    if cloud is not None:
        conf["cloud"] = cloud
    return conf


def validate(*items: dict[str, Any]) -> list[dict[str, Any]]:
    """Run CONFIG_SCHEMA over the items and return the validated list."""
    return CONFIG_SCHEMA({"gree_custom": list(items)})["gree_custom"]


def test_the_shipped_example_validates() -> None:
    """The example in the repository root is what users copy."""
    raw = cast(dict[str, Any], parse_yaml(EXAMPLE_FILE.read_text(encoding="utf-8")))

    assert validate(*raw["gree_custom"])


def test_a_minimal_local_device_gets_the_defaults() -> None:
    """A host and a name are enough. The rest comes from the defaults."""
    devices = validate(item({"20-FA-BB-12-34-56": device(LOCAL)}))[0]["devices"]

    assert list(devices) == ["20fabb123456"]
    connection = devices["20fabb123456"]["connection"]
    assert connection["local"]["mac_controller_local"] == "20fabb123456"
    assert connection["local"]["port"] == 7000
    assert connection["cloud"] == {"prefer_cloud": False, "mac_controller_cloud": ""}
    assert connection["encryption_key"] == ""
    assert connection["scan_interval"] == 60
    assert connection["disable_available_check"] is False
    assert connection["uid"] == 0
    assert devices["20fabb123456"]["options"] == {
        "name": "AC",
        "restore_states": True,
        "setpoint_memory": True,
    }


def test_a_vrf_main_unit_gets_its_controller_from_the_mac() -> None:
    """A 14 character MAC ending in 00 is the main unit behind its controller."""
    connection = {"local": {"host": "1.2.3.4"}, "cloud": {}}
    devices = validate(item({"20fabb12345600": device(connection)}, cloud=CLOUD))[0][
        "devices"
    ]

    assert list(devices) == ["20fabb12345600"]
    result = devices["20fabb12345600"]["connection"]
    assert result["local"]["mac_controller_local"] == "20fabb123456"
    assert result["cloud"]["mac_controller_cloud"] == "20fabb123456"


def test_a_vrf_sub_unit_gets_its_controller_from_the_key() -> None:
    """The form <mac>@<controller> names the controller for local and cloud."""
    connection = {"local": {"host": "1.2.3.4"}, "cloud": {}}
    key = "20FA:BB:12:34:56:01@AA:BB:CC:DD:EE:FF"
    devices = validate(item({key: device(connection)}, cloud=CLOUD))[0]["devices"]

    assert list(devices) == ["20fabb12345601"]
    result = devices["20fabb12345601"]["connection"]
    assert result["local"]["mac_controller_local"] == "aabbccddeeff"
    assert result["cloud"]["mac_controller_cloud"] == "aabbccddeeff"


def test_an_explicit_local_controller_wins_over_the_key() -> None:
    """What the user wrote in the local block is what they meant."""
    connection = {
        "local": {"host": "1.2.3.4", "mac_controller_local": "11:22:33:44:55:66"}
    }
    devices = validate(item({"20fabb12345601@aabbccddeeff": device(connection)}))[0][
        "devices"
    ]

    local = devices["20fabb12345601"]["connection"]["local"]
    assert local["mac_controller_local"] == "112233445566"


def test_the_encryption_version_is_kept_as_text() -> None:
    """YAML reads 1 as a number, and the entry keeps the version as text."""
    connection = {"local": {"host": "1.2.3.4", "encryption_version": 1}}
    devices = validate(item({"20fabb123456": device(connection)}))[0]["devices"]

    assert devices["20fabb123456"]["connection"]["local"]["encryption_version"] == "1"


def test_a_device_with_a_cloud_account_needs_no_local_block() -> None:
    """The cloud account is enough to reach the device."""
    connection = {"cloud": {"prefer_cloud": True}}

    assert validate(item({"20fabb123456": device(connection)}, cloud=CLOUD))


def test_known_features_are_accepted() -> None:
    """Every feature name from the documentation is a valid one."""
    options = {"features": ["beeper", "humidity_control"]}

    assert validate(item({"20fabb123456": device(LOCAL, options)}))


def test_an_external_sensor_entity_is_accepted() -> None:
    """The external temperature sensor is an entity ID."""
    options = {"external_temperature_sensor": "sensor.room_temp"}

    assert validate(item({"20fabb123456": device(LOCAL, options)}))


@pytest.mark.parametrize(
    "items",
    [
        pytest.param(
            [item({"20fabb12345601": device(LOCAL)})],
            id="vrf-sub-unit-without-controller",
        ),
        pytest.param(
            [
                item(
                    {
                        "20fabb123456": device(
                            {"local": {"host": "1.2.3.4", "encryption_version": 3}}
                        )
                    }
                )
            ],
            id="encryption-version-3",
        ),
        pytest.param(
            [item({"20fabb123456": device({"local": {"port": 7000}})})],
            id="local-without-host",
        ),
        pytest.param(
            [
                item({"20fabb123456": device(LOCAL)}),
                item({"20fabb123457": device(LOCAL)}),
            ],
            id="two-items-without-cloud",
        ),
        pytest.param(
            [item({"20fabb123456": device({"cloud": {"prefer_cloud": True}})})],
            id="no-local-and-no-cloud-account",
        ),
        pytest.param(
            [item({"20fabb123456": device(LOCAL, {"hvac_modes": ["cool", "bogus"]})})],
            id="unknown-hvac-mode",
        ),
        pytest.param(
            [item({"20fabb123456": device(LOCAL, {"features": ["faults"]})})],
            id="unknown-feature",
        ),
        pytest.param(
            [item({"20fabb123456": device(LOCAL, {"target_temp_step": 0.7})})],
            id="temperature-step-0.7",
        ),
        pytest.param(
            [
                item(
                    {
                        "20fabb123456": device(
                            {"scan_interval": 3, "local": {"host": "1.2.3.4"}}
                        )
                    }
                )
            ],
            id="scan-interval-3",
        ),
        pytest.param([item({"zz:zz": device(LOCAL)})], id="bad-mac"),
        pytest.param(
            [
                item(
                    {
                        "20fabb123456": device(
                            LOCAL, {"external_temperature_sensor": "not an id"}
                        )
                    }
                )
            ],
            id="bad-external-sensor",
        ),
    ],
)
def test_a_block_that_cannot_work_is_refused(items: list[dict[str, Any]]) -> None:
    """A wrong block fails at the start, with an error the user can read."""
    # The schema library is probatio, or voluptuous on an older Home
    # Assistant. config_schema.py picks one, so the test takes the same.
    with pytest.raises(config_schema.probatio.Invalid):
        validate(*items)
