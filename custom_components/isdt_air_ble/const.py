import re
from enum import StrEnum

DOMAIN = "isdt_air_ble"


class DeviceType(StrEnum):
    """Device type classification."""

    CHARGER = "charger"
    ADAPTER = "adapter"


class AdapterProtocol(StrEnum):
    """Wire protocol spoken by an adapter device.

    Adapters share the transport layer (0x31 frame header, bind handshake,
    hardware-info query) but use different status commands:
      - MASS2:  WorkStatusReq 0xC2 → 0xC3, fixed 8-port frame
      - PS200:  WorkStatusReq 0x94 → 0x95, variable channel count in the
                frame itself (Power 200 family)
    """

    MASS2 = "mass2"
    PS200 = "ps200"


class ChargeSessionAction(StrEnum):
    """What the "Charging Since" sensor should do with its latched start time."""

    CLEAR = "clear"    # no battery / not charging — report nothing
    ANCHOR = "anchor"  # (re)compute the start time from the device counter
    KEEP = "keep"      # keep the timestamp already latched for this session

# Config entry kind. Entries without this key are chargers or adapters.
CONF_DEVICE_KIND = "device_kind"
DEVICE_KIND_BATTAIR = "battair"


def is_battair_entry(entry) -> bool:
    """Return True for a BattAir pack or plugin entry."""
    return entry.data.get(CONF_DEVICE_KIND) == DEVICE_KIND_BATTAIR


# Options
# Pause between two commands of the poll cycle, 100 ms by default. Some
# chargers skip commands that arrive too close together on a weaker link,
# so it can be raised.
CONF_COMMAND_INTERVAL = "command_interval"
DEFAULT_COMMAND_INTERVAL = 100  # milliseconds
MIN_COMMAND_INTERVAL = 100
MAX_COMMAND_INTERVAL = 1000

# Adapter phantom-load filter (MASS2 etc.)
# Charging pads in standby periodically pulse small amounts of power
# (Apple pads ~0.2 W, Samsung pads up to ~0.6 W) to probe for devices.
# These pulses flip the port_status sensor and pollute the recorder.
# The filter zeroes out a port's data when power stays below the
# threshold, and requires it to stay above the threshold for at least
# the debounce window before reporting it as active.
CONF_PHANTOM_THRESHOLD = "phantom_threshold"   # watts — instant-active
CONF_PHANTOM_DEBOUNCE = "phantom_debounce"     # seconds — down-hysteresis
CONF_PHANTOM_SUSTAIN = "phantom_sustain"       # seconds — sustained low-power
DEFAULT_PHANTOM_THRESHOLD = 1.0
DEFAULT_PHANTOM_DEBOUNCE = 2.5
DEFAULT_PHANTOM_SUSTAIN = 5.0

# BLE GATT characteristic UUIDs
CHAR_UUID_AF01 = "0000af01-0000-1000-8000-00805f9b34fb"  # Notify/Write (normal polling)
CHAR_UUID_AF02 = "0000af02-0000-1000-8000-00805f9b34fb"  # Write (hardware info)

# BLE request commands (written to CHAR_UUID_AF02)
#   BindReq: registers the client with the charger (once after connect, before data polling)
#   Response CMD: 0x19 on AF02 (bound_status: 0=ok)
CMD_BIND_REQ = 0x18
RESP_BIND = 0x19

# BindReq status byte (last byte). Always 1 per the protocol.
# The device decides itself whether the UUID is known or pairing is needed.
BIND_STATUS = 0x01

# BindResp result codes (second byte after RESP_BIND)
#   0 = bound (UUID known or just stored after user pressed the button)
#   1 = waiting — device beeps and waits for the user to press a button;
#       a second BindResp with code 0 follows after the press
BIND_RESULT_OK = 0
BIND_RESULT_WAITING = 1

# Config entry data keys
CONF_BIND_UUID = "bind_uuid"
CONF_MODEL_ID = "model_id"

#   HardwareInfoReq: queries HW version, FW version, and serial number (once after connect)
#   Response CMD: 0xE1 on AF02
CMD_HARDWARE_INFO_REQ = bytearray([0xE0])

