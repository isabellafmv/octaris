"""Serial link to the printer.

One reader thread per connection owns the pyserial port: it reads every line
the printer sends and sorts it (reply, resend request, busy, temperature, log).
Commands are sent one at a time — a line goes out, and the next may only follow
once the reader has seen its "ok" (or its deadline has passed). Print lines
carry line numbers and checksums, so the printer can ask for a corrupted line
to be sent again.

When the printer has temperature sensors (a setting, off by default), a
monitor task asks it for temperature auto-reports, or polls with M105. Its
commands never hold up anyone else's: a poll is skipped while another command
is queued, and a poll in flight gives way to one that arrives. The "ok" of a
poll given up on may still come, and can't be told from the next command's by
itself, so the next exchange starts with an M114 that only counts as answered
once its position report is in: any "ok" before that is the poll's.

The lab firmware (temperature protocol "printess") reports its heater
channels in a block of lines instead of Marlin's "T:... B:..." (see
PrintessBlock). The block answers M105 and also comes unasked (after
connecting), so its lines are never taken for a command's reply. That
firmware is polled with M105: no M155, as its block on connect would pass
for an auto-report.
"""

from __future__ import annotations

import asyncio
import logging
import platform
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

import serial
import serial.tools.list_ports

from backend.checkpoint import parse_m114
from backend.config import CHANNEL_COUNT
from backend.gcode_processor import MachineState, step
from backend.printer import Axes, default_axes
from backend.schemas import (
    Event,
    PrinterEvent,
    SerialLogEvent,
    TemperatureEvent,
    TemperatureMonitor,
    TemperatureProtocol,
)

logger = logging.getLogger(__name__)

RECONNECT_ATTEMPTS = 5
RECONNECT_DELAY_S = 2.0
# pyserial readline() timeout. Short, so the reader can check deadlines and
# notice a stop request while the printer is silent.
SERIAL_TIMEOUT_S = 1.0
# Overall time to wait for "ok"/"error" after sending a command.
REPLY_DEADLINE_S = 60.0
# USB serial chips and boards printers use, by USB vendor ID: ports with
# one of these are listed first, labelled (see describe_ports)
PRINTER_BOARDS: dict[int, str] = {
    0x0483: "STM32 (Octopus)",  # STMicroelectronics: the Printess 2.0's BTT Octopus
    0x1D50: "Duet",  # OpenMoko IDs, used by Duet boards
    0x2341: "Arduino",
    0x2A03: "Arduino",
    0x1A86: "CH340",
    0x0403: "FTDI",
    0x10C4: "CP210x",
}
# The same, by words in the port's description, for a port listed without
# its vendor ID (some Windows drivers). Checked in order, case ignored.
PRINTER_BOARD_WORDS: tuple[tuple[str, str], ...] = (
    ("stmicroelectronics", "STM32 (Octopus)"),
    ("stm32", "STM32 (Octopus)"),
    ("duet", "Duet"),
    ("arduino", "Arduino"),
    ("ch340", "CH340"),
    ("ch341", "CH340"),
    ("ftdi", "FTDI"),
    ("ft232", "FTDI"),
    ("cp210", "CP210x"),
    ("silicon labs", "CP210x"),
)
# Device names of USB serial ports, for a port listed without a vendor ID
USB_DEVICE_WORDS = ("usbmodem", "usbserial", "ttyusb", "ttyacm")
# Firmware name (and version) in the reply to M115:
# "FIRMWARE_NAME:Marlin 2.1.2.4 (Github) SOURCE_CODE_URL:... PROTOCOL_VERSION:1.0 ..."
_FIRMWARE_NAME = re.compile(r"FIRMWARE_NAME:[ \t]*(.*?)[ \t]*(?:\(|[A-Z_]{4,}:|$)", re.MULTILINE)
_FIRMWARE_VERSION = re.compile(r"FIRMWARE_VERSION:\s*(\S+)")
# Commands that can legitimately block for minutes (homing, dwell, drain the
# move buffer, wait for temperature).
SLOW_COMMANDS = frozenset({"G28", "G4", "M400", "M109", "M190"})
SLOW_REPLY_DEADLINE_S = 300.0
# Queries answered straight away, without waiting for moves. A firmware that
# never answers one would otherwise hold the line for REPLY_DEADLINE_S.
QUICK_COMMANDS = frozenset({"M105", "M115", "M155", "M503"})
QUICK_REPLY_DEADLINE_S = 5.0
SERIAL_LOG_MAX_ENTRIES = 500
# Numbered lines kept for answering resend requests.
RESEND_HISTORY = 100
# Temperature auto-report interval requested with M155, and how long to wait
# for the first report before falling back to polling with M105.
AUTOREPORT_INTERVAL_S = 2
AUTOREPORT_WAIT_S = 5.0
TEMPERATURE_POLL_S = 2.0
# Reply deadline for the monitor's M155/M105 and for a sensor test
POLL_DEADLINE_S = 5.0
# A monitor command in flight for this long gives way to a command that is
# waiting (a healthy printer answers M105 within milliseconds)
POLL_PREEMPT_S = 0.5
# Polling pauses after this many M105s in a row without a usable reply
POLL_FAILURES_TO_PAUSE = 2

