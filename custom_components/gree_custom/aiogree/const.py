"""Constants for the aiogree."""

MAX_PACK_SIZE = 512

# Some firmwares cap a status request by column count, not by size.
# Measured on a U-CS532Z V3.75 unit: 29 props answered, 30 returned an empty
# result and 31 or more got no reply at all, independent of the pack size.
# The limit differs per firmware, so it is measured once right after binding
# (DeviceApiClient.probe_device_limits) instead of fixed. The search never
# goes below this size, and neither do the batches that use the result.
MIN_PACK_PROPS = 5

# A prop every unit answers. A probe request holds it, so a reply without it
# means the request had too many columns.
STATUS_CANARY_PROP = "Pow"

# After a status request gets no answer, the canary prop is asked up to this
# many times, PROBE_TIMEOUT each, to tell an ignored prop from a silent device.
STATUS_CANARY_PROP_MAX_REQUESTS = 2

# The probe requests at bind time wait this long, once, instead of the
# configured device timeout and retries, so a unit that goes silent on a too
# large request does not stall the bind.
PROBE_TIMEOUT = 5.0

# A probe over a transport that never hands a late reply to a later request
# (UDP: a request that times out resets its socket) waits only this long. A LAN
# reply takes milliseconds, while a probe above the limit of some firmwares gets
# no reply at all, so the full PROBE_TIMEOUT cost seconds at every start (issue
# 635). Over MQTT a late reply of an earlier probe could pass a later probe the
# unit did not answer and set the limit too high, so those probes keep
# PROBE_TIMEOUT.
PROBE_TIMEOUT_LOCAL = 2.0

# After a command, the sent values are shown for at most this many seconds
# while the device still reports the old ones. A VRF gateway caches the state of
# its indoor units and can answer with the old state for a few seconds after a
# command. After this time the reported value wins, so a command the device
# rejected is not shown for ever.
HELD_VALUE_TTL = 8.0

MIN_TEMP_C = 16
MAX_TEMP_C = 30

MIN_TEMP_F = 61
MAX_TEMP_F = 86

MIN_HUM_COOL_P = 40
MAX_HUM_COOL_P = 80

MIN_HUM_DRY_P = 30
MAX_HUM_DRY_P = 70

DEFAULT_DEVICE_USERID = 0
DEFAULT_DEVICE_PORT = 7000