# BLE request commands (written to CHAR_UUID_AF01, response via notifications)
#   AlarmToneReq: queries the current alarm tone status (on/off)
#   Response CMD: 0x93
CMD_ALARM_TONE_REQ = bytearray([0x12, 0x92])
CMD_ALARM_TONE_SET = bytearray([0x13, 0x9C])

#   ElectricReq: queries voltages and currents for a channel (+ cell voltages)
#   Byte 2: channel (0–5), Response CMD: 0xE5
CMD_ELECTRIC_REQ = bytearray([0x12, 0xE4])

#   WorkStateReq: queries charge state, capacity, battery type etc. for a channel
#   Byte 2: channel (0–5), Response CMD: 0xE7
CMD_WORKSTATE_REQ = bytearray([0x13, 0xE6])

#   IRReq: queries internal resistance of cells for a channel
#   Byte 2: channel (0–5), Response CMD: 0xFB
CMD_IR_REQ = bytearray([0x13, 0xFA])

# BLE response command bytes (received via AF01/AF02 notifications)
RESP_HARDWARE_INFO = 0xE1   # HardwareInfoResp on AF02
RESP_ALARM_TONE    = 0x93   # AlarmToneResp
RESP_ELECTRIC      = 0xE5   # ElectricResp
RESP_WORKSTATE     = 0xE7   # ChargerWorkStateResp
RESP_IR            = 0xFB   # IRResp

# WorkState status mapping for round-cell chargers (C4 Air, A8 Air, …)
WORK_STATE_MAP = {
    0: "idle",
    1: "charging",  # Pre-charge / trickle phase
    2: "charging",  # Active charging (CC phase)
    3: "charging",  # Active charging
    4: "charging",  # CV phase / topping
    5: "error",
    6: "done",      # 100% capacity_percentage, fully charged
}

# Battery type mapping for round-cell chargers
BATTERY_TYPE_MAP = {
    0: "LiHV",     # 4.35V Lithium High Voltage
    1: "LiIon",    # 4.20V Standard Lithium-Ion
    2: "LiFe",     # 3.65V Lithium Iron Phosphate (LiFePO4)
    3: "NiZn",     # Nickel-Zinc
    4: "NiMH/Cd",  # Nickel Metal Hydride / Cadmium
    5: "LiIon",    # 1.50V Lithium-Ion (special variant)
    6: "Auto",     # Automatic detection
}

# WorkState mapping for the Air 8 LiPo balance charger.
# The Air 8 firmware uses a different state enum than the round-cell
# chargers (idle/CC/CV plus storage, discharge and balance modes).
# v1 collapses every non-idle, non-done state to "charging" so the
# existing status sensor enum (empty/idle/charging/done/error) stays valid.
AIR8_WORK_STATE_MAP = {
    0: "idle",
    3: "charging",     # CC fast-charge
    4: "charging",
    5: "charging",     # ≥90% / CV
    6: "done",         # full
    7: "charging",     # storage modes
    8: "charging",
    9: "charging",
    10: "charging",
    11: "done",        # storage complete
    12: "charging",    # discharge in progress
    13: "done",        # discharge complete
    14: "charging",    # balance/destroy
    15: "done",
    16: "charging",
    17: "charging",
    18: "charging",
}

# Battery chemistry mapping for LiPo balance chargers (Air 8, K2 Air, K4).
# The enum is different from the round-cell chargers — index 1 is LiPo
# (not LiIon) and the higher indices are LiPo-specific chemistries.
AIR8_BATTERY_TYPE_MAP = {
    0: "LiHV",     # 4.35V Lithium High Voltage
    1: "LiPo",     # 4.20V Lithium Polymer
    2: "LiIon",    # 4.20V Lithium-Ion
    3: "LiFe",     # 3.65V Lithium Iron Phosphate
    4: "Pb",       # Lead-Acid
    5: "NiMH/Cd",  # Nickel Metal Hydride / Cadmium
    6: "ULiHV",    # Ultra-High Voltage LiHV
}

