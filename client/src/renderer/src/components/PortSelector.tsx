import { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import type { PortInfo } from '../types'
import { PORT_GROUPS, portOptionLabel, preselectPort } from './ports'

interface PortSelectorProps {
  connected: boolean
  port: string | null
  // The connected printer's firmware, from M115 ("Marlin 2.1.2.4")
  firmware: string | null
  onError: (msg: string) => void
}

export function PortSelector({
  connected,
  port,
  firmware,
  onError
}: PortSelectorProps): React.JSX.Element {
  const [ports, setPorts] = useState<PortInfo[]>([])
  const [selected, setSelected] = useState('')
  const [loading, setLoading] = useState(false)

  // Every port is listed, known printer boards first; the last port that
  // connected is preselected when it is there
  const refresh = useCallback(async () => {
    try {
      const data = await api.getPorts()
      setPorts(data.ports)
      setSelected((current) => preselectPort(data.ports, data.last_port, current))
    } catch {
      onError('Could not list serial ports')
    }
  }, [onError])

  useEffect(() => {
    refresh()
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  const handleConnect = async (): Promise<void> => {
    if (!selected) return
    setLoading(true)
    try {
      await api.connect(selected)
    } catch {
      onError('Printer not found. Check the USB cable and try again.')
    } finally {
      setLoading(false)
    }
  }

  const handleDisconnect = async (): Promise<void> => {
    try {
      await api.disconnect()
    } catch {
      onError('Failed to disconnect')
    }
  }

  if (connected) {
    return (
      <div className="flex items-center gap-2">
        <div className="flex items-center gap-1.5">
          <div className="w-1.5 h-1.5 rounded-full bg-primary" />
          <span className="text-xs font-medium text-text">{port || 'Connected'}</span>
          <span
            className="text-xs text-text-muted"
            title="The firmware, as the printer reports it (M115)"
          >
            {firmware ?? 'Firmware unknown'}
          </span>
        </div>
        <button
          onClick={handleDisconnect}
          className="text-xs px-2.5 py-1 rounded-lg font-medium transition-all active:scale-95 bg-surface-sunken text-text-secondary"
        >
          Disconnect
        </button>
      </div>
    )
  }

  const selectedPort = ports.find((p) => p.device === selected)

  return (
    <div className="flex items-center gap-2">
      <select
        value={selected}
        onChange={(e) => setSelected(e.target.value)}
        title={selectedPort?.description || undefined}
        className={`text-xs px-2.5 py-1.5 rounded-lg border outline-none border-border bg-white max-w-64 ${
          selectedPort && selectedPort.group === 'other' ? 'text-text-subtle' : 'text-text'
        }`}
      >
        {ports.length === 0 && <option value="">No ports found</option>}
        {PORT_GROUPS.map(({ group, label }) => {
          const inGroup = ports.filter((p) => p.group === group)
          if (inGroup.length === 0) return null
          return (
            <optgroup key={group} label={label}>
              {inGroup.map((p) => (
                <option
                  key={p.device}
                  value={p.device}
                  title={p.description || undefined}
                  // Greyed, but still selectable
                  className={group === 'other' ? 'text-text-subtle' : 'text-text'}
                >
                  {portOptionLabel(p)}
                </option>
              ))}
            </optgroup>
          )
        })}
      </select>

      <button
        onClick={refresh}
        className="text-xs px-2 py-1.5 rounded-lg border transition-all active:scale-95 border-border bg-white text-text-secondary"
        title="Refresh ports"
      >
        ↺
      </button>

      <button
        onClick={handleConnect}
        disabled={!selected || loading}
        className="text-xs px-3 py-1.5 rounded-lg font-semibold text-white transition-all active:scale-95 disabled:opacity-40 bg-primary"
      >
        {loading ? 'Connecting…' : 'Connect'}
      </button>
    </div>
  )
}
