"""Tests for the conversion of a 4.x device to a 5.0 device block (migration.py).

A 4.x user gets a `gree_custom:` block and moved entities, both built from the
old config. The block must keep the settings that differ from the 5.0
defaults, map the old names to the new ones by what goes on the wire, and pass
the 5.0 schema, so the user can paste it as it is.

The half degrees option of a migrated device is covered in
test_half_degrees.py.
"""

from typing import Any, cast

from custom_components.gree_custom import migration
from custom_components.gree_custom.config_schema import ITEM_SCHEMA
from homeassistant.util.yaml import parse_yaml

MAC = "aa0000000001"

# A 4.x YAML item after the 4.x schema filled in its defaults
VALIDATED_4X: dict[str, Any] = {
    "name": "Living room AC",
    "host": "192.168.1.100",
    "mac": "AA:00:00:00:00:01",
    "port": 7000,
    "encryption_key": "",
    "uid": 0,
    "encryption_version": 1,
    "hvac_modes": ["auto", "cool", "dry", "fan_only", "heat", "off"],
    "fan_modes": [
        "auto",
        "low",
        "medium_low",
        "medium",
        "medium_high",
        "high",
        "turbo",
        "quiet",
    ],
    "swing_modes": list(migration.LEGACY_SWING_MODE_VALUES),
    "swing_horizontal_modes": list(migration.LEGACY_SWING_HORIZONTAL_MODE_VALUES),
    "disable_available_check": False,
}

# A 4.x item with a value other than the default in every field
CUSTOM_4X: dict[str, Any] = {
    "name": "X",
    "host": "10.0.0.5",
    "mac": "20-FA-BB-12-34-56",
    "port": 7001,
    "encryption_key": "abcdefgh12345678",
    "uid": 42,
    "encryption_version": 2,
    "swing_modes": ["swing_downmost", "swing_upmost", "fixed_upmost", "bogus"],
    "swing_horizontal_modes": ["fixed_leftmost", "fixed_rightmost"],
    "hvac_modes": ["cool", "off"],
    "disable_available_check": True,
    "temp_sensor_offset": True,
}


def passes_the_schema(key: str, device: dict[str, Any]) -> dict[str, Any]:
    """Validate one converted device with the 5.0 schema and return it."""
    return ITEM_SCHEMA({"devices": {key: device}})["devices"]


def test_default_values_are_left_out() -> None:
    """Values equal to the 5.0 defaults stay out, so the block stays short."""
    key, device = migration.convert_legacy_device(VALIDATED_4X)
    options = device["options"]
    connection = device["connection"]

    assert key == MAC
    assert options["name"] == "Living room AC"
    assert "hvac_modes" not in options
    assert "swing_modes" not in options
    assert "swing_horizontal_modes" not in options
    assert "port" not in connection["local"]
    assert "encryption_key" not in connection
    assert "uid" not in connection
    assert MAC in passes_the_schema(key, device)


def test_the_4x_fan_list_is_kept() -> None:
    """The 4.x default fan list holds turbo and quiet, which 5.0 leaves out."""
    _, device = migration.convert_legacy_device(VALIDATED_4X)

    assert device["options"]["fan_modes"] == VALIDATED_4X["fan_modes"]


def test_the_encryption_version_is_kept_as_text() -> None:
    """The unit gets the same cipher as before, without a detection round."""
    _, device = migration.convert_legacy_device(VALIDATED_4X)

    assert device["connection"]["local"]["encryption_version"] == "1"


def test_values_other_than_the_default_are_kept() -> None:
    """Port, key, uid, version and the available check all carry over."""
    key, device = migration.convert_legacy_device(CUSTOM_4X)
    connection = device["connection"]

    assert key == "20fabb123456"
    assert connection["local"]["port"] == 7001
    assert connection["local"]["encryption_version"] == "2"
    assert connection["uid"] == 42
    assert connection["encryption_key"] == "abcdefgh12345678"
    assert connection["disable_available_check"] is True
    assert device["options"]["hvac_modes"] == ["cool", "off"]
    assert passes_the_schema(key, device)


def test_swing_modes_are_mapped_by_their_wire_value() -> None:
    """A migrated unit moves its louvers the same way as before.

    A name 4.x did not know is dropped.
    """
    _, device = migration.convert_legacy_device(CUSTOM_4X)
    options = device["options"]

    assert options["swing_modes"] == ["swing_upper", "swing_lower", "fixed_upper"]
    assert options["swing_horizontal_modes"] == ["left", "right"]


