"""Data update coordinator for ISDT Air BLE charger.

Uses a persistent BLE connection with continuous command cycling.
Commands are sent one at a time in an infinite loop. The next command only
goes out once the previous one was answered (or its response timed out),
at least 100 ms apart by default. A response watchdog drops the connection
when the device stops answering.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Callable

from bleak import BleakClient
from bleak_retry_connector import clear_cache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothCallbackMatcher
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    AdapterProtocol,
    BIND_RESULT_OK,
    BIND_RESULT_WAITING,
    BIND_STATUS,
    CHAR_UUID_AF01,
    CHAR_UUID_AF02,
    ISDT_MANUFACTURER_ID,
    CMD_ALARM_TONE_REQ,
    CMD_ALARM_TONE_SET,
    CMD_BIND_REQ,
    CMD_ELECTRIC_REQ,
    CMD_HARDWARE_INFO_REQ,
    CMD_IR_REQ,
    CMD_MASS2_SETTINGS_REQ,
    CMD_MASS2_USB_SCHEDULES_REQ,
    CMD_MASS2_WORK_STATUS_REQ,
    CMD_PS200_DC_STATUS_REQ,
    CMD_PS200_WORK_STATUS_REQ,
    CMD_WORKSTATE_REQ,
    CONF_PHANTOM_DEBOUNCE,
    CONF_PHANTOM_SUSTAIN,
    CONF_PHANTOM_THRESHOLD,
    DEFAULT_PHANTOM_DEBOUNCE,
    DEFAULT_PHANTOM_SUSTAIN,
    DEFAULT_PHANTOM_THRESHOLD,
    DEFAULT_COMMAND_INTERVAL,
    DeviceType,
    MASS2_FRAME_HEADER,
    MASS2_PORT_COUNT,
    MASS2_REPEAT_ENABLED,
    MASS2_SCHEDULE_PORT_COUNT,
    PS200_DC_STATUS_CHANNEL_SIZE,
    PS200_WORK_STATUS_CHANNEL_SIZE,
    RESP_ALARM_TONE,
    RESP_BIND,
    RESP_MASS2_ACKS,
    RESP_MASS2_SETTINGS,
    RESP_MASS2_USB_SCHEDULES,
    RESP_MASS2_WORK_STATUS,
    RESP_PS200_DC_STATUS,
    RESP_PS200_WORK_STATUS,
    get_adapter_protocol,
    get_channel_count,
    get_device_type,
)
from .parser import (
    ChargerValueHold,
    build_mass2_force_on_req,
    build_mass2_set_time_req,
    build_mass2_settings_set_req,
    build_mass2_usb_schedules_set_req,
    parse_charger_responses,
    clear_empty_slots,
    parse_hardware_info,
    parse_mass2_responses,
    parse_ps200_responses,
)
from .capture import CaptureRecorder
from .watchdog import ResponseStall, ResponseWatchdog

_LOGGER = logging.getLogger(__name__)
_RAW_LOGGER = logging.getLogger(__name__ + ".raw")
_RAW_LOGGER.setLevel(logging.WARNING)  # silent unless explicitly enabled

_CHAR_SHORT = {CHAR_UUID_AF01: "AF01", CHAR_UUID_AF02: "AF02"}


class CaptureBusy(HomeAssistantError):
    """A capture of this device is already running."""


class NotifyAcquired(Exception):
    """BlueZ refuses to subscribe because the notify is still acquired.

    BlueZ answers StartNotify with NotPermitted "Notify acquired" while an
    earlier AcquireNotify on the characteristic was never released. That
    state sits on the BlueZ device object and survives reconnects and Home
    Assistant restarts, so retrying only repeats the failure (once seen
    for 13 hours, reconnecting every 10 s). Removing the device from BlueZ
    drops it.
    """


def _is_notify_acquired(err: BaseException) -> bool:
    """Return True for BlueZ's NotPermitted "Notify acquired" error."""
    return "notify acquired" in str(err).lower()

# Backoff limits for reconnection attempts
_BACKOFF_MIN = 5
# RemoveDevice attempts per "Notify acquired" episode before giving up on it
_NOTIFY_ACQUIRED_MAX_REMOVALS = 3
# Retry a failed hardware info request after this long on a stable link
_HW_INFO_RETRY = 300.0
_BACKOFF_MAX = 300
# Warn once when the device has not advertised for this long, so the gap
# shows up in the log at the default level.
_SILENT_WARN_AFTER = 600  # seconds
# Re-send the MASS2 clock this often on a long-running connection, and at
# once when the UTC offset changes (daylight saving time).
_RTC_RESYNC_INTERVAL = 24 * 3600  # seconds

# Request/response pacing: how long to wait for the answer to a command
# before moving on. Adapters answer with one larger frame per command.
_RESPONSE_TIMEOUT_CHARGER = 1.0  # seconds
_RESPONSE_TIMEOUT_ADAPTER = 2.0  # seconds
# Adapters: extra pause at the end of each poll cycle, unchanged from the
# previous fixed pacing so the update rate stays the same.
_ADAPTER_CYCLE_MIN = 0.5  # seconds, on top of command_interval

# Response watchdog: drop the link when the device stops answering, before
# unacknowledged writes pile up in the host controller.
_STALL_MAX_MISSES_CHARGER = 8
_STALL_MAX_MISSES_ADAPTER = 3
_STALL_MAX_SILENCE = 10.0  # seconds without any response
# Seconds to wait after dropping a stalled link, by number of stalls in a
# row. A short drop is over by the first retry. A real MASS2 stall leaves
# new connections unanswered until the firmware's 120 s housekeeping run,
# once or twice in a row (btmon 06.11.2026: 2 and 4 minutes), so the later
# retries wait just past one such period instead of reconnecting every
# minute. The streak resets after a full command cycle.
_STALL_COOLDOWNS = (10.0, 130.0)
# Entities keep their last values this long after a stall before they go
# unavailable, so a stall that ends on its own does not show as an outage.
# The connectivity sensor still reports the dropped link at once.
_STALL_GRACE = 300.0  # seconds
# Upper bound for a single GATT operation (write, start/stop notify, MTU
# exchange). Writes without response normally return within milliseconds;
# when the controller stops taking ACL packets, BlueZ never answers the
# D-Bus call and the await would block the live loop forever — the
# response watchdog only runs after the write returns.
_GATT_OP_TIMEOUT = 5.0  # seconds

# Phantom-filter: low-power threshold for the sustained-active path.
# Below this, a port is considered definitely phantom/off regardless
# of duration. Above it (but below `phantom_threshold`), the port must
# stay continuously above for `phantom_sustain` seconds before it's
# reported as really charging (catches slow chargers like electric
# toothbrushes at ~0.5 W).
_PHANTOM_LOW_POWER = 0.3  # watts

# Phantom-filter: "disconnect floor". Once a port is considered active,
# the down-transition waits until power drops below this value for at
# least `phantom_debounce` seconds. This is *much* lower than the
# sustained-activation threshold so that devices with noisy standby
# draw (e.g. a C4 Air charger powered via MASS2 C3 pulsing between
# 0.2 W and 2 W due to MCU/BLE activity) stay "active" rather than
# flapping each time they dip below the 0.3 W activation floor. Real
# disconnects always drop to 0 W.
_PHANTOM_DISCONNECT_FLOOR = 0.05  # watts


def _build_charger_command_list(num_channels: int = 6) -> list[bytearray]:
    """Build the circular command list for charger devices.

    Order: AlarmTone, then per channel: WorkState, Electric, IR
    Total: 1 + num_channels*3 commands (19 for 6 channels, 25 for 8 channels).
    """
    commands = [CMD_ALARM_TONE_REQ]
    for ch in range(num_channels):
        commands.append(CMD_WORKSTATE_REQ + bytearray([ch]))
        commands.append(CMD_ELECTRIC_REQ + bytearray([ch]))
        commands.append(CMD_IR_REQ + bytearray([ch]))
    return commands


