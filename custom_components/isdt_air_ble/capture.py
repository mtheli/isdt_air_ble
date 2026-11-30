"""Protocol capture for the capture action.

Records the requests the integration writes and the notifications the
device answers with, in the JSONL format of ``tests/fixtures/*/*.jsonl``,
so a capture a user attaches to an issue can go into the test suite and
into the BLE emulator as it is.

Kept free of Home Assistant imports so the tests can use it directly.

Identifying data is replaced before anything is stored: the Bluetooth
address, the bind UUID (in BindReq) and the device ID in HardwareInfoResp
(the serial number on models that report one). The advertisement data
and all charger values stay in, they are what the capture is for.

Answers follow their request because the live loop has one request in
flight at a time. Writes sent without waiting for an answer (MASS2 setup
after a reconnect, user actions) can interleave; an emulator that maps
each write to the notifications after it may pair those wrongly.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import json
from typing import Any

from .parser import _is_placeholder_device_id

CAPTURE_ADDRESS = "AA:BB:CC:DD:EE:01"
DUMMY_BIND_UUID = bytes(range(0x10, 0x20))
DUMMY_DEVICE_ID = bytes(range(0x01, 0x09))

DEFAULT_DURATION = 60
MIN_DURATION = 10
MAX_DURATION = 300
# A charger answers about ten requests per second; this bounds memory
# for the longest capture with a wide margin.
MAX_LINES = 20000

# Request names by opcode (second byte of an AF01 request).
_AF01_PURPOSE = {
    0x92: "AlarmToneReq",
    0x9C: "AlarmToneSet",
    0xE4: "ElectricReq",
    0xE6: "WorkStateReq",
    0xFA: "IRReq",
    0xC2: "Mass2WorkStatusReq",
    0xC4: "Mass2UsbSchedulesSet",
    0xC6: "Mass2UsbSchedulesReq",
    0xC8: "Mass2SettingsSet",
    0xCA: "Mass2SettingsReq",
    0xCC: "Mass2ForceOn",
    0xCE: "Mass2SetTime",
    0x94: "PS200WorkStatusReq",
    0x96: "PS200DcStatusReq",
}
_BIND_REQ = 0x18
_HARDWARE_INFO_REQ = 0xE0
_HARDWARE_INFO_RESP = 0xE1


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def anonymize_hardware_info(data: bytes) -> bytes:
    """Replace the 8-byte device ID of a HardwareInfoResp.

    Applied to every notification: anything that is not a HardwareInfoResp
    is returned unchanged.

    Layout: [0x31]? 0xE1, hw main, hw sub, sw main, sw sub, device ID (8).
    Model names and blank fields in the ID are kept, they identify nothing
    (same rule as parse_hardware_info); anything else is replaced.
    """
    if data[:1] == bytes([_HARDWARE_INFO_RESP]):
        offset = 0
    elif data[1:2] == bytes([_HARDWARE_INFO_RESP]):
        offset = 1
    else:
        return data
    start, end = offset + 5, offset + 13
    if len(data) < end:
        return data
    if _is_placeholder_device_id(data[start:end]):
        return data
    return data[:start] + DUMMY_DEVICE_ID + data[end:]


def anonymize_write(char: str, data: bytes) -> bytes:
    """Replace the bind UUID in a BindReq (0x18, uuid[16], 0x00, status)."""
    if char == "AF02" and data[:1] == bytes([_BIND_REQ]) and len(data) >= 17:
        return data[:1] + DUMMY_BIND_UUID + data[17:]
    return data


def write_purpose(char: str, data: bytes) -> str | None:
    """Name of a request, for reading the capture; None if unknown."""
    if char == "AF02":
        if data[:1] == bytes([_BIND_REQ]):
            return "BindReq"
        if data[:1] == bytes([_HARDWARE_INFO_REQ]):
            return "HardwareInfoReq"
        return None
    if len(data) >= 2:
        return _AF01_PURPOSE.get(data[1])
    return None


class CaptureRecorder:
    """Collects one capture; the coordinator feeds it while it is active."""

    def __init__(
        self,
        *,
        label: str,
        model: str,
        model_id: str | None,
        manufacturer_data: bytes | None,
        channels: int,
        integration_version: str | None,
        hardware_info: bytes | None = None,
        now: Callable[[], str] = _now,
    ) -> None:
        self._now = now
        self.lines: list[dict[str, Any]] = []
        self.truncated = False
        self.notifications = 0
        self.writes = 0
        self._add(
            "meta",
            mac=CAPTURE_ADDRESS,
            label=label,
            model=model,
            model_id=model_id,
            manufacturer_data=manufacturer_data.hex(" ") if manufacturer_data else None,
            channels=str(list(range(channels))),
            integration_version=integration_version,
            source="isdt_air_ble.capture",
        )
        if hardware_info:
            # Read once at connect, before the capture started. Recorded as
            # a request/answer pair so the emulator can answer it too.
            self.write("AF02", bytes([_HARDWARE_INFO_REQ]), note="read at connect")
            self.notify("AF02", hardware_info)
        # Count only what the device sends during the capture, so a capture
        # with the device out of range the whole time reads as empty.
        self.writes = 0
        self.notifications = 0
        self.stopped_early = False

    def _add(self, kind: str, **fields: Any) -> None:
        if len(self.lines) >= MAX_LINES:
            self.truncated = True
            return
        self.lines.append({"t": self._now(), "kind": kind, **fields})

    def write(self, char: str, data: bytes, **extra: Any) -> None:
        data = anonymize_write(char, bytes(data))
        fields: dict[str, Any] = {"char": char}
        purpose = write_purpose(char, data)
        if purpose:
            fields["purpose"] = purpose
        fields.update(len=len(data), hex=data.hex(" "), **extra)
        self.writes += 1
        self._add("write", **fields)

    def notify(self, char: str, data: bytes) -> None:
        data = anonymize_hardware_info(bytes(data))
        self.notifications += 1
        self._add("notify", char=char, len=len(data), hex=data.hex(" "))

    def event(self, kind: str, **fields: Any) -> None:
        self._add(kind, **fields)

    def to_jsonl(self) -> str:
        return "".join(json.dumps(line) + "\n" for line in self.lines)
