"""Helpers for the Gree device API."""

from collections.abc import Iterable, Iterator
from itertools import islice
import json
import logging
from typing import Any, TypeVar

from .cipher import (
    GREE_GENERIC_DEVICE_KEY_ECB,
    CipherBase,
    EncryptionVersion,
    get_cipher,
)
from .const import MAX_PACK_SIZE, MAX_TEMP_C, MAX_TEMP_F, MIN_TEMP_C, MIN_TEMP_F
from .errors import GreeError

TEMSEN_OFFSET = 40

_LOGGER = logging.getLogger(__name__)


def gree_encrypt_pack(
    json_payload: dict[str, Any],
    cipher: CipherBase,
) -> dict[str, Any]:
    """Encrypt a protocol pack for transmission to the device."""

    if cipher is None:
        raise GreeError("Cipher must not be None")

    len1 = len(json.dumps(json_payload).encode("utf-8"))
    # encrypt pack if present
    if pack := json_payload.get("pack"):
        len2 = len(json.dumps(pack).encode("utf-8"))
        # WARNING: Packs over MAX_PACK_SIZE bytes may fail to get a response
        if len2 >= MAX_PACK_SIZE:
            _LOGGER.warning(
                "Pack length is over %d bytes. Expect no response", MAX_PACK_SIZE
            )

        json_payload["pack"], tag = cipher.encrypt(json.dumps(pack))
        if tag is not None:
            json_payload["tag"] = tag

        len3 = len(json_payload["pack"].encode("utf-8"))

        len4 = len(json.dumps(json_payload).encode("utf-8"))
        _LOGGER.debug(
            "Before Encryption(payload=%d, pack=%d) | After Encryption(payload=%d, pack=%d)",
            len1,
            len2,
            len3,
            len4,
        )
    return json_payload


def gree_decrypt_pack(
    recv_json: dict[str, Any],
    cipher: CipherBase,
) -> dict:
    """Decode and decrypt a response from a Gree device."""

    if cipher is None:
        raise GreeError("Cipher must not be None")

    if encoded_pack := recv_json.get("pack"):
        tag = recv_json.get("tag")
        if (
            tag is not None
            and cipher.version == EncryptionVersion.V1
            and cipher.key == GREE_GENERIC_DEVICE_KEY_ECB
        ):
            # GREE PROTOCOL: some V2 firmwares (seen: ver V2.0.0) answer a scan
            # under AES-GCM with the generic GCM key, even when the scan went
            # out with the generic V1 key. The tag shows it is a GCM reply.
            cipher = get_cipher(EncryptionVersion.V2)
        decrypted_pack = cipher.decrypt(encoded_pack, tag)
        # Replace encrypted pack with decrypted data
        recv_json["pack"] = json.loads(decrypted_pack)

    return recv_json


def gree_extract_macs(raw_mac: str) -> tuple[str, str]:
    """Extract the (mac, mac_controller) from a given raw_mac."""
    normalized_mac = raw_mac.replace(":", "").replace("-", "").strip().lower()

    # For VRF units, the MAC will be of >12 characters and end in "00"
    # where for MQTT the first 12 are the main_device MAC and the full string the sub_device
    # For imported configs in mac@main_mac format separate them
    # TODO: Cloud has a "pmac" field. Check if it is "parent mac" aka main_device.
    # For a zone controller it is the gateway, the first 12 characters of each
    # sub-unit MAC, and gree_discover_devices_cloud() uses it in that case only.
    if "@" in normalized_mac:
        mac, mac_controller = normalized_mac.split("@", 1)
    elif len(normalized_mac) > 12 and normalized_mac.endswith("00"):
        mac = normalized_mac
        mac_controller = normalized_mac[:12]
    else:
        mac = mac_controller = normalized_mac

    return mac, mac_controller


T = TypeVar("T")


def chunked(iterable: Iterable[T], size: int) -> Iterator[list[T]]:
    """Create chunks of data."""
    it = iter(iterable)
    while chunk := list(islice(it, size)):
        yield chunk


def redact_str(to_redact: str | None) -> str:
    """Redact an encryption key."""
    return (
        to_redact[:5] + "[redacted]"
        if (to_redact and to_redact.strip())
        else "[no_key]"
    )


