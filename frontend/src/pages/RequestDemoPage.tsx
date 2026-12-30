import { useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { submitDemoRequest } from '../api/demo'
import { ApiError, safeMessage, validationFields } from '../api/errors'
import { FormFeedback, FormField, TextAreaField } from '../components/public/FormField'
import { useRetryCooldown } from '../components/public/useRetryCooldown'
import PublicPageLayout from '../components/public/PublicPageLayout'

function RequestDemoPage() {
  const [name, setName] = useState(''); const [email, setEmail] = useState(''); const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false); const [accepted, setAccepted] = useState(false); const [error, setError] = useState('')
  const [fields, setFields] = useState<Record<string, string>>({})
  const submitLock = useRef(false)
  const cooldown = useRetryCooldown('demo-request')
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (submitLock.current || cooldown.isCoolingDown()) return
    setError(''); setAccepted(false); setFields({})
    const invalid: Record<string, string> = {}
    if (!name.trim() || name.length > 100) invalid.name = 'Enter a name of 1 to 100 characters.'
    if (!email.includes('@') || email.length > 255) invalid.email = 'Enter a valid email address of at most 255 characters.'
    if (!reason.trim() || reason.length > 1000) invalid.reason = 'Enter a reason of 1 to 1000 characters.'
    if (Object.keys(invalid).length) { setFields(invalid); return }
    submitLock.current = true
    setBusy(true)
    try { await submitDemoRequest({ name, email, reason }); setAccepted(true); setName(''); setEmail(''); setReason('') }
    catch (cause) { setError(safeMessage(cause)); setFields(validationFields(cause, ['name', 'email', 'reason'])); if (cause instanceof ApiError && cause.problem.retryAfter) cooldown.start(cause.problem.retryAfter) }
    finally { submitLock.current = false; setBusy(false) }
  }
  return <PublicPageLayout variant="demo" footer={<div className="public-form-links public-demo-links"><span>Need an account?</span><Link to="/register">Register</Link><Link to="/login">Login</Link></div>} eyebrow="03 / access request" title="Request demo access." description="Demo access requires an existing Foreman account using the same email address. An owner must approve a request before execution access is granted."><form className="public-form" onSubmit={submit} noValidate>
    {accepted && <FormFeedback kind="success">Your request was accepted for review. This does not confirm approval, access, or email delivery.</FormFeedback>}{error && <FormFeedback>{error}{cooldown.retrySeconds > 0 && ` Try again in ${cooldown.retrySeconds} seconds.`}</FormFeedback>}
    <FormField placeholder="Enter your full name" label="Name" name="name" autoComplete="name" required minLength={1} maxLength={100} value={name} error={fields.name} onChange={(e) => setName(e.target.value)} />
    <FormField placeholder="Enter your account email" label="Account email" name="email" type="email" autoComplete="email" required maxLength={255} value={email} error={fields.email} onChange={(e) => setEmail(e.target.value)} />
    <TextAreaField placeholder="Tell us why you need demo access and what you would like to explore." label="Reason for access" id="reason" required minLength={1} maxLength={1000} value={reason} error={fields.reason} onChange={(e) => setReason(e.target.value)} />
    <p className="public-note">Approved demo access is limited to 24 hours from approval. This form does not grant access.</p><button className="public-submit" disabled={busy || cooldown.retrySeconds > 0} aria-busy={busy}>{busy ? 'Submitting…' : 'Submit request'}</button>
  </form></PublicPageLayout>
}
export default RequestDemoPage