# Charger families that share the LiPo balance-charger work-state and
# battery-chemistry enums. The wire protocol is identical to the round-cell
# chargers; only the byte 17 (battery_type) and byte 3 (work_state) field
# semantics differ.
#
# Members:
#   - "Air 8" (single channel, 1S-8S)
#   - "K2 Air" (two independent channels, 1S-6S each, parallel mode 1S-12S)
#   - "K4" (two independent channels, 1S-8S each, parallel mode)
BALANCE_CHARGER_MODELS = frozenset({"Air 8", "K2 Air", "K4"})

# Camera battery chargers (NP2 Air for Sony, LP2 Air for Canon). Same wire
# protocol as the round-cell chargers, but a different work-state enum:
#   0      no battery in the slot
#   19     charging (normal mode)
#   21/22  charge done (not yet seen on a device)
#   any other non-zero value: charging in an alternative charge mode
# A non-zero error_code overrides the work state. After a battery is removed
# the slot reports 0 again, but keeps the last capacity, voltage, current,
# duration and battery type, so state 0 alone decides that the slot is empty.
CAMERA_CHARGER_MODELS = frozenset({"NP2 Air", "LP2 Air"})

# Chargers that send an all-zero ElectricResp cell list: the round-cell
# chargers (one cell per slot, voltage in output_voltage) and the camera
# chargers. Verified on C4 Air captures, the others by their slot layout.
NO_CELL_DATA_MODELS = frozenset(
    {"C4 Air", "C4 EVO", "A4 Air", "A8 Air"}
) | CAMERA_CHARGER_MODELS

CAMERA_WORK_STATE_MAP = {
    0: "empty",
    19: "charging",
    21: "done",
    22: "done",
}

CAMERA_BATTERY_TYPE_MAP = {
    7: "NP-FZ100",
    8: "NP-FW50",
    9: "NP-BX1",
    10: "LP-E6",
    11: "LP-E12",
    12: "LP-E17",
}

# Manufacturer data company ID (ISDT)
ISDT_MANUFACTURER_ID = 43962  # 0xABBA

# Device model lookup from manufacturer_data bytes [2:6]
DEVICE_MODEL_MAP = {
    "01010000": "K4",
    "81010000": "K4",
    "01020000": "X16",
    "01030000": "Air 8",
    "01040000": "K2 Air",
    "01050000": "NP2 Air",
    "81050000": "NP2 Air",
    "01060000": "LP2 Air",
    "81060000": "LP2 Air",
    "01070000": "C4 Air",
    "01080000": "Power 200",
    "010b0000": "PB10DW",
    "010b0001": "PB10DW",
    "010c0000": "PB50DW",
    "010d0000": "Power 200H",
    "010e0000": "Power 200X",
    "010f0000": "A4 Air",
    "810f0000": "A4 Air",
    "010f00a8": "A8 Air",
    "810f00a8": "A8 Air",
    "01100000": "PB70W",
    "01100001": "PB70W",
    "01110000": "EDGE",
    "01120000": "PB25DW",
    "01120001": "PB25DW",
    "01c00000": "608PD",
    "81c00000": "608PD",
    "81c00100": "PB25DW",
    "81c00200": "PB50DW",
    "01350000": "MASS2",
    "C4Air": "C4 Air",
    "NP2Air": "NP2 Air",
    "LP2Air": "LP2 Air",
    "A4Air": "A4 Air",
    "A8Air": "A8 Air",
}

# Map model names to device types
MODEL_DEVICE_TYPE_MAP: dict[str, DeviceType] = {
    "MASS2": DeviceType.ADAPTER,
    "Power 200": DeviceType.ADAPTER,
    "Power 200H": DeviceType.ADAPTER,
    "Power 200X": DeviceType.ADAPTER,
}

# Map adapter model names to their wire protocol (default: MASS2)
MODEL_ADAPTER_PROTOCOL_MAP: dict[str, AdapterProtocol] = {
    "Power 200": AdapterProtocol.PS200,
    "Power 200H": AdapterProtocol.PS200,
    "Power 200X": AdapterProtocol.PS200,
}

# Map model names to channel/slot counts
MODEL_CHANNEL_COUNT_MAP: dict[str, int] = {
    "A8 Air": 8,  # Channels 0-7
    "A4 Air": 4,
    "K2 Air": 2,  # Two balance channels
    "K4": 2,      # Two balance channels
    "Air 8": 1,   # Single LiPo pack port (up to 8 cells on one channel)
    "NP2 Air": 2,
    "LP2 Air": 2,
    # Default for most chargers is 6 channels
}

