// The Printess 2.0's UV light (M355): percent to PWM as the backend does it,
// the brightness field, and the slider's debounced sending.

// How long the slider has to rest before its value goes out
export const UV_DEBOUNCE_MS = 200

export const UNSUPPORTED_MESSAGE =
  "This printer's firmware doesn't support M355 (CASE_LIGHT_ENABLE)"

// M355's P for a brightness in percent: round(percent * 255 / 100), clamped
// to 0..255 (the backend sends the same)
export function percentToPwm(percent: number): number {
  if (Number.isNaN(percent)) return 0
  return Math.max(0, Math.min(255, Math.round((percent * 255) / 100)))
}

// The number field: a whole percent 0..100, or null if it isn't one
export function parsePercent(text: string): number | null {
  const trimmed = text.trim().replace(',', '.')
  if (trimmed === '' || !/^-?\d+(\.\d*)?$/.test(trimmed)) return null
  const value = Math.round(Number(trimmed))
  return value < 0 || value > 100 ? null : value
}

// Sends only the last of a quick run of values, once they have rested for
// `delayMs`; flush() sends a waiting one now, cancel() drops it.
export interface Debouncer<T> {
  push: (value: T) => void
  flush: () => void
  cancel: () => void
  pending: () => boolean
}

export function debounce<T>(
  send: (value: T) => void,
  delayMs: number = UV_DEBOUNCE_MS
): Debouncer<T> {
  let timer: ReturnType<typeof setTimeout> | null = null
  let waiting: { value: T } | null = null
  const fire = (): void => {
    timer = null
    const item = waiting
    waiting = null
    if (item) send(item.value)
  }
  return {
    push: (value) => {
      waiting = { value }
      if (timer !== null) clearTimeout(timer)
      timer = setTimeout(fire, delayMs)
    },
    flush: () => {
      if (timer !== null) clearTimeout(timer)
      fire()
    },
    cancel: () => {
      if (timer !== null) clearTimeout(timer)
      timer = null
      waiting = null
    },
    pending: () => waiting !== null
  }
}

// The switch's label for the light's state (null: not known yet)
export function stateLabel(on: boolean | null): string {
  if (on === null) return 'Unknown'
  return on ? 'On' : 'Off'
}
