import { ApiError } from './api'

// Asked before a print that leaves the bed limits goes ahead
export const PRINT_ANYWAY_QUESTION =
  'The print leaves the bed limits. Make sure nothing is in the way. Print anyway?'

// An error to show, and what "Print anyway" does for it, if it is offered
// (the print leaves the bed limits)
export interface ErrorNotice {
  message: string
  printAnyway?: () => void | Promise<void>
}

// The print leaves the bed limits: the user may print it anyway
export function leavesBed(e: unknown): boolean {
  return e instanceof ApiError && e.code === 'bed_limits'
}

// The notice for a failed load or start: with "Print anyway" (`retry` with
// the bed check skipped) when it left the bed
export function errorNotice(
  e: unknown,
  fallback: string,
  retry: () => void | Promise<void>
): ErrorNotice {
  const message = e instanceof Error && e.message ? e.message : fallback
  return leavesBed(e) ? { message, printAnyway: retry } : { message }
}

// "Print anyway" clicked: asks first; runs `notice.printAnyway` if confirmed
export async function confirmPrintAnyway(
  notice: ErrorNotice,
  confirm: (question: string) => boolean = window.confirm
): Promise<boolean> {
  if (!notice.printAnyway || !confirm(PRINT_ANYWAY_QUESTION)) return false
  await notice.printAnyway()
  return true
}