_RESEND = re.compile(r"^(?:resend:?|rs)\s*N?:?\s*(\d+)", re.IGNORECASE)
# A temperature report starts with a sensor key, optionally after "ok":
# "T:21.30 /0.00 B:20.10 /0.00 @:0 B@:0". M114's "X:... B:... C:..." does not.
_TEMPERATURE_REPORT = re.compile(r"^(?:ok\s+)?(?:T\d*|B|C|P|R|W):\s*-?\d")
_TEMPERATURE = re.compile(r"\b(T\d*|B|C|P|R|W):\s*(-?\d+(?:\.\d+)?)(?:\s*/\s*(-?\d+(?:\.\d+)?))?")
# A line of the lab firmware's temperature block: "Temperatures: [14.94, X, X, X, X]"
_BLOCK_LINE = re.compile(r"^(Status|Temperatures|Targets|PWM)\s*:\s*\[(.*)\]\s*$", re.IGNORECASE)
BLOCK_KEYS = ("Status", "Temperatures", "Targets", "PWM")
_M110 = re.compile(r"^M110\b.*?\bN(\d+)", re.IGNORECASE)
# Errors Marlin sends just before a "Resend:" request — not a reply by themselves.
_RESEND_ERRORS = ("checksum", "line number", "last line")


@dataclass
class SerialLogEntry:
    timestamp: str
    direction: str  # "sent" | "received"
    content: str
    line_number: int | None = None  # the N of a numbered line

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SerialError(Exception):
    pass


class SerialTimeout(SerialError):
    """The printer did not answer a command with "ok" or "error" in time."""

    def __init__(self, command: str, timeout_s: float):
        self.command = command
        self.timeout_s = timeout_s
        super().__init__(f"No reply from printer to '{command}' within {timeout_s:g} s")


class ResendUnavailable(SerialError):
    """The printer asked for a line that is no longer in the resend history."""


class _PortLost(SerialError):
    """Reading from or writing to the port failed; worth a reconnect."""


class _PollSkipped(SerialError):
    """A monitor command didn't go out because another command was queued,
    or was given up on because one arrived."""


def reply_deadline_s(line: str) -> float:
    """How long to wait for the reply to `line`, based on its command word."""
    command = line.split(";", 1)[0].split(maxsplit=1)
    if command and command[0].upper() in SLOW_COMMANDS:
        return SLOW_REPLY_DEADLINE_S
    if command and command[0].upper() in QUICK_COMMANDS:
        return QUICK_REPLY_DEADLINE_S
    if command == ["M92"] or command == ["m92"]:
        # A bare M92 only reports the steps/mm (with arguments it sets them)
        return QUICK_REPLY_DEADLINE_S
    return REPLY_DEADLINE_S


def checksum(body: str) -> int:
    """Marlin's line checksum: XOR of every byte before the '*'."""
    result = 0
    for byte in body.encode():
        result ^= byte
    return result


def number_line(number: int, command: str) -> str:
    body = f"N{number} {command}"
    return f"{body}*{checksum(body)}"


def parse_temperatures(line: str) -> dict[str, dict[str, float | None]] | None:
    """{"T": {"actual": 21.3, "target": 0.0}, ...} for a temperature report, else None."""
    if not _TEMPERATURE_REPORT.match(line):
        return None
    return {
        # findall gives "" for a sensor reported without "/target"
        key: {"actual": float(actual), "target": float(target) if target else None}
        for key, actual, target in _TEMPERATURE.findall(line)
    }


# One reading per sensor, as a TemperatureEvent carries it:
# {"I0": {"actual": 14.94, "target": 15.0, "status": "Cooling", "pwm": 127.0}, ...}
Readings = dict[str, dict[str, Any]]


def parse_block_line(line: str) -> tuple[str, list[str]] | None:
    """("Temperatures", ["14.94", "X", ...]) for a line of the lab
    firmware's temperature block, else None."""
    match = _BLOCK_LINE.match(line)
    if not match:
        return None
    key = next(k for k in BLOCK_KEYS if k.lower() == match.group(1).lower())
    body = match.group(2).strip()
    return key, [item.strip() for item in body.split(",")] if body else []


def _value(items: list[str] | None, n: int) -> str | None:
    """Entry `n` of a block list; None for X (no value) or a missing entry."""
    if items is None or n >= len(items) or items[n].upper() in ("X", ""):
        return None
    return items[n]


def _number(item: str | None) -> float | None:
    if item is None:
        return None
    try:
        return float(item)
    except ValueError:
        return None


def block_readings(lists: dict[str, list[str]]) -> Readings | None:
    """A block's lists as one reading per channel (I0..I3; the lists may be
    longer), or None without a Temperatures line."""
    temperatures = lists.get("Temperatures")
    if temperatures is None:
        return None
    return {
        f"I{n}": {
            "actual": _number(_value(temperatures, n)),
            "target": _number(_value(lists.get("Targets"), n)),
            "status": _value(lists.get("Status"), n),
            "pwm": _number(_value(lists.get("PWM"), n)),
        }
        for n in range(min(CHANNEL_COUNT, len(temperatures)))
    }


class PrintessBlock:
    """Puts the lab firmware's temperature block back together from its lines:

        Status:       [Cooling, Disabled, Disabled, Disabled, Disabled]
        Temperatures: [14.94, X, X, X, X]
        Targets:      [15.00, X, X, X, X]
        PWM:          [127, 0, 0, 0, 0]

    Entry n of each list is channel I<n>; X: no value. A block is complete
    once each list is in, or ends at the first other line or when a list
    repeats (the next block started).
    """

    def __init__(self) -> None:
        self._lists: dict[str, list[str]] = {}

    def feed(self, key: str, items: list[str]) -> Readings | None:
        """Take one parsed line (parse_block_line); returns a block it completes."""
        done = self.end() if key in self._lists else None
        self._lists[key] = items
        if len(self._lists) == len(BLOCK_KEYS):
            return self.end()
        return done

    def end(self) -> Readings | None:
        """The block so far is all there is: its readings, if it has any."""
        lists, self._lists = self._lists, {}
        return block_readings(lists)


def parse_block(text: str) -> Readings | None:
    """The last block in a reply (several lines), if there is one."""
    block = PrintessBlock()
    found: Readings | None = None
    for line in text.splitlines():
        parsed = parse_block_line(line.strip())
        readings = block.feed(*parsed) if parsed else block.end()
        found = readings or found
    return block.end() or found


