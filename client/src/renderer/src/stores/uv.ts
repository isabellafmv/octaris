import { create } from 'zustand'
import type { UvState } from '../types'

// The UV light (Printess 2.0), from the snapshot and uv events: every
// window shows the same. null until the first snapshot.
interface UvStore {
  state: UvState | null
  setState: (state: UvState | null) => void
}

export const useUv = create<UvStore>()((set) => ({
  state: null,
  setState: (state) => set({ state })
}))
