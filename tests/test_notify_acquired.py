"""Tests for recovering from BlueZ's NotPermitted "Notify acquired" error.

BlueZ refuses StartNotify on a characteristic whose notify was acquired
and never released. The state sits on the BlueZ device object and
survives reconnects and Home Assistant restarts: the MASS2 once
reconnected every 10 s for 13 hours, and the hardware info request
failed on every poll cycle in between. The fix stops retrying into it
and removes the device from BlueZ, which drops the stale state. The only
AcquireNotify this integration can cause, bleak's MTU acquire on a device
without a write-without-response characteristic, is avoided.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from isdt_air_ble import coordinator as coord  # noqa: E402
from isdt_air_ble.const import AdapterProtocol, DeviceType  # noqa: E402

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
    c._hw_info_retry_at = 0.0
    c._notify_acquired_streak = 0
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


def test_other_hardware_info_error_is_retried_later(monkeypatch):
    async def run():
        c = _make_coordinator()
        monkeypatch.setattr(coord.time, "monotonic", lambda: 1000.0)
        c._client = _client_failing_start_notify([], "Not connected")
        await c._fetch_hardware_info()
        assert c._hw_info_retry_at == 1000.0 + coord._HW_INFO_RETRY
        assert c._hw_info_fetched is False

    asyncio.run(run())


@pytest.mark.parametrize(
    ("now", "expected_calls"),
    [(1000.0 + coord._HW_INFO_RETRY - 1, 0), (1000.0 + coord._HW_INFO_RETRY, 1)],
)
def test_collect_and_push_waits_for_hardware_info_retry(
    monkeypatch, now, expected_calls
):
    async def run():
        c = _make_coordinator()
        c.adapter_protocol = AdapterProtocol.MASS2
        c._hw_info_retry_at = 1000.0 + coord._HW_INFO_RETRY
        c._response_queue = asyncio.Queue()
        c._response_queue.put_nowait(b"\x31\xc3")
        c._apply_phantom_filter = lambda parsed: None
        monkeypatch.setattr(
            coord, "parse_mass2_responses", lambda responses: ({}, None, None)
        )
        monkeypatch.setattr(coord.time, "monotonic", lambda: now)
        calls = []

        async def fake_fetch():
            calls.append("fetch")

        c._fetch_hardware_info = fake_fetch
        c._hw_info_fetched = False
        c._device_registry_updated = False
        # Unchanged data: _collect_and_push returns right after the gate.
        c._last_pushed_data = {}
        c._sensor_data_changed = lambda parsed: False
        await c._collect_and_push(0.0)
        assert len(calls) == expected_calls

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


def _connect_coordinator(monkeypatch, properties):
    """Coordinator whose _connect reaches the bind request and fails there."""
    c = _make_coordinator()
    c._charger_hold = SimpleNamespace(reset=lambda: None)
    c._response_queue = asyncio.Queue()
    events = []

    async def start_notify(char, callback):
        events.append(("start_notify", char))
        if char == coord.CHAR_UUID_AF02:
            raise Exception(_ACQUIRED)

    async def stop_notify(char):
        events.append(("stop_notify", char))

    async def disconnect():
        events.append(("disconnect", None))

    async def acquire_mtu():
        events.append(("acquire_mtu", None))

    chars = {
        1: SimpleNamespace(uuid=coord.CHAR_UUID_AF01, properties=properties),
        2: SimpleNamespace(uuid=coord.CHAR_UUID_AF02, properties=properties),
    }
    client = SimpleNamespace(
        is_connected=True,
        start_notify=start_notify,
        stop_notify=stop_notify,
        disconnect=disconnect,
        set_disconnected_callback=lambda callback: None,
        services=SimpleNamespace(services={}, characteristics=chars),
        _backend=SimpleNamespace(_acquire_mtu=acquire_mtu, _mtu_size=None),
    )

    async def fake_establish(*args, **kwargs):
        return client

    async def no_sleep(delay):
        return None

    monkeypatch.setattr(coord, "establish_connection", fake_establish)
    monkeypatch.setattr(coord.asyncio, "sleep", no_sleep)
    c.async_update_listeners = lambda: None
    return c, events


@pytest.mark.parametrize(
    ("properties", "acquires_mtu"),
    [
        (["notify", "write", "write-without-response"], True),
        (["notify", "write"], False),
    ],
)
def test_connect_acquires_mtu_only_with_write_without_response(
    monkeypatch, properties, acquires_mtu
):
    async def run():
        c, events = _connect_coordinator(monkeypatch, properties)
        with pytest.raises(coord.NotifyAcquired):
            await c._connect(object())
        assert (("acquire_mtu", None) in events) is acquires_mtu

    asyncio.run(run())


def test_connect_disconnects_and_reraises_notify_acquired(monkeypatch):
    async def run():
        c, events = _connect_coordinator(monkeypatch, ["notify", "write"])
        with pytest.raises(coord.NotifyAcquired):
            await c._connect(object())
        assert ("disconnect", None) in events
        assert c._client is None
        assert c._connected is False

    asyncio.run(run())


def test_recovery_warns_once_and_stops_removing(monkeypatch, caplog):
    async def run():
        c = _make_coordinator()
        removals = []

        async def fake_clear_cache(address):
            removals.append(address)
            return True

        monkeypatch.setattr(coord, "clear_cache", fake_clear_cache)
        err = coord.NotifyAcquired(f"bind request: {_ACQUIRED}")
        with caplog.at_level("DEBUG", logger=coord.__name__):
            for _ in range(coord._NOTIFY_ACQUIRED_MAX_REMOVALS + 5):
                await c._recover_notify_acquired(err)
        assert len(removals) == coord._NOTIFY_ACQUIRED_MAX_REMOVALS
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        # First occurrence, and once when giving up on RemoveDevice.
        assert len(warnings) == 2

    asyncio.run(run())


def test_recovery_reports_a_failed_removal(monkeypatch, caplog):
    async def run():
        c = _make_coordinator()

        async def fake_clear_cache(address):
            return False

        monkeypatch.setattr(coord, "clear_cache", fake_clear_cache)
        with caplog.at_level("WARNING", logger=coord.__name__):
            await c._recover_notify_acquired(coord.NotifyAcquired(_ACQUIRED))
        assert "could not remove the device from BlueZ" in caplog.text

    asyncio.run(run())


def test_wait_before_reconnect_ends_on_advertisement():
    async def run():
        c = _make_coordinator()
        c._device_available = asyncio.Event()
        task = asyncio.create_task(c._wait_before_reconnect(30))
        await asyncio.sleep(0)
        c._device_available.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())