class TempOffsetResolver:
    """Detect whether this sensor reports temperatures in °C or in (°C + 40)."""

    # Continues to check, and bases decision on historical min and max raw values
    # since there are extreme cases which would result in a switch.
    # Two running values are stored (min & max raw).
    #
    # Note: This could be simplified by just using 40C as a max point
    # for the unoffset case and a min point for the offset case. But
    # this doesn't account for the marginal cases around 40C as well.
    #
    # Example:

    # if raw < 40:
    #     return raw
    # else:
    #     return raw - 40

    def __init__(
        self,
        indoor_min: float = -15.0,  # coldest plausible indoor °C
        indoor_max: float = 40.0,  # hottest plausible indoor °C
        offset: float = TEMSEN_OFFSET,  # device's fixed offset
        margin: float = 2.0,  # tolerance before "impossible":
        assume_offset: bool = False,  # what to return while still undecided
    ) -> None:
        """Initialize the resolver."""
        self._lo_lim = indoor_min - margin
        self._hi_lim = indoor_max + margin
        self._offset = offset
        self._assume_offset = assume_offset

        self._min_raw: float | None = None
        self._max_raw: float | None = None
        self._has_offset: bool | None = None  # undecided until True/False

    @property
    def has_offset(self) -> bool | None:
        """Return whether the sensor has the offset, or None while undecided."""
        return self._has_offset

    def evaluate(self, raw: float, assume_offset: bool | None = None) -> float:
        """Evaluate the raw temperature and return corrected value.

        `assume_offset` overrides the constructor value for this call. It is
        only used while the resolver is still undecided.
        """
        if self._min_raw is None or raw < self._min_raw:
            self._min_raw = raw
        if self._max_raw is None or raw > self._max_raw:
            self._max_raw = raw
        self._check()  # evaluate every time, so it can change it's mind as needed
        if self._has_offset is not None:
            has_offset = self._has_offset
        elif assume_offset is not None:
            has_offset = assume_offset
        else:
            has_offset = self._assume_offset
        return raw - self._offset if has_offset else raw

    def _check(self) -> None:
        if self._min_raw is None or self._max_raw is None:
            return  # not enough data yet

        lo, hi = self._min_raw, self._max_raw
        penalty_no = self._penalty(lo, hi)
        penalty_off = self._penalty(lo - self._offset, hi - self._offset)
        if penalty_no == penalty_off:
            return  # still ambiguous - keep collecting data
        self._has_offset = penalty_off < penalty_no

    def _penalty(self, lo: float, hi: float) -> float:
        pen = 0.0
        if lo < self._lo_lim:
            pen += self._lo_lim - lo
        if hi > self._hi_lim:
            pen += hi - self._hi_lim
        return pen


def gree_get_target_temp_props_from_f(desired_temp_f: int) -> tuple[int, int]:
    """Get SetTem and TemRec for a given Fahrenheit temperature. Only integer values supported."""
    # See: https://github.com/tomikaa87/gree-remote

    if desired_temp_f > MAX_TEMP_F:
        _LOGGER.warning(
            "The desired temperature is greater than allowed. Clamping to highest value: %d > %d",
            desired_temp_f,
            MAX_TEMP_F,
        )
        desired_temp_f = MAX_TEMP_F

    if desired_temp_f < MIN_TEMP_F:
        _LOGGER.warning(
            "The desired temperature is lower than allowed. Clamping to lowest value: %d < %d",
            desired_temp_f,
            MIN_TEMP_F,
        )
        desired_temp_f = MIN_TEMP_F

    celsius = (desired_temp_f - 32.0) * 5.0 / 9.0
    SetTem = round(celsius)  # noqa: N806
    TemRec = int((celsius - SetTem) > -0.001)  # noqa: N806

    return SetTem, TemRec