MASS2_PORT_COUNT = 8

# MASS2 physical port layout (from MASS2Base.java line 119)
# Slots 1-6 are USB-C, slots 7-8 are USB-A
MASS2_PORT_LABELS = [
    "USB-C1", "USB-C2", "USB-C3", "USB-C4",
    "USB-C5", "USB-C6", "USB-A1", "USB-A2",
]

PS200_PORT_COUNT = 5

# Power 200 channel layout: channel 0 is the wireless charging pad,
# channels 1-4 are the USB ports (order per Power200Base.USBName).
PS200_PORT_LABELS = [
    "Wireless", "USB-A", "USB-C1", "USB-C2", "USB-C3",
]


def get_device_type(model: str) -> DeviceType:
    """Get device type for a model name. Defaults to CHARGER."""
    return MODEL_DEVICE_TYPE_MAP.get(model, DeviceType.CHARGER)


def get_adapter_protocol(model: str) -> AdapterProtocol:
    """Get the wire protocol for an adapter model. Defaults to MASS2."""
    return MODEL_ADAPTER_PROTOCOL_MAP.get(model, AdapterProtocol.MASS2)


def get_port_count(model: str) -> int:
    """Get the number of output ports for an adapter model."""
    if get_adapter_protocol(model) == AdapterProtocol.PS200:
        return PS200_PORT_COUNT
    return MASS2_PORT_COUNT


def get_port_labels(model: str) -> list[str]:
    """Get the physical port labels for an adapter model."""
    if get_adapter_protocol(model) == AdapterProtocol.PS200:
        return PS200_PORT_LABELS
    return MASS2_PORT_LABELS


def get_channel_count(model: str) -> int:
    """Get number of channels/slots for a charger model. Defaults to 6."""
    return MODEL_CHANNEL_COUNT_MAP.get(model, 6)


def supports_cell_voltages(model: str) -> bool:
    """Whether a charger can report per-cell voltages.

    The round-cell and camera chargers send the ElectricResp cell list,
    but all zeros (every C4 Air capture), and the slot voltage is in
    output_voltage only. Other models keep the cell sensors: the balance
    chargers fill the list, and for models without a capture yet (X16,
    608PD, …) there is no evidence either way.
    """
    return model not in NO_CELL_DATA_MODELS


def cell_voltages_enabled_by_default(model: str) -> bool:
    """Cell sensors are enabled by default where the card needs them.

    The pack tile of the balance chargers is built from the cell sensors.
    Models without confirmed cell data keep them disabled by default.
    """
    return model in BALANCE_CHARGER_MODELS


# Round-cell chargers whose WorkState carries the charge settings stored
# for the slot (cut-off in bytes 20-21, capacity limit in mAh in
# bytes 32-35). Only verified on the C4 Air so far.
CHARGE_SETTINGS_MODELS = frozenset({"C4 Air"})


def supports_charge_settings(model: str) -> bool:
    """Whether a charger reports its per-slot charge settings."""
    return model in CHARGE_SETTINGS_MODELS


_CHARGE_SETTING_KEYS = frozenset({"work_current", "cutoff_mv", "capacity_limit_mah"})


def supports_energy(model: str) -> bool:
    """Whether a charger reports the charged energy (mWh) per slot.

    The NP2 Air and LP2 Air send 0 in the energy field of every work-state
    update while the mAh counter counts normally (issue #13).
    """
    return model not in CAMERA_CHARGER_MODELS


