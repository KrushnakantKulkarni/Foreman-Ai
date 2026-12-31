import { useEffect, useRef, useState, type FormEvent } from 'react'

const empty = { name: '', email: '', reason: '', website: '' }

export default function DemoRequestForm() {
  const [values, setValues] = useState(empty)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [accepted, setAccepted] = useState(false)
  const lock = useRef(false)
  const alive = useRef(true)
  const active = useRef<AbortController | null>(null)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false; active.current?.abort() }
  }, [])

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (lock.current) return
    const payload = { name: values.name.trim(), email: values.email.trim(), reason: values.reason.trim(), website: values.website }
    const invalid: Record<string, string> = {}
    if (!payload.name || [...payload.name].length > 100) invalid.name = 'Enter a name of 1–100 characters.'
    if ([...payload.email].length > 255 || !/^[^\s@]+@[^\s@]+$/u.test(payload.email)) invalid.email = 'Enter a valid email address of at most 255 characters.'
    if (!payload.reason || [...payload.reason].length > 1000) invalid.reason = 'Enter a reason of 1–1,000 characters.'
    setErrors(invalid); setAccepted(false); setMessage('')
    if (Object.keys(invalid).length) { setMessage('Check the highlighted fields.'); return }
    lock.current = true
    setBusy(true)
    const controller = new AbortController()
    active.current = controller
    const timeout = setTimeout(() => controller.abort(), 12000)
    try {
      const response = await fetch('/api/demo-request', {
        method: 'POST', credentials: 'omit', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload), signal: controller.signal,
      })
      if (!alive.current) return
      if (controller.signal.aborted) throw new Error('Interrupted request')
      if (response.status === 202) {
        const text = await response.text()
        const result = JSON.parse(text)
        if (!result || result.status !== 'accepted' || Object.keys(result).length !== 1
            || !/^\s*\{\s*"status"\s*:\s*"accepted"\s*\}\s*$/.test(text)) throw new Error('Unexpected response')
        if (!alive.current) return
        if (controller.signal.aborted) throw new Error('Interrupted request')
        setValues(empty); setAccepted(true); setMessage('Your request has been received for review.')
      } else if (response.status === 429) {
        const retry = response.headers.get('Retry-After') ?? ''
        setMessage(/^[1-9]\d{0,4}$/.test(retry) && Number(retry) <= 86400
          ? `The request limit has been reached. You may try again in ${Number(retry)} seconds.`
          : 'The request limit has been reached. Please try again later.')
      } else if ([400, 422].includes(response.status)) {
        setMessage('Please check your details and try again.')
      } else if (response.status === 413) {
        setMessage('Your request is too large. Please shorten your details and try again.')
      } else if (response.status === 503) {
        setMessage('Demo requests are temporarily unavailable. Please try again later.')
      } else {
        throw new Error('Unexpected response')
      }
    } catch {
      if (alive.current) setMessage('We could not confirm whether your request was received. Your details are retained; you may try again intentionally.')
    } finally {
      clearTimeout(timeout)
      if (alive.current) setBusy(false)
      lock.current = false
      active.current = null
    }
  }

  function change(key: keyof typeof empty, value: string) {
    setValues(current => ({ ...current, [key]: value }))
    setAccepted(false)
  }

  return <form className="portfolio-demo-form" onSubmit={submit} noValidate aria-busy={busy} aria-label="Request a demo">
    <fieldset disabled={busy}>
      <legend className="portfolio-demo-form__sr">Demo request details</legend>
      <div className="portfolio-demo-form__row">
        <div><label htmlFor="demo-name">Name</label><input id="demo-name" name="name" autoComplete="name" required value={values.name} onChange={event => change('name', event.target.value)} aria-invalid={Boolean(errors.name)} aria-describedby={errors.name ? 'demo-name-error' : undefined} />{errors.name && <p id="demo-name-error" className="portfolio-demo-form__error">{errors.name}</p>}</div>
        <div><label htmlFor="demo-email">Email address</label><input id="demo-email" name="email" type="email" autoComplete="email" required value={values.email} onChange={event => change('email', event.target.value)} aria-invalid={Boolean(errors.email)} aria-describedby={errors.email ? 'demo-email-error' : undefined} />{errors.email && <p id="demo-email-error" className="portfolio-demo-form__error">{errors.email}</p>}</div>
      </div>
      <label htmlFor="demo-reason">Reason for requesting a demo</label><textarea id="demo-reason" name="reason" rows={4} required value={values.reason} onChange={event => change('reason', event.target.value)} aria-invalid={Boolean(errors.reason)} aria-describedby={errors.reason ? 'demo-reason-error' : undefined} />{errors.reason && <p id="demo-reason-error" className="portfolio-demo-form__error">{errors.reason}</p>}
      <div hidden aria-hidden="true"><label htmlFor="demo-website">Website</label><input id="demo-website" name="website" tabIndex={-1} autoComplete="off" value={values.website} onChange={event => change('website', event.target.value)} /></div>
      <button className="closing-cta-sage__button" type="submit" disabled={busy}>{busy ? 'Submitting…' : 'Request Demo'}</button>
    </fieldset>
    <p role="status" aria-live="polite">{busy ? 'Submitting your request…' : accepted ? message : ''}</p>
    {!busy && !accepted && message && <p role="alert">{message}</p>}
    <p className="portfolio-demo-form__privacy">Submitting a request does not create an account, grant immediate access or send an automatic email.</p>
  </form>
}
