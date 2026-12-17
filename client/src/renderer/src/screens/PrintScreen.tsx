import { useCallback, useState } from 'react'
import { ErrorBanner } from '../components/ErrorBanner'
import { ExtrusionSlider } from '../components/ExtrusionSlider'
import { PrintOverlay } from '../components/PrintOverlay'
import { UvLightPanel } from '../components/UvLightPanel'
import { api } from '../api'
import type { ErrorNotice } from '../printAnyway'
import type { PrintStatus, StopInfo } from '../types'

interface PrintScreenProps {
  status: PrintStatus
  linesSent: number
  linesTotal: number
  timeRemainingS: number | null
  extrusionRate: number
  filename: string | null
  onBack: () => void
  onRestart: () => void
  // A failed Restart, with "Print anyway" if it left the bed
  restartError: ErrorNotice | null
  onClearRestartError: () => void
  printerConnected: boolean
  printError: { id: number; message: string } | null
  stopInfo: StopInfo
}

function CircularProgress({ percentage }: { percentage: number }): React.JSX.Element {
  const r = 88
  const cx = 120
  const cy = 120
  const circumference = 2 * Math.PI * r

  return (
    <svg viewBox="0 0 240 240" className="w-52 h-52">
      {/* Pale outer gradient fill */}
      <defs>
        <radialGradient id="innerGlow" cx="50%" cy="50%" r="50%">
          <stop offset="0%" className="[stop-color:var(--color-primary-muted)]" stopOpacity="0.6" />
          <stop offset="100%" className="[stop-color:var(--color-primary-muted)]" stopOpacity="0" />
        </radialGradient>
      </defs>
      <circle cx={cx} cy={cy} r={r + 12} fill="url(#innerGlow)" />

      {/* Track */}
      <circle
        cx={cx}
        cy={cy}
        r={r}
        fill="none"
        className="stroke-[#E0DBD0]"
        strokeWidth="7"
        strokeLinecap="round"
      />
      {/* Progress arc */}
      <circle
        cx={cx}
        cy={cy}
        r={r}
        fill="none"
        className="stroke-primary [transition:stroke-dashoffset_0.5s_ease]"
        strokeWidth="7"
        strokeLinecap="round"
        strokeDasharray={circumference}
        strokeDashoffset={circumference - (percentage / 100) * circumference}
        transform={`rotate(-90 ${cx} ${cy})`}
      />
      {/* Percentage */}
      <text
        x={cx}
        y={cy - 10}
        textAnchor="middle"
        className="fill-primary"
        fontSize="46"
        fontWeight="700"
        fontFamily="DM Sans, system-ui, sans-serif"
      >
        {percentage}
      </text>
      <text
        x={cx}
        y={cy + 18}
        textAnchor="middle"
        className="fill-primary"
        fontSize="13"
        fontWeight="500"
        fontFamily="DM Sans, system-ui, sans-serif"
      >
        %
      </text>
      <text
        x={cx}
        y={cy + 40}
        textAnchor="middle"
        className="fill-text-muted"
        fontSize="10"
        letterSpacing="3"
        fontFamily="DM Sans, system-ui, sans-serif"
      >
        COMPLETED
      </text>
    </svg>
  )
}

