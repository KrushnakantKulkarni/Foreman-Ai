import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import PublicPageLayout from '../components/public/PublicPageLayout'
import { FormFeedback, FormField, PasswordField } from '../components/public/FormField'
import { useRetryCooldown } from '../components/public/useRetryCooldown'
import { ApiError, safeMessage, validationFields } from '../api/errors'
import { useAuth } from '../auth/useAuth'
import { hasUnconfirmedLogout, subscribeLogoutStatus } from '../auth/session'
import { returnPath } from '../auth/returnPath'

function LoginPage() {
  const { signIn } = useAuth(); const navigate = useNavigate(); const location = useLocation()
  const [email, setEmail] = useState(''); const [password, setPassword] = useState('')
  const [fields, setFields] = useState<Record<string, string>>({})
  const [error, setError] = useState(''); const [busy, setBusy] = useState(false)
  const [unconfirmedLogout, setUnconfirmedLogout] = useState(() => hasUnconfirmedLogout())
  const [logoutConfirmed, setLogoutConfirmed] = useState(false)
  const submitLock = useRef(false)
  const cooldown = useRetryCooldown('login')
  useEffect(() => subscribeLogoutStatus((unconfirmed) => {
    setUnconfirmedLogout(unconfirmed)
    setLogoutConfirmed(!unconfirmed)
  }), [])
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (submitLock.current || cooldown.isCoolingDown()) return
    setError(''); setFields({})
    const invalid: Record<string, string> = {}
    if (!email.includes('@') || email.length > 255) invalid.email = 'Enter a valid email address of at most 255 characters.'
    if (!password || password.length > 72 || new TextEncoder().encode(password).length > 72) invalid.password = 'Enter a password within the 72-byte limit.'
    if (Object.keys(invalid).length) { setFields(invalid); return }
    submitLock.current = true
    setBusy(true)
    try { await signIn(email, password); const requested = (location.state as { from?: unknown } | null)?.from; navigate(returnPath(requested), { replace: true }) }
    catch (cause) { setError(safeMessage(cause)); setFields(validationFields(cause, ['email', 'password'])); if (cause instanceof ApiError && cause.problem.retryAfter) cooldown.start(cause.problem.retryAfter) }
    finally { submitLock.current = false; setBusy(false) }
  }
  const showUnconfirmedLogout = unconfirmedLogout || (Boolean((location.state as { logoutFailed?: boolean } | null)?.logoutFailed) && !logoutConfirmed)
  return <PublicPageLayout eyebrow="02 / authenticated entry" title="Return to the control room." description="Sign in to view your account and the permissions currently reported by Foreman."><form className="public-form" onSubmit={submit} noValidate>
    <div className="public-panel-heading"><h2>Welcome back</h2><p>Sign in to access your Foreman control room.</p></div>
    {(location.state as { registered?: boolean } | null)?.registered && <FormFeedback kind="success">Account created. Sign in to continue.</FormFeedback>}
    {showUnconfirmedLogout && <FormFeedback>Local access was cleared, but server logout could not be confirmed. Your secure refresh cookie may remain; signing in again explicitly is required before session restoration can resume.</FormFeedback>}
    {error && <FormFeedback>{error}{cooldown.retrySeconds > 0 && ` Try again in ${cooldown.retrySeconds} seconds.`}</FormFeedback>}
    <FormField icon="email" placeholder="you@company.com" label="Email" name="email" type="email" autoComplete="username" required maxLength={255} value={email} error={fields.email} onChange={(e) => setEmail(e.target.value)} />
    <PasswordField placeholder="Enter your password" label="Password" name="password" autoComplete="current-password" required maxLength={72} value={password} error={fields.password} onChange={(e) => setPassword(e.target.value)} />
    <button className="public-submit" disabled={busy || cooldown.retrySeconds > 0} aria-busy={busy}>{busy ? 'Signing in…' : 'Login'}</button>
    <div className="public-form-links"><span>New to Foreman?</span><Link to="/register">Create account</Link><Link to="/request-demo">Request demo access</Link></div>
  </form></PublicPageLayout>
}
export default LoginPage