def _build_adapter_command_list(protocol: AdapterProtocol) -> list[bytearray]:
    """Build the circular command list for adapter devices.

    MASS2: a single WorkStatusReq polls all 8 ports at once.
    PS200: WorkingStatusReq (all channels) + DCStatusReq + AlarmToneReq.
    """
    if protocol == AdapterProtocol.PS200:
        return [
            CMD_PS200_WORK_STATUS_REQ,
            CMD_PS200_DC_STATUS_REQ,
            CMD_ALARM_TONE_REQ,
        ]
    return [CMD_MASS2_WORK_STATUS_REQ]


class ISDTDataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinator that keeps a persistent BLE connection to an ISDT device."""

    # Active protocol capture (capture action), None when idle
    _capture: CaptureRecorder | None = None
    # Last HardwareInfoResp, so a capture started later can include it
    _hw_info_raw: bytes | None = None
    # Set on unload to end a running capture early
    _capture_stop: asyncio.Event | None = None

    def __init__(
        self,
        hass,
        address,
        model="C4 Air",
        bind_uuid: bytes | None = None,
        command_interval_ms: int = DEFAULT_COMMAND_INTERVAL,
        model_id: str | None = None,
        phantom_threshold: float = DEFAULT_PHANTOM_THRESHOLD,
        phantom_debounce: float = DEFAULT_PHANTOM_DEBOUNCE,
        phantom_sustain: float = DEFAULT_PHANTOM_SUSTAIN,
    ):
        super().__init__(
            hass,
            _LOGGER,
            name=f"ISDT {model}",
            update_interval=None,  # no HA-driven polling; live loop handles everything
        )
        self.address = address
        self.model = model
        self.model_id = model_id
        self.device_type = get_device_type(model)
        self.adapter_protocol = (
            get_adapter_protocol(model)
            if self.device_type == DeviceType.ADAPTER
            else None
        )
        self.channel_count = get_channel_count(model) if self.device_type == DeviceType.CHARGER else 0
        self.command_interval = command_interval_ms / 1000
        self.phantom_threshold = phantom_threshold
        self.phantom_debounce = phantom_debounce
        self.phantom_sustain = phantom_sustain
        self.data = {}

        # Per-port phantom-filter state with hysteresis + sustained
        # low-power detection. See _apply_phantom_filter for details.
        self._port_active: dict[int, bool] = {}
        self._port_below_since: dict[int, float] = {}
        self._port_sustain_since: dict[int, float] = {}

        # Hardware info (populated once after first connect)
        self.hw_version: str | None = None
        self.sw_version: str | None = None
        self.serial_number: str | None = None
        self._hw_info_fetched = False
        self._hw_info_retry_at = 0.0
        self._notify_acquired_streak = 0
        self._device_registry_updated = False

        # Alarm tone state (charger only)
        self._alarm_tone_on: bool | None = None

        # Persistent BLE connection
        self._client: BleakClient | None = None
        self._connected = False
        self._connect_time: float | None = None
        # Start of the current stall, while its grace period runs
        self._stall_since: float | None = None
        self._grace_unsub: Callable | None = None
        self._response_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._notification_started = False

        # Set by the notification handlers whenever a (complete) response
        # arrives; the command loop waits on it before sending the next one.
        self._response_event = asyncio.Event()
        is_adapter = self.device_type == DeviceType.ADAPTER
        self._response_timeout = (
            _RESPONSE_TIMEOUT_ADAPTER if is_adapter else _RESPONSE_TIMEOUT_CHARGER
        )
        self._watchdog = ResponseWatchdog(
            max_consecutive_misses=(
                _STALL_MAX_MISSES_ADAPTER if is_adapter else _STALL_MAX_MISSES_CHARGER
            ),
            max_silence=_STALL_MAX_SILENCE,
        )

        # Notification reassembly buffer for MASS2 (BLE notifications can be
        # fragmented when MTU is small — a 59-byte WorkStatus response will
        # arrive as 3 notifications with a 23-byte MTU). We accumulate the
        # bytes here and emit complete responses to the queue.
        self._mass2_buffer = bytearray()

        # Cached MASS2 device settings (beep, volume, mute schedule, alarms).
        # Populated once on connect from a SettingsResp (cmd 0xCB).
        self._mass2_settings: dict | None = None
        self._mass2_settings_requested = False

        # Cached MASS2 USB-C port schedules (6 entries, cmd 0xC7). Read on
        # every connect because the vendor app may have changed them.
        self._mass2_usb_schedules: list[dict] | None = None
        self._mass2_usb_schedules_requested = False

        # Live monitoring
        self._connection_lock = asyncio.Lock()
        self._live_task: asyncio.Task | None = None

        # Cached PS200 DC connector status (Power 200 family)
        self._ps200_dc: dict | None = None

        # Circular command list (device-type-specific)
        if self.device_type == DeviceType.ADAPTER:
            self._commands = _build_adapter_command_list(self.adapter_protocol)
        else:
            self._commands = _build_charger_command_list(self.channel_count)

        # Bind UUID — persistent per device. Must stay stable across restarts
        # so the device recognizes us and doesn't require re-pairing (which
        # would beep and need a button press).
        self._bind_uuid = bind_uuid if bind_uuid else uuid.uuid4().bytes

        # Bluetooth advertisement callback for instant reconnection
        self._device_available = asyncio.Event()
        self._unsub_bluetooth: Callable | None = None

        # Change detection: only push to HA when sensor data actually changed
        self._last_pushed_data: dict | None = None

        # Since when the loop has been waiting for an advertisement
        self._silent_since: float | None = None
        self._silent_warned = False

        # Last MASS2 clock sync: monotonic time and the UTC offset sent
        self._rtc_synced_at: float | None = None
        self._rtc_offset = None

        # Charger values survive cycles in which their response is missing
        self._charger_hold = ChargerValueHold()

    @property
    def alarm_tone_on(self) -> bool | None:
        """Return alarm tone state (charger only)."""
        return self._alarm_tone_on

    @property
    def mass2_settings(self) -> dict | None:
        """Return cached MASS2 device settings (adapter only)."""
        return self._mass2_settings

    @property
    def mass2_usb_schedules(self) -> list[dict] | None:
        """Return cached MASS2 USB-C port schedules (adapter only)."""
        return self._mass2_usb_schedules

    @property
    def entities_available(self) -> bool:
        """Return True while entities should show values.

        True while connected, and for ``_STALL_GRACE`` seconds after a stall
        dropped the link.
        """
        if self._connected:
            return True
        since = getattr(self, "_stall_since", None)
        return since is not None and time.monotonic() - since < _STALL_GRACE

    def _begin_stall_grace(self) -> None:
        """Start the grace period, unless one is already running."""
        if getattr(self, "_stall_since", None) is not None:
            return
        self._stall_since = time.monotonic()
        self._grace_unsub = async_call_later(
            self.hass, _STALL_GRACE, self._async_end_stall_grace
        )

    @callback
    def _async_end_stall_grace(self, _now) -> None:
        """Grace period over without a connection: entities go unavailable."""
        self._grace_unsub = None
        self._stall_since = None
        if not self._connected:
            self.async_update_listeners()

    def _clear_stall_grace(self) -> None:
        """Stop a running grace period."""
        unsub = getattr(self, "_grace_unsub", None)
        if unsub is not None:
            unsub()
        self._grace_unsub = None
        self._stall_since = None

    @property
    def ps200_dc(self) -> dict | None:
        """Return cached PS200 DC connector status (Power 200 family)."""
        return self._ps200_dc

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @callback
    def _async_on_bluetooth_event(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Wake the monitoring loop when the device advertises."""
        _LOGGER.debug("Bluetooth event for %s: %s", self.address, change)
        self._device_available.set()

    def start_live_monitoring(self):
        """Start the persistent connection loop as a background task."""
        if self._live_task is None or self._live_task.done():
            self._live_task = self.hass.loop.create_task(
                self._live_monitoring_loop()
            )
        # Register BLE advertisement callback for instant wake-up on reconnect
        if self._unsub_bluetooth is None:
            self._unsub_bluetooth = bluetooth.async_register_callback(
                self.hass,
                self._async_on_bluetooth_event,
                BluetoothCallbackMatcher(address=self.address, connectable=True),
                bluetooth.BluetoothScanningMode.ACTIVE,
            )

    async def async_shutdown(self):
        """Called on unload – cancel live task and disconnect."""
        _LOGGER.info("Shutting down ISDT %s coordinator", self.model)
        if self._capture_stop is not None:
            self._capture_stop.set()
        if self._unsub_bluetooth:
            self._unsub_bluetooth()
            self._unsub_bluetooth = None
        if self._live_task:
            self._live_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._live_task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        self._clear_stall_grace()
        await self._disconnect()

    # ------------------------------------------------------------------
    # Live monitoring loop – continuous command cycling
    # ------------------------------------------------------------------

    async def _live_monitoring_loop(self):
        """Continuous command loop for live data polling.

        Sends one command at a time in a circular fashion. The next command
        goes out once the previous one was answered or its response timed
        out, but never sooner than command_interval (100 ms by default).
        After each full cycle (19 commands for a 6-slot charger), responses
        are collected, parsed, and pushed to HA if enough time has passed
        since the last push.

        If the device stops answering, the response watchdog raises
        ResponseStall: the link is dropped cleanly and re-established after
        a cooldown instead of writing into a dead connection.
        """
        backoff = _BACKOFF_MIN
        cmd_index = 0
        last_push_time = 0.0
        self._stall_streak = 0

        while True:
            try:
                # Release any stale BleakClient so BlueZ frees the connection
                # slot — otherwise the slot stays allocated while we wait for
                # the next advertisement, and new connects can't succeed.
                if self._client and not (
                    self._client.is_connected and self._notification_started
                ):
                    _LOGGER.info(
                        "Stale client for %s (is_connected=%s, notifications=%s); cleaning up",
                        self.address,
                        self._client.is_connected,
                        self._notification_started,
                    )
                    await self._disconnect()

                # --- Ensure connection ---
                if not self._client:
                    service_info = bluetooth.async_last_service_info(
                        self.hass, self.address, connectable=True
                    )

                    # Waiting for the device to be in range (advertising)
                    if not service_info:
                        _LOGGER.info(
                            "Device %s not in range – waiting for advertisement (max %ds)",
                            self.address,
                            backoff,
                        )
                        self._note_silence()
                        self._device_available.clear()
                        try:
                            await asyncio.wait_for(
                                self._device_available.wait(), timeout=backoff
                            )
                            _LOGGER.info("Device advertisement received, reconnecting now")
                        except asyncio.TimeoutError:
                            pass
                        backoff = min(backoff * 2, _BACKOFF_MAX)
                        continue

                    self._note_advertising()

                    # Connecting to device
                    async with self._connection_lock:
                        await self._connect(service_info.device)
                    # Reset backoff only after successful connect
                    backoff = _BACKOFF_MIN
                    cmd_index = 0
                    last_push_time = 0.0

                    # Drain any stale responses after reconnect
                    while not self._response_queue.empty():
                        try:
                            self._response_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break

                # Send next command in the cycle. For adapters, clear the
                # reassembly buffer at the start of each cycle so a stale
                # partial frame from the previous cycle cannot drift into
                # the new response (would otherwise mis-align port data
                # when a notification was dropped — the 0x31 resync byte
                # also occurs inside payloads). Only at cycle start, not
                # before every command: PS200 cycles poll several commands
                # and a response may still be reassembling when the next
                # command goes out.
                if self.device_type == DeviceType.ADAPTER and cmd_index == 0:
                    self._mass2_buffer.clear()

                cmd = self._commands[cmd_index]
                await self._send_and_wait(
                    cmd, cycle_end=cmd_index == len(self._commands) - 1
                )

                # Increment command index for next cycle
                cmd_index = (cmd_index + 1) % len(self._commands)

                # After cycle completion, collect responses and push data
                if cmd_index == 0:
                    self._stall_streak = 0
                    await self._collect_and_push(last_push_time)
                    last_push_time = asyncio.get_event_loop().time()
                    if self._rtc_resync_due():
                        await self._resync_mass2_clock()

            except asyncio.CancelledError:
                _LOGGER.debug("Live monitoring cancelled")
                raise
            except ResponseStall as err:
                cooldown = self._next_stall_cooldown()
                _LOGGER.warning(
                    "%s stopped answering (%s) – dropping the connection, "
                    "reconnecting in %ds",
                    self.address,
                    err,
                    cooldown,
                )
                # Before _disconnect(), which notifies the entities
                self._begin_stall_grace()
                await self._disconnect()
                await asyncio.sleep(cooldown)
            except NotifyAcquired as err:
                await self._disconnect()
                await self._recover_notify_acquired(err)
                # No growing backoff: removing the device clears the state,
                # so reconnect as soon as it advertises again.
                await self._wait_before_reconnect(_BACKOFF_MIN)
            except Exception as err:
                _LOGGER.warning(
                    "Live monitoring error: %s: %s – waiting %ds before reconnect",
                    type(err).__name__,
                    err,
                    backoff,
                )
                await self._disconnect()
                await self._wait_before_reconnect(backoff)
                backoff = min(backoff * 2, _BACKOFF_MAX)

    async def _recover_notify_acquired(self, err: NotifyAcquired) -> None:
        """Remove the device from BlueZ to drop a stale notify acquire.

        clear_cache only sends RemoveDevice, it cannot confirm the removal.
        If the error persists after a few tries, stop removing the device
        and keep reconnecting quietly: one warning per episode, not one
        per attempt.
        """
        self._notify_acquired_streak += 1
        streak = self._notify_acquired_streak
        if streak <= _NOTIFY_ACQUIRED_MAX_REMOVALS:
            sent = await clear_cache(self.address)
            action = (
                "sent RemoveDevice to BlueZ"
                if sent
                else "could not remove the device from BlueZ"
            )
        else:
            action = "not removing the device again"
        if streak == 1:
            _LOGGER.warning(
                "%s: BlueZ still holds an old notification (%s) – %s, "
                "reconnecting on the next advertisement",
                self.address,
                err,
                action,
            )
        elif streak == _NOTIFY_ACQUIRED_MAX_REMOVALS + 1:
            _LOGGER.warning(
                "%s: BlueZ still holds an old notification after %d removals "
                "– restarting Bluetooth on the host may be needed; "
                "still reconnecting",
                self.address,
                _NOTIFY_ACQUIRED_MAX_REMOVALS,
            )
        else:
            _LOGGER.debug(
                "%s: notify still acquired (attempt %d): %s – %s",
                self.address,
                streak,
                err,
                action,
            )

    def _has_write_without_response(self) -> bool:
        """Return True if a characteristic offers write-without-response."""
        try:
            chars = list(self._client.services.characteristics.values())
        except Exception:  # noqa: BLE001 - no services, no MTU acquire
            return False
        return any("write-without-response" in c.properties for c in chars)

    async def _wait_before_reconnect(self, backoff: float) -> None:
        """Wait up to backoff seconds, or until the device advertises again."""
        self._device_available.clear()
        try:
            await asyncio.wait_for(self._device_available.wait(), timeout=backoff)
            _LOGGER.debug("Device advertisement received, reconnecting now")
        except asyncio.TimeoutError:
            pass

    def _next_stall_cooldown(self) -> float:
        """Return the wait before reconnecting and count the stall."""
        streak = getattr(self, "_stall_streak", 0)
        self._stall_streak = streak + 1
        return _STALL_COOLDOWNS[min(streak, len(_STALL_COOLDOWNS) - 1)]

    def _note_silence(self) -> None:
        """Track how long the device has not advertised; warn once past the limit."""
        now = time.monotonic()
        if self._silent_since is None:
            self._silent_since = now
            return
        silent = now - self._silent_since
        if not self._silent_warned and silent >= _SILENT_WARN_AFTER:
            self._silent_warned = True
            _LOGGER.warning(
                "%s has not advertised for %d minutes; it cannot reconnect "
                "until it does",
                self.address,
                silent // 60,
            )

    def _note_advertising(self) -> None:
        """End a silent period; report its length if it was long enough to warn."""
        if self._silent_since is not None and self._silent_warned:
            _LOGGER.warning(
                "%s is advertising again after %d minutes",
                self.address,
                (time.monotonic() - self._silent_since) // 60,
            )
        self._silent_since = None
        self._silent_warned = False

    async def _send_and_wait(self, cmd: bytearray, cycle_end: bool = False) -> None:
        """Send one command and wait for its response (or a timeout).

        Only one command is in flight at a time: the device sends at most one
        notification per connection event, so writing ahead of its answers
        only queues packets in the host controller.
        """
        started = time.monotonic()
        self._response_event.clear()
        await self._gatt(
            self._write(CHAR_UUID_AF01, cmd),
            "command write",
        )

        try:
            async with asyncio.timeout(self._response_timeout):
                await self._response_event.wait()
        except TimeoutError:
            self._watchdog.on_miss()
            _LOGGER.debug(
                "No response to %s within %.1fs (%d in a row)",
                cmd.hex(" "),
                self._response_timeout,
                self._watchdog.consecutive_misses,
            )

        reason = self._watchdog.check(time.monotonic())
        if reason:
            raise ResponseStall(reason)

        # Keep the configured minimum spacing; adapters additionally pause at
        # the end of each cycle as before, so the update rate does not change.
        min_spacing = self.command_interval
        if self.device_type == DeviceType.ADAPTER and cycle_end:
            min_spacing += _ADAPTER_CYCLE_MIN
        remaining = min_spacing - (time.monotonic() - started)
        if remaining > 0:
            await asyncio.sleep(remaining)

    def _write(self, char_uuid: str, cmd: bytes | bytearray):
        """Write a request without response; recorded while a capture runs.

        Recorded before the write is sent: the answer can arrive before the
        write call returns, and a capture must keep request before answer.
        """
        if self._capture is not None:
            self._capture.write(_CHAR_SHORT[char_uuid], bytes(cmd))
        return self._client.write_gatt_char(char_uuid, cmd, response=False)

    def _record_notify(self, char_uuid: str, data: bytes) -> None:
        if self._capture is not None:
            self._capture.notify(_CHAR_SHORT[char_uuid], bytes(data))

    @property
    def capture_active(self) -> bool:
        return self._capture is not None

    async def async_capture(
        self, duration: float, label: str, integration_version: str | None = None
    ) -> CaptureRecorder:
        """Record requests and answers for ``duration`` seconds.

        The live loop keeps running unchanged; the capture only listens.
        A reconnect during the capture is recorded too (bind, hardware
        info), with the bind UUID replaced.
        """
        if self._capture is not None:
            raise CaptureBusy
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        mfr_data = None
        if service_info is not None:
            mfr_data = service_info.manufacturer_data.get(ISDT_MANUFACTURER_ID)
        recorder = CaptureRecorder(
            label=label,
            model=self.model,
            model_id=self.model_id,
            manufacturer_data=mfr_data,
            channels=self.channel_count,
            integration_version=integration_version,
            hardware_info=self._hw_info_raw,
        )
        recorder.event("connect", connected=self.connected)
        self._capture = recorder
        self._capture_stop = asyncio.Event()
        try:
            async with asyncio.timeout(duration):
                await self._capture_stop.wait()
            # Stopped by unload or shutdown before the time was up
            recorder.stopped_early = True
        except TimeoutError:
            pass
        finally:
            self._capture = None
            self._capture_stop = None
        recorder.event("done", connected=self.connected)
        return recorder

    def _on_response(self) -> None:
        """Note that a response arrived (called from notification handlers)."""
        self._watchdog.on_response(time.monotonic())
        self._response_event.set()

    async def _gatt(self, operation, what: str):
        """Await one GATT operation, bounded by _GATT_OP_TIMEOUT.

        Raises ResponseStall when BlueZ does not complete the operation in
        time, so the live loop drops and re-establishes the link instead of
        waiting forever on a connection that no longer moves data.
        """
        try:
            async with asyncio.timeout(_GATT_OP_TIMEOUT):
                return await operation
        except TimeoutError as err:
            raise ResponseStall(
                f"{what} not completed within {_GATT_OP_TIMEOUT:.0f}s"
            ) from err

    async def _collect_and_push(self, last_push_time: float):
        """Collect queued responses, parse, and push to HA."""
        responses = []
        try:
            while not self._response_queue.empty():
                responses.append(self._response_queue.get_nowait())
        except asyncio.QueueEmpty:
            pass

        if not responses:
            return

        # Parsing response (device-type-specific)
        _LOGGER.debug("Received %d responses", len(responses))
        if self.adapter_protocol == AdapterProtocol.PS200:
            parsed_ports, parsed_dc, alarm_tone_on = parse_ps200_responses(responses)
            if parsed_dc is not None:
                self._ps200_dc = parsed_dc
            if alarm_tone_on is not None:
                self._alarm_tone_on = alarm_tone_on
            if parsed_ports is None:
                # No complete WorkingStatus response — keep existing data.
                return
            self._apply_phantom_filter(parsed_ports)
            parsed = parsed_ports
        elif self.device_type == DeviceType.ADAPTER:
            parsed_ports, parsed_settings, parsed_schedules = (
                parse_mass2_responses(responses)
            )
            if parsed_settings is not None:
                self._mass2_settings = parsed_settings
                _LOGGER.debug("MASS2 settings updated from device")
            if parsed_schedules is not None:
                self._mass2_usb_schedules = parsed_schedules
                _LOGGER.debug("MASS2 USB schedules updated from device")
            if parsed_ports is None:
                # No complete WorkStatus response — keep existing data
                # instead of overwriting it with empty values. Push current
                # data anyway so settings entities update.
                if (
                    parsed_settings is not None or parsed_schedules is not None
                ) and self.data:
                    self.async_set_updated_data(self.data)
                return
            if parsed_schedules is not None:
                # Settings-only changes don't alter the port data, so the
                # change detection would swallow the push.
                self._last_pushed_data = None
            self._apply_phantom_filter(parsed_ports)
            parsed = parsed_ports
        else:
            parsed, alarm_tone_on = parse_charger_responses(responses, self.channel_count, self.model)
            parsed = clear_empty_slots(self._charger_hold.apply(parsed))
            if alarm_tone_on is not None:
                self._alarm_tone_on = alarm_tone_on

        # Fetch hardware info if not yet done
        if not self._hw_info_fetched and time.monotonic() >= self._hw_info_retry_at:
            await self._fetch_hardware_info()

        # Update device registry once when hw info is available
        if self._hw_info_fetched and not self._device_registry_updated:
            self._update_device_registry()

        # Only push to HA when sensor data actually changed (skip rssi/last_seen)
        if self._last_pushed_data is not None and not self._sensor_data_changed(parsed):
            _LOGGER.debug("Data unchanged, skipping push")
            return

        # Add device-level metadata (not part of change detection)
        parsed["_device"] = {
            "rssi": self._get_rssi(),
        }

        self._last_pushed_data = parsed
        self.async_set_updated_data(parsed)

    def _sensor_data_changed(self, parsed: dict) -> bool:
        """Compare channel sensor data against last push, ignoring _device metadata."""
        if self._last_pushed_data is None:
            return True
        for key in parsed:
            if key == "_device":
                continue
            if parsed[key] != self._last_pushed_data.get(key):
                return True
        return False

    def _apply_phantom_filter(self, parsed_ports: dict) -> None:
        """Filter per-port phantom pulses with three-path detection.

        Charging pads like Apple MagSafe (~0.2 W) and Samsung wireless
        dock (up to ~0.6 W) periodically probe for devices in standby.
        These pulses would otherwise flip port_status and spam the
        recorder. Meanwhile some small devices (e.g. electric
        toothbrushes) genuinely charge at 0.5 W continuously — a pure
        threshold check would hide them forever.

        Three paths run per port, in priority order:

        1. **Instant-active** — power ≥ ``phantom_threshold``. Real
           charging at normal levels (watch 2 W, phone 15 W) snaps to
           active on the very next poll. No waiting.

        2. **Sustained low-power** — power between ``_PHANTOM_LOW_POWER``
           and ``phantom_threshold``, continuously above low for at
           least ``phantom_sustain`` seconds. Catches slow chargers
           (toothbrush etc.). Samsung-style pulses at 0.5 W / 2–3 s
           never reach the window because they return to 0 between
           pulses, resetting the sustain timer.

        3. **Down-hysteresis** — once a port is active, it stays
           active as long as *any* non-trivial load is present
           (above ``_PHANTOM_DISCONNECT_FLOOR``, ~0.05 W). Only when
           power drops to effectively zero for ``phantom_debounce``
           seconds does the port transition back to off. This covers
           both brief PD re-negotiation dips and devices with noisy
           standby draw that oscillate around the activation floor
           (e.g. a C4 Air charger powered via MASS2 C3).

        Any port below ``_PHANTOM_LOW_POWER`` when not already active is
        masked to zeroed values so the recorder doesn't see the phantom.

        Disabled when ``phantom_threshold`` <= 0.
        """
        threshold = self.phantom_threshold
        if threshold <= 0:
            return

        debounce = self.phantom_debounce
        sustain_seconds = self.phantom_sustain
        low_power = _PHANTOM_LOW_POWER
        disconnect_floor = _PHANTOM_DISCONNECT_FLOOR
        now = asyncio.get_event_loop().time()

        for port, ch in parsed_ports.items():
            if not isinstance(ch, dict):
                continue
            power = ch.get("power") or 0.0

            # Path 1: instant active (clear charging). Override the
            # device status byte to 1 so the port_status sensor always
            # follows our filter decision, not the raw (sometimes
            # momentarily 0) device reading.
            if power >= threshold:
                self._port_active[port] = True
                self._port_sustain_since.pop(port, None)
                self._port_below_since.pop(port, None)
                ch["status"] = 1
                continue

            # Path 3: already active, apply down-hysteresis. Stay active
            # for any non-trivial load (>= disconnect floor). Only drop
            # to off when power is effectively zero for `debounce` seconds.
            # Raw voltage/current/power/protocol are passed through
            # untouched so the history reflects honest device data —
            # only the status byte is overridden to prevent the
            # port_state badge from flipping on every 0 W dip.
            if self._port_active.get(port):
                ch["status"] = 1
                if power >= disconnect_floor:
                    self._port_below_since.pop(port, None)
                    continue
                below_since = self._port_below_since.get(port)
                if below_since is None:
                    self._port_below_since[port] = now
                    continue  # bridge the gap, pass real (tiny) values
                if now - below_since >= debounce:
                    self._port_active[port] = False
                    self._port_below_since.pop(port, None)
                    self._mask_port_as_off(ch)
                # else: still inside hysteresis window, keep active
                continue

            # Path 2: currently off, check for sustained low-power
            # charging (slow chargers like toothbrushes).
            if power < low_power:
                # Definitely phantom or nothing. Reset sustain timer.
                self._port_sustain_since.pop(port, None)
                self._mask_port_as_off(ch)
                continue

            # Between low_power and threshold, port is off → build up
            # sustained detection.
            sustain_since = self._port_sustain_since.get(port)
            if sustain_since is None:
                self._port_sustain_since[port] = now
                self._mask_port_as_off(ch)
                continue
            if now - sustain_since >= sustain_seconds:
                # Continuously above low-power long enough → real charge.
                self._port_active[port] = True
                self._port_sustain_since.pop(port, None)
                ch["status"] = 1
                continue  # pass real values through
            # Still within the sustain window — hide for now.
            self._mask_port_as_off(ch)

        # Recompute the device-level total from the (possibly masked)
        # per-port values. The device's own byte-2 total accumulates the
        # raw phantom pulses across all ports — without this, "Total
        # Power" can show 1 W even when every port is filtered to 0.
        if "_total_power" in parsed_ports:
            filtered_total = sum(
                ch.get("power") or 0.0
                for ch in parsed_ports.values()
                if isinstance(ch, dict)
            )
            # MASS2 reports the total with 1 W resolution; PS200 totals
            # are computed from mW-resolution per-port values.
            parsed_ports["_total_power"] = (
                round(filtered_total, 1)
                if self.adapter_protocol == AdapterProtocol.PS200
                else round(filtered_total)
            )

    @staticmethod
    def _mask_port_as_off(ch: dict) -> None:
        """Zero out a port's dynamic fields so it appears idle.

        Leaves internal-use fields like ``alarm`` untouched so the
        raw device report is still available if needed.
        """
        ch["status"] = 0
        ch["voltage"] = 0.0
        ch["current"] = 0.0
        ch["power"] = 0.0
        ch["protocol"] = 0
        ch["protocol_str"] = "none"

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    async def _connect(self, ble_device):
        """Establish BLE connection and set up notifications."""
        if self._client:
            await self._disconnect()

        _LOGGER.debug("Connecting to %s", self.address)

        try:
            self._client = await establish_connection(
                BleakClient, ble_device, f"ISDT {self.model}", timeout=15
            )

            # Negotiate a larger ATT MTU so the 59-byte MASS2 WorkStatus
            # response arrives in a single notification instead of 3
            # fragments. The protocol requests MTU=240; under BlueZ
            # we have to trigger negotiation explicitly via _acquire_mtu()
            # (otherwise BlueZ keeps the default 23-byte MTU).
            #
            # Only when a characteristic offers write-without-response:
            # bleak then uses AcquireWrite. Without one it falls back to
            # AcquireNotify on some notify characteristic (AF02 included),
            # and if that times out BlueZ keeps the half-done acquire on the
            # device object; every later subscribe then fails with "Notify
            # acquired" until the device is removed from BlueZ. Fragmented
            # frames are reassembled anyway.
            backend = getattr(self._client, "_backend", None)
            if backend is not None and hasattr(backend, "_acquire_mtu"):
                if self._has_write_without_response():
                    try:
                        await self._gatt(backend._acquire_mtu(), "MTU exchange")
                    except ResponseStall:
                        raise
                    except Exception as err:
                        _LOGGER.debug("MTU negotiation failed: %s", err)
                else:
                    _LOGGER.debug(
                        "No write-without-response characteristic, "
                        "skipping MTU acquire"
                    )

            mtu = getattr(backend, "_mtu_size", None)
            _LOGGER.debug(
                "Connected, services available: %d, MTU=%s",
                len(self._client.services.services),
                mtu,
            )
            # Reset reassembly buffer + settings request flag on every (re)connect
            self._mass2_buffer = bytearray()
            self._mass2_settings_requested = False
            self._mass2_usb_schedules_requested = False
            self._charger_hold.reset()
            self._hw_info_retry_at = 0.0
            await asyncio.sleep(1.0)

            await self._setup_notifications()
            await self._send_bind_request()
            self._connected = True
            self._clear_stall_grace()
            self._notify_acquired_streak = 0
            # Push the first cycle after every connect, even when the values
            # equal the last push from before the drop: the entities went
            # unavailable on disconnect and only a push brings them back.
            self._last_pushed_data = None
            self._connect_time = time.monotonic()
            self._watchdog.reset(self._connect_time)
            _LOGGER.debug("Persistent connection established to %s", self.address)

            # Fetch hardware info once
            if not self._hw_info_fetched:
                await self._fetch_hardware_info()

            # For MASS2 adapters: query settings once after connect.
            # The response (cmd 0xCB) will be picked up by the notification
            # handler and stored in self._mass2_settings.
            if (
                self.adapter_protocol == AdapterProtocol.MASS2
                and not self._mass2_settings_requested
            ):
                _LOGGER.debug("Sending MASS2 SettingsReq")
                await self._gatt(
                    self._write(CHAR_UUID_AF01, CMD_MASS2_SETTINGS_REQ),
                    "settings request",
                )
                self._mass2_settings_requested = True

            if (
                self.adapter_protocol == AdapterProtocol.MASS2
                and not self._mass2_usb_schedules_requested
            ):
                _LOGGER.debug("Sending MASS2 USB schedules request")
                await self._gatt(
                    self._write(CHAR_UUID_AF01, CMD_MASS2_USB_SCHEDULES_REQ),
                    "USB schedules request",
                )
                self._mass2_usb_schedules_requested = True

            # For MASS2 adapters: push current wall-clock time so per-port
            # schedules and alarm clocks fire at the correct times even
            # when no other client has connected recently. The device
            # protocol expects a time-sync on every successful connect.
            # PS200 devices have no schedules and no SetTime command.
            if self.adapter_protocol == AdapterProtocol.MASS2:
                await self._send_mass2_set_time()

        except NotifyAcquired:
            # Logged by the live loop, which also clears the BlueZ state.
            await self._disconnect()
            raise
        except Exception as err:
            _LOGGER.warning(
                "Failed to connect to %s: %s: %s",
                self.address,
                type(err).__name__,
                err,
            )
            # Route cleanup through _disconnect() so BlueZ slot is freed
            # via the same path used everywhere else.
            await self._disconnect()
            raise

    async def _setup_notifications(self):
        """Set up BLE notifications for responses on AF01."""
        if self._notification_started:
            return

        if not self._client:
            raise UpdateFailed("Client not connected, cannot setup notifications")

        def disconnected_callback(client):
            uptime = (
                time.monotonic() - self._connect_time
                if self._connect_time is not None
                else -1.0
            )
            _LOGGER.info(
                "BLE link dropped: %s (uptime=%.1fs)",
                self.address,
                uptime,
            )
            self._connected = False
            self._notification_started = False
            self._connect_time = None
            # Notify entities so connected sensor updates immediately
            self.async_set_updated_data(self.data or {})

        self._client.set_disconnected_callback(disconnected_callback)

        def notification_callback(sender, data):
            _RAW_LOGGER.debug("Notification received (%d bytes): %s", len(data), data.hex(" "))
            self._record_notify(CHAR_UUID_AF01, data)
            if self.device_type == DeviceType.ADAPTER:
                self._handle_adapter_notification(data)
            else:
                try:
                    self._response_queue.put_nowait(data)
                except asyncio.QueueFull:
                    _LOGGER.warning("Response queue full, dropping packet")
                self._on_response()

        await self._gatt(
            self._client.start_notify(CHAR_UUID_AF01, notification_callback),
            "start_notify AF01",
        )
        self._notification_started = True

        await asyncio.sleep(0.5)
        _LOGGER.debug("Notifications started on %s", CHAR_UUID_AF01)

    def _handle_adapter_notification(self, data: bytes) -> None:
        """Reassemble fragmented MASS2 notifications into complete responses.

        Frame format:
            byte 0: 0x31 = frame header for normal MASS2 data packets
            byte 1: cmd word (0xC3 = WorkStatusResp, 0xC5/0xC7/0xCB = others)
            byte 2: payload-specific (port_count for WorkStatus)
            byte 3+: payload

        With the default ATT MTU of 23, a 59-byte WorkStatus response arrives
        in 3 notifications and we have to reassemble it. We resync by looking
        for the 0x31 frame header.
        """
        self._mass2_buffer.extend(data)

        while len(self._mass2_buffer) >= 2:
            # Resync: discard everything up to the next 0x31 frame header
            if self._mass2_buffer[0] != MASS2_FRAME_HEADER:
                idx = self._mass2_buffer.find(MASS2_FRAME_HEADER)
                if idx == -1:
                    _LOGGER.debug(
                        "Discarding %d bytes — no MASS2 frame header found: %s",
                        len(self._mass2_buffer),
                        self._mass2_buffer.hex(" "),
                    )
                    self._mass2_buffer.clear()
                    return
                _LOGGER.debug(
                    "Resyncing: dropped %d bytes before frame header", idx,
                )
                del self._mass2_buffer[:idx]

            if len(self._mass2_buffer) < 3:
                return

            cmd = self._mass2_buffer[1]

            if cmd == RESP_MASS2_WORK_STATUS:
                # Always 8 ports (3 header + 8 * 7 = 59 bytes).
                # Byte 2 is total power, not port count.
                expected = 3 + MASS2_PORT_COUNT * 7
            elif cmd == RESP_MASS2_SETTINGS:
                # Settings response: scheduledMute, volume, opSoundRepeat,
                # openingTime[2], closingTime[2], 4 × (switchRepeatDay,
                # openingTime[2]) = 21 bytes
                expected = 21
            elif cmd == RESP_PS200_WORK_STATUS:
                # PS200 WorkingStatus: channel count in byte 2, then a
                # 4-byte timestamp and 34 bytes per channel.
                total_channels = self._mass2_buffer[2]
                if not 1 <= total_channels <= 8:
                    _LOGGER.debug(
                        "Implausible PS200 channel count %d, skipping frame",
                        total_channels,
                    )
                    del self._mass2_buffer[0]
                    continue
                expected = 7 + total_channels * PS200_WORK_STATUS_CHANNEL_SIZE
            elif cmd == RESP_PS200_DC_STATUS:
                # PS200 DCStatus: 4-byte timestamp first, channel count in
                # byte 6, then 22 bytes per channel.
                if len(self._mass2_buffer) < 7:
                    return  # need more data to know the length
                total_channels = self._mass2_buffer[6]
                if not 1 <= total_channels <= 4:
                    _LOGGER.debug(
                        "Implausible PS200 DC channel count %d, skipping frame",
                        total_channels,
                    )
                    del self._mass2_buffer[0]
                    continue
                expected = 7 + total_channels * PS200_DC_STATUS_CHANNEL_SIZE
            elif cmd == RESP_ALARM_TONE:
                # AlarmToneResp: frame header, cmd word, state byte.
                expected = 3
            elif cmd == RESP_MASS2_USB_SCHEDULES:
                # 6 ports x (repeat, on[h,m], off[h,m])
                expected = 2 + MASS2_SCHEDULE_PORT_COUNT * 5
            elif cmd in RESP_MASS2_ACKS:
                # 31 <cmd> 01 — set/force/time acknowledgements
                expected = 3
            else:
                # Unknown cmd word. We don't know the length, so log and
                # try to find the next frame header.
                _LOGGER.debug(
                    "Unknown adapter cmd 0x%02x, skipping frame", cmd,
                )
                del self._mass2_buffer[0]
                continue

            if len(self._mass2_buffer) < expected:
                return  # need more data

            response = bytes(self._mass2_buffer[:expected])
            del self._mass2_buffer[:expected]
            try:
                self._response_queue.put_nowait(response)
            except asyncio.QueueFull:
                _LOGGER.warning("Response queue full, dropping packet")
            self._on_response()

    async def _send_bind_request(self):
        """Send bind request on AF02.

        Packet: [0x18, uuid[0..15], 0x00, status=1]  (19 bytes)

        The protocol sends BindReq once and then passively waits for
        a BindResp with result=0. The device behavior:
            - If the UUID is already known: device replies with bound=0 immediately
            - If the UUID is unknown: device beeps and waits for the user to
              press a button. After the press, the device sends bound=0
              spontaneously (no retransmit needed).

        We follow this: send once, then wait up to 30 seconds for any
        BindResp with bound=0. Any intermediate bound=1 just means "still
        waiting for user".
        """
        bind_response: asyncio.Queue = asyncio.Queue(maxsize=20)

        def af02_callback(sender, data):
            _LOGGER.debug("AF02 bind response (%d bytes): %s", len(data), data.hex(" "))
            self._record_notify(CHAR_UUID_AF02, data)
            try:
                bind_response.put_nowait(data)
            except asyncio.QueueFull:
                pass

        subscribed = False
        try:
            await self._gatt(
                self._client.start_notify(CHAR_UUID_AF02, af02_callback),
                "start_notify AF02",
            )
            subscribed = True
            await asyncio.sleep(0.3)

            cmd = (
                bytearray([CMD_BIND_REQ])
                + bytearray(self._bind_uuid)
                + bytearray([0x00, BIND_STATUS])
            )
            _LOGGER.debug("Sending BindReq on AF02: %s", cmd.hex(" "))
            await self._gatt(
                self._write(CHAR_UUID_AF02, cmd),
                "bind request",
            )

            # Wait up to 30s for a successful BindResp.
            try:
                async with asyncio.timeout(30.0):
                    while True:
                        data = await bind_response.get()
                        if len(data) < 2 or data[0] != RESP_BIND:
                            _LOGGER.debug(
                                "Non-BindResp on AF02 while pairing: %s", data.hex(" ")
                            )
                            continue
                        if data[1] == BIND_RESULT_OK:
                            _LOGGER.info("Bind successful")
                            return
                        if data[1] == BIND_RESULT_WAITING:
                            _LOGGER.warning(
                                "Device requires pairing — please press a button on the device"
                            )
                            continue
                        _LOGGER.warning("Unknown BindResp result: %d", data[1])
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "Timeout waiting for BindResp on AF02 — pairing may have failed"
                )

        except ResponseStall:
            raise
        except Exception as err:
            if _is_notify_acquired(err):
                raise NotifyAcquired(f"bind request: {err}") from err
            _LOGGER.warning("Failed to send bind request: %s", err)

        finally:
            # Same BlueZ abort as in _disconnect() if the subscribe is pending.
            if subscribed:
                try:
                    await self._gatt(
                        self._client.stop_notify(CHAR_UUID_AF02),
                        "stop_notify AF02",
                    )
                except Exception:
                    pass

    @property
    def connected(self) -> bool:
        """Return True while the BLE link to the device is up."""
        return self._connected

    async def _disconnect(self):
        """Disconnect from BLE device (with timeout to avoid hanging).

        Always attempts to disconnect even when is_connected reports False
        — BlueZ may still hold the connection slot until disconnect() is
        called on the client object.
        """
        client = self._client
        was_connected = self._connected
        notifying = self._notification_started
        self._client = None
        self._connected = False
        self._notification_started = False
        self._connect_time = None
        if was_connected:
            # Entities follow the connection, so they have to hear about it
            # even when the bleak callback does not fire.
            self.async_update_listeners()

        if client is None:
            return

        is_connected = getattr(client, "is_connected", None)
        try:
            async with asyncio.timeout(5.0):
                # Only unsubscribe after a completed start_notify. While the
                # subscribe write is still pending, stop_notify makes BlueZ
                # 5.85 abort (gatt-client.c disable_ccc_callback assertion),
                # which restarts bluetoothd and drops every other device.
                if notifying:
                    try:
                        await client.stop_notify(CHAR_UUID_AF01)
                    except Exception as err:
                        _LOGGER.debug(
                            "stop_notify failed during disconnect: %s", err
                        )
                await client.disconnect()
                _LOGGER.debug(
                    "Disconnected from %s (was_connected=%s, bleak_is_connected=%s)",
                    self.address,
                    was_connected,
                    is_connected,
                )
        except TimeoutError:
            _LOGGER.warning(
                "Disconnect timed out for %s after 5s (was_connected=%s, bleak_is_connected=%s) "
                "— BlueZ slot may still be allocated",
                self.address,
                was_connected,
                is_connected,
            )
        except Exception as err:
            _LOGGER.info(
                "Disconnect error for %s: %s: %s (was_connected=%s, bleak_is_connected=%s)",
                self.address,
                type(err).__name__,
                err,
                was_connected,
                is_connected,
            )

    # ------------------------------------------------------------------
    # DataUpdateCoordinator override – passive when live connection active
    # ------------------------------------------------------------------

    async def _async_update_data(self):
        """Called by HA's update interval – skip when live loop is active."""
        return self.data or {}

    # ------------------------------------------------------------------
    # Alarm tone control
    # ------------------------------------------------------------------

    async def async_set_alarm_tone(self, enable: bool) -> None:
        """Send alarm tone command to the charger."""
        async with self._connection_lock:
            if not self._client or not self._client.is_connected:
                _LOGGER.warning("Cannot set alarm tone – not connected")
                return
            task_type = 0x01 if enable else 0x00
            cmd = CMD_ALARM_TONE_SET + bytearray([task_type])
            await self._gatt(
                self._write(CHAR_UUID_AF01, cmd),
                "alarm tone write",
            )
            self._alarm_tone_on = enable
            _LOGGER.info("Alarm tone %s", "enabled" if enable else "disabled")

    # ------------------------------------------------------------------
    # MASS2 settings (beep, volume)
    # ------------------------------------------------------------------

    async def _async_send_mass2_settings(self, updates: dict) -> None:
        """Merge updates into the cached settings and send to the device."""
        if self._mass2_settings is None:
            _LOGGER.warning("Cannot set MASS2 settings — not yet read from device")
            return

        async with self._connection_lock:
            if not self._client or not self._client.is_connected:
                _LOGGER.warning("Cannot set MASS2 settings — not connected")
                return

            # Merge: keep all existing fields, override only the updates.
            new_settings = dict(self._mass2_settings)
            new_settings.update(updates)
            cmd = build_mass2_settings_set_req(new_settings)
            _LOGGER.debug("Sending MASS2 SettingsSetReq: %s", cmd.hex(" "))
            await self._gatt(
                self._write(CHAR_UUID_AF01, cmd),
                "settings write",
            )

            # Optimistic local update — the device usually echoes the new
            # state in the next SettingsResp anyway.
            self._mass2_settings = new_settings
            if self.data:
                self.async_set_updated_data(self.data)

    async def async_set_mass2_beep(self, value: int) -> None:
        """Set the MASS2 beep mode (scheduledMute field)."""
        await self._async_send_mass2_settings({"scheduledMute": value})

    async def async_set_mass2_volume(self, value: int) -> None:
        """Set the MASS2 buzzer volume (0=low, 1=medium, 2=high)."""
        await self._async_send_mass2_settings({"volume": value})

    async def async_set_mass2_quiet_hours(self, **updates) -> None:
        """Update the quiet hours (mute timer) fields.

        Accepts ``operationSoundRepeatDay``, ``openingTime`` and
        ``closingTime``. All other settings fields are sent unchanged.
        """
        await self._async_send_mass2_settings(updates)

    # ------------------------------------------------------------------
    # MASS2 USB-C port schedules and force-on
    # ------------------------------------------------------------------

    async def _async_write_mass2_usb_schedules(self, schedules: list[dict]) -> None:
        """Send the full six-port schedule block (caller holds the lock)."""
        cmd = build_mass2_usb_schedules_set_req(schedules)
        _LOGGER.debug("Sending MASS2 USB schedules: %s", cmd.hex(" "))
        await self._gatt(
            self._write(CHAR_UUID_AF01, cmd),
            "USB schedules write",
        )

    async def async_set_mass2_usb_schedule(self, port: int, **updates) -> None:
        """Update one USB-C port schedule (port 1..6) and send all six.

        Accepts ``repeat``, ``openingTime`` and ``closingTime``. The other
        five ports go out exactly as last read from the device.
        """
        if self._mass2_usb_schedules is None:
            raise HomeAssistantError("USB schedules not yet read from the device")
        if not 1 <= port <= MASS2_SCHEDULE_PORT_COUNT:
            raise ValueError(f"port must be 1..{MASS2_SCHEDULE_PORT_COUNT}")

        async with self._connection_lock:
            if not self._client or not self._client.is_connected:
                raise HomeAssistantError("Not connected")
            schedules = [dict(s) for s in self._mass2_usb_schedules]
            schedules[port - 1].update(updates)
            await self._async_write_mass2_usb_schedules(schedules)
            self._mass2_usb_schedules = schedules
            # Switching a schedule off also ends a force-on; the next
            # WorkStatus brings the new state, until then keep it unknown
            # rather than stale.
            self._last_pushed_data = None
            if self.data:
                self.async_set_updated_data(self.data)

    async def async_mass2_force_on(self, port: int) -> None:
        """Force USB-C port 1..6 on while its schedule keeps it off."""
        async with self._connection_lock:
            if not self._client or not self._client.is_connected:
                raise HomeAssistantError("Not connected")
            cmd = build_mass2_force_on_req(port)
            _LOGGER.debug("Sending MASS2 force-on: %s", cmd.hex(" "))
            await self._gatt(
                self._write(CHAR_UUID_AF01, cmd),
                "force-on write",
            )

    async def async_mass2_end_force_on(self, port: int) -> None:
        """End a force-on on USB-C port 1..6.

        The firmware has no "off" command for force-on; it clears the flag
        when the port's schedule is switched off. So the schedule is sent
        once with bit 7 cleared for this port and then restored. Each write
        is stored in the device flash.
        """
        if self._mass2_usb_schedules is None:
            raise HomeAssistantError("USB schedules not yet read from the device")
        async with self._connection_lock:
            if not self._client or not self._client.is_connected:
                raise HomeAssistantError("Not connected")
            original = [dict(s) for s in self._mass2_usb_schedules]
            cleared = [dict(s) for s in original]
            cleared[port - 1]["repeat"] &= ~MASS2_REPEAT_ENABLED & 0xFF
            await self._async_write_mass2_usb_schedules(cleared)
            await asyncio.sleep(0.5)
            await self._async_write_mass2_usb_schedules(original)

    async def _send_mass2_set_time(self) -> None:
        """Push the current local wall-clock time to the device RTC.

        Sent on every successful connect so per-port schedules and alarm
        clocks fire at the right time. The device has no built-in NTP —
        without this it stays on whatever time it booted with (typically
        2000-01-01).
        """
        from homeassistant.util import dt as dt_util

        now = dt_util.now()  # tz-aware, in HA's configured timezone
        offset = now.utcoffset()
        offset_hours = int(offset.total_seconds() // 3600) if offset else 0

        cmd = build_mass2_set_time_req(now, offset_hours, is_24h=True)
        try:
            await self._gatt(
                self._write(CHAR_UUID_AF01, cmd),
                "set-time write",
            )
            _LOGGER.debug(
                "MASS2 RTC set to %s (UTC%+d)",
                now.strftime("%Y-%m-%d %H:%M:%S"),
                offset_hours,
            )
            self._rtc_synced_at = time.monotonic()
            self._rtc_offset = offset
        except Exception as err:
            _LOGGER.debug("Failed to set MASS2 RTC: %s", err)

    def _rtc_resync_due(self) -> bool:
        """Whether the MASS2 clock needs another sync on the running link.

        The clock is set on connect. A connection can run for days, across
        a daylight saving change, so re-send it when the UTC offset moved
        and once a day against drift.
        """
        if self.adapter_protocol != AdapterProtocol.MASS2 or self._rtc_synced_at is None:
            return False
        from homeassistant.util import dt as dt_util

        if dt_util.now().utcoffset() != self._rtc_offset:
            return True
        return time.monotonic() - self._rtc_synced_at >= _RTC_RESYNC_INTERVAL

    async def _resync_mass2_clock(self) -> None:
        """Send the clock between two cycles without disturbing the next one."""
        await self._send_mass2_set_time()
        # Whatever the device sends back must not count as the answer to
        # the next command of the cycle.
        await asyncio.sleep(0.3)
        while not self._response_queue.empty():
            try:
                self._response_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._response_event.clear()

    # ------------------------------------------------------------------
    # Hardware info (one-time query after connect)
    # ------------------------------------------------------------------

    async def _fetch_hardware_info(self):
        """Fetch hardware/firmware info from the device (once)."""
        hw_response: asyncio.Queue = asyncio.Queue(maxsize=5)

        def hw_notification_callback(sender, data):
            _LOGGER.debug("AF02 notification (%d bytes): %s", len(data), data.hex(" "))
            self._record_notify(CHAR_UUID_AF02, data)
            try:
                hw_response.put_nowait(data)
            except asyncio.QueueFull:
                pass

        subscribed = False
        try:
            await self._gatt(
                self._client.start_notify(CHAR_UUID_AF02, hw_notification_callback),
                "start_notify AF02",
            )
            subscribed = True
            await asyncio.sleep(0.3)

            _LOGGER.debug("Sending HardwareInfoReq on AF02: %s", CMD_HARDWARE_INFO_REQ.hex(" "))
            await self._gatt(
                self._write(CHAR_UUID_AF02, CMD_HARDWARE_INFO_REQ),
                "hardware info request",
            )

            try:
                data = await asyncio.wait_for(hw_response.get(), timeout=3.0)
                _LOGGER.debug(
                    "HardwareInfo raw response (%d bytes): %s",
                    len(data),
                    data.hex(" "),
                )
                self._hw_info_raw = bytes(data)
                result = parse_hardware_info(data)
                if result:
                    self.hw_version, self.sw_version, self.serial_number = result
                self._hw_info_fetched = True
                _LOGGER.info(
                    "Hardware info: HW=%s, FW=%s, Serial=%s",
                    self.hw_version,
                    self.sw_version,
                    self.serial_number,
                )
            except asyncio.TimeoutError:
                _LOGGER.warning("Timeout waiting for HardwareInfoResp on AF02")
                self._hw_info_fetched = True

        except ResponseStall:
            raise
        except Exception as err:
            if _is_notify_acquired(err):
                raise NotifyAcquired(f"hardware info: {err}") from err
            # Retried after the next connect or after _HW_INFO_RETRY,
            # not on every poll cycle.
            self._hw_info_retry_at = time.monotonic() + _HW_INFO_RETRY
            _LOGGER.warning("Failed to fetch hardware info: %s", err)

        finally:
            # Same BlueZ abort as in _disconnect() if the subscribe is pending.
            if subscribed:
                try:
                    await self._gatt(
                        self._client.stop_notify(CHAR_UUID_AF02),
                        "stop_notify AF02",
                    )
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # RSSI / device registry
    # ------------------------------------------------------------------

    def _get_rssi(self) -> int | None:
        """Get current RSSI from HA bluetooth scanner data."""
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if service_info:
            return service_info.rssi
        return None

    def _update_device_registry(self):
        """Update device registry with hardware/firmware info."""
        from homeassistant.helpers import device_registry as dr

        from .helpers import async_get_own_device

        registry = dr.async_get(self.hass)
        entry_id = self.config_entry.entry_id if self.config_entry else None
        device = async_get_own_device(registry, self.address, entry_id)
        if device is None:
            return

        updates = {}
        if self.model_id and device.model_id != self.model_id:
            updates["model_id"] = self.model_id
        # Without hardware info (HardwareInfoResp timed out) leave the
        # hardware fields as they are, the serial number included.
        if self.hw_version or self.sw_version:
            if self.sw_version:
                updates["sw_version"] = self.sw_version
            if self.hw_version:
                updates["hw_version"] = self.hw_version
            if self.serial_number:
                updates["serial_number"] = self.serial_number
            elif device.serial_number:
                # Earlier versions stored the model name as serial number
                updates["serial_number"] = None

        if updates:
            registry.async_update_device(device.id, **updates)
            self._device_registry_updated = True
            _LOGGER.info(
                "Updated device registry: model ID=%s, SW=%s, HW=%s, Serial=%s",
                self.model_id,
                self.sw_version,
                self.hw_version,
                self.serial_number,
            )
