"""Tests for recovering from BlueZ's NotPermitted "Notify acquired" error.

BlueZ refuses StartNotify on a characteristic whose notify was acquired
and never released. The state sits on the BlueZ device object and
survives reconnects and Home Assistant restarts: the MASS2 once
reconnected every 10 s for 13 hours, and the hardware info request
failed on every poll cycle in between. The fix stops retrying into it
and removes the device from BlueZ, which drops the stale state.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from isdt_air_ble import coordinator as coord  # noqa: E402
from isdt_air_ble.const import DeviceType  # noqa: E402

_ACQUIRED = "[org.bluez.Error.NotPermitted] Notify acquired"


def _make_coordinator():
    c = object.__new__(coord.ISDTDataUpdateCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c.model = "MASS2"
    c.device_type = DeviceType.ADAPTER
    c._client = None
    c._connected = False
    c._notification_started = False
    c._connect_time = None
    c._bind_uuid = bytes(16)
    c._hw_info_fetched = False
    c._hw_info_failed_this_link = False
    return c


def _client_failing_start_notify(calls, message):
    async def start_notify(char, callback):
        calls.append(("start_notify", char))
        raise Exception(message)

    async def stop_notify(char):
        calls.append(("stop_notify", char))

    async def write_gatt_char(char, data, response):
        calls.append(("write", char))

    return SimpleNamespace(
        is_connected=True,
        start_notify=start_notify,
        stop_notify=stop_notify,
        write_gatt_char=write_gatt_char,
    )


@pytest.mark.parametrize("method", ["_send_bind_request", "_fetch_hardware_info"])
def test_notify_acquired_on_af02_is_raised(method):
    async def run():
        c = _make_coordinator()
        calls = []
        c._client = _client_failing_start_notify(calls, _ACQUIRED)
        with pytest.raises(coord.NotifyAcquired):
            await getattr(c, method)()
        assert not [x for x in calls if x[0] in ("write", "stop_notify")]

    asyncio.run(run())


def test_other_hardware_info_error_waits_for_next_connect():
    async def run():
        c = _make_coordinator()
        c._client = _client_failing_start_notify([], "Not connected")
        await c._fetch_hardware_info()
        assert c._hw_info_failed_this_link is True
        assert c._hw_info_fetched is False

    asyncio.run(run())


def test_other_bind_error_is_still_swallowed():
    async def run():
        c = _make_coordinator()
        c._client = _client_failing_start_notify([], "Not connected")
        await c._send_bind_request()

    asyncio.run(run())


def test_live_loop_removes_device_from_bluez(monkeypatch):
    async def run():
        c = _make_coordinator()
        c._connection_lock = asyncio.Lock()
        c._device_available = asyncio.Event()
        c._note_advertising = lambda: None
        events = []

        async def fake_connect(device):
            events.append("connect")
            if events.count("connect") <= 2:
                raise coord.NotifyAcquired(f"bind request: {_ACQUIRED}")
            raise asyncio.CancelledError

        async def fake_disconnect():
            events.append("disconnect")

        async def fake_clear_cache(address):
            events.append(("clear_cache", address))
            return True

        async def fake_wait(backoff):
            events.append(("wait", backoff))

        c._connect = fake_connect
        c._disconnect = fake_disconnect
        c._wait_before_reconnect = fake_wait
        monkeypatch.setattr(coord, "clear_cache", fake_clear_cache)
        monkeypatch.setattr(
            coord.bluetooth,
            "async_last_service_info",
            lambda hass, address, connectable: SimpleNamespace(device=object()),
        )
        c.hass = object()

        with pytest.raises(asyncio.CancelledError):
            await c._live_monitoring_loop()

        # The wait does not grow between attempts.
        attempt = [
            "connect",
            "disconnect",
            ("clear_cache", c.address),
            ("wait", coord._BACKOFF_MIN),
        ]
        assert events == attempt * 2 + ["connect"]

    asyncio.run(run())
