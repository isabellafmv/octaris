"""Every WebSocket event and REST response, as Pydantic models.

The client's TypeScript types are generated from the OpenAPI schema, which
includes the event models too (see backend/openapi.py and the client's
`gen:types` script).
"""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.printer import BedFields, NozzleFields, PrinterProfile

# The worker's print status, plus the upload states the client also shows
PrintStatus = Literal["idle", "slicing", "ready", "printing", "paused", "stopped", "completed"]
# "estop" only appears in history recorded before /print/estop merged into /print/stop
EndReason = Literal["completed", "stopped", "estop", "error"]
# "off": temperature control is off in the settings (the printer has no
# sensors). "waiting": connected, no temperature report yet. "no_sensors":
# connected, and none came in the time one should have.
TemperatureState = Literal["off", "disconnected", "waiting", "no_sensors", "ok"]
# How the backend gets temperature reports. "off": temperature control is off.
# "idle": on, not connected. "starting": M155 sent, waiting for the first
# auto-report. "autoreport": the printer reports by itself. "polling": M105
# every couple of seconds. "paused": M105 got no usable reply twice in a row;
# polling stopped until a retry.
TemperatureMonitor = Literal["off", "idle", "starting", "autoreport", "polling", "paused"]
HeaterStatus = Literal["heating", "cooling", "at_target", "off"]
# How the printer's heaters are addressed (the temperature_protocol setting,
# or config.json's temperature.protocol until one is chosen in the app)
TemperatureProtocol = Literal["marlin", "printess"]
# printess: the way a channel is moving, from the firmware's status (Heating:
# heat, Cooling: cool), and the way a target is sent (H: heat, C: cool)
HeaterMode = Literal["heat", "cool"]
# How a serial port is listed: a known printer board, another USB serial
# port, or anything else (Bluetooth, the computer's own ports), shown greyed
PortGroup = Literal["printer", "usb", "other"]
# G-code uploads whose "Needs changes" choice is remembered, by file type:
# "txt" (PrintessFlow and other lab files), "gcode" (.gcode and .gco)
GcodeKind = Literal["txt", "gcode"]
# An error code for the client: "bed_limits" means the print leaves the bed
# limits, which the user may override ("Print anyway": ignore_bed_limits)
ErrorCode = Literal["bed_limits"]
# printess: what a channel heats, the temperature_channels setting: "bed", or
# "syringe:<nozzle id>" for one of the printer profile's syringes. A channel
# left out is not used.
ChannelUse = str


def _type_required(schema: dict[str, Any]) -> None:
    # "type" has a default, so Pydantic leaves it out of "required"; the
    # client needs it there to tell events apart.
    if "type" in schema.get("properties", {}):
        required = schema.setdefault("required", [])
        if "type" not in required:
            required.insert(0, "type")


