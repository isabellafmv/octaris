"""The printer as the app sees it: connection, calibration, the loaded print
and the print itself. Routers translate HTTP to calls on PrinterSession and
its exceptions back to HTTP (see main.py for the status codes)."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError

from backend.checkpoint import moved, parse_m114, travel_moves
from backend.config import Config
from backend.gcode_processor import (
    TRAVEL_FEED,
    Command,
    GcodeValidationError,
    MachineState,
    ProcessedGcode,
    as_uploaded,
    check_as_uploaded,
    is_relative_program,
    mirror_to_nozzles,
    moved_axes,
    parse,
    parse_words,
    process_gcode,
    render,
    scale_flow,
    simulate_states,
    step,
    validate,
)
from backend.history import PrintHistory
from backend.limits import (
    BedLimitError,
    Copy,
    LimitError,
    check_jog,
    check_move_to,
    check_path,
    check_plunger_travel,
    copies_of,
    plunger_step,
    plunger_travel_needed,
    start_state,
)
from backend.printer import (
    CUSTOM_PROFILE_ID,
    DEFAULT_PROFILE,
    MAX_NOZZLES,
    BedFields,
    NozzleFields,
    NozzleSpec,
    PrinterProfile,
    custom_profile,
)
from backend.program_store import ProgramStore, SavedProgram
from backend.queue_worker import InvalidTransition, PrintStatus, QueueWorker
from backend.schemas import (
    CalibrationEvent,
    ChannelUse,
    Event,
    ExtrusionRateEvent,
    HeaterMode,
    LoadedProgram,
    NozzleCalibration,
    PrinterEvent,
    PrinterProfileEvent,
    PrinterProfilesEvent,
    SensorTestResponse,
    Settings,
    SettingsEvent,
    Snapshot,
    StatusEvent,
    StepsPerMmEvent,
    StepsPerMmMismatch,
    StepsPerMmReport,
    UvResponse,
    WarningEvent,
)
from backend.serial_manager import SerialError, SerialManager, firmware_name, reply_temperatures
from backend.settings import SettingsStore
from backend.slicer import PrintSettings, slice_model
from backend.steps_per_mm import READ_COMMAND, Mismatch, describe, mismatches, parse_steps_per_mm
from backend.temperature import TargetError, TemperatureStore
from backend.uv_light import UV_AUTO_OFF, UvLight

logger = logging.getLogger(__name__)

# Where uploaded models are written for the slicer
DATA_DIR = Path(tempfile.gettempdir()) / "octaris"

# Sends one line and returns the printer's reply: SerialManager.send, or
# the send a reopen handler gets (see SerialManager.set_on_reopen)
Send = Callable[[str], Awaitable[str]]

# The longest jog, in mm either way (the jog panel's custom step)
MAX_JOG_MM = 200.0
# The feed rates a jog or Go to Origin may use, in mm/min
MIN_JOG_FEED = 1.0
MAX_JOG_FEED = 3000.0
# How long to wait for the reply to M115 on connect (Marlin answers at once)
FIRMWARE_TIMEOUT_S = 3.0
# How long a shutdown waits for the UV light's M355 S0 (behind a print line, say)
SHUTDOWN_UV_TIMEOUT_S = 5.0


def zero_axes(nozzle: NozzleSpec) -> frozenset[str]:
    """The axes a nozzle's zero sets: X/Y (the start point, set at the first
    selected nozzle) and the nozzle's own height motor. A nozzle is
    calibrated once all of them are zeroed."""
    return frozenset(("X", "Y", nozzle.height_axis))


def offset_unmeasured(profile: PrinterProfile) -> str:
    offsets = ", ".join(
        f"{n.name.lower()} {n.offset_x:g} mm in X" + (f", {n.offset_y:g} mm in Y" if n.offset_y else "")
        for n in profile.nozzles[1:]
    )
    first, second = profile.nozzles[0].name.lower(), profile.nozzles[-1].name.lower()
    measure = (
        f"Prints with several nozzles are disabled: the {profile.name}'s nozzle offsets "
        f"({offsets}) are placeholders that haven't been measured. Zero at the {first} "
        f"nozzle, jog until the {second} nozzle is over the same point, and read the X "
        f"distance."
    )
    if profile.id == CUSTOM_PROFILE_ID:
        return f'{measure} Enter it as that syringe\'s offset X on Setup, tick "Offsets measured", and save.'
    return (
        f'{measure} Set that nozzle\'s offset_x under "profiles" → "{profile.id}" in '
        f'config.json, set "nozzle_offset_measured": true there, and restart.'
    )


TEMPERATURE_OFF = "Temperature control is off — enable it in Setup"
# A lab firmware channel heating one of the printer profile's syringes:
# the temperature_channels setting's "syringe:<nozzle id>"
SYRINGE_USE = "syringe:"


def syringe_label(nozzle: NozzleSpec) -> str:
    """What a channel heating `nozzle` is called: "Left syringe", "Syringe 2"."""
    return nozzle.name if "syringe" in nozzle.name.lower() else f"{nozzle.name} syringe"


def channel_label(use: ChannelUse, profile: PrinterProfile) -> str | None:
    """What a channel used for `use` is called, or None if `profile` has no
    such syringe (or `use` means nothing)."""
    if use == "bed":
        return "Bed"
    if use.startswith(SYRINGE_USE):
        nozzle_id = use[len(SYRINGE_USE) :]
        nozzle = next((n for n in profile.nozzles if n.id == nozzle_id), None)
        return syringe_label(nozzle) if nozzle is not None else None
    return None


def profile_errors(exc: ValidationError) -> str:
    """A profile's validation errors in words, one per line: "Syringe 2:
    ..." for a nozzle's own."""
    messages = []
    for error in exc.errors():
        message = error["msg"].removeprefix("Value error, ")
        loc = error["loc"]
        if len(loc) >= 2 and loc[0] == "nozzles" and isinstance(loc[1], int):
            field = f" {loc[2]}" if len(loc) > 2 else ""
            message = f"Syringe {loc[1] + 1}{field}: {message}"
        elif len(loc) >= 2 and loc[0] == "bed":
            message = f"Bed {str(loc[1]).upper()}: {message}"
        elif loc == ("steps_per_mm",):
            message = f"Steps per mm: {message}"
        messages.append(message)
    return "\n".join(messages)


class NotReady(Exception):
    """The request needs something that isn't there yet (a connection,
    calibration, a loaded file) or has invalid input."""


class Conflict(Exception):
    """The request isn't allowed in the printer's current state."""


class StaleProgram(Exception):
    """An edit was made to a program that is no longer the loaded one."""


class GcodeEditError(Exception):
    """An edited program failed a check. `line` is the 1-based line it
    failed on, if the problem is on one line; `code` "bed_limits" if it
    leaves the bed (which ignore_bed_limits overrides)."""

    def __init__(self, message: str, line: int | None = None, code: str | None = None):
        super().__init__(message)
        self.line = line
        self.code = code


@dataclass
class LoadedPrint:
    gcode: ProcessedGcode
    filename: str = "unknown"
    # The ids of the nozzles it prints with, left to right
    nozzles: tuple[str, ...] = ()
    source: Literal["stl", "gcode"] | None = None
    # The upload settings it was made with, recorded in the print history
    settings: PrintSettings = field(default_factory=lambda: PrintSettings())
    # Changed in the G-code editor since it was loaded
    edited: bool = False
    # Sent exactly as uploaded ("Needs changes" off), so an edit gets the
    # upload's check_as_uploaded instead of the processed print's validation
    as_uploaded: bool = False
    # Loaded in an earlier run of the backend (see ProgramStore)
    restored: bool = False
    # Loaded with "Print anyway" although it leaves the bed: its print
    # start skips the bed check too. Never restored after a restart.
    bed_limits_ignored: bool = False