export function PrintScreen({
  status,
  linesSent,
  linesTotal,
  extrusionRate,
  filename,
  onBack,
  onRestart,
  restartError,
  onClearRestartError,
  printError,
  stopInfo,
  printerConnected
}: PrintScreenProps): React.JSX.Element {
  const [error, setError] = useState<string | null>(null)
  // Show each new print error once (until dismissed)
  const [shownErrorId, setShownErrorId] = useState<number | null>(null)
  if (printError && printError.id !== shownErrorId) {
    setShownErrorId(printError.id)
    setError(printError.message)
  }

  const handleStop = useCallback(async () => {
    try {
      await api.printStop()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Stop failed')
    }
  }, [])

  const handlePause = useCallback(async () => {
    try {
      await api.printPause()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Pause failed')
    }
  }, [])

  const handleResume = useCallback(async () => {
    try {
      await api.printResume()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Resume failed')
    }
  }, [])

  const percentage = linesTotal > 0 ? Math.round((linesSent / linesTotal) * 100) : 0
  const vesselName = filename ?? 'Printing File'
  const isStabilized = status === 'printing'

  return (
    <div className="flex h-full text-text">
      {/* ── Main content ── */}
      <div className="flex-1 flex flex-col overflow-hidden">
        {error && (
          <div className="mx-6 mt-4 px-4 py-2 rounded-lg text-sm flex items-center justify-between bg-danger-muted text-danger">
            <span>{error}</span>
            <button onClick={() => setError(null)} className="ml-3 font-bold text-lg leading-none">
              &times;
            </button>
          </div>
        )}
        {restartError && (
          <ErrorBanner notice={restartError} onClose={onClearRestartError} className="mx-6 mt-4" />
        )}

        {/* Header */}
        <div className="flex items-start justify-between px-7 pt-6 pb-2 shrink-0">
          <div>
            <p className="text-xs font-semibold tracking-widest uppercase text-text-muted">
              Live Feed
            </p>
            <h2 className="text-2xl font-bold mt-0.5">{vesselName}</h2>
          </div>
          <div className="flex items-center gap-1.5 mt-2">
            <div className={`w-2 h-2 rounded-full ${isStabilized ? 'bg-primary' : 'bg-warning'}`} />
            <span className="text-[10px] font-semibold tracking-widest uppercase text-text-muted">
              {isStabilized ? 'READY' : status.toUpperCase()}
            </span>
          </div>
        </div>

        {/* Circular progress */}
        <div className="flex justify-center py-3 shrink-0">
          <CircularProgress percentage={percentage} />
        </div>

        {/* Stats row */}
        <div className="mx-7 rounded-2xl overflow-hidden shrink-0 bg-[linear-gradient(135deg,var(--color-primary-muted)_0%,var(--color-surface-sunken)_100%)]">
          <div className="flex">
            <div className="flex-1 px-5 py-4 border-r border-[#C8C3B4]">
              <p className="text-[9px] font-semibold tracking-widest uppercase text-text-tinted">
                Lines Sent
              </p>
              <p className="text-2xl font-bold mt-1 text-text">
                {linesSent.toLocaleString()}
                <span className="text-xs font-medium ml-1 text-text-tinted">
                  / {linesTotal.toLocaleString()}
                </span>
              </p>
            </div>
            <div className="flex-1 px-5 py-4">
              <p className="text-[9px] font-semibold tracking-widest uppercase text-text-tinted">
                Extrusion Rate
              </p>
              <p className="text-2xl font-bold mt-1 text-text">
                {extrusionRate}
                <span className="text-xs font-medium ml-1 text-text-tinted">M221</span>
              </p>
            </div>
          </div>
        </div>

        {/* Flow Adjustment slider */}
        <div className="px-7 py-4 shrink-0">
          <div className="flex items-center justify-between mb-2">
            <span className="text-xs font-semibold tracking-widest uppercase text-text-muted">
              Flow Adjustment
            </span>
            <span className="text-xs font-semibold text-text">{extrusionRate}%</span>
          </div>
          <ExtrusionSlider currentRate={extrusionRate} />
          <div className="flex justify-between mt-1">
            <span className="text-[10px] text-text-subtle">50%</span>
            <span className="text-[10px] text-text-subtle">150%</span>
          </div>
        </div>

        {/* UV light (Printess 2.0, when ticked in Edit setup) */}
        <UvLightPanel
          printerConnected={printerConnected}
          onError={setError}
          className="mx-7 mb-4 shrink-0"
        />

        {/* Pause / Stop buttons */}
        <div className="flex gap-4 px-7 pb-4 shrink-0">
          {status !== 'paused' && (
            <button
              onClick={handlePause}
              className="flex-1 flex items-center justify-center gap-2 py-4 rounded-2xl text-white font-semibold text-sm tracking-wide transition-all active:scale-95 bg-[#C07060]"
            >
              <svg viewBox="0 0 24 24" fill="currentColor" className="w-4 h-4">
                <path
                  fillRule="evenodd"
                  d="M6.75 5.25a.75.75 0 0 1 .75-.75H9a.75.75 0 0 1 .75.75v13.5a.75.75 0 0 1-.75.75H7.5a.75.75 0 0 1-.75-.75V5.25Zm7.5 0A.75.75 0 0 1 15 4.5h1.5a.75.75 0 0 1 .75.75v13.5a.75.75 0 0 1-.75.75H15a.75.75 0 0 1-.75-.75V5.25Z"
                  clipRule="evenodd"
                />
              </svg>
              PAUSE
            </button>
          )}
          {status === 'paused' && (
            <button
              onClick={handleResume}
              className="flex-1 flex items-center justify-center gap-2 py-4 rounded-2xl text-white font-semibold text-sm tracking-wide transition-all active:scale-95 bg-primary"
            >
              <svg viewBox="0 0 24 24" fill="currentColor" className="w-4 h-4">
                <path
                  fillRule="evenodd"
                  d="M4.5 5.653c0-1.427 1.529-2.33 2.779-1.643l11.54 6.347c1.295.712 1.295 2.573 0 3.286L7.28 19.99c-1.25.687-2.779-.217-2.779-1.643V5.653Z"
                  clipRule="evenodd"
                />
              </svg>
              RESUME
            </button>
          )}
          <button
            onClick={handleStop}
            className="flex-1 flex items-center justify-center gap-2 py-4 rounded-2xl text-white font-semibold text-sm tracking-wide transition-all active:scale-95 bg-danger-strong"
          >
            <svg viewBox="0 0 24 24" fill="currentColor" className="w-4 h-4">
              <path
                fillRule="evenodd"
                d="M4.5 7.5a3 3 0 0 1 3-3h9a3 3 0 0 1 3 3v9a3 3 0 0 1-3 3h-9a3 3 0 0 1-3-3v-9Z"
                clipRule="evenodd"
              />
            </svg>
            STOP
          </button>
        </div>
      </div>

      {(status === 'stopped' || status === 'completed') && (
        <PrintOverlay
          status={status}
          stopInfo={stopInfo}
          onResume={handleResume}
          onRestart={onRestart}
          onBack={onBack}
        />
      )}
    </div>
  )
}
