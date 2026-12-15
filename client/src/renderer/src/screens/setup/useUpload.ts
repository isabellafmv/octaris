import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api'
import { errorNotice, type ErrorNotice } from '../../printAnyway'
import { usePrinter } from '../../stores/printer'
import { sliceOptions, usePrintSettings } from '../../stores/printSettings'
import type { GcodeKind, UploadResult } from '../../types'
import { gcodeKind, needsChangesFor, type NeedsChangesChoices } from './needsChanges'

export type UploadMode = 'stl' | 'gcode'

export interface Upload {
  mode: UploadMode
  stlFile: File | null
  gcodeFile: File | null
  // True while slicing an STL or processing a G-code file
  slicing: boolean
  result: UploadResult | null
  // The loaded program was loaded in the last session (no file picked here)
  restored: boolean
  // G-code only: post-process the file, or send it as uploaded
  needsChanges: boolean
  canSlice: boolean
  changeMode: (mode: UploadMode) => void
  selectStl: (file: File) => void
  slice: () => Promise<void>
  uploadGcode: (file: File) => Promise<void>
  reprocessGcode: () => Promise<void>
  setNeedsChanges: (needsChanges: boolean) => void
  // Unload the loaded program (also for the next start)
  clear: () => Promise<void>
}

// File selection, slicing and the processed result for the Setup screen.
// Print settings are read when slicing starts, not subscribed to. A load
// that leaves the bed is reported with "Print anyway" (see printAnyway.ts).
export function useUpload(setError: (notice: ErrorNotice | string | null) => void): Upload {
  const [mode, setMode] = useState<UploadMode>('stl')
  const [stlFile, setStlFile] = useState<File | null>(null)
  const [gcodeFile, setGcodeFile] = useState<File | null>(null)
  const [slicing, setSlicing] = useState(false)
  const [result, setResult] = useState<UploadResult | null>(null)
  const [restored, setRestored] = useState(false)
  // The "Needs changes" choice per file type, kept across restarts
  // (settings.json); `kind` is the type of the file picked (or last picked)
  const [choices, setChoices] = useState<NeedsChangesChoices>({})
  const [kind, setKind] = useState<GcodeKind>('gcode')
  const needsChanges = needsChangesFor(kind, choices)

  // Switching the printer profile unloads the print on the backend. Not the
  // first profile seen: that is the one the restored program was loaded for.
  const profileId = usePrinter((s) => s.profile?.id)
  const lastProfile = useRef<string | undefined>(undefined)
  useEffect(() => {
    if (lastProfile.current !== undefined && lastProfile.current !== profileId) {
      setResult(null)
      setRestored(false)
    }
    lastProfile.current = profileId
  }, [profileId])

  // At launch: the saved choices, and the program still loaded (from the
  // last session, or loaded in another window)
  useEffect(() => {
    let cancelled = false
    api
      .getSettings()
      .then((settings) => !cancelled && setChoices(settings.gcode_needs_changes ?? {}))
      .catch(() => {})
    api
      .getProgram()
      .then(({ program, restore_error }) => {
        if (cancelled) return
        if (restore_error) setError(restore_error)
        if (!program) return
        setMode(program.source === 'stl' ? 'stl' : 'gcode')
        setKind(gcodeKind(program.filename))
        const loadedChoice = program.needs_changes
        if (loadedChoice != null) {
          const loadedKind = gcodeKind(program.filename)
          setChoices((saved) => ({ ...saved, [loadedKind]: loadedChoice }))
        }
        usePrintSettings.getState().setSelectedNozzles(program.nozzles)
        setResult(program)
        setRestored(program.restored ?? false)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [setError])

  const changeMode = (next: UploadMode): void => {
    setMode(next)
    setResult(null)
    setRestored(false)
    setError(null)
    setStlFile(null)
    setGcodeFile(null)
  }

  const selectStl = (file: File): void => {
    setStlFile(file)
    setResult(null)
    setRestored(false)
  }

  const sliceWith = useCallback(
    async (ignoreBedLimits: boolean) => {
      if (!stlFile) return
      setSlicing(true)
      setResult(null)
      setRestored(false)
      setError(null)
      try {
        const settings = usePrintSettings.getState()
        setResult(
          await api.upload(
            stlFile,
            settings.selectedNozzles,
            sliceOptions(settings),
            ignoreBedLimits
          )
        )
      } catch (e) {
        setError(
          errorNotice(e, 'Slicing failed. Check that CuraEngine is installed.', () =>
            sliceWith(true)
          )
        )
      } finally {
        setSlicing(false)
      }
    },
    [stlFile, setError]
  )

  const slice = useCallback(() => sliceWith(false), [sliceWith])

  const sendGcode = useCallback(
    async (file: File, changes: boolean, ignoreBedLimits = false): Promise<void> => {
      setGcodeFile(file)
      setResult(null)
      setRestored(false)
      setError(null)
      setSlicing(true)
      try {
        const nozzles = usePrintSettings.getState().selectedNozzles
        setResult(await api.uploadGcode(file, nozzles, changes, ignoreBedLimits))
      } catch (e) {
        setError(errorNotice(e, 'Processing failed.', () => sendGcode(file, changes, true)))
      } finally {
        setSlicing(false)
      }
    },
    [setError]
  )

  // A new file is loaded the way last chosen for its type
  const uploadGcode = useCallback(
    (file: File) => {
      const fileKind = gcodeKind(file.name)
      setKind(fileKind)
      return sendGcode(file, needsChangesFor(fileKind, choices))
    },
    [sendGcode, choices]
  )

  const reprocessGcode = useCallback(async () => {
    if (!gcodeFile) return
    await sendGcode(gcodeFile, needsChanges)
  }, [gcodeFile, sendGcode, needsChanges])

  // Kept for this file type, here and across restarts; a file already picked
  // is loaded again the new way
  const setNeedsChanges = (next: boolean): void => {
    const updated: Record<string, boolean> = { ...choices, [kind]: next }
    setChoices(updated)
    api.saveSettings({ gcode_needs_changes: updated }).catch(() => {})
    if (gcodeFile && !slicing) void sendGcode(gcodeFile, next)
  }

  const clear = useCallback(async () => {
    setError(null)
    try {
      await api.clearProgram()
      setResult(null)
      setRestored(false)
      setStlFile(null)
      setGcodeFile(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Clearing the program failed')
    }
  }, [setError])

  return {
    mode,
    stlFile,
    gcodeFile,
    slicing,
    result,
    restored,
    needsChanges,
    canSlice: stlFile !== null && !slicing,
    changeMode,
    selectStl,
    slice,
    uploadGcode,
    reprocessGcode,
    setNeedsChanges,
    clear
  }
}
