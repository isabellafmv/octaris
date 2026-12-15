import { create } from 'zustand'
import type { SerialLogEntry } from '../types'

export const MAX_LOG_ENTRIES = 200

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
      const updated = [...s.entries, entry]
      return {
        entries: updated.length > MAX_LOG_ENTRIES ? updated.slice(-MAX_LOG_ENTRIES) : updated
      }
    }),
  clear: () => set({ entries: [] })
}))