def reply_temperatures(reply: str, protocol: TemperatureProtocol) -> Readings:
    """Every sensor in a reply to M105, read the way `protocol` reports them."""
    if protocol == "printess":
        return parse_block(reply) or {}
    found: Readings = {}
    for line in reply.splitlines():
        found.update(parse_temperatures(line) or {})
    return found


@dataclass
class _Pending:
    """The one command in flight. While set, nothing else may be sent."""

    command: str
    number: int | None
    timeout_s: float
    deadline: float
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future
    lines: list[str] = field(default_factory=list)
    wants_temperatures: bool = False
    # Sent by the temperature monitor: gives way to a command that arrives
    poll: bool = False
    # The M114 sent after a poll was given up on: an "ok" before its position
    # report is the poll's, not its own
    sync: bool = False
    sent_at: float = field(default_factory=time.monotonic)
    resend_from: int | None = None
    # Numbered lines still to re-send before the command's own "ok" counts.
    resend_queue: deque[tuple[int, str]] = field(default_factory=deque)


def _settle(future: asyncio.Future, result: str | None, exc: BaseException | None) -> None:
    if future.done():
        return
    if exc is not None:
        future.set_exception(exc)
    else:
        future.set_result(result)


class SerialManager:
    def __init__(
        self,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        can_reconnect: Callable[[], bool] | None = None,
        on_traffic: Callable[[SerialLogEntry], None] | None = None,
        temperature_enabled: bool = False,
        on_monitor: Callable[[], None] | None = None,
        axes: Axes | None = None,
        temperature_protocol: TemperatureProtocol = "marlin",
    ):
        # The printer profile's axes: the ones tracked and read from M114
        # (see set_axes)
        self._axes = axes or default_axes()
        self._serial: serial.Serial | None = None
        self._port: str | None = None
        self._baud_rate: int = 115200
        # Serializes connect/disconnect, so two can't open the port at once.
        self._connect_lock = asyncio.Lock()
        # Queues senders; whoever holds it may put one command in flight at a
        # time. Holding it across several lines makes them one atomic exchange.
        self._send_lock = asyncio.Lock()
        # Guards only port.write(), so emergency_write() and resends from the
        # reader thread can't interleave bytes with a normal send.
        self._write_lock = threading.Lock()
        # Guards _pending and _history, shared with the reader thread.
        self._state_lock = threading.Lock()
        self._pending: _Pending | None = None
        self._history: deque[tuple[int, str]] = deque(maxlen=RESEND_HISTORY)
        # One entry per emergency line written whose own "ok" is still to
        # come: the command that was in flight when it went out (or None).
        # Marlin acks an M410 once its turn in the command queue comes, so
        # that "ok" follows the in-flight command's and belongs to neither.
        self._emergency_oks: deque[_Pending | None] = deque()
        # A poll was given up on (gave way, or timed out) and its "ok" may
        # still come: the next exchange starts with a sync (see _sync).
        self._stale_ok = False
        # Commands waiting for _send_lock; a poll doesn't go out ahead of them
        self._commands_waiting = 0
        self._next_line_number = 1
        # Set when the printer's idea of the last line number may differ from
        # ours (fresh port, or a numbered line that failed); the next numbered
        # line is preceded by an M110 to agree on it.
        self._resync = True
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reader_stop: threading.Event | None = None
        self._monitor: asyncio.Task | None = None
        self._autoreport_seen: asyncio.Event | None = None
        # The printer has temperature sensors (the temperature_sensors setting).
        # Off: the monitor never runs, so no M155/M105 goes out by itself.
        self._temperature_enabled = temperature_enabled
        self._monitor_state: TemperatureMonitor = "idle" if temperature_enabled else "off"
        # How the printer reports temperatures (see set_temperature_protocol)
        self._temperature_protocol: TemperatureProtocol = temperature_protocol
        # The lab firmware's temperature block being read (reader thread only)
        self._block = PrintessBlock()
        # Called on the event loop whenever temperature_monitor changes
        self._on_monitor = on_monitor
        # Keeps a fire-and-forget task (M155 S0) referenced until it's done
        self._background: set[asyncio.Task] = set()
        # Receives, always on the event loop: "serial_log" and "temperature"
        # events, and "printer" events when the port is lost or reopened
        # *automatically*. A manual connect()/disconnect() is reported by the
        # caller, not from here.
        self._on_event = on_event
        # Whether an automatic reconnect is allowed right now. Reopening the
        # port can reset the board, losing its position and G92 zero, so the
        # app only allows it while no print is active.
        self._can_reconnect = can_reconnect or (lambda: True)
        # Run right after the port was reopened by itself (see reconnect),
        # before the command that reopened it goes out: gets a send for its
        # own lines (the session sends the steps/mm with it)
        self._on_reopen: Callable[[Callable[[str], Awaitable[str]]], Awaitable[None]] | None = None
        # Called on the event loop with every line that went out and its
        # reply, once answered (see set_on_command)
        self._on_command: Callable[[str, str], None] | None = None
        # Where the printer was last commanded to go, from every line written
        # (G-code semantics via gcode_processor.step) and every M114 reply.
        # Axes are None while unknown.
        self._state = self._unknown_position()
        self._log_buffer: deque[SerialLogEntry] = deque(maxlen=SERIAL_LOG_MAX_ENTRIES)
        # Receives every serial log entry as it is made, from whichever thread
        # made it, in order (unlike on_event, which runs later on the loop).
        self._on_traffic = on_traffic

    @property
    def axes(self) -> Axes:
        return self._axes

    def set_axes(self, axes: Axes) -> None:
        """Track `axes` (another printer profile's) from now on, all unknown."""
        self._axes = axes
        self._state = self._unknown_position(self._state.relative)

    def _unknown_position(self, relative: bool = False) -> MachineState:
        return MachineState.unknown(self._axes.all, relative)

    @property
    def log_buffer(self) -> list[dict[str, Any]]:
        """Return the serial log buffer as a list of dicts (oldest first)."""
        return [entry.to_dict() for entry in self._log_buffer]

    @property
    def is_connected(self) -> bool:
        return self._serial is not None and self._serial.is_open

    @property
    def port(self) -> str | None:
        return self._port

    @property
    def position(self) -> dict[str, float | None]:
        """Tracked logical position per axis; None where unknown."""
        return dict(self._state.pos)

    @property
    def temperature_monitor(self) -> TemperatureMonitor:
        """How temperature reports are being got; see schemas.TemperatureMonitor."""
        return self._monitor_state

    @property
    def relative(self) -> bool:
        """The printer is in relative positioning (G91), as last sent.
        False on a fresh connection: Marlin starts in G90."""
        return self._state.relative

    @staticmethod
    def list_ports() -> list[dict[str, Any]]:
        """Every serial port, known printer boards first (see describe_ports)."""
        return _virtual_ports() + _hardware_ports()

    # --- events ---------------------------------------------------------------

    def _emit(self, event: Event) -> None:
        """Hand an event to on_event on the event loop, from any thread."""
        if self._on_event is None or self._loop is None:
            return
        try:
            self._loop.call_soon_threadsafe(self._on_event, event.dump())
        except RuntimeError:
            pass  # the loop is closed; nobody is listening any more

    def _log(self, direction: str, content: str, line_number: int | None = None) -> None:
        entry = SerialLogEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            direction=direction,
            content=content,
            line_number=line_number,
        )
        self._log_buffer.append(entry)
        if self._on_traffic is not None:
            self._on_traffic(entry)
        self._emit(SerialLogEvent.model_validate({"entry": entry.to_dict()}))

    # --- connection -------------------------------------------------------------

    async def connect(self, port: str, baud_rate: int) -> None:
        async with self._connect_lock:
            self._close(SerialError("Reconnected"))
            try:
                ser = await asyncio.to_thread(_open_port, port, baud_rate)
            except Exception as exc:
                raise SerialError(f"Could not connect to {port}: {exc}") from exc
            self._attach(ser, port, baud_rate)
            if self._temperature_enabled:
                self._start_monitor()
            logger.info("Connected to %s at %d baud", port, baud_rate)

    def _attach(self, ser: Any, port: str, baud_rate: int | None = None) -> None:
        """Take over an open port and start its reader thread."""
        self._stop_reader()
        self._loop = asyncio.get_running_loop()
        self._serial = ser
        self._port = port
        if baud_rate is not None:
            self._baud_rate = baud_rate
        self._resync = True
        self._stale_ok = False
        self._state = self._unknown_position()
        self._block = PrintessBlock()
        with self._state_lock:
            self._emergency_oks.clear()
        stop = threading.Event()
        self._reader_stop = stop
        threading.Thread(
            target=self._read_loop, args=(ser, stop), name=f"serial-reader {port}", daemon=True
        ).start()

    async def disconnect(self) -> None:
        async with self._connect_lock:
            was_open = self._serial is not None
            # Disconnecting the virtual printer powers it off: it forgets
            # its steps/mm (a port lost and reopened by itself doesn't)
            power_off = getattr(self._serial, "power_off", None)
            if callable(power_off):
                power_off()
            self._close(SerialError("Disconnected"))
            self._port = None
            if was_open:
                logger.info("Disconnected")

    def _stop_reader(self) -> None:
        if self._reader_stop is not None:
            self._reader_stop.set()
            self._reader_stop = None

    def _close(self, reason: SerialError) -> None:
        """Stop the reader and monitor, close the port, fail the command in flight."""
        self._stop_monitor()
        self._set_monitor("idle" if self._temperature_enabled else "off")
        self._stop_reader()
        ser, self._serial = self._serial, None
        self._state = self._unknown_position()
        if ser is not None:
            try:
                ser.close()
            except Exception:
                logger.debug("Closing the port failed", exc_info=True)
        with self._state_lock:
            pending, self._pending = self._pending, None
        if pending is not None:
            pending.loop.call_soon_threadsafe(_settle, pending.future, None, reason)

    def _handle_disconnect(self, ser: Any) -> None:
        """The port `ser` failed. No-op if it was already replaced or closed."""
        if ser is None or self._serial is not ser:
            return
        self._close(SerialError("The printer disconnected"))
        if self._on_event:
            self._on_event(PrinterEvent(connected=False, port=None).dump())

    async def reconnect(self) -> bool:
        """Reconnect using the last-known port and baud rate."""
        if not self._port or not self._can_reconnect():
            return False
        if not await self.try_reconnect(self._port, self._baud_rate):
            return False
        if self._on_reopen is not None:
            try:
                await self._on_reopen(self._send_held)
            except SerialError as exc:
                logger.warning("Setting up the reopened port failed: %s", exc)
        return self.is_connected

    def set_on_reopen(self, handler: Callable[[Callable[[str], Awaitable[str]]], Awaitable[None]]) -> None:
        """Have `handler` run whenever the port is reopened by itself (not
        by connect()), before anything else is sent. It gets a send for its
        own lines: the send lock is already held."""
        self._on_reopen = handler

    def set_on_command(self, handler: Callable[[str, str], None]) -> None:
        """Have `handler(command, reply)` called for every line that was
        sent and answered, whoever sent it (a print's lines too): the
        session follows the UV light's M355 with it."""
        self._on_command = handler

    async def _send_held(self, line: str) -> str:
        """send() for the reopen handler, which runs with _send_lock held."""
        try:
            return await self._transact(line.strip(), False, True)
        except _PortLost as exc:
            self._handle_disconnect(self._serial)
            raise SerialError(f"Connection lost: {exc}") from exc

    async def try_reconnect(self, port: str, baud_rate: int) -> bool:
        for attempt in range(1, RECONNECT_ATTEMPTS + 1):
            logger.info("Reconnect attempt %d/%d to %s", attempt, RECONNECT_ATTEMPTS, port)
            try:
                await self.connect(port, baud_rate)
                if self._on_event:
                    self._on_event(PrinterEvent(connected=True, port=port).dump())
                return True
            except SerialError:
                if attempt < RECONNECT_ATTEMPTS:
                    await asyncio.sleep(RECONNECT_DELAY_S)
        return False

    # --- sending ------------------------------------------------------------------

    async def send(
        self, line: str, numbered: bool = False, *, log: bool = True, timeout_s: float | None = None
    ) -> str:
        """Send one line and return the printer's reply once it's "ok"/"error".

        `numbered` lines go out as "N<n> <line>*<checksum>" (comment removed),
        so a corrupted one is re-sent when the printer asks for it. Send
        "M110 N0" first to start numbering from 1. `timeout_s` overrides the
        reply deadline (see reply_deadline_s).
        """
        await self._acquire_for_command()
        try:
            return await self._exchange(line.strip(), numbered, log, timeout_s)
        finally:
            self._send_lock.release()

    async def send_lines(self, lines: list[str]) -> list[str]:
        """Send several unnumbered lines as one atomic exchange."""
        await self._acquire_for_command()
        try:
            return [await self._exchange(line.strip(), False, True) for line in lines]
        finally:
            self._send_lock.release()

    async def _acquire_for_command(self) -> None:
        """Take _send_lock for a command (not a poll): a poll in flight gives
        way to it, and none goes out while it waits."""
        self._preempt_poll()
        self._commands_waiting += 1
        try:
            await self._send_lock.acquire()
        finally:
            self._commands_waiting -= 1

    def _preempt_poll(self) -> None:
        """A command wants to go out: a monitor command in flight gives way
        once it has had POLL_PREEMPT_S to be answered."""
        pending = self._pending
        if pending is None or not pending.poll:
            return
        delay = max(0.0, pending.sent_at + POLL_PREEMPT_S - time.monotonic())
        pending.loop.call_later(delay, self._finish, pending, None, _PollSkipped("Gave way to a command"))

    async def emergency_write(self, line: str) -> None:
        """Write a line immediately, without waiting for "ok" or for a command in flight.

        Meant for commands like M410 that Marlin's EMERGENCY_PARSER handles as
        soon as they arrive, even while another command is in flight.
        """
        ser = self._serial
        if not self.is_connected:
            raise SerialError("Not connected")
        stripped = line.strip()
        # A quick stop (M410) halts mid-move: the position is unknown until
        # the next M114.
        self._state = self._unknown_position(self._state.relative)
        with self._state_lock:
            self._emergency_oks.append(self._pending)
        try:
            self._log("sent", stripped)
            await asyncio.to_thread(self._write, ser, stripped)
        except (serial.SerialException, OSError) as exc:
            logger.error("Serial error on emergency write: %s", exc)
            self._handle_disconnect(ser)
            raise SerialError(f"Emergency write failed: {exc}") from exc

    def _write(self, ser: Any, wire: str) -> None:
        with self._write_lock:
            ser.write((wire + "\n").encode())
            ser.flush()

    async def _exchange(
        self,
        line: str,
        numbered: bool,
        log: bool,
        timeout_s: float | None = None,
        poll: bool = False,
        skip_if_busy: bool = False,
    ) -> str:
        """Send a line and wait for its reply. Caller must hold _send_lock.
        A monitor command (`poll`) with `skip_if_busy` is skipped, raising
        _PollSkipped, if a command is waiting by the time it would go out.

        A serial error closes the connection and raises. If `can_reconnect`
        allows it (never during a print), the port is reopened first, but the
        line is never re-sent: it may already have reached the printer, and
        the board may have reset and lost its zero.
        """
        if not self.is_connected and not await self.reconnect():
            raise SerialError("Not connected")
        try:
            if self._stale_ok:
                await self._sync()
            if skip_if_busy and self._commands_waiting:
                raise _PollSkipped("Another command is queued")
            return await self._transact(line, numbered, log, timeout_s, poll)
        except _PortLost as exc:
            logger.error("Serial error sending line: %s", exc)
            # Decided before the disconnect event, whose listeners stop a
            # running print.
            may_reconnect = self._can_reconnect()
            self._handle_disconnect(self._serial)
            if may_reconnect:
                logger.info("Attempting reconnect after serial error…")
                if await self.reconnect():
                    raise SerialError(
                        f"Connection lost and re-established ({exc}); '{line}' was not re-sent"
                    ) from exc
            raise SerialError(f"Connection lost: {exc}") from exc

    async def _sync(self) -> None:
        """A poll was given up on, and its "ok" may still come: send M114,
        whose reply counts only once its position report is in. Marlin
        answers in order, so an "ok" before the report is the poll's.

        (Counting one "ok" as owed to the poll instead would take the next
        command's reply when the printer never answers the M105 at all.)
        """
        await self._transact("M114", False, True, QUICK_REPLY_DEADLINE_S, sync=True)
        self._stale_ok = False

    async def _transact(
        self,
        line: str,
        numbered: bool,
        log: bool,
        timeout_s: float | None = None,
        poll: bool = False,
        sync: bool = False,
    ) -> str:
        if numbered:
            if self._resync:
                await self._transact(f"M110 N{self._next_line_number - 1}", False, log)
            command = line.split(";", 1)[0].strip()
            if not command:
                raise ValueError(f"Nothing to send in {line!r}")
            number: int | None = self._next_line_number
            wire = number_line(self._next_line_number, command)
        else:
            command, number, wire = line, None, line
            m110 = _M110.match(command)
            if m110:
                self._next_line_number = int(m110.group(1)) + 1
                self._resync = False
                with self._state_lock:
                    self._history.clear()

        ser = self._serial
        loop = asyncio.get_running_loop()
        if timeout_s is None:
            timeout_s = reply_deadline_s(command)
        words = command.split(maxsplit=1)
        pending = _Pending(
            command=command,
            number=number,
            timeout_s=timeout_s,
            deadline=time.monotonic() + timeout_s,
            loop=loop,
            future=loop.create_future(),
            wants_temperatures=bool(words) and words[0].upper() == "M105",
            poll=poll,
            sync=sync,
        )
        with self._state_lock:
            if number is not None:
                self._next_line_number = number + 1
                self._history.append((number, wire))
            self._pending = pending
        try:
            if log:
                self._log("sent", command, number)
            try:
                await asyncio.to_thread(self._write, ser, wire)
            except (serial.SerialException, OSError) as exc:
                raise _PortLost(str(exc)) from exc
            self._state = step(self._state, command)
            reply = await pending.future
        except BaseException as exc:
            if poll and isinstance(exc, (SerialTimeout, _PollSkipped)):
                # Went out, but its reply wasn't waited for
                self._stale_ok = True
            if isinstance(exc, SerialTimeout) and not poll:
                # Unknown whether (or when) the printer acts on it (a poll
                # moves nothing)
                self._state = self._unknown_position(self._state.relative)
            if number is not None:
                # The printer may or may not have taken this line. Re-use its
                # number for the retry, and agree on it with M110 first.
                with self._state_lock:
                    self._next_line_number = number
                    if self._history and self._history[-1][0] == number:
                        self._history.pop()
                self._resync = True
            raise
        finally:
            with self._state_lock:
                if self._pending is pending:
                    self._pending = None
        if self._on_command is not None:
            try:
                self._on_command(command, reply)
            except Exception:
                logger.exception("The command handler failed on %r", command)
        if words and words[0].upper() == "M114":
            reported = parse_m114(reply, self._axes.all)
            if reported is not None:
                pos = {ax: reported.get(ax, self._state.pos.get(ax)) for ax in self._axes.all}
                self._state = MachineState(pos, self._state.relative, self._state.feed)
        return reply

    # --- reader thread -----------------------------------------------------------

    def _read_loop(self, ser: Any, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                raw = ser.readline()
            except Exception as exc:
                if stop.is_set():
                    break
                logger.error("Serial read failed: %s", exc)
                self._port_lost(ser, exc)
                break
            if raw:
                try:
                    self._handle_line(ser, raw.decode("utf-8", errors="replace").strip())
                except Exception:
                    logger.exception("Failed to handle serial line %r", raw)
            self._check_deadline()

    def _port_lost(self, ser: Any, exc: Exception) -> None:
        """Reader thread: the port failed. A sender in flight handles the
        reconnect; otherwise report the disconnect from the event loop."""
        with self._state_lock:
            pending, self._pending = self._pending, None
        if pending is not None:
            pending.loop.call_soon_threadsafe(_settle, pending.future, None, _PortLost(str(exc)))
        elif self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._handle_disconnect, ser)
            except RuntimeError:
                pass

    def _finish(self, pending: _Pending, result: str | None = None, exc: BaseException | None = None) -> None:
        with self._state_lock:
            if self._pending is not pending:
                return
            self._pending = None
        pending.loop.call_soon_threadsafe(_settle, pending.future, result, exc)

    def _check_deadline(self) -> None:
        pending = self._pending
        if pending is not None and time.monotonic() >= pending.deadline:
            self._finish(pending, exc=SerialTimeout(pending.command, pending.timeout_s))

    def _handle_line(self, ser: Any, line: str) -> None:
        if not line:
            return
        pending = self._pending
        lowered = line.lower()

        if lowered.startswith("echo:busy"):
            # The printer is still working on the command; keep waiting.
            self._log("received", line)
            if pending is not None:
                pending.deadline = time.monotonic() + pending.timeout_s
            return

        block_line = parse_block_line(line)
        if block_line is not None:
            # The lab firmware's temperature block: part of M105's reply,
            # never of another command's (it also comes unasked)
            self._block_readings(self._block.feed(*block_line))
            if pending is not None and pending.wants_temperatures:
                pending.lines.append(line)
            return
        self._block_readings(self._block.end())

        temperatures = parse_temperatures(line)
        if temperatures is not None and self._temperature_protocol == "marlin":
            self._emit(TemperatureEvent.model_validate({"temperatures": temperatures}))
            autoreport_seen, loop = self._autoreport_seen, self._loop
            if (pending is None or not pending.wants_temperatures) and autoreport_seen and loop:
                loop.call_soon_threadsafe(autoreport_seen.set)

        resend = _RESEND.match(line)
        if resend:
            self._log("received", line)
            if pending is not None and pending.number is not None:
                pending.resend_from = int(resend.group(1))
            return

        if lowered.startswith("ok"):
            if temperatures is None:
                self._log("received", line)
            if self._is_emergency_ok(pending):
                return
            position_seen = pending is not None and any(parse_m114(r, self._axes.all) for r in pending.lines)
            if pending is not None and pending.sync and not position_seen:
                return  # the late reply to a poll that was given up on
            if temperatures is not None and pending is not None and not pending.wants_temperatures:
                # Only M105 is acked with "ok T:...": the late reply to a
                # poll that was given up on, not this command's
                return
            if pending is not None:
                self._on_ok(ser, pending, line)
            return

        if temperatures is not None:
            if pending is not None and pending.wants_temperatures:
                pending.lines.append(line)
            return

        self._log("received", line)
        if pending is None or line.startswith("//"):
            return  # unsolicited, or a host action message
        if lowered.startswith("error"):
            if any(marker in lowered for marker in _RESEND_ERRORS):
                return  # a "Resend:" follows
            pending.lines.append(line)
            self._finish(pending, "\n".join(pending.lines))
            return
        pending.lines.append(line)

    def _block_readings(self, readings: Readings | None) -> None:
        """A complete block from the lab firmware: a temperature report,
        if the printer is set up to speak that protocol."""
        if readings is not None and self._temperature_protocol == "printess":
            self._emit(TemperatureEvent.model_validate({"temperatures": readings}))

    def _is_emergency_ok(self, pending: _Pending | None) -> bool:
        """Whether an "ok" is the ack of an emergency line, not a reply to
        `pending`: nothing was in flight when it went out, or what was has
        had its own "ok" already. (Marlin acks in order, so a command sent
        after the emergency line gets its "ok" after it.)"""
        with self._state_lock:
            if self._emergency_oks:
                in_flight = self._emergency_oks[0]
                if in_flight is None or in_flight is not pending:
                    self._emergency_oks.popleft()
                    return True
        return False

    def _on_ok(self, ser: Any, pending: _Pending, line: str) -> None:
        if pending.resend_from is not None:
            wanted, pending.resend_from = pending.resend_from, None
            if pending.number is not None and wanted == pending.number + 1:
                # The printer already has this line (e.g. it was sent twice).
                self._finish(pending, "\n".join([*pending.lines, line]))
                return
            with self._state_lock:
                lines = [(n, wire) for n, wire in self._history if n >= wanted]
            if not lines or lines[0][0] != wanted:
                self._finish(
                    pending,
                    exc=ResendUnavailable(
                        f"The printer asked to resend line {wanted}, which is no longer available"
                    ),
                )
                return
            pending.resend_queue = deque(lines)

        if pending.resend_queue:
            number, wire = pending.resend_queue.popleft()
            self._log("sent", wire.split(" ", 1)[1].rsplit("*", 1)[0], number)
            pending.deadline = time.monotonic() + pending.timeout_s
            try:
                self._write(ser, wire)
            except (serial.SerialException, OSError) as exc:
                self._finish(pending, exc=_PortLost(str(exc)))
            return

        self._finish(pending, "\n".join([*pending.lines, line]))

    # --- temperature ---------------------------------------------------------------

    def set_temperature_enabled(self, enabled: bool) -> None:
        """Turn the temperature monitor on or off, at once, connected or not.

        Turning it off while the printer auto-reports sends M155 S0, so the
        reports stop too.
        """
        if enabled == self._temperature_enabled:
            return
        self._temperature_enabled = enabled
        if enabled:
            if self.is_connected:
                self._start_monitor()
            else:
                self._set_monitor("idle")
            return
        reporting = self._monitor_state in ("starting", "autoreport")
        self._stop_monitor()
        self._set_monitor("off")
        if reporting and self.is_connected:
            task = asyncio.create_task(self._stop_autoreport())
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    @property
    def temperature_protocol(self) -> TemperatureProtocol:
        return self._temperature_protocol

    def set_temperature_protocol(self, protocol: TemperatureProtocol) -> None:
        """Read temperature reports the way `protocol` sends them, at once;
        a running monitor starts again (the lab firmware is polled)."""
        if protocol == self._temperature_protocol:
            return
        self._temperature_protocol = protocol
        if self._temperature_enabled and self.is_connected:
            self._start_monitor()

    def retry_temperature(self) -> None:
        """Start the monitor again after polling paused (or at any time it's on)."""
        if self._temperature_enabled and self.is_connected:
            self._start_monitor()

    async def test_sensors(self) -> str | None:
        """Send one M105 and return its reply, or None if none came within
        POLL_DEADLINE_S. Works whether or not the monitor is on."""
        try:
            return await self.send("M105", timeout_s=POLL_DEADLINE_S)
        except SerialTimeout:
            return None

    def _start_monitor(self) -> None:
        self._stop_monitor()
        self._monitor = asyncio.create_task(self._monitor_temperature())

    def _stop_monitor(self) -> None:
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None

    def _set_monitor(self, state: TemperatureMonitor) -> None:
        if state == self._monitor_state:
            return
        self._monitor_state = state
        if self._on_monitor is not None:
            self._on_monitor()

    async def _stop_autoreport(self) -> None:
        try:
            await self._poll("M155 S0", skip_if_busy=False)
        except SerialError as exc:
            logger.info("Couldn't turn temperature auto-reports off: %s", exc)

    async def _poll(self, command: str, *, skip_if_busy: bool) -> str:
        """Send a monitor command: POLL_DEADLINE_S to answer, and it gives
        way to a command that arrives meanwhile (raising _PollSkipped). With
        `skip_if_busy`, it isn't sent at all while another command is queued.

        Shielded: cancelling the monitor (setting turned off) lets a command
        already in flight finish, so its "ok" isn't taken for the next one's.
        """
        task = asyncio.ensure_future(self._poll_exchange(command, skip_if_busy))
        # Retrieved here, so a shielded task left behind doesn't log its error
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return await asyncio.shield(task)

    async def _poll_exchange(self, command: str, skip_if_busy: bool) -> str:
        if skip_if_busy and self._send_lock.locked():
            raise _PollSkipped("Another command is queued")
        async with self._send_lock:
            if not self.is_connected:
                raise SerialError("Not connected")
            return await self._exchange(
                command, False, command != "M105", POLL_DEADLINE_S, poll=True, skip_if_busy=skip_if_busy
            )

    async def _monitor_temperature(self) -> None:
        """Ask for temperature auto-reports; poll with M105 if they don't come."""
        self._autoreport_seen = asyncio.Event()
        try:
            if self._temperature_protocol == "printess":
                await self._poll_temperatures()
                return
            self._set_monitor("starting")
            try:
                await self._poll(f"M155 S{AUTOREPORT_INTERVAL_S}", skip_if_busy=False)
            except (SerialTimeout, _PollSkipped) as exc:
                logger.info("M155 got no reply (%s); waiting for reports anyway", exc)
            try:
                await asyncio.wait_for(self._autoreport_seen.wait(), AUTOREPORT_WAIT_S)
                self._set_monitor("autoreport")
                return
            except asyncio.TimeoutError:
                logger.info("No temperature auto-report; polling with M105")
            await self._poll_temperatures()
        except SerialError as exc:
            logger.info("Temperature monitoring stopped: %s", exc)

    async def _poll_temperatures(self) -> None:
        """Poll with M105 between other commands, until POLL_FAILURES_TO_PAUSE
        polls in a row get no usable reply."""
        self._set_monitor("polling")
        failures = 0
        while True:
            await asyncio.sleep(TEMPERATURE_POLL_S)
            try:
                reply: str | None = await self._poll("M105", skip_if_busy=True)
            except _PollSkipped:
                continue
            except SerialTimeout:
                reply = None
            if reply is not None and reply_temperatures(reply, self._temperature_protocol):
                failures = 0
                continue
            failures += 1
            logger.warning("M105 temperature poll got no usable reply: %r", reply)
            if failures >= POLL_FAILURES_TO_PAUSE:
                logger.warning("The printer doesn't report temperatures; temperature polling paused")
                self._set_monitor("paused")
                return


