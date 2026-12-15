import { describe, expect, it } from 'vitest'
import { gcodeKind, needsChangesFor } from './needsChanges'

describe('needsChangesFor', () => {
  it("defaults to Doesn't need changes for .txt and Needs changes for .gcode", () => {
    expect(needsChangesFor(gcodeKind('flow.TXT'), {})).toBe(false)
    expect(needsChangesFor(gcodeKind('cube.gcode'), {})).toBe(true)
    expect(needsChangesFor(gcodeKind('cube.gco'), {})).toBe(true)
  })

  it('remembers the last choice for each file type', () => {
    const saved = { txt: true, gcode: false }
    expect(needsChangesFor('txt', saved)).toBe(true)
    expect(needsChangesFor('gcode', saved)).toBe(false)
    // One type's choice leaves the other's default alone
    expect(needsChangesFor('gcode', { txt: true })).toBe(true)
  })
})
