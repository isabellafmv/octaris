import { useCallback, useEffect, useState } from 'react'
import { SetupScreen } from './screens/SetupScreen'
import { PrintScreen } from './screens/PrintScreen'
import { TakeOverScreen } from './screens/TakeOverScreen'
import { TemperatureScreen } from './screens/TemperatureScreen'
import { useWebSocket } from './hooks/useWebSocket'
import { useScreenNavigation, type Screen } from './hooks/useScreenNavigation'
import { Sidebar } from './components/Sidebar'
import { TEMPERATURE_OFF_HINT } from './components/SensorsNotReporting'
import { api } from './api'
import { errorNotice, type ErrorNotice } from './printAnyway'

const screenTitles: Record<Screen, string> = {
  setup: 'Setup',
  print: 'Monitoring',
  temperature: 'Temperature',
  takeover: 'Manual Control'
}

function OctarisLogo(): React.JSX.Element {
  return (
    <svg viewBox="0 0 24 24" fill="white" className="w-4 h-4">
      <rect x="3" y="3" width="7.5" height="7.5" rx="1.5" />
      <rect x="13.5" y="3" width="7.5" height="7.5" rx="1.5" />
      <rect x="3" y="13.5" width="7.5" height="7.5" rx="1.5" />
      <rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.5" />
    </svg>
  )
}

function App(): React.JSX.Element {
  const { screen, navigate, back } = useScreenNavigation()
  const [filename, setFilename] = useState<string | null>(null)
  const ws = useWebSocket()
  const { resetPrintState } = ws

  const printerConnected = ws.printerConnected

  const connectionLabel = !ws.wsConnected
    ? 'Backend unreachable'
    : printerConnected
      ? 'Printer connected'
      : 'Printer disconnected'
  const connectionDot = !ws.wsConnected
    ? 'bg-danger'
    : printerConnected
      ? 'bg-primary'
      : 'bg-warning'

  // A failed start, with "Print anyway" (this print only) if it left the bed
  const [startError, setStartError] = useState<ErrorNotice | null>(null)
  // The same for Restart, shown on the Monitor screen
  const [restartError, setRestartError] = useState<ErrorNotice | null>(null)

  const handleStartPrint = useCallback(
    async function start(ignoreBedLimits = false): Promise<void> {
      setStartError(null)
      try {
        await api.printStart(false, ignoreBedLimits)
        setRestartError(null)
        navigate('print')
      } catch (e) {
        setStartError(errorNotice(e, 'Failed to start print', () => start(true)))
      }
    },
    [navigate]
  )

  const handleBack = useCallback(() => {
    navigate('setup')
    setFilename(null)
    resetPrintState()
  }, [navigate, resetPrintState])

  // Restart goes back to the zero point (lift, X0 Y0, lower) and prints again
  const handleRestart = useCallback(
    async function restart(ignoreBedLimits = false): Promise<void> {
      setRestartError(null)
      try {
        await api.printStart(true, ignoreBedLimits)
        resetPrintState()
      } catch (e) {
        setRestartError(errorNotice(e, 'Failed to restart print', () => restart(true)))
      }
    },
    [resetPrintState]
  )

  // Leaving Monitor for Setup clears the finished print, like the overlay's Back button
  const handleNavigate = useCallback(
    (to: Screen) => (screen === 'print' && to === 'setup' ? handleBack() : navigate(to)),
    [screen, handleBack, navigate]
  )

  const handleClearStartError = useCallback(() => setStartError(null), [])

  // Temperature control turned off (here or in another window) while its screen is open
  useEffect(() => {
    if (!ws.temperatureSensors && screen === 'temperature') navigate('setup')
  }, [ws.temperatureSensors, screen, navigate])

  return (
    <div className="dot-grid h-screen flex flex-col select-none">
      {/* ── Title bar ── */}
      <div className="drag-region flex items-center gap-3 px-5 py-3 shrink-0">
        <div className="no-drag flex items-center gap-2.5">
          <div className="w-7 h-7 rounded-lg flex items-center justify-center shrink-0 bg-primary">
            <OctarisLogo />
          </div>
          <span className="text-white text-sm font-medium tracking-wide opacity-90">
            {screenTitles[screen]}
          </span>
        </div>
        <div className="no-drag flex items-center gap-1.5 ml-auto">
          <div className={`w-1.5 h-1.5 rounded-full ${connectionDot}`} />
          <span className="text-[10px] font-medium tracking-wide opacity-80 text-white">
            {connectionLabel}
          </span>
        </div>
      </div>

      {/* ── Content row ── */}
      <div className="flex flex-1 gap-3 px-4 pb-4 min-h-0">
        <Sidebar
          screen={screen}
          onNavigate={handleNavigate}
          disabled={ws.temperatureSensors ? {} : { temperature: TEMPERATURE_OFF_HINT }}
        />

        {/* Main content card */}
        <div className="flex-1 rounded-2xl overflow-hidden min-h-0 flex flex-col bg-surface">
          {screen === 'setup' ? (
            <SetupScreen
              printerConnected={printerConnected}
              port={ws.port}
              firmware={ws.firmware}
              calibratedNozzles={ws.calibratedNozzles}
              printStatus={ws.status}
              temperatureSensors={ws.temperatureSensors}
              onStartPrint={() => void handleStartPrint()}
              externalError={startError}
              onClearExternalError={handleClearStartError}
            />
          ) : screen === 'print' ? (
            <PrintScreen
              status={ws.status}
              linesSent={ws.linesSent}
              linesTotal={ws.linesTotal}
              timeRemainingS={ws.timeRemainingS}
              extrusionRate={ws.extrusionRate}
              filename={filename}
              onBack={handleBack}
              onRestart={() => void handleRestart()}
              restartError={restartError}
              onClearRestartError={() => setRestartError(null)}
              printerConnected={printerConnected}
              printError={ws.lastError}
              stopInfo={ws.stopInfo}
            />
          ) : screen === 'temperature' ? (
            <TemperatureScreen printerConnected={printerConnected} lastError={ws.lastError} />
          ) : (
            <TakeOverScreen
              printerConnected={printerConnected}
              printStatus={ws.status}
              onBack={back}
            />
          )}
        </div>
      </div>
    </div>
  )
}

export default App
