import type { PortGroup, PortInfo } from '../types'

// How the port list is split up, in the order the backend sorts the ports.
// "other" ports (Bluetooth, the computer's own) are shown greyed.
export const PORT_GROUPS: { group: PortGroup; label: string }[] = [
  { group: 'printer', label: 'Printer boards' },
  { group: 'usb', label: 'Other USB serial ports' },
  { group: 'other', label: 'Other ports' }
]

// "COM3 · STM32 (Octopus)"; just the device when the label adds nothing
export function portOptionLabel(port: PortInfo): string {
  return port.label && port.label !== port.device ? `${port.device} · ${port.label}` : port.device
}

// The port to select in the list: the one selected already, if it is still
// there; else the last one that connected, if it is there; else the first
// likely printer; else the first port ('' when there is none).
export function preselectPort(
  ports: PortInfo[],
  lastPort: string | null | undefined,
  current = ''
): string {
  const listed = (device: string | null | undefined): device is string =>
    !!device && ports.some((p) => p.device === device)
  if (listed(current)) return current
  if (listed(lastPort)) return lastPort
  return (ports.find((p) => p.likely_printer) ?? ports[0])?.device ?? ''
}