def test_an_empty_swing_list_stays_empty() -> None:
    """An empty list is a choice of the user, not a missing value."""
    _, device = migration.convert_legacy_device({**CUSTOM_4X, "swing_modes": []})

    assert device["options"]["swing_modes"] == []


def test_the_temperature_sensor_offset_is_dropped() -> None:
    """5.0 finds the offset by itself, so the 4.x setting has no place."""
    _, device = migration.convert_legacy_device(CUSTOM_4X)

    assert "temp_sensor_offset" not in device["options"]
    assert "temp_sensor_offset" not in device["connection"]


def test_extra_options_are_merged() -> None:
    """Options that 4.x kept as entity state end up in the options."""
    _, device = migration.convert_legacy_device(
        CUSTOM_4X, {"external_temperature_sensor": "sensor.room"}
    )

    assert device["options"]["external_temperature_sensor"] == "sensor.room"


def test_raw_and_validated_4x_yaml_give_the_same_block() -> None:
    """Missing lists get the 4.x defaults, as 4.x itself did at run time."""
    raw = {"name": "Living room AC", "host": "192.168.1.100", "mac": MAC}

    assert migration.convert_legacy_device(raw) == migration.convert_legacy_device(
        VALIDATED_4X
    )


def test_a_vrf_sub_unit_keeps_its_controller() -> None:
    """The 4.x key <sub mac>@<controller mac> becomes the same 5.0 key."""
    key, device = migration.convert_legacy_device(
        {"name": "V", "host": "10.0.0.6", "mac": "aabbccddeeff00@112233445566"}
    )
    ((mac, validated),) = passes_the_schema(key, device).items()

    assert mac == "aabbccddeeff00"
    assert validated["connection"]["local"]["mac_controller_local"] == "112233445566"


def test_unique_ids_map_to_the_5_0_entities() -> None:
    """Moved entities keep their history. Entities without a 5.0 match stay."""
    new = migration._new_unique_id  # noqa: SLF001

    assert new(f"gree_{MAC}", MAC, MAC) == f"{MAC}_hvac"
    assert new(f"{MAC}_lights", MAC, MAC) == f"{MAC}_lights"
    assert new(f"{MAC}_room_humidity", MAC, MAC) == f"{MAC}_room_humidity"
    assert new(f"{MAC}_outside_temperature", MAC, MAC) == f"{MAC}_outdoor_temperature"
    assert new(f"{MAC}_target_temp_step", MAC, MAC) is None
    assert new(f"{MAC}_external_temperature_sensor", MAC, MAC) is None


def test_only_the_climate_entity_of_a_vrf_sub_unit_moves() -> None:
    """4.x gave all sub-units of a controller the same IDs for the other entities."""
    new = migration._new_unique_id  # noqa: SLF001
    sub, controller = "aabbccddeeff00", "112233445566"

    assert new(f"gree_{sub}", sub, controller) == f"{sub}_hvac"
    assert new(f"{controller}_lights", sub, controller) is None


def test_the_yaml_block_parses_and_validates() -> None:
    """The block in the repair issue is pasted as it is, so it must load."""
    _, config = migration.convert_legacy_device(VALIDATED_4X)
    block = migration._legacy_yaml_block(  # noqa: SLF001
        [migration.LegacyDevice(key=MAC, mac=MAC, mac_controller=MAC, config=config)]
    )
    parsed = cast(dict[str, Any], parse_yaml(block))

    assert MAC in ITEM_SCHEMA(parsed["gree_custom"][0])["devices"]


def test_a_mac_of_digits_only_stays_text_in_the_yaml_block() -> None:
    """YAML would read 123456789012 as a number without quotes."""
    mac = "123456789012"
    config = {"connection": {"local": {"host": "1.2.3.4"}}, "options": {"name": "n"}}
    block = migration._legacy_yaml_block(  # noqa: SLF001
        [migration.LegacyDevice(key=mac, mac=mac, mac_controller=mac, config=config)]
    )

    parsed = cast(dict[str, Any], parse_yaml(block))
    (key,) = parsed["gree_custom"][0]["devices"]
    assert key == mac
