import { useState } from 'react'
import { confirmPrintAnyway, type ErrorNotice } from '../printAnyway'

interface ErrorBannerProps {
  notice: ErrorNotice
  onClose: () => void
  className?: string
}

// An error, dismissable. For a print that leaves the bed limits it offers
// "Print anyway", which asks first (see printAnyway.ts).
export function ErrorBanner({
  notice,
  onClose,
  className = ''
}: ErrorBannerProps): React.JSX.Element {
  const [busy, setBusy] = useState(false)

  const printAnyway = async (): Promise<void> => {
    setBusy(true)
    try {
      // The retry reports its own result (a new notice on failure)
      await confirmPrintAnyway(notice)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      role="alert"
      className={`px-4 py-2 rounded-lg text-sm flex items-start justify-between gap-3 bg-danger-muted text-danger ${className}`}
    >
      <pre className="whitespace-pre-wrap break-all font-sans overflow-y-auto max-h-40 flex-1">
        {notice.message}
      </pre>
      {notice.printAnyway && (
        <button
          onClick={printAnyway}
          disabled={busy}
          className="shrink-0 px-3 py-1 rounded-lg text-xs font-semibold text-white transition-all active:scale-95 disabled:opacity-40 bg-danger-strong"
        >
          {busy ? 'Print anyway…' : 'Print anyway'}
        </button>
      )}
      <button onClick={onClose} className="font-bold text-lg leading-none shrink-0">
        &times;
      </button>
    </div>
  )
}
