import { useRef, useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import PublicPageLayout from '../components/public/PublicPageLayout'
import { FormFeedback, FormField, PasswordField } from '../components/public/FormField'
import { useRetryCooldown } from '../components/public/useRetryCooldown'
import { ApiError, safeMessage, validationFields } from '../api/errors'
import { useAuth } from '../auth/useAuth'

function RegisterPage() {
  const { register } = useAuth(); const navigate = useNavigate()
  const [email, setEmail] = useState(''); const [password, setPassword] = useState(''); const [confirm, setConfirm] = useState('')
  const [error, setError] = useState(''); const [busy, setBusy] = useState(false)
  const [fields, setFields] = useState<Record<string, string>>({})
  const submitLock = useRef(false)
  const cooldown = useRetryCooldown('register')
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (submitLock.current || cooldown.isCoolingDown()) return
    setError(''); setFields({})
    const invalid: Record<string, string> = {}
    if (!email.includes('@') || email.length > 255) invalid.email = 'Enter a valid email address of at most 255 characters.'
    if (password.length < 12 || password.length > 72 || new TextEncoder().encode(password).length > 72) invalid.password = 'Use 12 to 72 characters and no more than 72 UTF-8 bytes.'
    if (password !== confirm) invalid.confirm = 'Passwords do not match.'
    if (Object.keys(invalid).length) { setFields(invalid); return }
    submitLock.current = true
    setBusy(true)
    try { await register({ email, password }); navigate('/login', { state: { registered: true } }) }
    catch (cause) { setError(safeMessage(cause)); setFields(cause instanceof ApiError && cause.problem.code === 'email_already_exists' ? { email: 'An account already uses this email.' } : validationFields(cause, ['email', 'password'])); if (cause instanceof ApiError && cause.problem.retryAfter) cooldown.start(cause.problem.retryAfter) }
    finally { submitLock.current = false; setBusy(false) }
  }
  return <PublicPageLayout eyebrow="01 / create account" title="Start with a secure account." description="Registration creates an account. Execution access is granted separately by backend permissions."><form className="public-form" onSubmit={submit} noValidate>
    {error && <FormFeedback>{error}{cooldown.retrySeconds > 0 && ` Try again in ${cooldown.retrySeconds} seconds.`}</FormFeedback>}
    <FormField icon="email" placeholder="Enter your email" label="Email" name="email" type="email" autoComplete="email" required maxLength={255} value={email} error={fields.email} onChange={(e) => setEmail(e.target.value)} />
    <PasswordField placeholder="Enter your password" label="Password" name="password" autoComplete="new-password" required minLength={12} maxLength={72} value={password} error={fields.password} onChange={(e) => setPassword(e.target.value)} />
    <PasswordField placeholder="Re-enter password" label="Confirm password" name="confirm" autoComplete="new-password" required value={confirm} error={fields.confirm} onChange={(e) => setConfirm(e.target.value)} />
    <p className="public-note">Passwords must fit within the 72-byte UTF-8 limit.</p>
    <button className="public-submit" disabled={busy || cooldown.retrySeconds > 0} aria-busy={busy}>{busy ? 'Creating account…' : 'Create account'}</button>
    <div className="public-form-links"><span>Already registered?</span><Link to="/login">Login</Link><Link to="/request-demo">Request demo access</Link></div>
  </form></PublicPageLayout>
}
export default RegisterPage
