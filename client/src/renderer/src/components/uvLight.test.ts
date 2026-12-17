import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { UV_DEBOUNCE_MS, debounce, parsePercent, percentToPwm, stateLabel } from './uvLight'

describe('percent to PWM', () => {
  it('converts as M355 P', () => {
    expect(percentToPwm(0)).toBe(0)
    expect(percentToPwm(1)).toBe(3)
    expect(percentToPwm(50)).toBe(128)
    expect(percentToPwm(100)).toBe(255)
    // Halves round up, as on the backend
    expect(percentToPwm(30)).toBe(77)
    expect(percentToPwm(10)).toBe(26)
  })

  it('clamps out of range values', () => {
    expect(percentToPwm(-5)).toBe(0)
    expect(percentToPwm(150)).toBe(255)
    expect(percentToPwm(Infinity)).toBe(255)
    expect(percentToPwm(-Infinity)).toBe(0)
    expect(percentToPwm(NaN)).toBe(0)
  })
})

describe('the brightness field', () => {
  it('takes a whole percent', () => {
    expect(parsePercent('50')).toBe(50)
    expect(parsePercent(' 0 ')).toBe(0)
    expect(parsePercent('100')).toBe(100)
    expect(parsePercent('12.6')).toBe(13)
    expect(parsePercent('12,4')).toBe(12)
  })

  it('refuses anything else', () => {
    expect(parsePercent('')).toBeNull()
    expect(parsePercent('101')).toBeNull()
    expect(parsePercent('-1')).toBeNull()
    expect(parsePercent('abc')).toBeNull()
    expect(parsePercent('5%')).toBeNull()
  })
})

describe('the state label', () => {
  it('says unknown until read back', () => {
    expect(stateLabel(null)).toBe('Unknown')
    expect(stateLabel(true)).toBe('On')
    expect(stateLabel(false)).toBe('Off')
  })
})

describe('the slider debounce', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => vi.useRealTimers())

  it('sends only the last value, once the slider rests', () => {
    const send = vi.fn()
    const d = debounce<number>(send)
    d.push(10)
    vi.advanceTimersByTime(100)
    d.push(20)
    vi.advanceTimersByTime(100)
    d.push(30)
    expect(d.pending()).toBe(true)
    vi.advanceTimersByTime(UV_DEBOUNCE_MS - 1)
    expect(send).not.toHaveBeenCalled()
    vi.advanceTimersByTime(1)
    expect(send).toHaveBeenCalledTimes(1)
    expect(send).toHaveBeenCalledWith(30)
    expect(d.pending()).toBe(false)
  })

  it('waits about 200 ms', () => {
    expect(UV_DEBOUNCE_MS).toBe(200)
  })

  it('sends again after the next run', () => {
    const send = vi.fn()
    const d = debounce<number>(send)
    d.push(1)
    vi.advanceTimersByTime(UV_DEBOUNCE_MS)
    d.push(2)
    d.push(3)
    vi.advanceTimersByTime(UV_DEBOUNCE_MS)
    expect(send.mock.calls).toEqual([[1], [3]])
  })

  it('flush sends the waiting value at once, cancel drops it', () => {
    const send = vi.fn()
    const d = debounce<number>(send)
    d.push(40)
    d.flush()
    expect(send).toHaveBeenCalledWith(40)
    d.flush() // nothing waiting
    expect(send).toHaveBeenCalledTimes(1)

    d.push(50)
    d.cancel()
    vi.advanceTimersByTime(UV_DEBOUNCE_MS * 2)
    expect(send).toHaveBeenCalledTimes(1)
  })
})