def charge_session_action(
    work_state: str,
    work_period: int,
    last_work_period: int,
    has_anchor: bool,
) -> ChargeSessionAction:
    """Decide how the "Charging Since" timestamp reacts to a poll.

    The start of a charge is derived as ``now - work_period``, but neither
    side of that subtraction is stable: ``now`` carries microseconds, so
    recomputing it on every poll wrote a new state every couple of seconds,
    and the device's own counter does not advance in lockstep with
    wall-clock time, so the result also wandered by minutes over a single
    charge.

    The timestamp is therefore anchored once and then held for the rest of
    the session. It is re-anchored only when a genuinely new session
    starts, which shows up as the device counter jumping backwards — a
    battery swapped out and back in fast enough that no idle poll fell in
    between still resets the counter.

    Callers must only pass a work state the device actually reported. A
    cycle that produced no WorkState frame at all carries no information
    about the session and must leave the latch untouched, rather than
    reaching CLEAR here and re-anchoring on the next frame.
    """
    if work_state in ("empty", "idle") or work_period <= 0:
        return ChargeSessionAction.CLEAR
    if not has_anchor or work_period < last_work_period:
        return ChargeSessionAction.ANCHOR
    return ChargeSessionAction.KEEP


_CHANNEL_UID_RE = re.compile(r"ch(\d+)_(.+)$")
_SLOT_UID_RE = re.compile(r"slot(\d+)_")
_CELL_KEY_RE = re.compile(r"cell\d+$")


def is_cell_voltage_unique_id(unique_id: str, address: str) -> bool:
    """Whether a unique_id belongs to a per-cell voltage sensor."""
    prefix = f"{address}_"
    if not unique_id.startswith(prefix):
        return False
    m = _CHANNEL_UID_RE.match(unique_id[len(prefix):])
    return bool(m and _CELL_KEY_RE.fullmatch(m.group(2)))


def is_stale_charger_unique_id(
    unique_id: str, address: str, model: str, channel_count: int
) -> bool:
    """Whether an entity-registry unique_id is stale for this charger.

    Entities can outlive the code that created them: before a model is
    known (or before it was supported at all) the integration falls back
    to a generic 6-channel charger profile, registering entities the real
    device never provides. Those registry entries stick around as
    permanently disabled/unavailable ghosts, so setup prunes:

    - per-channel entities on channels the model doesn't have,
    - per-slot entities on slots the model doesn't have,
    - cell-voltage entities on models without per-cell data,
    - energy entities on models that report no energy,
    - charge-setting entities on models that report no charge settings.
    """
    prefix = f"{address}_"
    if not unique_id.startswith(prefix):
        return False
    rest = unique_id[len(prefix):]

    m = _CHANNEL_UID_RE.match(rest)
    if m:
        if int(m.group(1)) >= channel_count:
            return True
        key = m.group(2)
        if key == "energy_done_wh":
            return not supports_energy(model)
        if key in _CHARGE_SETTING_KEYS:
            return not supports_charge_settings(model)
        return bool(_CELL_KEY_RE.fullmatch(key)) and not supports_cell_voltages(model)

    m = _SLOT_UID_RE.match(rest)
    if m:
        return int(m.group(1)) > channel_count

    return False


def is_sub_device_identifier(identifier: str, address: str) -> bool:
    """Whether a registry identifier names one of this device's slots or ports.

    Slot devices are registered as ``<address>_slot<n>`` and port devices as
    ``<address>_port<n>``; the main device is the bare address.
    """
    for kind in ("_slot", "_port"):
        suffix = identifier.removeprefix(f"{address}{kind}")
        if suffix != identifier and suffix.isdigit():
            return True
    return False


def should_inherit_area(
    device_area: str | None, main_area: str, previous_area: str | None = None
) -> bool:
    """Whether a slot/port sub-device should take over the main device's area.

    Slots and ports are separate devices so their sensors group nicely, but
    Home Assistant asks for an area per device and inherits nothing along
    ``via_device``. Sub-devices therefore follow the main device — unless
    the user deliberately put one somewhere else.

    ``previous_area`` is the area the main device just moved away from. A
    sub-device still sitting there was following the main device, so it
    moves along; one in any other area was placed by hand and stays put.
    At setup time there is no previous area, so only sub-devices without
    an area at all are filled in.
    """
    if device_area == main_area:
        return False  # already correct
    if device_area is None:
        return True  # never assigned
    return device_area == previous_area


# ---------------------------------------------------------------------------
# MASS2 adapter commands (written to CHAR_UUID_AF01)
# ---------------------------------------------------------------------------

