import { useCallback, useEffect, useState } from 'react'
import { ErrorBanner } from '../components/ErrorBanner'
import { UvLightPanel } from '../components/UvLightPanel'
import type { ErrorNotice } from '../printAnyway'
import { useSelectedNozzles } from '../stores/printer'
import type { NozzleCalibration, NozzleSpec, PrintStatus } from '../types'
import { isCalibratedFor } from './setup/calibration'
import { CalibrationSection } from './setup/CalibrationSection'
import { ConnectionSection } from './setup/ConnectionSection'
import { PrintParametersSection } from './setup/PrintParametersSection'
import { SyringeSelectionSection } from './setup/SyringeSelectionSection'
import { TemperatureSection } from './setup/TemperatureSection'
import { UploadPreview, UploadSection } from './setup/UploadSection'
import { useUpload, type Upload } from './setup/useUpload'

interface SetupScreenProps {
  printerConnected: boolean
  port: string | null
  firmware: string | null
  calibratedNozzles: NozzleCalibration
  printStatus: PrintStatus
  temperatureSensors: boolean
  onStartPrint: () => void
  // A failed print start, with "Print anyway" if it left the bed
  externalError?: ErrorNotice | null
  onClearExternalError?: () => void
}

function calibrateHint(selected: NozzleSpec[]): string {
  const names = selected.map((n) => n.name.toLowerCase())
  if (names.length === 1) return `Jog to position and zero the ${names[0]} nozzle to continue`
  return `Zero the ${names.slice(0, -1).join(', the ')}, then the ${names.at(-1)} nozzle to continue`
}

function nextStepHint(upload: Upload, selected: NozzleSpec[], calibrated: boolean): string {
  if (upload.result && upload.restored && !calibrated)
    return `Loaded from last session. ${calibrateHint(selected)}`
  if (upload.result) return calibrated ? 'Ready to print' : calibrateHint(selected)
  if (upload.mode === 'stl')
    return upload.stlFile ? 'Slice the file to continue' : 'Upload an STL to get started'
  return upload.gcodeFile ? 'Processing…' : 'Upload a pre-sliced G-code file'
}

export function SetupScreen({
  printerConnected,
  port,
  firmware,
  calibratedNozzles: nozzlesFromEvents,
  printStatus,
  temperatureSensors,
  onStartPrint,
  externalError,
  onClearExternalError
}: SetupScreenProps): React.JSX.Element {
  // A message, or a notice with "Print anyway" (a print that leaves the bed)
  const [error, setErrorNotice] = useState<ErrorNotice | null>(null)
  const setError = useCallback(
    (e: ErrorNotice | string | null) => setErrorNotice(typeof e === 'string' ? { message: e } : e),
    []
  )
  const [nozzles, setNozzles] = useState(nozzlesFromEvents)
  const selected = useSelectedNozzles()
  const upload = useUpload(setError)

  // Merge external errors (from failed print start) into local error state
  useEffect(() => {
    if (externalError) {
      setError(externalError)
      onClearExternalError?.()
    }
  }, [externalError, onClearExternalError, setError])

  // Calibration state is pushed live over the websocket (snapshot on connect,
  // then calibration events), not polled.
  useEffect(() => {
    setNozzles(nozzlesFromEvents)
  }, [nozzlesFromEvents])

  const handleCalibrated = useCallback((zeroed: NozzleCalibration) => setNozzles(zeroed), [])

  // Every selected nozzle must be zeroed
  const calibrated = isCalibratedFor(selected, nozzles)
  const canStartPrint = upload.result !== null && !upload.slicing && calibrated

  return (
    <div className="flex flex-col h-full overflow-hidden text-text">
      <ConnectionSection
        printerConnected={printerConnected}
        port={port}
        firmware={firmware}
        onError={setError}
      />

      {error && <ErrorBanner notice={error} onClose={() => setError(null)} className="mx-8 mb-3" />}

      {/* ── Two-column body ── */}
      <div className="flex flex-1 min-h-0 px-8 pb-6 gap-6">
        {/* Left column — syringe viz + parameters + upload */}
        <div className="flex flex-col gap-4 w-[48%]">
          <SyringeSelectionSection
            printStatus={printStatus}
            printerConnected={printerConnected}
            onError={setError}
          />
          <PrintParametersSection />
          <UploadSection upload={upload} onError={setError} />
        </div>

        {/* Right column */}
        <div className="flex flex-col gap-4 flex-1 min-h-0 overflow-y-auto">
          <CalibrationSection
            printerConnected={printerConnected}
            printStatus={printStatus}
            nozzles={nozzles}
            hasUpload={upload.result !== null}
            onCalibrated={handleCalibrated}
            onError={setError}
          />

          <UvLightPanel printerConnected={printerConnected} onError={setError} />

          <TemperatureSection
            printerConnected={printerConnected}
            enabled={temperatureSensors}
            onError={setError}
          />

          <UploadPreview upload={upload} />

          <div className="flex-1" />

          {/* Proceed CTA */}
          <button
            onClick={onStartPrint}
            disabled={!canStartPrint}
            className="w-full flex items-center justify-center gap-2 py-3.5 rounded-2xl text-white font-semibold text-base transition-all active:scale-[0.98] disabled:opacity-40 shrink-0 bg-primary"
          >
            <span>Proceed to Preview</span>
            <span className="text-lg">→</span>
          </button>
          <p className="text-center text-xs -mt-2 text-text-subtle">
            {nextStepHint(upload, selected, calibrated)}
          </p>
        </div>
      </div>
    </div>
  )
}
