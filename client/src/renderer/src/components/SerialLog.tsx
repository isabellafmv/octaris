import { useEffect, useRef, useState } from 'react'
import type { SerialLogEntry } from '../types'

interface SerialLogProps {
  entries: SerialLogEntry[]
  onClear: () => void
}

export function SerialLog({ entries, onClear }: SerialLogProps): React.JSX.Element {
  const containerRef = useRef<HTMLDivElement>(null)
  const [autoScroll, setAutoScroll] = useState(true)

  // Auto-scroll to bottom on new entries (unless user scrolled up)
  useEffect(() => {
    if (autoScroll && containerRef.current) {
      containerRef.current.scrollTop = containerRef.current.scrollHeight
    }
  }, [entries, autoScroll])

  const handleScroll = (): void => {
    if (!containerRef.current) return
    const { scrollTop, scrollHeight, clientHeight } = containerRef.current
    // If user is within 40px of bottom, keep auto-scrolling
    const atBottom = scrollHeight - scrollTop - clientHeight < 40
    setAutoScroll(atBottom)
  }

  const formatTime = (iso: string): string => {
    try {
      const d = new Date(iso)
      return d.toLocaleTimeString('en-GB', {
        hour12: false,
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
      })
    } catch {
      return ''
    }
  }

  return (
    <div className="flex flex-col h-full">
      <div className="flex items-center justify-between px-3 py-2 border-b shrink-0 bg-surface-card border-border">
        <h3 className="text-xs font-semibold uppercase tracking-widest text-text-muted">
          Serial Log
        </h3>
        <div className="flex items-center gap-2">
          {!autoScroll && (
            <button
              onClick={() => {
                setAutoScroll(true)
                if (containerRef.current) {
                  containerRef.current.scrollTop = containerRef.current.scrollHeight
                }
              }}
              className="text-xs px-2 py-1 rounded transition-opacity active:opacity-60 bg-border text-text-secondary"
            >
              ↓ Scroll to bottom
            </button>
          )}
          <button
            onClick={() => {
              const text = entries
                .map(
                  (e) =>
                    `${formatTime(e.timestamp)} ${e.direction === 'sent' ? '>' : '<'} ${e.content}`
                )
                .join('\n')
              navigator.clipboard.writeText(text)
            }}
            className="text-xs px-2 py-1 rounded transition-opacity active:opacity-60 bg-border text-text-secondary"
          >
            Copy All
          </button>
          <button
            onClick={onClear}
            className="text-xs px-2 py-1 rounded transition-opacity active:opacity-60 bg-border text-text-secondary"
          >
            Clear
          </button>
        </div>
      </div>
      <div
        ref={containerRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto p-3 font-mono text-sm leading-relaxed select-text cursor-text bg-surface"
      >
        {entries.length === 0 ? (
          <p className="italic text-text-subtle">No serial activity yet...</p>
        ) : (
          entries.map((entry, i) => (
            <div key={i} className="flex gap-2">
              <span className="shrink-0 text-text-subtle">{formatTime(entry.timestamp)}</span>
              <span className={entry.direction === 'sent' ? 'text-primary' : 'text-warning'}>
                {entry.direction === 'sent' ? '›' : '‹'}
              </span>
              <span
                className={
                  entry.direction === 'sent'
                    ? 'text-primary'
                    : /^error/i.test(entry.content)
                      ? 'text-danger'
                      : 'text-text'
                }
              >
                {entry.content}
              </span>
            </div>
          ))
        )}
      </div>
    </div>
  )
}
