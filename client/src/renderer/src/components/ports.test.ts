import { describe, expect, it } from 'vitest'
import type { PortInfo } from '../types'
import { portOptionLabel, preselectPort } from './ports'

const port = (device: string, group: PortInfo['group'], label = 'Serial port'): PortInfo => ({
  device,
  description: '',
  label,
  group,
  likely_printer: group === 'printer'
})

const PORTS = [
  port('COM3', 'printer', 'STM32 (Octopus)'),
  port('COM8', 'printer', 'Duet'),
  port('COM7', 'usb', 'USB Serial Device (COM7)'),
  port('COM5', 'other', 'Standard Serial over Bluetooth link (COM5)')
]

describe('preselectPort', () => {
  it('preselects the last port that connected when it is listed', () => {
    expect(preselectPort(PORTS, 'COM8')).toBe('COM8')
    expect(preselectPort(PORTS, 'COM5')).toBe('COM5') // even a greyed one
  })

  it('falls back to the first likely printer when the last port is gone', () => {
    expect(preselectPort(PORTS, 'COM9')).toBe('COM3')
    expect(preselectPort(PORTS, null)).toBe('COM3')
  })

  it('takes the first port when none is a likely printer', () => {
    expect(preselectPort([port('COM1', 'other'), port('COM7', 'usb')], null)).toBe('COM1')
  })

  it('keeps the port picked by hand on a refresh', () => {
    expect(preselectPort(PORTS, 'COM8', 'COM7')).toBe('COM7')
    expect(preselectPort(PORTS, 'COM8', 'COM2')).toBe('COM8') // unplugged
  })

  it('is empty without ports', () => {
    expect(preselectPort([], 'COM8')).toBe('')
  })
})

describe('portOptionLabel', () => {
  it('names the board next to the device', () => {
    expect(portOptionLabel(PORTS[1])).toBe('COM8 · Duet')
    expect(portOptionLabel(port('/dev/x', 'other', '/dev/x'))).toBe('/dev/x')
  })
})