# WorkStatusReq: polls real-time port status (voltage, current, protocol)
# Response CMD: 0xC3
CMD_MASS2_WORK_STATUS_REQ = bytearray([0x12, 0xC2])

# SettingsReq: query device settings (beep, volume, mute schedule, alarms)
# Response CMD: 0xCB
CMD_MASS2_SETTINGS_REQ = bytearray([0x12, 0xCA])

# SettingsSetReq: write device settings
# (full 21-byte frame: scheduledMute, volume, operationSoundRepeatDay,
#  openingTime[2], closingTime[2], 4 × (switchRepeatDay, openingTime[2]))
CMD_MASS2_SETTINGS_SET = bytearray([0x12, 0xC8])

# SetTimeReq: push current wall-clock time + tz offset to the device RTC.
# Sent on every successful connect; without it, the device clock stays
# on whatever it booted with (typically 2000-01-01) and per-port
# schedules / alarm clocks would not fire at the right time.
CMD_MASS2_SET_TIME = bytearray([0x12, 0xCE])

# USB schedules ("scheduled output" per USB-C port, C1..C6).
# Read:  12 C6 -> 31 C7 + 30 bytes (6 ports x {repeat, on[h,m], off[h,m]})
# Write: 12 C4 + the same 30 bytes -> 31 C5 01 (ack). The device stores the
# whole block, so a write always carries all six ports.
CMD_MASS2_USB_SCHEDULES_REQ = bytearray([0x12, 0xC6])
CMD_MASS2_USB_SCHEDULES_SET = bytearray([0x12, 0xC4])

# Force a port on while its schedule keeps it off: 12 CC (port | 0x80),
# port 1-based -> 31 CD 01. The firmware has no matching "off" command; the
# flag is cleared when the port's schedule is switched off (repeat bit 7
# cleared in a 12 C4 write), on the next day, or on reboot.
CMD_MASS2_FORCE_ON = 0xCC

# MASS2 response command bytes
RESP_MASS2_WORK_STATUS = 0xC3   # WorkStatusResp (8 ports × 7 bytes)
RESP_MASS2_SETTINGS    = 0xCB   # SettingsResp (21 bytes)
RESP_MASS2_USB_SCHEDULES = 0xC7  # USB schedules (2 + 30 bytes)
# One-byte acknowledgements (frame = 31 <cmd> 01)
RESP_MASS2_ACKS = (0xC5, 0xC9, 0xCD, 0xCF)

# Ports with a schedule (USB-C1..C6; the USB-A ports have none)
MASS2_SCHEDULE_PORT_COUNT = 6

# Repeat byte shared by the quiet hours, the alarms and the port schedules:
# bit 7 = enabled, bits 0..6 = Monday..Sunday. Switching off keeps the days.
MASS2_REPEAT_ENABLED = 0x80
MASS2_REPEAT_DAYS = 0x7F

# Per-port schedule state (WorkStatus byte +2)
MASS2_SCHEDULE_STATE_OFF = 0      # no schedule, port always on
MASS2_SCHEDULE_STATE_ON = 1       # schedule on, inside the window
MASS2_SCHEDULE_STATE_WAITING = 2  # schedule on, outside the window (port off)
MASS2_SCHEDULE_STATE_FORCED = 3   # schedule on, forced on

# Frame header byte (byte 0) for normal MASS2 data packets.
# Verified against MASS2Fragment.onBleByte: `if (bArr[0] != 49)` = 0x31.
# Special packets like HardwareInfoResp (0xE1) use a different prefix.
MASS2_FRAME_HEADER = 0x31

# MASS2 charging protocol mapping
MASS2_PROTOCOL_MAP = {
    0: "none",
    1: "pd",
    2: "fast_charge",
}

# ---------------------------------------------------------------------------
# PS200 adapter commands (Power 200 / 200H / 200X, written to CHAR_UUID_AF01)
# ---------------------------------------------------------------------------

# WorkingStatusReq: polls all output channels (wireless pad + USB ports)
# Response CMD: 0x95
CMD_PS200_WORK_STATUS_REQ = bytearray([0x12, 0x94])

# DCStatusReq: polls the DC barrel connector status
# Response CMD: 0x97
CMD_PS200_DC_STATUS_REQ = bytearray([0x12, 0x96])

