"""Tests for the capture action's recorder and its coordinator hooks.

A capture a user attaches to an issue has to work as a test fixture as it
is, and must not carry the Bluetooth address, the bind UUID or a serial
number.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from isdt_air_ble.capture import (
    CAPTURE_ADDRESS,
    DUMMY_BIND_UUID,
    DUMMY_DEVICE_ID,
    MAX_LINES,
    CaptureRecorder,
    anonymize_hardware_info,
    anonymize_write,
    write_purpose,
)
from isdt_air_ble.parser import parse_charger_responses, parse_hardware_info

FIXTURES = Path(__file__).parent / "fixtures"
REAL_BIND_UUID = bytes.fromhex("f4dff4c1fa91359862 94d8d7169ffd99".replace(" ", ""))


def _recorder(**kwargs):
    defaults = dict(
        label="k2_air_test",
        model="K2 Air",
        model_id="01040000",
        manufacturer_data=bytes.fromhex("affa010400004b32416972000000000000000000"),
        channels=2,
        integration_version="0.17.0",
    )
    defaults.update(kwargs)
    return CaptureRecorder(**defaults)


def _lines(recorder):
    return [json.loads(line) for line in recorder.to_jsonl().splitlines()]


def test_meta_line_carries_model_and_no_real_address():
    lines = _lines(_recorder())
    meta = lines[0]
    assert meta["kind"] == "meta"
    assert meta["mac"] == CAPTURE_ADDRESS
    assert meta["model"] == "K2 Air"
    assert meta["model_id"] == "01040000"
    assert meta["channels"] == "[0, 1]"
    assert meta["manufacturer_data"].startswith("af fa 01 04")


def test_bind_uuid_is_replaced():
    req = bytes([0x18]) + REAL_BIND_UUID + bytes([0x00, 0x01])
    out = anonymize_write("AF02", req)
    assert out == bytes([0x18]) + DUMMY_BIND_UUID + bytes([0x00, 0x01])
    rec = _recorder()
    rec.write("AF02", req)
    text = rec.to_jsonl()
    assert REAL_BIND_UUID.hex(" ") not in text
    assert _lines(rec)[-1]["purpose"] == "BindReq"


def test_af01_requests_are_kept_and_named():
    assert anonymize_write("AF01", bytes.fromhex("13e600")) == bytes.fromhex("13e600")
    assert write_purpose("AF01", bytes.fromhex("13e600")) == "WorkStateReq"
    assert write_purpose("AF01", bytes.fromhex("12e4")) == "ElectricReq"
    assert write_purpose("AF02", bytes([0xE0])) == "HardwareInfoReq"
    assert write_purpose("AF01", bytes.fromhex("1299")) is None


def test_binary_device_id_is_replaced():
    real = bytes.fromhex("e1 01 00 02 00 9a 4c 1e 77 03 b2 5d 10".replace(" ", ""))
    out = anonymize_hardware_info(real)
    assert out[:5] == real[:5]
    assert out[5:13] == DUMMY_DEVICE_ID
    # Still a valid HardwareInfoResp with a (dummy) serial number
    hw, sw, serial = parse_hardware_info(out)
    assert (hw, sw) == ("1.0", "2.0")
    assert serial is not None


def test_model_name_in_device_id_is_kept():
    # C4 Air sends its padded model name instead of an ID
    c4 = bytes.fromhex("e1 01 00 02 00 43 34 41 69 72 20 20 20".replace(" ", ""))
    assert anonymize_hardware_info(c4) == c4
    # 0x31-framed variant with a blank ID
    framed = bytes([0x31, 0xE1, 1, 0, 2, 0]) + b"\x00" * 8
    assert anonymize_hardware_info(framed) == framed


def test_hardware_info_read_at_connect_is_included():
    hw = bytes.fromhex("e1 01 00 02 00 9a 4c 1e 77 03 b2 5d 10".replace(" ", ""))
    lines = _lines(_recorder(hardware_info=hw))
    assert lines[1]["kind"] == "write" and lines[1]["hex"] == "e0"
    assert lines[2]["kind"] == "notify" and lines[2]["char"] == "AF02"
    assert bytes.fromhex(lines[2]["hex"].replace(" ", ""))[5:13] == DUMMY_DEVICE_ID


def test_line_limit():
    rec = _recorder()
    for _ in range(MAX_LINES + 5):
        rec.notify("AF01", b"\x31\xe5")
    assert len(rec.lines) == MAX_LINES
    assert rec.truncated


@pytest.mark.parametrize(
    "fixture", ["c4air/4cell_charging.jsonl", "air8/idle_4s_battery.jsonl"]
)
def test_capture_of_a_fixture_parses_the_same(fixture):
    """Feed a recorded session through the recorder: the result must
    parse exactly like the original fixture."""
    source = [json.loads(l) for l in (FIXTURES / fixture).read_text().splitlines() if l.strip()]
    meta = source[0]
    channels = len(json.loads(meta["channels"]))
    model = "C4 Air" if fixture.startswith("c4air") else "Air 8"

    rec = _recorder(model=model, channels=channels)
    for row in source:
        data = bytes.fromhex(row.get("hex", "").replace(" ", ""))
        if row["kind"] == "write":
            rec.write(row["char"], data)
        elif row["kind"] == "notify":
            rec.notify(row["char"], data)

    def notifies(rows):
        return [
            bytes.fromhex(r["hex"].replace(" ", ""))
            for r in rows
            if r["kind"] == "notify" and r["char"] == "AF01"
        ]

    original = parse_charger_responses(notifies(source), num_channels=channels, model=model)
    captured = parse_charger_responses(notifies(_lines(rec)), num_channels=channels, model=model)
    assert captured == original
    # Every answer keeps its request in front of it
    kinds = [r["kind"] for r in _lines(rec) if r["kind"] in ("write", "notify")]
    assert kinds[0] == "write"


# --- coordinator hooks ------------------------------------------------------

homeassistant = pytest.importorskip("homeassistant")

from isdt_air_ble import coordinator as coord  # noqa: E402


def _make_coordinator(events):
    c = object.__new__(coord.ISDTDataUpdateCoordinator)
    c.address = "50:54:7B:00:00:01"
    c.model = "K2 Air"
    c.model_id = "01040000"
    c.channel_count = 2
    c._connected = True
    c._client = None
    c.hass = SimpleNamespace()

    class Client:
        def write_gatt_char(self, char, data, response=False):
            events.append(("write", bytes(data)))
            # The device can answer before the write call returns
            c._record_notify(coord.CHAR_UUID_AF01, b"\x31\xe7\x00")

            async def done():
                return None

            return done()

    c._client = Client()
    return c


def test_write_is_recorded_before_the_answer(monkeypatch):
    async def run():
        events = []
        c = _make_coordinator(events)
        monkeypatch.setattr(coord.bluetooth, "async_last_service_info", lambda *a, **k: None)

        task = asyncio.create_task(c.async_capture(0.05, "test", integration_version="x"))
        await asyncio.sleep(0)
        assert c.capture_active
        await c._write(coord.CHAR_UUID_AF01, bytes.fromhex("13e600"))
        rec = await task
        assert not c.capture_active
        kinds = [(r["kind"], r.get("hex")) for r in _lines(rec) if r["kind"] in ("write", "notify")]
        assert kinds == [("write", "13 e6 00"), ("notify", "31 e7 00")]

    asyncio.run(run())


def test_second_capture_is_refused(monkeypatch):
    async def run():
        c = _make_coordinator([])
        monkeypatch.setattr(coord.bluetooth, "async_last_service_info", lambda *a, **k: None)
        first = asyncio.create_task(c.async_capture(0.05, "a"))
        await asyncio.sleep(0)
        with pytest.raises(coord.CaptureBusy):
            await c.async_capture(0.05, "b")
        await first

    asyncio.run(run())


def test_nothing_is_recorded_without_a_capture():
    c = _make_coordinator([])
    c._record_notify(coord.CHAR_UUID_AF01, b"\x31")
    assert c._capture is None