def gree_get_target_temp_props_from_c(desired_temp_c: float) -> tuple[int, int]:
    """Get SetTem and TemRec for a given 1/2 degree Celsius temperature."""

    if desired_temp_c > MAX_TEMP_C:
        _LOGGER.warning(
            "The desired temperature is greater than allowed. Clamping to highest value: %d > %d",
            desired_temp_c,
            MAX_TEMP_C,
        )
        desired_temp_c = MAX_TEMP_C

    if desired_temp_c < MIN_TEMP_C:
        _LOGGER.warning(
            "The desired temperature is lower than allowed. Clamping to lowest value: %d < %d",
            desired_temp_c,
            MIN_TEMP_C,
        )
        desired_temp_c = MIN_TEMP_C

    # Encode any floating-point temperature T into:
    #   ‣ temp_int: the integer (°C) portion of the nearest 0.0/0.5 step,
    #   ‣ half_bit: 1 if the nearest step has a ".5", else 0.

    # This "finds the closest multiple of 0.5" to T, then:
    #   n = round(T * 2)
    #   temp_int = n >> 1      (i.e. floor(n/2))
    #   half_bit = n & 1       (1 if it's an odd half-step)

    # 1) Compute "twice T" and round to nearest integer:
    #    math.floor(T * 2 + 0.5) is equivalent to rounding ties upward.
    n: int = round(desired_temp_c * 2)

    # 2) The low bit of n says ".5" (odd) versus ".0" (even):
    TemRec = n & 1  # noqa: N806

    # 3) Shifting right by 1 gives floor(n/2), i.e. the integer °C of that nearest half-step:
    SetTem = n >> 1  # noqa: N806

    return SetTem, TemRec


def gree_get_target_temperature_f(SetTem: int, TemRec: int) -> float:
    """Convert SetTem and TemRec back to the Fahrenheit temperature."""

    # Convert SetTem back to the minimum and maximum Fahrenheit before rounding
    # We consider the worst case scenario: SetTem could be the result of rounding from any value in a range
    # If TemRec is 1, it indicates the value was closer to the upper range of the rounding
    # If TemRec is 0, it indicates the value was closer to the lower range

    if TemRec == 1:
        # SetTem is closer to its higher bound, so we consider SetTem as the lower limit
        min_celsius: float = SetTem
        max_celsius: float = SetTem + 0.4999  # Just below the next rounding threshold
    else:
        # SetTem is closer to its lower bound, so we consider SetTem-1 as the potential lower limit
        min_celsius = SetTem - 0.4999  # Just above the previous rounding threshold
        max_celsius = SetTem

    # Convert these Celsius values back to Fahrenheit
    min_fahrenheit = (min_celsius * 9.0 / 5.0) + 32.0
    max_fahrenheit = (max_celsius * 9.0 / 5.0) + 32.0

    return round((min_fahrenheit + max_fahrenheit) / 2.0)


def gree_get_target_temperature_c(SetTem: int, TemRec: int) -> float:
    """Convert SetTem and TemRec back to the Celsius temperature."""

    # Given:
    #   SetTem = the "rounded-down" integer (⌊T⌋ or for negatives, floor(T))
    #   TemRec = 0 or 1, where 1 means "there was a 0.5"
    # Returns the original temperature as a float.

    return SetTem + (0.5 if TemRec else 0.0)


def gree_get_target_humidity_prop_from_p(
    desired_humidity_percentage: int, min_val: int, max_val: int
) -> int:
    """Compute the prop value for a given humidity percentage."""

    if desired_humidity_percentage > max_val:
        _LOGGER.warning(
            "The desired humidity is greater than allowed. Clamping to highest value: %d > %d",
            desired_humidity_percentage,
            max_val,
        )
        desired_humidity_percentage = max_val

    if desired_humidity_percentage < min_val:
        _LOGGER.warning(
            "The desired humidity is lower than allowed. Clamping to lowest value: %d < %d",
            desired_humidity_percentage,
            min_val,
        )
        desired_humidity_percentage = min_val

    if desired_humidity_percentage % 5 != 0:
        _LOGGER.warning(
            "Humidity target %s is not a multiple of 5; rounding to the nearest multiple",
            desired_humidity_percentage,
        )
        desired_humidity_percentage = round(desired_humidity_percentage / 5) * 5

    return int((desired_humidity_percentage - 15) / 5)


def gree_get_target_humidity_p(Dwet: int) -> int:
    """Return a humidity percentage based on the device property value."""

    return 5 * Dwet + 15