class Event(BaseModel):
    """A message on the event bus and the WebSocket."""

    model_config = ConfigDict(json_schema_extra=_type_required)

    # Fields left out of the message while they are None
    omit_if_none: ClassVar[tuple[str, ...]] = ()

    def dump(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        for name in self.omit_if_none:
            if data[name] is None:
                del data[name]
        return data


# --- shared parts -----------------------------------------------------------------


class SerialLogEntry(BaseModel):
    timestamp: str
    direction: Literal["sent", "received"]
    content: str
    line_number: int | None = None  # the N of a numbered line


class Temperature(BaseModel):
    actual: float | None  # None: no value (printess: X, a disabled channel)
    target: float | None
    # printess only: the firmware's own status ("Heating", "Cooling",
    # "Disabled") and the heater's PWM
    status: str | None = None
    pwm: float | None = None


class SensorInfo(BaseModel):
    sensor: str  # the key the printer reports: "T0", "B", ...
    name: str
    # Targets it accepts, besides 0 (off)
    min: float
    max: float
    settable: bool  # has a heater whose target can be set


class SensorReading(SensorInfo):
    # None: no value (printess: a disabled channel has none)
    actual: float | None
    target: float | None
    status: HeaterStatus
    # printess: the firmware's status as it reports it ("Heating",
    # "Cooling", "Disabled"), and the way it is moving: heat or cool (None:
    # disabled)
    firmware_status: str | None = None
    mode: HeaterMode | None = None
    timestamp: float  # Unix seconds


class ChannelInfo(BaseModel):
    """A heater channel of the lab (printess) firmware."""

    sensor: str  # the key it goes by: "I0"
    index: int  # the I of M104 I<n>
    # What it heats (the temperature_channels setting); None: not used
    use: ChannelUse | None
    # By what it heats: "Left syringe (I0)", "Bed (I2)"; "I1 (not used)"
    name: str
    min: float
    max: float


class TemperatureStatus(BaseModel):
    """The latest reading of every sensor the printer reports."""

    state: TemperatureState
    monitor: TemperatureMonitor
    sensors: list[SensorReading]
    protocol: TemperatureProtocol = "marlin"
    # printess: every configured channel, used or not, reported or not
    # (empty for marlin). sensors has the used ones only.
    channels: list[ChannelInfo] = []


class Settings(BaseModel):
    """Settings changed in the app (Setup screen), kept across restarts."""

    # The printer has temperature sensors: poll or auto-report temperatures,
    # show and log them, and warn about them. Off: no M155/M105 is ever sent
    # by itself, and every temperature feature is off.
    temperature_sensors: bool = False
    # How the heaters are addressed: Marlin's M104/M140/M141, or the lab
    # firmware's channels (M104 I<n> T<°C> H|C). None: config.json's
    # temperature.protocol, until one is chosen in the app.
    temperature_protocol: TemperatureProtocol | None = None
    # Lab firmware: what each channel heats, by channel ("I0"): "bed" or
    # "syringe:<nozzle id>". Channels left out are not used. A syringe the
    # printer profile no longer has is dropped (the channel falls back to
    # not used).
    temperature_channels: dict[str, ChannelUse] = {}
    # The last port a printer was connected on, preselected in the port list
    # when it is there. Saved on every successful connect.
    last_port: str | None = None
    # The last "Needs changes" choice for a G-code upload, by file type. A
    # type not chosen yet: .txt doesn't need changes (PrintessFlow files are
    # sent as uploaded), .gcode does.
    gcode_needs_changes: dict[GcodeKind, bool] = {}
    # "Has UV light" (Edit setup), by printer profile id: only a profile
    # with uv_light_available (the Printess 2.0) can have it ticked
    uv_light: dict[str, bool] = {}
    # The UV light's last brightness in percent, used by its On
    uv_brightness: int = Field(default=100, ge=0, le=100)


class UvState(BaseModel):
    """The UV light (M355), as far as Octaris knows it."""

    # The printer profile has a UV light and "Has UV light" is ticked: the
    # UV panel shows, and its commands are allowed
    available: bool
    # The printer profile can have one (uv_light_available): Edit setup
    # shows "Has UV light"
    capable: bool
    # On or off; None while unknown (not connected, or not read back yet)
    on: bool | None
    # The brightness in percent (0..100) and as M355's P (0..255): the
    # last sent or reported, or the saved uv_brightness
    brightness: int
    pwm: int
    # The firmware handles M355; False: it answered "Unknown command"
    # (built without CASE_LIGHT_ENABLE); None: not known yet
    supported: bool | None


# Which of the profile's nozzles are zeroed (X/Y and the nozzle's own
# height axis), by nozzle id
NozzleCalibration = dict[str, bool]


class StepsPerMmMismatch(BaseModel):
    axis: str
    # None: the printer didn't report this axis
    reported: float | None
    expected: float


class StepsPerMmReport(BaseModel):
    """The steps/mm the printer reported (a bare M92 sent to read them back)
    against the selected profile's."""

    # The profile it was compared with
    profile: str
    # The profile uses the printer's own steps/mm: Octaris sends it no M92
    use_printer_steps: bool
    # X, Y and every axis of the profile
    expected: dict[str, float]
    # By axis, as the printer reported them; None if it reported none
    reported: dict[str, float] | None
    # The profile's axes whose reported value differs (or is missing);
    # empty when nothing was reported
    mismatches: list[StepsPerMmMismatch]
    # When they were read (ISO 8601, UTC)
    read_at: str
    # Why nothing was reported (no reply, or no M92 line in it)
    error: str | None = None


class Snapshot(BaseModel):
    """Current connection and print state."""

    printer_connected: bool
    port: str | None
    print_status: PrintStatus
    lines_sent: int
    lines_total: int
    # Every selected nozzle is zeroed
    calibrated: bool
    calibrated_nozzles: NozzleCalibration
    # The printer profile, and the ids of the nozzles the loaded print (or,
    # with none loaded, the last calibration) uses, left to right
    printer: PrinterProfile
    nozzles: list[str]
    flow_rate: float
    resumable: bool
    stop_reason: str | None
    time_estimate_s: int | None
    settings: Settings
    # The connected printer's firmware, from its reply to M115 ("Marlin
    # 2.1.2.4"); None when not connected or it didn't say
    firmware: str | None = None
    # The printer's steps/mm as last read back; None while not connected or
    # not read yet
    steps_per_mm: StepsPerMmReport | None = None
    # The UV light (Printess 2.0)
    uv: UvState | None = None


# --- events -------------------------------------------------------------------------


class SnapshotEvent(Event, Snapshot):
    """Sent once, right after a WebSocket connects."""

    type: Literal["snapshot"] = "snapshot"


class StatusEvent(Event):
    type: Literal["status"] = "status"
    value: PrintStatus


class ProgressEvent(Event):
    type: Literal["progress"] = "progress"
    lines_sent: int
    lines_total: int
    time_remaining_s: float | None = None  # only when the time is known

    omit_if_none = ("time_remaining_s",)


class ExtrusionRateEvent(Event):
    type: Literal["extrusion_rate"] = "extrusion_rate"
    value: int


class ErrorEvent(Event):
    type: Literal["error"] = "error"
    message: str


class WarningEvent(Event):
    """E.g. a syringe running low during a print."""

    type: Literal["warning"] = "warning"
    message: str


class StopEvent(Event):
    """Sent after a stop once the backend knows whether the print can resume."""

    type: Literal["stop"] = "stop"
    resumable: bool
    reason: str | None
    line: int | None = None  # the line a resumable stop halted on

    omit_if_none = ("line",)


class SerialLogEvent(Event):
    type: Literal["serial_log"] = "serial_log"
    entry: SerialLogEntry


class TemperatureEvent(Event):
    type: Literal["temperature"] = "temperature"
    temperatures: dict[str, Temperature]  # by sensor: "T", "T0", "B", ...


class TemperatureStatusEvent(Event, TemperatureStatus):
    """GET /temperature's body, after every report and when the state changes."""

    type: Literal["temperature_status"] = "temperature_status"


class SettingsEvent(Event, Settings):
    """The settings changed (PUT /settings)."""

    type: Literal["settings"] = "settings"


class TemperatureWaitSensor(BaseModel):
    sensor: str
    name: str
    actual: float
    target: float
    stable_s: float  # how long it has been within target_band_c of its target


class TemperatureWaitEvent(Event):
    """Sent about once a second while a print waits for its temperatures,
    and once with waiting=False when it stops waiting (reached or stopped)."""

    type: Literal["temperature_wait"] = "temperature_wait"
    waiting: bool
    settle_s: float  # how long each target has to hold
    sensors: list[TemperatureWaitSensor]


class PrinterEvent(Event):
    type: Literal["printer"] = "printer"
    connected: bool
    port: str | None
    # From M115, on a connect from the app (see Snapshot.firmware); left
    # out of the message when unknown
    firmware: str | None = None

    omit_if_none: ClassVar[tuple[str, ...]] = ("firmware",)


class CalibrationEvent(Event):
    """value: every selected nozzle is zeroed. nozzles: which of the
    profile's nozzles are zeroed."""

    type: Literal["calibration"] = "calibration"
    value: Literal["calibrated", "uncalibrated"]
    nozzles: NozzleCalibration


class PrinterProfileEvent(Event):
    """Another printer profile was selected (PUT /printer), or the Custom
    profile in use was saved (PUT /printer/custom)."""

    type: Literal["printer_profile"] = "printer_profile"
    printer: PrinterProfile


class PrinterProfilesEvent(Event):
    """The list of printer profiles changed: the Custom profile was saved
    or reset (PUT/DELETE /printer/custom). Same body as GET /printer/profiles."""

    type: Literal["printer_profiles"] = "printer_profiles"
    selected: str
    profiles: list[PrinterProfile]


class StepsPerMmEvent(Event):
    """The printer's steps/mm were read back (on connect, on a change of
    profile, after an M92, or on request); report is None once the printer
    disconnects. A mismatch also sends a warning event."""

    type: Literal["steps_per_mm"] = "steps_per_mm"
    report: StepsPerMmReport | None


class UvEvent(Event, UvState):
    """The UV light's state changed: an M355 went out (from the UV panel,
    Take Over or a print), was answered, or the profile or "Has UV light"
    changed. Same body as GET /uv."""

    type: Literal["uv"] = "uv"


class PrintEndEvent(Event):
    """A print ended; resume_line is where a resumable stop halted."""

    type: Literal["print_end"] = "print_end"
    reason: EndReason
    resume_line: int | None


class PrintResumedEvent(Event):
    """A stopped print was resumed from its checkpoint."""

    type: Literal["print_resumed"] = "print_resumed"


WsEvent = Annotated[
    SnapshotEvent
    | StatusEvent
    | ProgressEvent
    | ExtrusionRateEvent
    | ErrorEvent
    | WarningEvent
    | StopEvent
    | SerialLogEvent
    | TemperatureEvent
    | TemperatureStatusEvent
    | TemperatureWaitEvent
    | SettingsEvent
    | PrinterEvent
    | CalibrationEvent
    | PrinterProfileEvent
    | PrinterProfilesEvent
    | StepsPerMmEvent
    | PrintEndEvent
    | PrintResumedEvent
    | UvEvent,
    Field(discriminator="type"),
]


# --- REST responses -------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: Literal["ok"]


class PortInfo(BaseModel):
    """A serial port. Every port the computer has is listed, none hidden:
    known printer boards first, then other USB serial ports, then the rest."""

    device: str
    description: str
    # What it is, for the port list: the board ("Duet", "STM32 (Octopus)")
    # or the port's own description
    label: str
    # A known printer board or USB serial chip (by USB vendor ID, or by
    # description). Ports are never opened to find out.
    likely_printer: bool
    group: PortGroup


class PortsResponse(BaseModel):
    ports: list[PortInfo]
    # The port that last connected (settings.json), whether listed now or not
    last_port: str | None = None


class ConnectResponse(BaseModel):
    status: Literal["connected"]
    port: str


class DisconnectResponse(BaseModel):
    status: Literal["disconnected"]


class CalibrationStatusResponse(BaseModel):
    calibrated: bool
    nozzles: NozzleCalibration


class CalibrateResponse(BaseModel):
    # The G92 sent, and the calibration after it: with several nozzles
    # selected, calibrated only once each of them is zeroed.
    command: str
    calibrated: bool
    nozzles: NozzleCalibration


class CalibrationResetResponse(BaseModel):
    status: Literal["uncalibrated"]


class PrinterProfilesResponse(BaseModel):
    """Every printer profile (built in, from config.json, and the Custom
    profile once one is saved), and the selected one's id."""

    selected: str
    profiles: list[PrinterProfile]


class SelectProfileRequest(BaseModel):
    profile: str


class CustomProfileRequest(BaseModel):
    """The Custom profile's nozzles, left to right, its bed limits and
    steps/mm, as edited on the Setup screen. Its build volume (and the bed
    and steps/mm, without `bed` or `steps_per_mm`) are kept from the Custom
    profile saved before or, the first time, copied from `base` (the profile
    being edited; default: the selected one)."""

    nozzles: list[NozzleFields]
    nozzle_offset_measured: bool = False
    base: str | None = None
    # In mm relative to the zero point; each min below its max
    bed: BedFields | None = None
    # Of every axis, X/Y included (sent as M92); above 0. Checked by the
    # session, which reports it in words with the other problems.
    steps_per_mm: float | None = None
    # Use the printer's own steps/mm: never send M92 for it (default: as
    # the profile it is copied from)
    use_printer_steps: bool | None = None


class UsePrinterStepsRequest(BaseModel):
    """Turn "Use the printer's own steps/mm" on or off for one profile."""

    profile: str
    enabled: bool


class UvRequest(BaseModel):
    """Turn the UV light on (at `brightness` percent, or the last one) or off."""

    on: bool
    brightness: float | None = Field(default=None, ge=0, le=100)


class UvResponse(UvState):
    """The UV light's state after a PUT /uv, and the M355 sent."""

    command: str


class UploadResult(BaseModel):
    status: Literal["ready"]
    filename: str
    lines_total: int
    time_estimate_s: int | None
    feed_log_entries: int
    preview_lines: list[str]
    # Changed in the G-code editor since it was loaded
    edited: bool = False
    # Checks on a file sent as uploaded that don't stop it printing
    warnings: list[str] = []
    # Loaded with "Print anyway" (ignore_bed_limits): it leaves the bed
    # limits, and its print start doesn't check them again
    bed_limits_ignored: bool = False


class GcodeEditResult(UploadResult):
    """PUT /gcode/loaded's body. program_id changes on every load and edit;
    GET /gcode/loaded sends it as its ETag."""

    program_id: str


class LoadedProgram(GcodeEditResult):
    """The loaded program, as GET /gcode/program describes it."""

    # The ids of the syringes it prints with, left to right
    nozzles: list[str]
    source: Literal["stl", "gcode"] | None
    # G-code uploads: post-processed (True) or sent as uploaded (False)
    needs_changes: bool | None
    # Restored at startup: loaded in an earlier run of Octaris
    restored: bool = False


class ProgramResponse(BaseModel):
    """GET /gcode/program: the loaded program, if any, and why the one
    loaded last time wasn't restored, if it wasn't."""

    program: LoadedProgram | None
    restore_error: str | None = None


class ClearProgramResponse(BaseModel):
    status: Literal["idle"]


class GcodeLineError(BaseModel):
    line: int | None  # 1-based; None when the error isn't on one line
    message: str


class GcodeEditErrorResponse(BaseModel):
    """PUT /gcode/loaded's 422 body: the edit was rejected, the loaded
    program is unchanged. The checks stop at the first problem, so
    `errors` holds one entry."""

    detail: str
    errors: list[GcodeLineError]
    # "bed_limits": the edit leaves the bed; save it again with
    # ignore_bed_limits to keep it anyway
    code: ErrorCode | None = None


class PrintStartRequest(BaseModel):
    # Hold the print until every sensor with a target has stayed within
    # temperature.target_band_c of it for temperature.settle_s
    wait_for_temperature: bool = False
    # Return to the zero point first (Restart): lift clear, travel to X0 Y0,
    # lower to height 0. Converted prints always do; this makes a file sent
    # as uploaded, which otherwise starts wherever the nozzle is, do it too.
    from_origin: bool = False
    # "Print anyway": start even though the print leaves the bed limits, for
    # this print only (recorded in the history). Calibration, the syringe
    # travel and unmeasured nozzle offsets are checked regardless.
    ignore_bed_limits: bool = False


class PrintStartResponse(BaseModel):
    status: Literal["printing"]
    lines_total: int


class StopResponse(BaseModel):
    status: Literal["stopped"]
    resumable: bool
    reason: str | None  # why it can't be resumed


class PauseResponse(BaseModel):
    status: Literal["paused"]


class ResumeResponse(BaseModel):
    status: Literal["printing"]


class ExtrusionResponse(BaseModel):
    status: Literal["ok"]
    rate: int


class JogResponse(BaseModel):
    status: Literal["ok"]
    axis: str  # the first of `axes`
    axes: list[str]  # every axis moved, in one G1 block
    distance: float


class OriginResponse(BaseModel):
    status: Literal["ok"]
    # The G-code sent, in order
    lines: list[str]


class GcodeSendResponse(BaseModel):
    status: Literal["ok"]
    response: str


class SerialLogResponse(BaseModel):
    entries: list[SerialLogEntry]


class ExtrusionChange(BaseModel):
    id: int
    session_id: int
    timestamp: str
    extrusion_rate: int
    lines_sent: int


class PrintSession(BaseModel):
    """One print in the history."""

    id: int
    started_at: str
    ended_at: str | None
    filename: str
    # The nozzle ids it printed with, comma-joined ("left,right"); before
    # printer profiles, the syringe mode ("left", "right", "both")
    syringe_config: str
    total_lines: int
    completed: bool
    nozzle_diameter: float | None
    syringe_diameter: float | None
    layer_height: float | None
    pressurize_mm: float | None
    flow_multiplier: float | None
    travel_retract_multiplier: float | None
    print_speed: float | None = None  # mm/s
    source: Literal["stl", "gcode"] | None
    end_reason: EndReason | None
    resume_line: int | None
    edited: bool = False  # the program was changed in the G-code editor
    # Printed with "Print anyway": it left the bed limits
    bed_limits_ignored: bool = False
    serial_log: str | None = None  # path of the file with the print's serial traffic
    extrusion_events: list[ExtrusionChange]


class HistoryResponse(BaseModel):
    sessions: list[PrintSession]


class TemperatureSeries(SensorInfo):
    """One sensor's readings, oldest first, as parallel lists."""

    timestamps: list[float]  # Unix seconds
    actual: list[float]
    target: list[float | None]


class TemperatureHistoryResponse(BaseModel):
    series: list[TemperatureSeries]


class TemperatureTargetResponse(BaseModel):
    status: Literal["ok"]
    sensor: str
    target: float
    command: str


class SensorTestReading(BaseModel):
    sensor: str
    name: str
    actual: float | None
    target: float | None
    status: HeaterStatus
    firmware_status: str | None = None
    mode: HeaterMode | None = None


class SensorTestResponse(BaseModel):
    """One M105's raw reply (None: no reply in time) and the sensors in it."""

    reply: str | None
    sensors: list[SensorTestReading]


class ErrorResponse(BaseModel):
    """The body of every 4xx/5xx response."""

    detail: str
    # Set for an error the user may override (see ErrorCode)
    code: ErrorCode | None = None
