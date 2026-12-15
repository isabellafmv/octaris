import type { GcodeKind } from '../../types'

// The "Needs changes" choice saved per file type (settings.json)
export type NeedsChangesChoices = Partial<Record<GcodeKind, boolean>>

// .txt files (PrintessFlow and other lab files); .gcode and .gco otherwise
export function gcodeKind(filename: string): GcodeKind {
  return filename.toLowerCase().endsWith('.txt') ? 'txt' : 'gcode'
}

// Whether a file of `kind` is post-processed: the last choice for that type,
// or the first time, "Doesn't need changes" for .txt (lab files are sent as
// uploaded) and "Needs changes" for .gcode (sliced files are converted).
export function needsChangesFor(kind: GcodeKind, saved: NeedsChangesChoices): boolean {
  return saved[kind] ?? kind === 'gcode'
}
