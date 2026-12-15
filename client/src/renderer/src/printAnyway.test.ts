import { describe, expect, it, vi } from 'vitest'
import { ApiError } from './api'
import { PRINT_ANYWAY_QUESTION, confirmPrintAnyway, errorNotice } from './printAnyway'

describe('errorNotice', () => {
  it('offers Print anyway only when the print leaves the bed', () => {
    const retry = vi.fn()
    const bed = errorNotice(new ApiError('The print leaves the bed', 'bed_limits'), 'x', retry)
    expect(bed).toEqual({ message: 'The print leaves the bed', printAnyway: retry })

    const travel = errorNotice(new ApiError('This print needs 50 mm of plunger travel'), 'x', retry)
    expect(travel).toEqual({ message: 'This print needs 50 mm of plunger travel' })
    expect(errorNotice('boom', 'Failed to start print', retry)).toEqual({
      message: 'Failed to start print'
    })
  })
})

describe('confirmPrintAnyway', () => {
  it('asks, and prints only once confirmed', async () => {
    const printAnyway = vi.fn()
    const notice = { message: 'leaves the bed', printAnyway }

    const no = vi.fn(() => false)
    expect(await confirmPrintAnyway(notice, no)).toBe(false)
    expect(no).toHaveBeenCalledWith(PRINT_ANYWAY_QUESTION)
    expect(printAnyway).not.toHaveBeenCalled()

    expect(await confirmPrintAnyway(notice, () => true)).toBe(true)
    expect(printAnyway).toHaveBeenCalledOnce()
  })

  it('does nothing for an error it is not offered for', async () => {
    const confirm = vi.fn(() => true)
    expect(await confirmPrintAnyway({ message: 'not calibrated' }, confirm)).toBe(false)
    expect(confirm).not.toHaveBeenCalled()
  })
})
