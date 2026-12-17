// REST and WebSocket types, generated from the backend's Pydantic models.
// Regenerate with `npm run gen:types` after changing backend/backend/schemas.py.
import type { components } from './generated/api'

type Schemas = components['schemas']

export type PrintStatus = Schemas['StatusEvent']['value']

// A serial port, labelled; group "printer" (a known board), "usb" or "other"
export type PortInfo = Schemas['PortInfo']
export type PortGroup = PortInfo['group']
// GET /ports: every port, and the one that last connected
export type PortsResponse = Schemas['PortsResponse']
// GET /gcode/program: the loaded program (restored from the last session?)
export type LoadedProgram = Schemas['LoadedProgram']
export type ProgramResponse = Schemas['ProgramResponse']
// "bed_limits": the print leaves the bed, which "Print anyway" overrides
export type ErrorCode = NonNullable<Schemas['ErrorResponse']['code']>
// The file types whose "Needs changes" choice is remembered (the backend's
// GcodeKind; the generated type of the settings map has plain string keys)
export type GcodeKind = 'txt' | 'gcode'
export type SerialLogEntry = Schemas['SerialLogEntry']
export type UploadResult = Schemas['UploadResult']
// PUT /gcode/loaded: the edited program, with its new id (the GET's ETag)
export type GcodeEditResult = Schemas['GcodeEditResult']
export type GcodeLineError = Schemas['GcodeLineError']
export type Snapshot = Schemas['Snapshot']
// Which of the profile's nozzles are zeroed (X/Y plus the nozzle's own height), by id
export type NozzleCalibration = Record<string, boolean>
// The printer: its nozzles left to right (each with its height and plunger
// axis and its offset from the first), bed limits and build volume
export type PrinterProfile = Schemas['PrinterProfile']
export type NozzleSpec = Schemas['NozzleSpec']
export type PrinterProfilesResponse = Schemas['PrinterProfilesResponse']
// PUT /printer/custom: the Custom profile's syringes, as edited on Setup
export type CustomProfileRequest = Schemas['CustomProfileRequest']
export type CalibrateResponse = Schemas['CalibrateResponse']
export type PrintSession = Schemas['PrintSession']
export type SensorInfo = Pick<SensorReading, 'sensor' | 'name' | 'min' | 'max' | 'settable'>
export type SensorReading = Schemas['SensorReading']
export type TemperatureStatus = Schemas['TemperatureStatus']
// The lab firmware's heater channels (protocol "printess"), I0..I3
export type ChannelInfo = Schemas['ChannelInfo']
export type TemperatureProtocol = TemperatureStatus['protocol']
export type TemperatureSeries = Schemas['TemperatureSeries']
export type TemperatureHistoryResponse = Schemas['TemperatureHistoryResponse']
// How the backend gets temperature reports; "paused": the printer doesn't answer M105
export type TemperatureMonitor = TemperatureStatus['monitor']
// POST /temperature/test: one M105's raw reply (null: none came) and the sensors in it
export type SensorTestResponse = Schemas['SensorTestResponse']
// Settings changed on the Setup screen, kept by the backend across restarts
export type Settings = Schemas['Settings']

export type ProgressEvent = Schemas['ProgressEvent']
export type StatusEvent = Schemas['StatusEvent']
export type ExtrusionRateEvent = Schemas['ExtrusionRateEvent']
export type ErrorEvent = Schemas['ErrorEvent']
// E.g. a syringe running low during a print
export type WarningEvent = Schemas['WarningEvent']
// Sent after a stop once the backend knows whether the print can resume
export type StopEvent = Schemas['StopEvent']
export type SerialLogWsEvent = Schemas['SerialLogEvent']
export type TemperatureEvent = Schemas['TemperatureEvent']
// GET /temperature's body, after every report and when the state changes
export type TemperatureStatusEvent = Schemas['TemperatureStatusEvent']
export type PrinterEvent = Schemas['PrinterEvent']
export type SettingsEvent = Schemas['SettingsEvent']
export type SnapshotEvent = Schemas['SnapshotEvent']
export type CalibrationEvent = Schemas['CalibrationEvent']
// Another printer profile was selected
export type PrinterProfileEvent = Schemas['PrinterProfileEvent']
// The list of profiles changed (the Custom profile was saved or reset)
export type PrinterProfilesEvent = Schemas['PrinterProfilesEvent']
// The steps/mm the printer reported (a bare M92) against the profile's
export type StepsPerMmReport = Schemas['StepsPerMmReport']
// They were read back; report is null once the printer disconnects
export type StepsPerMmEvent = Schemas['StepsPerMmEvent']
export type PrintEndEvent = Schemas['PrintEndEvent']
export type PrintResumedEvent = Schemas['PrintResumedEvent']
// The UV light (Printess 2.0, M355): available (profile has one and "Has UV
// light" is ticked), on (null: unknown), brightness %, pwm, supported by the
// firmware (false: "Unknown command"; null: not known yet)
export type UvState = Schemas['UvState']
export type UvEvent = Schemas['UvEvent']
// PUT /uv: the state after it, and the M355 sent
export type UvResponse = Schemas['UvResponse']
export type WsEvent = Schemas['WsEvent']

// null while the backend is still working out where the print stopped
export type StopInfo = { resumable: boolean; reason: string | null } | null
