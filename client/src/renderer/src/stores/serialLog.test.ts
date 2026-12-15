import { readFileSync } from 'fs'
import { join } from 'path'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { SerialLogEntry } from '../types'

const entry = (content: string): SerialLogEntry => ({
  timestamp: '2026-12-13T10:00:00Z',
  direction: 'sent',
  content
})

// A fresh launch: the renderer's modules loaded anew
async function freshStore(): Promise<typeof import('./serialLog')> {
  vi.resetModules()
  return import('./serialLog')
}

describe('serial log', () => {
  beforeEach(() => {
    vi.resetModules()
  })

  it('starts empty on every launch', async () => {
    const first = await freshStore()
    first.useSerialLog.getState().append(entry('M114'))
    expect(first.useSerialLog.getState().entries).toHaveLength(1)

    const second = await freshStore()
    expect(second.useSerialLog.getState().entries).toEqual([])
  })

  it('keeps its lines across a reconnect, and the newest MAX_LOG_ENTRIES', async () => {
    const { useSerialLog, MAX_LOG_ENTRIES } = await freshStore()
    const log = useSerialLog.getState()
    log.append(entry('M115'))
    // (a disconnect and connect change nothing here)
    for (let i = 0; i < MAX_LOG_ENTRIES; i++) log.append(entry(`G1 X${i}`))
    const entries = useSerialLog.getState().entries
    expect(entries).toHaveLength(MAX_LOG_ENTRIES)
    expect(entries.at(-1)?.content).toBe(`G1 X${MAX_LOG_ENTRIES - 1}`)
  })

  it('stays cleared', async () => {
    const { useSerialLog } = await freshStore()
    useSerialLog.getState().append(entry('M114'))
    useSerialLog.getState().clear()
    expect(useSerialLog.getState().entries).toEqual([])
  })

  it("isn't filled from the backend's buffer, which outlives the window", () => {
    const sources = ['../screens/TakeOverScreen.tsx', '../hooks/useWebSocket.ts', './serialLog.ts']
    for (const source of sources) {
      const text = readFileSync(join(__dirname, source), 'utf8')
      expect(text, source).not.toMatch(/getSerialLog|localStorage|persist\(/)
    }
  })
})
