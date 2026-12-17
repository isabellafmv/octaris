import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useUv } from '../stores/uv'
import { UNSUPPORTED_MESSAGE, debounce, parsePercent, percentToPwm, stateLabel } from './uvLight'

const errorMessage = (e: unknown, fallback: string): string =>
  e instanceof Error ? e.message : fallback

interface UvLightPanelProps {
  printerConnected: boolean
  onError: (msg: string) => void
  className?: string
}

// The Printess 2.0's UV light: On/Off and the brightness, 0–100 %. Shown
// only while the profile has one and "Has UV light" is ticked (Edit setup).
// Works during a print: M355 moves nothing. Stop, Disconnect and quitting
// turn it off.
export function UvLightPanel({
  printerConnected,
  onError,
  className = ''
}: UvLightPanelProps): React.JSX.Element | null {
  const state = useUv((s) => s.state)
  // The brightness being chosen, until it has gone out; null: the light's
  const [draft, setDraft] = useState<number | null>(null)
  // The number field's text while it is typed in
  const [fieldText, setFieldText] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  // The send reads the light's state when it fires, not when it was made
  const lightOn = state?.on === true
  const onRef = useRef(lightOn)
  const onErrorRef = useRef(onError)
  useEffect(() => {
    onRef.current = lightOn
    onErrorRef.current = onError
  }, [lightOn, onError])

  const [sender] = useState(() =>
    debounce<number>((brightness) => {
      // On: the new brightness goes to the printer; off: it is only remembered
      const request = onRef.current
        ? api.setUv(true, brightness)
        : api.saveSettings({ uv_brightness: brightness })
      request
        .catch((e) => onErrorRef.current(errorMessage(e, 'Could not set the UV brightness')))
        .finally(() => setDraft((d) => (d === brightness ? null : d)))
    })
  )
  useEffect(() => () => sender.cancel(), [sender])

  if (!state?.available) return null

  const value = draft ?? state.brightness
  const disabled = !printerConnected || busy
  const why = printerConnected ? undefined : 'Connect the printer first'

  const choose = (brightness: number): void => {
    setDraft(brightness)
    sender.push(brightness)
  }

  const toggle = async (): Promise<void> => {
    // A brightness still waiting goes with the switch
    sender.cancel()
    setBusy(true)
    try {
      await api.setUv(state.on !== true, value)
    } catch (e) {
      onError(errorMessage(e, 'Could not switch the UV light'))
    } finally {
      setDraft(null)
      setBusy(false)
    }
  }

  const fieldValue = parsePercent(fieldText ?? '')
  const fieldInvalid = fieldText !== null && fieldValue === null

  return (
    <div className={`rounded-2xl px-4 py-3 bg-surface-card ${className}`}>
      <div className="flex items-center justify-between gap-3">
        <span className="text-xs font-semibold tracking-widest uppercase text-text-muted">
          UV light
        </span>
        {state.supported !== false && (
          <span title={why} className="flex items-center gap-2">
            <span className="text-[10px] font-semibold tracking-widest uppercase text-text-muted">
              {stateLabel(state.on)}
            </span>
            <button
              role="switch"
              aria-checked={state.on === true}
              aria-label="UV light on"
              onClick={toggle}
              disabled={disabled}
              className={`relative w-10 h-5 rounded-full transition-colors disabled:opacity-40 ${
                state.on ? 'bg-primary' : 'bg-border'
              }`}
            >
              <span
                className={`absolute top-0.5 w-4 h-4 rounded-full bg-white shadow transition-all ${
                  state.on ? 'left-[22px]' : 'left-0.5'
                }`}
              />
            </button>
          </span>
        )}
      </div>

      {state.supported === false ? (
        <p className="mt-2 text-xs text-danger">{UNSUPPORTED_MESSAGE}</p>
      ) : (
        <div className="mt-3 flex items-center gap-3" title={why}>
          <input
            type="range"
            min={0}
            max={100}
            step={1}
            value={value}
            onChange={(e) => choose(Number(e.target.value))}
            disabled={disabled}
            aria-label="UV brightness in percent"
            className="flex-1 accent-[var(--color-primary)] disabled:opacity-40"
          />
          <label className="flex items-center gap-1 text-xs text-text-muted">
            <input
              value={fieldText ?? String(value)}
              onChange={(e) => {
                setFieldText(e.target.value)
                const parsed = parsePercent(e.target.value)
                if (parsed !== null) choose(parsed)
              }}
              onBlur={() => setFieldText(null)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') sender.flush()
              }}
              disabled={disabled}
              inputMode="numeric"
              aria-label="UV brightness, percent"
              aria-invalid={fieldInvalid}
              title={fieldInvalid ? 'A whole number from 0 to 100' : undefined}
              className={`w-12 px-1.5 py-1 rounded-md text-xs text-center outline-none bg-surface text-text border ${
                fieldInvalid ? 'border-danger text-danger' : 'border-border'
              } disabled:opacity-50`}
            />
            %
          </label>
        </div>
      )}
      {state.supported !== false && (
        <p className="mt-1 text-[10px] text-text-subtle">
          {printerConnected
            ? `M355 P${percentToPwm(value)}. Turns off on Stop, Disconnect and quitting.`
            : 'Connect the printer to switch the UV light.'}
        </p>
      )}
    </div>
  )
}

// Take Over: the UV light on at its last brightness, or off
export function UvQuickButtons({
  printerConnected,
  onError
}: {
  printerConnected: boolean
  onError: (msg: string) => void
}): React.JSX.Element | null {
  const state = useUv((s) => s.state)
  const [busy, setBusy] = useState(false)
  if (!state?.available) return null
  if (state.supported === false)
    return <p className="px-4 pt-3 text-[10px] text-danger">{UNSUPPORTED_MESSAGE}</p>

  const send = async (on: boolean): Promise<void> => {
    setBusy(true)
    try {
      await api.setUv(on)
    } catch (e) {
      onError(errorMessage(e, 'Could not switch the UV light'))
    } finally {
      setBusy(false)
    }
  }
  const buttonClass =
    'flex-1 px-2 py-1.5 rounded-lg text-xs font-semibold transition-all active:scale-95 disabled:opacity-40'

  return (
    <div className="px-4 pt-3">
      <p className="mb-1.5 text-[10px] font-semibold tracking-widest uppercase text-text-muted">
        UV light · {stateLabel(state.on)}
      </p>
      <div className="flex gap-2">
        <button
          onClick={() => send(true)}
          disabled={!printerConnected || busy}
          className={`${buttonClass} bg-primary text-white`}
        >
          On ({state.brightness} %)
        </button>
        <button
          onClick={() => send(false)}
          disabled={!printerConnected || busy}
          className={`${buttonClass} bg-surface-sunken text-text`}
        >
          Off
        </button>
      </div>
    </div>
  )
}