class PrinterSession:
    def __init__(
        self,
        config: Config,
        serial: SerialManager,
        worker: QueueWorker,
        history: PrintHistory,
        publish: Callable[[dict[str, Any]], None],
        temperature: TemperatureStore,
        settings: SettingsStore,
        programs: ProgramStore | None = None,
    ):
        self.config = config
        self.settings = settings
        # The Custom profile edited in the app, once saved (settings.json)
        self._custom = self._load_custom()
        # The printer: its nozzles, bed limits and build volume. The one
        # last chosen in the app, or config.json's printer_profile.
        self.profile = self.profiles.get(settings.printer.selected or "") or self.profiles[config.profile.id]
        # The printer's steps/mm as last read back (None: not connected, or
        # not read since)
        self.steps_report: StepsPerMmReport | None = None
        self.serial = serial
        self.worker = worker
        self.history = history
        self.temperature = temperature
        self._bus_publish = publish
        # The Printess 2.0's UV light (M355), followed from every M355 sent
        self.uv = UvLight(self._send_uv, self._publish, settings.current.uv_brightness)
        serial.set_on_command(self.uv.observe)
        self.uv.configure(self.profile, settings.current.uv_light)
        # Keeps the print-end UV off task referenced until it's done
        self._background: set[asyncio.Task] = set()
        self.loaded: LoadedPrint | None = None
        # The axes zeroed with G92 since the printer was last (re)connected
        self.zeroed: set[str] = set()
        # The nozzles the last zero was set for, while no print is loaded
        self._calibration_nozzles: tuple[str, ...] = (self.profile.nozzles[0].id,)
        # Counts loads and edits, for program_id. The prefix tells this run's
        # ids from those of an earlier run of the backend.
        self._loads = 0
        self._run_id = secrets.token_hex(4)
        # The connected printer's firmware, from M115 ("Marlin 2.1.2.4")
        self.firmware: str | None = None
        # The loaded program, kept across restarts
        self.programs = programs or ProgramStore()
        # Why the program loaded last time wasn't restored, until another loads
        self.restore_error: str | None = None
        serial.set_axes(self.profile.axes)
        worker.set_axes(self.profile.axes)
        # A port the serial manager reopens by itself gets the steps/mm too,
        # before the command that reopened it
        serial.set_on_reopen(self._apply_steps_per_mm)
        self._check_channel_uses()
        self._restore_program()

    def _with_saved_option(self, profile: PrinterProfile) -> PrinterProfile:
        saved = self.settings.printer.use_printer_steps.get(profile.id)
        if saved is None or saved == profile.use_printer_steps:
            return profile
        return profile.model_copy(update={"use_printer_steps": saved})

    def _load_custom(self) -> PrinterProfile | None:
        saved = self.settings.printer.custom
        if saved is None:
            return None
        try:
            # Never with a UV light, whatever settings.json says (see custom_profile)
            return PrinterProfile.model_validate(
                {**saved, "id": CUSTOM_PROFILE_ID, "uv_light_available": False}
            )
        except ValidationError as exc:
            logger.error("The Custom printer profile in settings.json isn't valid, ignored: %s", exc)
            return None

    def _publish(self, event: Event) -> None:
        self._bus_publish(event.dump())

    @property
    def selected_nozzles(self) -> tuple[str, ...]:
        """The nozzles the loaded print uses or, with none loaded, the last
        calibration was for: ids, left to right."""
        return (self.loaded and self.loaded.nozzles) or self._calibration_nozzles

    def select_nozzles(self, nozzle_ids: Sequence[str] | None) -> tuple[str, ...]:
        """`nozzle_ids` checked against the profile and put left to right
        (None or empty: the profile's first nozzle). Raises NotReady for an
        unknown or repeated id."""
        try:
            return tuple(n.id for n in self.profile.select(nozzle_ids or self.profile.nozzle_ids[:1]))
        except ValueError as exc:
            raise NotReady(str(exc)) from exc

    def nozzles_calibrated(self) -> NozzleCalibration:
        return {n.id: zero_axes(n) <= self.zeroed for n in self.profile.nozzles}

    def calibrated_for(self, nozzle_ids: Sequence[str]) -> bool:
        """Every nozzle in `nozzle_ids` is zeroed (several: one step each)."""
        return all(zero_axes(n) <= self.zeroed for n in self.profile.select(nozzle_ids))

    @property
    def calibrated(self) -> bool:
        return self.calibrated_for(self.selected_nozzles)

    def snapshot(self) -> Snapshot:
        """Current connection/print state, for GET /status and the ws snapshot."""
        worker = self.worker
        return Snapshot(
            printer_connected=self.serial.is_connected,
            port=self.serial.port,
            print_status=worker.status.value,
            lines_sent=worker.lines_sent,
            lines_total=worker.lines_total,
            calibrated=self.calibrated,
            calibrated_nozzles=self.nozzles_calibrated(),
            flow_rate=worker.flow_rate,
            resumable=worker.resumable,
            stop_reason=worker.stop_reason,
            time_estimate_s=self.loaded.gcode.time_estimate_s if self.loaded else None,
            settings=self.settings.current,
            printer=self.profile,
            nozzles=list(self.selected_nozzles),
            firmware=self.firmware if self.serial.is_connected else None,
            steps_per_mm=self.steps_report,
            uv=self.uv.state(),
        )

    # --- printer profile --------------------------------------------------------

    @property
    def profiles(self) -> dict[str, PrinterProfile]:
        """Every profile: config.json's (the built-in ones and any it adds)
        and the Custom one, once saved."""
        # config.json's, with "Use the printer's own steps/mm" as changed in the app
        profiles = {pid: self._with_saved_option(p) for pid, p in self.config.profiles.items()}
        if self._custom is not None:
            profiles[CUSTOM_PROFILE_ID] = self._custom
        return profiles

    async def select_profile(self, profile_id: str) -> PrinterProfile:
        """Switch to another printer profile, kept across restarts (in
        settings.json). The calibration, any resume checkpoint and the
        loaded print are dropped: they were made for the old profile's
        nozzles.

        Raises NotReady for an unknown id and Conflict during a print."""
        profiles = self.profiles
        profile = profiles.get(profile_id)
        if profile is None:
            raise NotReady(f"Unknown printer profile {profile_id!r} (there are {', '.join(profiles)})")
        self._refuse_during_print()
        if profile == self.profile:
            return profile
        try:
            self.settings.save_printer(self.settings.printer.model_copy(update={"selected": profile.id}))
        except OSError:
            # It's still selected, until the backend restarts
            logger.exception("Couldn't save the selected printer profile")
        await self._use_profile(profile)
        return profile

    async def save_custom_profile(
        self,
        nozzles: Sequence[NozzleFields],
        nozzle_offset_measured: bool = False,
        base: str | None = None,
        bed: BedFields | None = None,
        steps_per_mm: float | None = None,
        use_printer_steps: bool | None = None,
    ) -> PrinterProfile:
        """Save the Custom profile with these nozzles (left to right), bed
        limits and steps/mm (one value for every axis) and select it, kept
        across restarts; a connected printer is sent the new M92 (unless
        it uses the printer's own steps/mm). Its build volume (and its bed,
        steps/mm and use_printer_steps, where they are None)
        are `base`'s (a profile id: the one being edited, copied into
        Custom) or, without one, the Custom profile's so far (or the
        selected one's).
        As when switching profile, the calibration, any resume checkpoint
        and the loaded print are dropped.

        Raises NotReady for an invalid profile (every problem, one per
        line), Conflict during a print and OSError if it can't be saved."""
        profiles = self.profiles
        if base is not None and base not in profiles:
            raise NotReady(f"Unknown printer profile {base!r} (there are {', '.join(profiles)})")
        if not nozzles:
            raise NotReady("A printer needs at least one syringe")
        if len(nozzles) > MAX_NOZZLES:
            raise NotReady(f"A printer can have at most {MAX_NOZZLES} syringes")
        source = profiles[base] if base is not None else self._custom or self.profile
        try:
            profile = custom_profile(
                source, nozzles, nozzle_offset_measured, bed, steps_per_mm, use_printer_steps
            )
        except ValidationError as exc:
            raise NotReady(profile_errors(exc)) from exc
        self._refuse_during_print()
        update = {"selected": CUSTOM_PROFILE_ID, "custom": profile.model_dump()}
        self.settings.save_printer(self.settings.printer.model_copy(update=update))
        self._custom = profile
        await self._use_profile(profile)
        self._publish_profiles()
        return profile

    async def reset_custom_profile(self) -> PrinterProfile:
        """Delete the Custom profile and select the Printess 1.0 (as
        config.json has it). Raises Conflict during a print and OSError if
        settings.json can't be written."""
        self._refuse_during_print()
        printess = self._with_saved_option(self.config.profiles[DEFAULT_PROFILE])
        self.settings.save_printer(
            self.settings.printer.model_copy(update={"selected": DEFAULT_PROFILE, "custom": None})
        )
        self._custom = None
        if self.profile.id != printess.id:
            await self._use_profile(printess)
        self._publish_profiles()
        return printess

    async def _use_profile(self, profile: PrinterProfile) -> None:
        """Make `profile` the printer's: its axes are tracked, calibration
        and checkpoint are reset and the loaded print is unloaded, and a
        connected printer is sent its steps/mm, for its axes (unless it
        uses the printer's own), and they are read back."""
        self.profile = profile
        self._calibration_nozzles = (profile.nozzles[0].id,)
        self.worker.invalidate_checkpoint("The printer profile was changed")
        self.worker.set_axes(profile.axes)
        self.serial.set_axes(profile.axes)
        if self.loaded is not None:
            self.loaded = None
            self.programs.clear()
            self._publish(StatusEvent(value="idle"))
        self.reset_calibration()
        self._publish(PrinterProfileEvent(printer=profile))
        self._check_channel_uses()
        if self.serial.is_connected:
            await self._apply_steps_per_mm()
        elif self.steps_report is not None:
            # Read for another profile
            self._set_steps_report(None)
        await self._apply_uv()

    async def set_use_printer_steps(self, profile_id: str, enabled: bool) -> PrinterProfile:
        """Turn "Use the printer's own steps/mm" on or off for a profile,
        kept across restarts (settings.json; the Custom profile's in the
        profile itself). For the selected profile, a connected printer is
        sent its M92 (turned off) or only read back (turned on), with a
        warning if its values differ. Raises NotReady for an unknown id and
        Conflict during a print."""
        profile = self.profiles.get(profile_id)
        if profile is None:
            raise NotReady(f"Unknown printer profile {profile_id!r} (there are {', '.join(self.profiles)})")
        self._refuse_during_print()
        updated = profile.model_copy(update={"use_printer_steps": enabled})
        printer = self.settings.printer
        if profile_id == CUSTOM_PROFILE_ID:
            self.settings.save_printer(printer.model_copy(update={"custom": updated.model_dump()}))
            self._custom = updated
        else:
            saved = dict(printer.use_printer_steps)
            # Only a change from the profile's default is kept, so the
            # default (PRINTESS_2_USES_PRINTER_STEPS) applies otherwise
            if enabled == self.config.profiles[profile_id].use_printer_steps:
                saved.pop(profile_id, None)
            else:
                saved[profile_id] = enabled
            self.settings.save_printer(printer.model_copy(update={"use_printer_steps": saved}))
        if self.profile.id == profile_id:
            self.profile = updated
            self._publish(PrinterProfileEvent(printer=updated))
        self._publish_profiles()
        if self.profile.id == profile_id and self.serial.is_connected:
            await self._apply_steps_per_mm()
        return updated

    # --- lab firmware heater channels -----------------------------------------------

    def _check_channel_uses(self) -> None:
        """Name the lab firmware's channels after what they heat (the
        temperature_channels setting). A channel assigned to a syringe this
        profile doesn't have falls back to not used, saved, with a warning."""
        uses = self.settings.current.temperature_channels
        kept = {key: use for key, use in uses.items() if channel_label(use, self.profile) is not None}
        if kept != uses:
            dropped = ", ".join(sorted(key for key in uses if key not in kept))
            message = (
                f"Temperature channel {dropped} was assigned to a syringe the {self.profile.name} "
                "doesn't have, and is now not used. Assign it again in Setup."
            )
            settings = self.settings.current.model_copy(update={"temperature_channels": kept})
            try:
                self.settings.save(settings)
            except OSError:
                logger.exception("Couldn't save the temperature channels")
                self.settings.current = settings
            logger.warning(message)
            self._publish(WarningEvent(message=message))
            self._publish(SettingsEvent(**settings.model_dump()))
        self._apply_channel_uses()

    def _apply_channel_uses(self) -> None:
        uses = self.settings.current.temperature_channels
        self.temperature.set_channel_uses(
            {key: (use, label) for key, use in uses.items() if (label := channel_label(use, self.profile))}
        )

    def _checked_channel_uses(self, uses: dict[str, ChannelUse]) -> dict[str, ChannelUse]:
        """A new temperature_channels setting, checked against the configured
        channels and the profile's syringes; "unused" (or "") entries are
        dropped. Raises NotReady for an unknown channel or use."""
        channels = [c.sensor for c in self.config.temperature.channels]
        result = {}
        for key, use in uses.items():
            if key not in channels:
                raise NotReady(f"Unknown temperature channel {key!r} (there are {', '.join(channels)})")
            if use in ("", "unused"):
                continue
            if channel_label(use, self.profile) is None:
                syringes = ", ".join(SYRINGE_USE + n.id for n in self.profile.nozzles)
                raise NotReady(
                    f"{key} can't be used for {use!r}: choose unused, bed or a syringe ({syringes})"
                )
            result[key] = use
        return result

    def _publish_profiles(self) -> None:
        self._publish(PrinterProfilesEvent(selected=self.profile.id, profiles=list(self.profiles.values())))

    # --- steps/mm ---------------------------------------------------------------

    async def _apply_steps_per_mm(self, send: Send | None = None) -> None:
        """On every (re)connect and change of profile: M92 for X, Y and every
        axis of the profile (EEPROM is disabled on the board, so Marlin
        keeps an M92 only until it is powered off), unless the profile uses
        the printer's own steps/mm; then read them back. A failure is
        warned about rather than raised: the printer is still usable."""
        send = send or self.serial.send
        profile = self.profile
        if not profile.use_printer_steps:
            for command in profile.steps_per_mm_commands:
                try:
                    reply = await send(command)
                except SerialError as exc:
                    self._warn(f"Couldn't set the steps/mm on the printer ({command}): {exc}")
                    break
                if any(line.lower().startswith("error") for line in reply.splitlines()):
                    self._warn(f"The printer refused the steps/mm ({command}): {reply}")
        await self._read_steps_per_mm(send)

    async def read_steps_per_mm(self) -> StepsPerMmReport:
        """Read the printer's steps/mm back now (Refresh on Setup) and
        compare them with the profile's, warning on a mismatch."""
        if self.worker.status == PrintStatus.PRINTING:
            raise Conflict("Pause the print first")
        self._require_connection()
        return await self._read_steps_per_mm()

    async def _read_steps_per_mm(self, send: Send | None = None) -> StepsPerMmReport:
        send = send or self.serial.send
        try:
            reply = await send(READ_COMMAND)
        except SerialError as exc:
            logger.warning("Couldn't read the steps/mm back: %s", exc)
            report = self._steps_report(None, f"Couldn't read the steps/mm from the printer: {exc}")
        else:
            report = self._report_from_reply(reply)
        self._set_steps_report(report)
        return report

    def _report_from_reply(self, reply: str) -> StepsPerMmReport:
        reported = parse_steps_per_mm(reply)
        if reported is None:
            logger.info("The printer didn't report its steps/mm: %r", reply)
            return self._steps_report(None, "The printer didn't report its steps/mm (no M92 in its reply)")
        return self._steps_report(reported)

    def _steps_report(self, reported: dict[str, float] | None, error: str | None = None) -> StepsPerMmReport:
        profile = self.profile
        expected = profile.expected_steps_per_mm
        found = mismatches(expected, reported) if reported is not None else []
        return StepsPerMmReport(
            profile=profile.id,
            use_printer_steps=profile.use_printer_steps,
            expected=expected,
            reported=reported,
            mismatches=[
                StepsPerMmMismatch(axis=m.axis, reported=m.reported, expected=m.expected) for m in found
            ],
            read_at=datetime.now(timezone.utc).isoformat(),
            error=error,
        )

    def _set_steps_report(self, report: StepsPerMmReport | None) -> None:
        """Keep and publish `report`, warning (in the app and the log) if
        the printer's values differ from the profile's."""
        self.steps_report = report
        self._publish(StepsPerMmEvent(report=report))
        if report is not None and report.mismatches:
            self._warn(steps_mismatch_message(self.profile, report))

    def _warn(self, message: str) -> None:
        logger.warning(message)
        self._publish(WarningEvent(message=message))

    # --- connection -----------------------------------------------------------

    def _refuse_during_print(self) -> None:
        # (Re)opening or closing the port can reset the board mid-print.
        if self.worker.print_active:
            raise Conflict("Stop the print first")

    async def connect(self, port: str) -> None:
        """Open `port`, read the firmware's name (M115) and remember the port
        for next time (settings.json). Raises SerialError if it can't be
        opened."""
        self._refuse_during_print()
        await self.serial.connect(port, self.config.baud_rate)
        self.worker.invalidate_checkpoint("The printer was reconnected")
        self.firmware = await self._read_firmware()
        self._remember_port(port)
        # on_event() resets the calibration
        self._publish(PrinterEvent(connected=True, port=port, firmware=self.firmware))
        await self._apply_steps_per_mm()
        if self.uv.available:
            await self.uv.read_back()

    async def _read_firmware(self) -> str | None:
        """The firmware's name and version from its reply to M115, so a
        wrong port is obvious; None if it doesn't answer or say."""
        try:
            reply = await self.serial.send("M115", timeout_s=FIRMWARE_TIMEOUT_S)
        except SerialError:
            logger.info("No reply to M115: firmware unknown")
            return None
        name = firmware_name(reply)
        logger.info("Firmware: %s", name or "unknown")
        return name

    def _remember_port(self, port: str) -> None:
        """Save `port` as the one to preselect next time (settings.json)."""
        if self.settings.current.last_port == port:
            return
        try:
            self.settings.save(self.settings.current.model_copy(update={"last_port": port}))
        except OSError:
            logger.exception("Couldn't save the last port")

    async def disconnect(self) -> None:
        """Turn the UV light off (see uv_light.UV_AUTO_OFF), then close the
        port. Raises Conflict during a print."""
        self._refuse_during_print()
        if self.serial.is_connected:
            await self.uv.auto_off("disconnect")
        await self.serial.disconnect()
        self.worker.invalidate_checkpoint("The printer disconnected")
        self._publish(PrinterEvent(connected=False, port=None))

    async def shutdown(self) -> None:
        """The backend is shutting down: turn the UV light off (see
        uv_light.UV_AUTO_OFF), during a print too, then close the port."""
        if self.serial.is_connected:
            try:
                await asyncio.wait_for(self.uv.auto_off("shutdown"), SHUTDOWN_UV_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning("Couldn't turn the UV light off before shutting down: no reply")
        await self.serial.disconnect()

    def on_event(self, event: dict[str, Any]) -> None:
        """Reacts to the printer connecting or disconnecting, however it
        happened: by connect()/disconnect(), or by the serial manager
        losing or reopening the port by itself; and to a print's end."""
        if event["type"] == "print_end":
            self._on_print_end(event["reason"])
            return
        if event["type"] != "printer":
            return
        if not event["connected"]:
            self.uv.disconnected()
            self.firmware = None
            # Stops a running print for good (the board may reset on reconnect).
            self.worker.connection_lost()
            if self.steps_report is not None:
                self._set_steps_report(None)
        # Opening or losing the port may reset the board, losing the G92 zero.
        self.reset_calibration()

    def _on_print_end(self, reason: str) -> None:
        """A print finished normally: the UV light goes off only if
        "print_end" is in UV_AUTO_OFF (it isn't, as shipped)."""
        if reason != "completed" or "print_end" not in UV_AUTO_OFF or not self.uv.available:
            return
        if not self.serial.is_connected:
            return
        task = asyncio.get_running_loop().create_task(self.uv.auto_off("print_end"))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def can_reconnect(self) -> bool:
        # Never reconnect automatically during a print; see on_event().
        # A line the worker queued before the connection dropped must not
        # reopen the port either, hence `sending`.
        return not (self.worker.print_active or self.worker.sending)

    def list_ports(self) -> list[dict[str, Any]]:
        """Every serial port, known printer boards first; see
        serial_manager.describe_ports."""
        return self.serial.list_ports()

    def _require_connection(self) -> None:
        if not self.serial.is_connected:
            raise NotReady("Printer not connected")

    # --- calibration ------------------------------------------------------------

    async def calibrate(self, nozzle: str | None = None, nozzles: Sequence[str] | None = None) -> str:
        """Zero one of the selected nozzles where it is; returns the G92 sent.

        X/Y are set at the first (leftmost) selected nozzle, over the
        print's start point. Each nozzle's height is zeroed with that nozzle
        lowered onto the bed:
          the first selected nozzle:  G92 X0 Y0 <height>0 <plunger>0
          each further one:           G92 <height>0 <plunger>0, after the
                                      first has set the start point.
        On the Printess 1.0: ["left"] G92 X0 Y0 Z0 B0; ["right"] G92 X0 Y0
        A0 C0; ["left", "right"] G92 X0 Y0 Z0 B0, then G92 A0 C0.
        `nozzles` defaults to the loaded print's (or the last calibration's),
        and `nozzle` to their first.
        """
        if self.worker.status == PrintStatus.PRINTING:
            raise Conflict("Pause the print first")
        if self.worker.status == PrintStatus.PAUSED:
            raise Conflict("Can't re-zero during a print")
        self._require_connection()

        ids = self.select_nozzles(nozzles) if nozzles is not None else self.selected_nozzles
        selected = self.profile.select(ids)
        spec = next((n for n in selected if n.id == (nozzle or ids[0])), None)
        if spec is None:
            raise NotReady(f"Nozzle {nozzle!r} isn't selected (selected: {', '.join(ids)})")
        axes = ["X", "Y"] if spec is selected[0] else []
        axes += [spec.height_axis, spec.plunger_axis]
        command = "G92 " + " ".join(f"{axis}0" for axis in axes)

        self.worker.invalidate_checkpoint("The printer was re-zeroed")
        await self.serial.send(command)
        self.zeroed.update(axes)
        self._calibration_nozzles = ids
        self._publish_calibration()
        return command

    def reset_calibration(self) -> None:
        """Mark calibration as invalid (e.g. after a disconnect or power cycle)."""
        self.zeroed.clear()
        self._publish_calibration()

    def _publish_calibration(self) -> None:
        value: Literal["calibrated", "uncalibrated"] = "calibrated" if self.calibrated else "uncalibrated"
        self._publish(CalibrationEvent(value=value, nozzles=self.nozzles_calibrated()))

    # --- manual control -----------------------------------------------------------

    async def jog(self, axis: str, distance: float, feed_rate: float) -> str:
        """Move one axis by `distance`; returns the axis, upper-cased.
        Raises LimitError if the move would leave the bed."""
        [moved] = await self.jog_axes([axis], distance, feed_rate)
        return moved

    async def jog_axes(self, axes: Sequence[str], distance: float, feed_rate: float) -> list[str]:
        """Move each of `axes` (the profile's) by `distance`, together, in one
        G1 block (several height axes, say: `G1 Z1 A1 F300`, or plungers:
        `G1 U-1 V-1 F300`) at `feed_rate` (mm/min); returns the axes,
        upper-cased. Raises NotReady for a distance over MAX_JOG_MM or a
        feed rate outside MIN_JOG_FEED..MAX_JOG_FEED. Each axis is checked
        against the bed limits before anything moves: raises LimitError if
        one would leave the bed."""
        axes = [axis.strip().upper() for axis in axes]
        if not axes:
            raise NotReady("No axis to jog")
        if len(set(axes)) != len(axes):
            raise NotReady(f"An axis is given twice: {', '.join(axes)}")
        if abs(distance) > MAX_JOG_MM:
            raise NotReady(f"A jog moves at most {MAX_JOG_MM:g} mm (not {abs(distance):g} mm)")
        check_feed("Jog", feed_rate)
        plungers = [n.plunger_axis for n in self.profile.nozzles]
        for axis in axes:
            if axis not in ("X", "Y", *self._height_axes(), *plungers):
                raise NotReady(f"Invalid axis: {axis}")
        if self.worker.status == PrintStatus.PRINTING:
            raise Conflict("Pause the print first")
        self._require_connection()
        for axis in axes:
            await self._check_jog_limits(axis, distance)

        moved_plungers = [axis for axis in axes if axis in plungers]
        if moved_plungers:
            self.worker.invalidate_checkpoint(f"The {', '.join(moved_plungers)} plunger was jogged")
        self.worker.manual_command()
        # Leave the printer in the mode it was in, except that it never goes
        # back to G90 while a print is loaded: every print runs in G91, and
        # a G90 slipped in before its next line would make that absolute.
        restore = [] if self.serial.relative or self.loaded is not None else ["G90"]
        move = " ".join(f"{axis}{distance}" for axis in axes)
        await self.serial.send_lines(["G91", f"G1 {move} F{feed_rate}", *restore])
        return axes

    def _height_axes(self, nozzle_ids: Sequence[str] | None = None) -> list[str]:
        """The height axes of `nozzle_ids` (default: every nozzle), left to right."""
        nozzles = self.profile.nozzles if nozzle_ids is None else self.profile.select(nozzle_ids)
        return [n.height_axis for n in nozzles]

    async def _check_jog_limits(self, axis: str, distance: float) -> None:
        """Only once that axis is zeroed: before the G92 zero the bed's
        position is unknown, and the nozzle has to be jogged freely to find
        it. Every nozzle's height has the bed's z limits; with several
        nozzles selected, X/Y are checked for each one's place."""
        if axis not in ("X", "Y", *self._height_axes()) or axis not in self.zeroed:
            return
        current = self.serial.position.get(axis)
        if current is None:
            await self.serial.send("M114")  # the reply updates serial.position
            current = self.serial.position.get(axis)
        if current is None:
            raise SerialError(f"Couldn't read the printer's {axis} position to check the bed limits")
        check_jog(self.profile.bed, self._height_axes(), axis, current, distance, self._copies())

    def _copies(self, nozzle_ids: Sequence[str] | None = None) -> tuple[Copy, ...]:
        """The copies of the print `nozzle_ids` (default: the selected
        nozzles) make, for the bed checks: see limits.copies_of."""
        return copies_of(self.profile.select(nozzle_ids or self.selected_nozzles))

    async def go_to_origin(
        self, lower: bool = False, xy_feed: float = TRAVEL_FEED, z_feed: float = TRAVEL_FEED
    ) -> list[str]:
        """Travel to X0 Y0 at the current height, at `xy_feed`, and, with
        `lower`, then lower the height axes of the selected nozzles to 0 —
        onto the bed — at `z_feed` (mm/min). Returns the lines sent, as one
        sequence.

        Raises Conflict while printing, NotReady for a feed rate outside
        MIN_JOG_FEED..MAX_JOG_FEED or if `lower` and those height axes
        aren't zeroed (their 0 would be wherever the printer powered up),
        and LimitError if the origin is off the bed.
        """
        check_feed("XY feed", xy_feed)
        check_feed("Z feed", z_feed)
        if self.worker.status == PrintStatus.PRINTING:
            raise Conflict("Pause the print first")
        self._require_connection()
        heights = self._height_axes(self.selected_nozzles)
        if lower and not set(heights) <= self.zeroed:
            raise NotReady("Zero the nozzle height first: lowering to an unset zero could crash the nozzle")
        # As for jogs, the bed limits only apply once an axis is zeroed, and
        # X/Y are checked for every selected nozzle's place
        copies = self._copies()
        for axis in ["X", "Y", *(heights if lower else [])]:
            if axis in self.zeroed:
                check_move_to(self.profile.bed, heights, axis, 0.0, copies)

        self.worker.manual_command()
        lines = ["G90", f"G1 X0 Y0 F{xy_feed:g}"]
        if lower:
            lines.append("G1 " + " ".join(f"{axis}0" for axis in heights) + f" F{z_feed:g}")
        # Back to the mode the printer was in; G91 while a print is loaded,
        # as every print runs relative (see jog)
        if self.serial.relative or self.loaded is not None:
            lines.append("G91")
        await self.serial.send_lines(lines)
        return lines

    async def send_gcode(self, line: str) -> str:
        """Send one raw line and return the printer's reply."""
        if self.worker.status == PrintStatus.PRINTING:
            raise Conflict("Pause the print first")
        self._require_connection()
        line = line.strip()
        if not line:
            raise NotReady("Empty G-code line")
        if self.worker.status == PrintStatus.PAUSED and line.upper().startswith("G92"):
            raise Conflict("Can't re-zero during a print")

        reason = _invalidates_checkpoint(line, self.profile.axes.plungers)
        if reason:
            self.worker.invalidate_checkpoint(reason)
        self.worker.manual_command()
        reply = await self.serial.send(line)
        words = parse_words(line)
        if words and words[0] == ("M", 92):
            # The console's own M92: check what the printer uses now
            if len(words) > 1:
                await self._read_steps_per_mm()
            else:
                self._set_steps_report(self._report_from_reply(reply))
        return reply

    async def set_temperature_target(
        self, sensor: str, target: float, direction: HeaterMode | None = None
    ) -> str:
        """Set a heater's target (0: off); returns the command sent.

        Allowed while printing, unlike other manual commands: it moves
        nothing, and M104/M140/M141 return at once (M109/M190, which wait
        for the temperature, are never sent). It goes out between two print
        lines. With the lab firmware (printess) it is M104 I<n> T<°C> H|C,
        heating or cooling as `direction` says, or as the channel's reading
        does without one, and M104 I<n> D for off.
        """
        try:
            plan = self.temperature.plan_target(sensor, target, direction)
        except TargetError as exc:
            raise NotReady(str(exc)) from exc
        self._require_connection()
        await self.serial.send(plan.command)
        return plan.command

    async def test_sensors(self) -> SensorTestResponse:
        """Send one M105 (whether or not temperature control is on) and
        return its raw reply, None if none came, with the sensors it lists."""
        self._require_connection()
        reply = await self.serial.test_sensors()
        found = reply_temperatures(reply or "", self.temperature.config.protocol)
        return SensorTestResponse(reply=reply, sensors=self.temperature.test_readings(found))

    # --- UV light -----------------------------------------------------------------

    async def _send_uv(self, command: str, timeout_s: float) -> str:
        return await self.serial.send(command, timeout_s=timeout_s)

    async def set_uv(self, on: bool, brightness: float | None = None) -> UvResponse:
        """Turn the UV light on (M355 S1 P<pwm>, at `brightness` percent or
        the last one) or off (M355 S0). A brightness given is remembered
        (the uv_brightness setting), also with off, which sends no P.

        Allowed while printing, like a temperature target: M355 moves
        nothing, and goes out between two print lines. Raises NotReady
        unless the profile has a UV light with "Has UV light" ticked, the
        firmware has M355 and the printer is connected."""
        refusal = self.uv.refusal()
        if refusal is not None:
            raise NotReady(refusal)
        self._require_connection()
        command = await self.uv.set(on, brightness)
        if self.uv.brightness != self.settings.current.uv_brightness:
            settings = self.settings.current.model_copy(update={"uv_brightness": self.uv.brightness})
            try:
                self.settings.save(settings)
            except OSError:
                logger.exception("Couldn't save the UV light's brightness")
                self.settings.current = settings
            self._publish(SettingsEvent(**settings.model_dump()))
        return UvResponse(**self.uv.state().model_dump(), command=command)

    async def _apply_uv(self) -> None:
        """Follow a change of profile or of "Has UV light": a UV light that
        becomes available is read back (M355); one whose controls go away
        while it is on is turned off first, as nothing could turn it off
        later."""
        was_on = self.uv.available and self.uv.on is not False and self.uv.supported is not False
        if not self.uv.configure(self.profile, self.settings.current.uv_light):
            return
        if not self.serial.is_connected:
            return
        if self.uv.available:
            await self.uv.read_back()
        elif was_on:
            try:
                await self.uv.set(False)
            except SerialError as exc:
                self._warn(f"Couldn't turn the UV light off: {exc}")

    def _checked_uv_light(self, uv_light: dict[str, bool]) -> dict[str, bool]:
        """A new uv_light setting: only profiles with a UV light may have it
        ticked; unticked entries are dropped. Raises NotReady otherwise."""
        result = {}
        for profile_id, enabled in uv_light.items():
            if not enabled:
                continue
            profile = self.profiles.get(profile_id)
            if profile is None or not profile.uv_light_available:
                name = profile.name if profile is not None else repr(profile_id)
                raise NotReady(f"The {name} can't have a UV light: only the Printess 2.0 can")
            result[profile_id] = True
        return result

    def retry_temperature(self) -> None:
        """Start temperature monitoring again after polling paused."""
        if not self.settings.current.temperature_sensors:
            raise NotReady(TEMPERATURE_OFF)
        self._require_connection()
        self.serial.retry_temperature()

    # --- settings -----------------------------------------------------------------

    async def update_settings(self, changes: Settings) -> Settings:
        """Save the settings given in `changes` (the others stay as they
        are) and apply them at once (no reconnect needed). Ticking "Has UV
        light" (uv_light) for the selected profile reads the light back
        (M355); unticking it turns a light that is on off.

        Raises NotReady for uv_light ticked for a profile without a UV
        light, Conflict for a change of heater protocol while a print waits
        for its temperatures, and OSError if they can't be saved."""
        old = self.settings.current
        settings = old.model_copy(update={name: getattr(changes, name) for name in changes.model_fields_set})
        if "temperature_channels" in changes.model_fields_set:
            settings.temperature_channels = self._checked_channel_uses(changes.temperature_channels)
        if "uv_light" in changes.model_fields_set:
            settings.uv_light = self._checked_uv_light(changes.uv_light)
        protocol = settings.temperature_protocol or self.config.temperature.protocol
        protocol_changed = protocol != self.temperature.config.protocol
        if protocol_changed and self.worker.waiting_for_temperature:
            raise Conflict("Stop the print first: it is waiting for its temperatures")
        self.settings.save(settings)
        if settings.temperature_sensors != old.temperature_sensors:
            self.serial.set_temperature_enabled(settings.temperature_sensors)
            self.temperature.enabled_changed()
        if protocol_changed:
            self.serial.set_temperature_protocol(protocol)
            self.temperature.protocol_changed(protocol)
        if settings.temperature_channels != old.temperature_channels:
            self._apply_channel_uses()
        self._publish(SettingsEvent(**settings.model_dump()))
        if settings.uv_brightness != old.uv_brightness:
            self.uv.remember(settings.uv_brightness)
        await self._apply_uv()
        return settings

    def serial_log(self, limit: int) -> list[dict[str, Any]]:
        entries = self.serial.log_buffer
        return entries[-limit:] if limit > 0 else entries

    def print_history(self, limit: int) -> list[dict[str, Any]]:
        return self.history.list(limit)

    def set_flow_rate(self, rate: int) -> None:
        if rate < 50 or rate > 150:
            raise NotReady("Rate must be between 50 and 150")
        self.worker.set_flow_rate(rate)
        # No-op unless a print session is active
        self.history.log_extrusion(rate, self.worker.lines_sent)
        self._publish(ExtrusionRateEvent(value=rate))

    # --- loading a print --------------------------------------------------------

    async def load_model(
        self,
        filename: str,
        content: bytes,
        nozzles: Sequence[str] | None,
        settings: PrintSettings,
        ignore_bed_limits: bool = False,
    ) -> ProcessedGcode:
        """Slice an STL model for the `nozzles` (ids) and load the result.

        Raises NotReady for an unknown nozzle, SlicingError or
        GcodeValidationError if slicing fails, and BedLimitError if the
        model can't fit on the bed with these nozzles (before slicing) or a
        nozzle's copy of the print would leave it, unless
        `ignore_bed_limits` ("Print anyway").
        """
        ids = self.select_nozzles(nozzles)
        selected = self.profile.select(ids)
        axes = self.profile.axes
        self._publish(StatusEvent(value="slicing"))
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        model_path = DATA_DIR / filename
        model_path.write_bytes(content)
        try:
            gcode = await slice_model(
                model_path,
                selected,
                **settings,
                max_feed=self.config.max_feed_mm_min,
                build_volume=self.profile.build_volume,
                axes=axes,
                # The footprint check before slicing is a bed check too
                bed=None if ignore_bed_limits else self.profile.bed,
            )
            start = start_state(gcode.start_position, axes.all)
            ignored = _check_bed(
                lambda: check_path(
                    self.profile.bed, gcode.lines, start, gcode.height_axes, copies_of(selected)
                ),
                ignore_bed_limits,
                filename,
            )
        except Exception:
            self._publish(StatusEvent(value="idle"))
            raise
        self._load(LoadedPrint(gcode, filename, ids, "stl", settings, bed_limits_ignored=ignored))
        return gcode

    def load_gcode(
        self,
        filename: str,
        raw: str,
        nozzles: Sequence[str] | None,
        needs_changes: bool = True,
        ignore_bed_limits: bool = False,
    ) -> ProcessedGcode:
        """Load an uploaded G-code file for the `nozzles` (ids): post-processed
        if it `needs_changes`, otherwise exactly as uploaded, with warnings
        for what may print differently than intended.

        Raises NotReady for an unknown nozzle, GcodeValidationError if it
        can't be printed (converted, a file with tool changes (T0/T1) is
        refused; sent as uploaded, it gets a warning) and BedLimitError if
        it leaves the bed, unless `ignore_bed_limits` ("Print anyway").
        """
        ids = self.select_nozzles(nozzles)
        selected = self.profile.select(ids)
        axes = self.profile.axes
        max_feed = self.config.max_feed_mm_min
        cmds = parse(raw.splitlines())
        # A file kept as it is (as uploaded, or a relative lab file) and
        # written for one nozzle prints from every selected nozzle
        kept = not needs_changes or is_relative_program(cmds)
        notes: list[str] = []
        if len(selected) > 1 and kept:
            cmds, note = mirror_to_nozzles(cmds, selected)
            if note:
                raw = "\n".join(render(cmds))
                notes.append(note)
        if needs_changes:
            gcode = process_gcode(raw, selected, max_feed=max_feed, axes=axes)
            gcode.warnings[:0] = notes
        else:
            gcode = as_uploaded(raw, axes, warnings=[*notes, *check_as_uploaded(cmds, axes, max_feed)])
        # A converted print is checked from the zero point it starts at; a
        # lab file starts wherever the head is, so only at print start.
        start = start_state(gcode.start_position, axes.all)
        ignored = _check_bed(
            lambda: check_path(self.profile.bed, gcode.lines, start, gcode.height_axes, copies_of(selected)),
            ignore_bed_limits,
            filename,
        )
        self._load(
            LoadedPrint(
                gcode, filename, ids, "gcode", as_uploaded=not needs_changes, bed_limits_ignored=ignored
            )
        )
        return gcode

    def _load(self, loaded: LoadedPrint, reason: str = "A new file was loaded") -> None:
        """Make `loaded` the loaded program, and keep it for the next start."""
        self.worker.invalidate_checkpoint(reason)
        self.loaded = loaded
        self._loads += 1
        self.restore_error = None
        self.programs.save(
            SavedProgram.of(
                loaded.gcode,
                filename=loaded.filename,
                source=loaded.source,
                settings=dict(loaded.settings),
                nozzles=loaded.nozzles,
                profile=self.profile.id,
                edited=loaded.edited,
                as_uploaded=loaded.as_uploaded,
            )
        )
        self._publish(StatusEvent(value="ready"))

    def unload(self) -> None:
        """Unload the loaded program ("Clear") and forget it for the next
        start. Raises Conflict during a print."""
        self._refuse_during_print()
        self.worker.invalidate_checkpoint("The loaded program was cleared")
        was_loaded = self.loaded is not None
        self.loaded = None
        self.restore_error = None
        self.programs.clear()
        if was_loaded:
            self._publish(StatusEvent(value="idle"))

    def _restore_program(self) -> None:
        """Load the program loaded when the backend last stopped, unless it
        doesn't fit the printer profile (then restore_error says why). Not
        the calibration or a resume checkpoint: zero has to be set again."""
        saved = self.programs.load()
        if saved is None:
            return
        problem = self._restore_problem(saved)
        if problem is not None:
            self.restore_error = (
                f"{saved.filename}, loaded when Octaris was last closed, wasn't loaded again: "
                f"{problem} Load the file again."
            )
            logger.warning("%s", self.restore_error)
            self.programs.clear()
            return
        settings = cast(
            PrintSettings, {key: saved.settings.get(key) for key in PrintSettings.__annotations__}
        )
        self.loaded = LoadedPrint(
            saved.gcode(self.profile.axes.all),
            saved.filename,
            self.select_nozzles(saved.nozzles),
            saved.source,
            settings if saved.source == "stl" else PrintSettings(),
            edited=saved.edited,
            as_uploaded=saved.as_uploaded,
            restored=True,
        )
        self._loads += 1
        logger.info("Restored the program loaded last time: %s", saved.filename)

    def _restore_problem(self, saved: SavedProgram) -> str | None:
        """Why a saved program can't be loaded with the printer profile now
        selected, or None if it can."""
        profile = self.profile
        known = {n.id for n in profile.nozzles}
        unknown = [nozzle for nozzle in saved.nozzles if nozzle not in known]
        if unknown or not saved.nozzles or len(set(saved.nozzles)) != len(saved.nozzles):
            has = ", ".join(n.id for n in profile.nozzles)
            return (
                f"it prints with the syringes {', '.join(saved.nozzles) or '(none)'}, and the "
                f"{profile.name} has {has}."
            )
        missing = sorted({*saved.extrusion_axes, *saved.height_axes} - set(profile.axes.all))
        if missing:
            return f"it moves the axes {', '.join(missing)}, which the {profile.name} doesn't have."
        return None

    def program_info(self) -> LoadedProgram | None:
        """The loaded program, for GET /gcode/program; None if none is."""
        loaded, program_id = self.loaded, self.program_id
        if loaded is None or program_id is None:
            return None
        gcode = loaded.gcode
        return LoadedProgram(
            status="ready",
            filename=loaded.filename,
            lines_total=len(gcode.lines),
            time_estimate_s=gcode.time_estimate_s,
            feed_log_entries=len(gcode.feed_log),
            preview_lines=gcode.lines[:40],
            edited=loaded.edited,
            warnings=gcode.warnings,
            bed_limits_ignored=loaded.bed_limits_ignored,
            program_id=program_id,
            nozzles=list(loaded.nozzles),
            source=loaded.source,
            needs_changes=None if loaded.source != "gcode" else not loaded.as_uploaded,
            restored=loaded.restored,
        )

    @property
    def program_id(self) -> str | None:
        """Identifies the loaded program's content: changes on every load
        and edit. None while nothing is loaded."""
        return f"{self._run_id}-{self._loads}" if self.loaded else None

    # --- editing the loaded print -------------------------------------------------

    async def replace_loaded_lines(
        self, text: str, program_id: str | None = None, ignore_bed_limits: bool = False
    ) -> ProcessedGcode:
        """Replace the loaded print's lines with `text`, an edited copy of
        them (as GET /gcode/loaded sends them, one line per line).

        The edit gets the checks a loaded print gets (validation, or for a
        file sent as uploaded check_as_uploaded with its warnings recomputed;
        the bed limits from the print's start point) and the syringe travel
        check (start_print repeats it with the flow override). The print
        keeps its filename, nozzles and start point, and is marked edited.

        Raises Conflict while a print is printing or paused, NotReady if
        nothing is loaded, StaleProgram if `program_id` is given and isn't
        the loaded program's, and GcodeEditError if the edit fails a check
        (with code "bed_limits" if it leaves the bed, which
        `ignore_bed_limits` overrides).
        """
        loaded = self._editable(program_id)
        # Half a million lines take a few seconds to check: off the event loop
        gcode, ignored = await asyncio.to_thread(
            self._check_edit, loaded, split_lines(text), ignore_bed_limits
        )
        if self._editable(program_id) is not loaded:
            raise StaleProgram("Another file was loaded while the edit was checked")
        edited = replace(loaded, gcode=gcode, edited=True, restored=False, bed_limits_ignored=ignored)
        self._load(edited, "The loaded program was edited")
        return gcode

    def _editable(self, program_id: str | None) -> LoadedPrint:
        if self.worker.print_active:
            raise Conflict("Stop the print before editing its G-code")
        if self.loaded is None:
            raise NotReady("No print loaded")
        if program_id is not None and program_id != self.program_id:
            raise StaleProgram("The loaded program has changed since the editor opened it")
        return self.loaded

    def _check_edit(
        self, loaded: LoadedPrint, lines: list[str], ignore_bed_limits: bool = False
    ) -> tuple[ProcessedGcode, bool]:
        """The edited program, and whether it leaves the bed (allowed with
        `ignore_bed_limits`). Raises GcodeEditError if a check fails."""
        old = loaded.gcode
        cmds = parse(lines)
        axes = self.profile.axes
        max_feed = self.config.max_feed_mm_min
        warnings: list[str] = []
        if loaded.as_uploaded:
            # Held to the upload's check: only an empty file or one without
            # moves fails, the rest is warned about
            try:
                warnings = check_as_uploaded(cmds, axes, max_feed)
            except GcodeValidationError as exc:
                raise GcodeEditError(str(exc)) from exc
        else:
            try:
                validate(cmds, max_feed)
            except GcodeValidationError as exc:
                raise GcodeEditError(str(exc), _line_in(str(exc)) or _first_command_line(cmds)) from exc

        # From where the print was planned to start: its zero point, or for
        # a file kept as uploaded, unknown
        planned = old.state_before[0] if old.state_before else MachineState.unknown(axes.all)
        before, after = simulate_states(lines, planned)
        gcode = replace(old, lines=lines, state_before=before, state_after=after, warnings=warnings)
        if old.start_position is None:
            # As process_gcode derives them for a lab file
            gcode.extrusion_axes, gcode.height_axes = moved_axes(cmds, axes)

        start = start_state(gcode.start_position, axes.all)
        ignored = False
        try:
            check_path(self.profile.bed, lines, start, gcode.height_axes, self._copies(loaded.nozzles))
        except BedLimitError as exc:
            if not ignore_bed_limits:
                raise GcodeEditError(str(exc), exc.line, exc.code) from exc
            logger.warning("Bed limits ignored (Print anyway) for the edit of %s: %s", loaded.filename, exc)
            ignored = True

        # Each plunger counts from where it is, a full syringe
        full = {**(gcode.start_position or {}), **dict.fromkeys(axes.plungers, 0.0)}
        plungers = start_state(full, axes.all)
        travel_mm = self.config.syringe_travel_mm
        try:
            check_plunger_travel(plunger_travel_needed(lines, plungers, axes.plungers), travel_mm, axes)
        except LimitError as exc:
            line = _plunger_overrun_line(lines, plungers, travel_mm, axes.plungers)
            raise GcodeEditError(str(exc), line) from exc
        return gcode, ignored

    # --- printing ---------------------------------------------------------------

    async def start_print(
        self, wait_for_temperature: bool = False, from_origin: bool = False, ignore_bed_limits: bool = False
    ) -> int:
        """Start the loaded print; returns its line count. Raises
        BedLimitError if it would leave the bed, unless `ignore_bed_limits`
        ("Print anyway", for this print only; a program loaded that way
        skips it too), and LimitError if it would run a syringe empty. With
        `wait_for_temperature`, its first line waits until every sensor
        with a target has held it (see QueueWorker.start). With
        `from_origin` (Restart), a file sent as uploaded also starts from
        the zero point: the nozzle lifts, travels to X0 Y0 and lowers to
        height 0 first, as a converted print always does."""
        worker = self.worker
        loaded = self.loaded
        if loaded is None:
            raise NotReady("No G-code loaded. Upload an STL first.")
        if worker.print_active:
            raise Conflict("A print is already running")
        if wait_for_temperature and not self.settings.current.temperature_sensors:
            raise NotReady("Can't wait for temperatures: temperature control is off — enable it in Setup")
        await worker.wait_until_sent()
        self._require_connection()
        ids = loaded.nozzles or self._calibration_nozzles
        selected = self.profile.select(ids)
        if not self.calibrated_for(ids):
            missing = [n.name.lower() for n in selected if not zero_axes(n) <= self.zeroed]
            steps = "with /calibration/zero" if len(missing) == 1 else f"{len(missing)} steps"
            raise NotReady(
                f"Printer not calibrated: zero the {' and '.join(missing)} nozzle ({steps}) first. "
                f"Jog it to the start point, lower it onto the bed, and zero it."
            )
        if len(selected) > 1 and not self.profile.nozzle_offset_measured:
            raise NotReady(offset_unmeasured(self.profile))

        # The printer's actual position, so relative moves can be checked too.
        # Also seeds the worker's as-sent tracker (see QueueWorker.start).
        axes = self.profile.axes
        reply = await self.serial.send("M114")
        position = parse_m114(reply, axes.all)
        if position is None:
            raise SerialError(f"Couldn't read the printer's position (M114 replied {reply!r})")

        # A converted print's moves are relative to its zero point: if the
        # head isn't there, it travels back first.
        gcode = loaded.gcode
        # The height motors lifted on a resume: the print's, or (for a
        # program that doesn't say) the first selected nozzle's
        heights = gcode.height_axes or (selected[0].height_axis,)
        target = gcode.start_position
        if target is None and from_origin:
            origin_axes = ["X", "Y", *heights]
            unzeroed = [axis for axis in origin_axes if axis not in self.zeroed]
            if unzeroed:
                raise NotReady(
                    f"Can't return to the zero point: {', '.join(unzeroed)} not zeroed. "
                    "Zero the nozzle first."
                )
            target = dict.fromkeys(origin_axes, 0.0)
        # Each selected nozzle's copy of the path is checked, from where
        # the printer actually is
        copies = copies_of(selected)
        bed = self.profile.bed
        ignore = ignore_bed_limits or loaded.bed_limits_ignored
        ignored = False
        travel: list[str] = []
        if target is not None:
            if moved(position, target):
                travel = travel_moves(position, target)
                start = start_state(position, axes.all)
                ignored |= _check_bed(
                    lambda: check_path(bed, travel, start, heights, copies), ignore, loaded.filename
                )
            position = {**position, **target}

        # Checked before load_gcode, which would drop a resumable checkpoint.
        start = start_state(position, axes.all)
        ignored |= _check_bed(
            lambda: check_path(bed, gcode.lines, start, heights, copies), ignore, loaded.filename
        )
        # As it will be sent: the flow override scales every plunger's values.
        lines = [scale_flow(line, worker.flow_rate / 100.0, axes.plungers) for line in gcode.lines]
        needed = plunger_travel_needed(lines, start_state(position, axes.all), axes.plungers)
        check_plunger_travel(needed, self.config.syringe_travel_mm, axes)

        # The checks above were of `loaded`: an edit may have replaced it since
        if self.loaded is not loaded:
            raise Conflict("The loaded program changed while the print was starting")
        # Raises InvalidTransition if another start got in while M114 was read.
        worker.load_gcode(
            gcode.lines,
            time_estimate_s=gcode.time_estimate_s,
            state_before=gcode.state_before or None,
            state_after=gcode.state_after or None,
            extrusion_axes=gcode.extrusion_axes,
            height_axes=heights,
            pressurize_mm=gcode.pressurize_mm,
        )
        if travel:
            await self.serial.send_lines(travel)
        self.history.start(
            filename=loaded.filename,
            syringe_config=",".join(ids),
            total_lines=worker.lines_total,
            source=loaded.source,
            settings=loaded.settings,
            edited=loaded.edited,
            bed_limits_ignored=ignored or loaded.bed_limits_ignored,
        )
        worker.start(start_position=position, wait_for_temperature=wait_for_temperature)
        return worker.lines_total

    async def stop(self) -> tuple[bool, str | None]:
        """Stop any print (M410), then turn the UV light off (see
        uv_light.UV_AUTO_OFF); returns whether it can be resumed, and if
        not, why."""
        await self.worker.estop()
        if self.serial.is_connected:
            await self.uv.auto_off("stop")
        return self.worker.resumable, self.worker.stop_reason

    def pause(self) -> None:
        try:
            self.worker.pause()
        except InvalidTransition as exc:
            raise Conflict("No running print to pause") from exc

    async def resume(self) -> None:
        """Continue a paused print, or a stopped one from its checkpoint.
        Raises NotResumable if the stop can't be resumed."""
        if self.worker.status == PrintStatus.PAUSED:
            self.worker.resume()
            return
        if self.worker.status != PrintStatus.STOPPED:
            raise Conflict("No paused or stopped print to resume")
        self.history.resuming()
        try:
            await self.worker.resume_from_stop()
        except BaseException:
            self.history.resume_failed()
            raise


def _check_bed(check: Callable[[], None], ignore: bool, filename: str) -> bool:
    """Run a bed limit check (one raising BedLimitError). With `ignore`
    ("Print anyway") a failure is logged instead; returns whether it was."""
    try:
        check()
    except BedLimitError as exc:
        if not ignore:
            raise
        logger.warning("Bed limits ignored (Print anyway) for %s: %s", filename, exc)
        return True
    return False


def steps_mismatch_message(profile: PrinterProfile, report: StepsPerMmReport) -> str:
    """ "Steps/mm on the printer don't match the profile: U 800 (expected
    3200). ..." and what to do about it."""
    found = describe([Mismatch(m.axis, m.reported, m.expected) for m in report.mismatches])
    message = f"Steps/mm on the printer don't match the profile: {found}."
    if profile.use_printer_steps:
        return (
            f"{message} The {profile.name} uses the printer's own steps/mm, so Octaris doesn't send "
            "M92: power-cycle the printer to get its built-in values back, or turn off "
            '"Use the printer\'s own steps/mm" in Edit setup.'
        )
    return (
        f"{message} Octaris sent the {profile.name}'s steps/mm (M92), but the printer reports other "
        "values: check them before printing."
    )


def check_feed(what: str, feed_rate: float) -> None:
    """Raises NotReady for a jog or Go to Origin feed rate out of range."""
    if not MIN_JOG_FEED <= feed_rate <= MAX_JOG_FEED:
        raise NotReady(
            f"{what} must be between {MIN_JOG_FEED:g} and {MAX_JOG_FEED:g} mm/min (not {feed_rate:g})"
        )


def split_lines(text: str) -> list[str]:
    """Split as the editor counts lines (str.splitlines also splits on form
    feeds and other separators, which would shift the line numbers)."""
    return re.split(r"\r\n|\r|\n", text)


# How validate names the line ("Line 12: ...")
_LINE_NUMBER = re.compile(r"\b[Ll]ine (\d+)\b")


def _line_in(message: str) -> int | None:
    match = _LINE_NUMBER.search(message)
    return int(match.group(1)) if match else None


def _first_command_line(cmds: list[Command]) -> int | None:
    return next((i for i, cmd in enumerate(cmds, start=1) if cmd.code), None)


def _plunger_overrun_line(
    lines: list[str], start: MachineState, available_mm: float, plungers: Sequence[str]
) -> int | None:
    """The first line that pushes one of `plungers` past `available_mm`."""
    state = start
    displacement = dict.fromkeys(plungers, 0.0)
    for number, line in enumerate(lines, start=1):
        after = step(state, line)
        for axis, delta in plunger_step(state, after, line, plungers).items():
            displacement[axis] += delta
            if -displacement[axis] > available_mm:
                return number
        state = after
    return None


def _invalidates_checkpoint(line: str, plungers: Sequence[str]) -> str | None:
    """Why a manual line would make an e-stop checkpoint unusable, if it
    does. `plungers`: the profile's."""
    words = parse_words(line)
    if not words or words[0][0] != "G":
        return None
    if words[0][1] == 92:
        return "G92 changed the coordinate system"
    if words[0][1] in (0, 1) and any(letter in plungers for letter, _ in words[1:]):
        return "A plunger was moved manually"
    return None