# PS200 response command bytes
RESP_PS200_WORK_STATUS = 0x95   # PS200WorkingStatusResp (variable length)
RESP_PS200_DC_STATUS   = 0x97   # PS200DCStatusResp (variable length)

# PS200 per-channel record size in WorkingStatusResp / DCStatusResp
PS200_WORK_STATUS_CHANNEL_SIZE = 34
PS200_DC_STATUS_CHANNEL_SIZE = 22

# PS200 fast-charge protocol mapping (chargingProtocol in Power200Base)
PS200_PROTOCOL_MAP = {
    0: "none",
    1: "other",
    2: "qc2",     # QC2.0
    3: "qc3",     # QC3.0
    4: "pd2",     # PD2.0
    5: "pd3",     # PD3.0
}

# Phone brand detected by the wireless charging pad (channel 0). The pad
# recognizes the phone via its wireless-charging handshake and reports the
# brand index plus (for some brands) the phone's battery level.
PS200_PHONE_BRANDS = {
    0: None,
    1: "Apple",
    2: "Samsung",
    3: "Google",
    4: "Sony",
    5: "LG",
    6: "Xiaomi",
    7: "HUAWEI",
}

# ---------------------------------------------------------------------------
# Firmware update check (public ISDT OTA API, no auth required)
# ---------------------------------------------------------------------------
OTA_BLE_URL = "https://www.isdt.co/ota/newble.json"

# Map our model names → deviceName in ISDT OTA JSON
MODEL_OTA_NAME_MAP: dict[str, str] = {
    "C4 Air": "C4Air",
    "C4 EVO": "C4Air",
    "A4 Air": "A4Air",
    "A8 Air": "A8Air",
    "NP2 Air": "NP2Air",
    "LP2 Air": "LP2Air",
    "MASS2": "MASS2",
    "608PD": "608PD",
    "EDGE": "EDGE",
    "Power 200": "Power200",
    "Power 200H": "Power200H",
    "Power 200X": "Power200X",
}


def model_id_from_mfg_data(mfr_data: bytes | None) -> str | None:
    """Return the 4-byte ``DeviceModelID`` from ISDT manufacturer data as hex.

    This is the manufacturer's own model code (``01070000`` on the C4 Air).
    It is returned for unknown models too, since it identifies the hardware
    even when ``DEVICE_MODEL_MAP`` has no name for it.
    """
    if not mfr_data or len(mfr_data) < 6:
        return None
    return mfr_data[2:6].hex()


# Embedded advertisement names the digit-letter rule below cannot map.
_ADV_NAME_ALIASES = {"Air8": "Air 8"}


def detect_model_from_mfg_data(mfr_data: bytes | None) -> str | None:
    """Best-effort device-model detection from ISDT BLE manufacturer data.

    ISDT advertisements carry a 2-byte magic prefix ``af fa`` followed by a
    4-byte ``DeviceModelID`` at offset 2-5.  Many devices additionally
    embed their marketing name as a NUL-terminated ASCII string starting
    at offset 6 (e.g. ``K2Air`` on the K2 Air, ``C4Air`` on the C4 Air).

    Resolution order:
      1. Exact ``DeviceModelID`` lookup in ``DEVICE_MODEL_MAP``.
      2. ASCII fallback from the embedded name, normalised so a digit
         followed by a letter gets a space ("K2Air" → "K2 Air").

    Returning ``None`` means "unknown" — the caller should keep the
    previously stored model name or log a warning, but never invent one.
    """
    model_id = model_id_from_mfg_data(mfr_data)
    if model_id is None:
        return None

    model = DEVICE_MODEL_MAP.get(model_id)
    if model:
        return model

    name_bytes = mfr_data[6:].split(b"\x00", 1)[0]
    if not name_bytes:
        return None
    try:
        name = name_bytes.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not name.isprintable() or not name:
        return None
    # ISDT joins the model line and the product suffix without a space
    # ("K2Air"), but the integration uses spaced names ("K2 Air").
    name = _ADV_NAME_ALIASES.get(name, name)
    return re.sub(r"(\d)([A-Za-z])", r"\1 \2", name)