def _open_port(port: str, baud_rate: int) -> serial.Serial:
    """Open `port` with DTR and RTS asserted.

    The printer's STM32 board (native USB CDC) doesn't send anything until
    the host asserts DTR, so a port opened with DTR cleared never answers.
    Native-USB boards don't reset on DTR, so asserting it keeps the position
    and the G92 zero. (An Arduino-style board with auto-reset would reset
    here; calibration is reset after every (re)connect regardless.) Setting
    dtr/rts on the unopened Serial makes pyserial apply them as part of open().
    """
    from backend import virtual_printer

    if port == virtual_printer.VIRTUAL_PORT and virtual_printer.enabled():
        return virtual_printer.open_virtual()  # type: ignore[return-value]
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud_rate
    ser.timeout = SERIAL_TIMEOUT_S
    ser.dtr = True
    ser.rts = True
    ser.open()
    return ser


def _virtual_ports() -> list[dict[str, Any]]:
    """The virtual printer, in dev mode (OCTARIS_VIRTUAL_PRINTER=1)."""
    from backend import virtual_printer

    if not virtual_printer.enabled():
        return []
    return [
        {
            "device": virtual_printer.VIRTUAL_PORT,
            "description": virtual_printer.VIRTUAL_PORT_DESCRIPTION,
            "label": "Virtual printer",
            "likely_printer": True,
            "group": "printer",
        }
    ]


