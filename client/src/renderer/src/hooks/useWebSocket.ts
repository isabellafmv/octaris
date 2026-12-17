import { useCallback, useEffect, useRef, useState } from 'react'
import { usePrinter } from '../stores/printer'
import { useSerialLog } from '../stores/serialLog'
import { useTemperature } from '../stores/temperature'
import { useUv } from '../stores/uv'
import { NO_NOZZLES } from '../screens/setup/calibration'
import type { NozzleCalibration, PrintStatus, StopInfo, WsEvent } from '../types'

const WS_BASE_URL = 'ws://127.0.0.1:8000/ws'

// Present in Electron (set by preload from --octaris-token=...); absent when
// the renderer is opened outside Electron, e.g. a plain browser during dev.
function wsUrl(): string {
  const token = window.octaris?.token
  return token ? `${WS_BASE_URL}?token=${encodeURIComponent(token)}` : WS_BASE_URL
}
const RECONNECT_DELAY = 2000

interface PrintState {
  status: PrintStatus
  linesSent: number
  linesTotal: number
  timeRemainingS: number | null
  extrusionRate: number
  // Whether the websocket to the backend itself is open.
  wsConnected: boolean
  // Whether the backend currently has a serial connection to the printer.
  printerConnected: boolean
  port: string | null
  // The connected printer's firmware, from M115 ("Marlin 2.1.2.4")
  firmware: string | null
  // Which nozzles are zeroed; whether that's enough depends on the selection
  calibratedNozzles: NozzleCalibration
  // The printer has temperature sensors (Setup); off, every temperature feature is
  temperatureSensors: boolean
  // id changes on every error event, so a repeated message is shown again
  lastError: { id: number; message: string } | null
  stopInfo: StopInfo
}

export function useWebSocket(): PrintState & { resetPrintState: () => void } {
  const [state, setState] = useState<PrintState>({
    status: 'idle',
    linesSent: 0,
    linesTotal: 0,
    timeRemainingS: null,
    extrusionRate: 100,
    wsConnected: false,
    printerConnected: false,
    port: null,
    firmware: null,
    calibratedNozzles: NO_NOZZLES,
    temperatureSensors: false,
    lastError: null,
    stopInfo: null
  })

  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimer = useRef<ReturnType<typeof setTimeout>>(null)
  // connect() schedules itself after a close, through this ref
  const connectRef = useRef<() => void>(() => {})

  const connect = useCallback(() => {
    if (wsRef.current?.readyState === WebSocket.OPEN) return

    const ws = new WebSocket(wsUrl())
    wsRef.current = ws

    ws.onopen = () => {
      setState((s) => ({ ...s, wsConnected: true }))
    }

    ws.onmessage = (evt) => {
      const data: WsEvent = JSON.parse(evt.data)
      // Serial lines go to their own store so they don't re-render the app
      if (data.type === 'serial_log') {
        if (data.entry) useSerialLog.getState().append(data.entry)
        return
      }
      if (data.type === 'temperature_status') {
        useTemperature.getState().applyStatus(data)
        return
      }
      // The printer profile goes to its own store, read where it's drawn
      if (data.type === 'snapshot') {
        usePrinter.getState().setProfile(data.printer)
        usePrinter.getState().setStepsReport(data.steps_per_mm ?? null)
        useUv.getState().setState(data.uv ?? null)
      }
      if (data.type === 'uv') {
        useUv.getState().setState(data)
        return
      }
      if (data.type === 'steps_per_mm') {
        usePrinter.getState().setStepsReport(data.report)
        return
      }
      if (data.type === 'printer_profile') {
        usePrinter.getState().setProfile(data.printer)
        return
      }
      if (data.type === 'printer_profiles') {
        usePrinter.getState().setProfiles(data.profiles)
        return
      }
      setState((prev) => {
        switch (data.type) {
          case 'progress':
            return {
              ...prev,
              linesSent: data.lines_sent ?? prev.linesSent,
              linesTotal: data.lines_total ?? prev.linesTotal,
              timeRemainingS: data.time_remaining_s ?? prev.timeRemainingS
            }
          case 'status':
            return {
              ...prev,
              status: data.value ?? prev.status,
              // A new stop gets its own stop event; drop the old one's info
              stopInfo: data.value === 'stopped' ? prev.stopInfo : null
            }
          case 'stop':
            return { ...prev, stopInfo: { resumable: data.resumable, reason: data.reason } }
          case 'extrusion_rate':
            return { ...prev, extrusionRate: data.value ?? prev.extrusionRate }
          case 'error':
          case 'warning':
            return {
              ...prev,
              lastError: {
                id: (prev.lastError?.id ?? 0) + 1,
                message: data.message ?? 'Printer error'
              }
            }
          case 'printer':
            return {
              ...prev,
              printerConnected: data.connected,
              port: data.port,
              // An automatic reconnect (same port) doesn't read it again
              firmware: data.connected ? (data.firmware ?? prev.firmware) : null
            }
          case 'snapshot': {
            const timeRemainingS =
              data.time_estimate_s != null && data.lines_total > 0
                ? data.time_estimate_s * (1 - data.lines_sent / data.lines_total)
                : prev.timeRemainingS
            return {
              ...prev,
              printerConnected: data.printer_connected,
              port: data.port,
              firmware: data.firmware ?? null,
              status: data.print_status,
              linesSent: data.lines_sent,
              linesTotal: data.lines_total,
              calibratedNozzles: data.calibrated_nozzles,
              temperatureSensors: data.settings.temperature_sensors ?? false,
              extrusionRate: data.flow_rate,
              stopInfo:
                data.print_status === 'stopped'
                  ? { resumable: data.resumable, reason: data.stop_reason }
                  : null,
              timeRemainingS
            }
          }
          case 'calibration':
            return { ...prev, calibratedNozzles: data.nozzles }
          case 'settings':
            return { ...prev, temperatureSensors: data.temperature_sensors ?? false }
          default:
            return prev
        }
      })
    }

    ws.onclose = () => {
      setState((s) => ({ ...s, wsConnected: false }))
      reconnectTimer.current = setTimeout(() => connectRef.current(), RECONNECT_DELAY)
    }

    ws.onerror = () => {
      ws.close()
    }
  }, [])

  useEffect(() => {
    connectRef.current = connect
  }, [connect])

  useEffect(() => {
    connect()
    return () => {
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current)
      wsRef.current?.close()
    }
  }, [connect])

  const resetPrintState = useCallback(() => {
    setState((s) => ({
      ...s,
      status: 'idle',
      linesSent: 0,
      linesTotal: 0,
      timeRemainingS: null,
      extrusionRate: 100
    }))
  }, [])

  return { ...state, resetPrintState }
}
