import { create } from 'zustand'
import type { SerialLogEntry } from '../types'

export const MAX_LOG_ENTRIES = 200

// The printer's "ok" ack of a command ("ok", or "ok N12 P15 B3" with
// numbered lines and ADVANCED_OK). It comes after every command, so it is
// left out of the log; errors, and any other reply, are kept.
export function isAck(entry: SerialLogEntry): boolean {
  return entry.direction === 'received' && /^ok\b/i.test(entry.content.trim())
}

interface SerialLogState {
  entries: SerialLogEntry[]
  append: (entry: SerialLogEntry) => void
  clear: () => void
}

// Kept outside the websocket hook's state: a line arrives for every command
// sent or received, and only the Logs screen needs to re-render for it.
// In memory only, never persisted and never filled from the backend's
// buffer: every launch (every new window) starts with an empty log, and
// reconnecting the printer within one keeps it.
export const useSerialLog = create<SerialLogState>()((set) => ({
  entries: [],
  append: (entry) =>
    set((s) => {
      if (isAck(entry)) return s
      const updated = [...s.entries, entry]
      return {
        entries: updated.length > MAX_LOG_ENTRIES ? updated.slice(-MAX_LOG_ENTRIES) : updated
      }
    }),
  clear: () => set({ entries: [] })
}))