def _hardware_ports() -> list[dict[str, Any]]:
    return describe_ports(serial.tools.list_ports.comports(), platform.system())


def board_label(vid: int | None, description: str) -> str | None:
    """The printer board or USB serial chip a port belongs to ("Duet"), by
    its USB vendor ID or, without one, by its description; None if unknown."""
    if vid is not None:
        return PRINTER_BOARDS.get(vid)
    lowered = description.lower()
    return next((label for word, label in PRINTER_BOARD_WORDS if word in lowered), None)


def describe_ports(ports: Iterable[Any], system: str) -> list[dict[str, Any]]:
    """Every port pyserial lists (`ports`, its ListPortInfo), none hidden,
    each with a label and a group, sorted by group:

    "printer": a known printer board or USB serial chip (PRINTER_BOARDS),
        by USB vendor ID or by description; `likely_printer` is true;
    "usb": another USB serial port;
    "other": the rest (Bluetooth, the computer's own and virtual ports),
        which the client shows greyed but still lets you pick.

    Nothing is opened or probed. On macOS a tty.* port whose cu.* twin is
    listed is left out: the same device, and the cu.* one is the one to
    open (it doesn't wait for carrier detect).
    """
    ports = list(ports)
    if system == "Darwin":
        devices = {p.device for p in ports}
        ports = [
            p
            for p in ports
            if not (p.device.startswith("/dev/tty.") and p.device.replace("tty.", "cu.", 1) in devices)
        ]
    groups = {"printer": 0, "usb": 1, "other": 2}
    described = []
    for p in ports:
        description = p.description if p.description and p.description != "n/a" else ""
        text = f"{p.device} {description} {p.hwid or ''}".lower()
        board = None if "bluetooth" in text else board_label(p.vid, description)
        if board is not None:
            group, label = "printer", board
        elif "bluetooth" not in text and (
            p.vid is not None or any(w in p.device.lower() for w in USB_DEVICE_WORDS)
        ):
            group, label = "usb", description or "USB serial port"
        else:
            group, label = "other", description or "Serial port"
        described.append(
            {
                "device": p.device,
                "description": description,
                "label": label,
                "likely_printer": group == "printer",
                "group": group,
            }
        )
    # Stable: within a group, in the order pyserial lists them
    return sorted(described, key=lambda port: groups[port["group"]])


def firmware_name(reply: str) -> str | None:
    """ "Marlin 2.1.2.4" from the reply to M115; None without a FIRMWARE_NAME."""
    match = _FIRMWARE_NAME.search(reply)
    if match is None or not match.group(1):
        return None
    name = match.group(1).strip()
    version = _FIRMWARE_VERSION.search(reply)
    if version is not None and version.group(1) not in name:
        name = f"{name} {version.group(1)}"
    return name
