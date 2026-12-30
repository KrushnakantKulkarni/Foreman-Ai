import { useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useAuth } from '../auth/useAuth'
import { FormFeedback } from '../components/public/FormField'
import '../components/public/PublicPages.css'
import './AccountPage.css'

function AccountPage() {
  const { state, signOut } = useAuth(); const navigate = useNavigate()
  const logoutLock = useRef(false)
  const [loggingOut, setLoggingOut] = useState(false)
  if (state.status !== 'authenticated') return null
  const { user } = state
  async function logout() {
    if (logoutLock.current) return
    logoutLock.current = true
    setLoggingOut(true)
    try {
      const confirmed = await signOut()
      navigate('/login', { replace: true, state: confirmed ? undefined : { logoutFailed: true } })
    } finally {
      logoutLock.current = false
      setLoggingOut(false)
    }
  }
  return <div className="industrial-page workspace-account"><header className="industrial-nav"><nav className="industrial-nav__inner" aria-label="Primary navigation"><Link className="industrial-brand" to="/">FOREMAN <span>/ AI</span></Link><div className="public-nav-links"><Link to="/workspace">Workspace</Link><Link to="/">Home</Link><button className="public-nav-button" type="button" disabled={loggingOut} aria-busy={loggingOut} onClick={() => void logout()}>{loggingOut ? 'Logging out…' : 'Logout'}</button></div></nav></header><main className="public-account"><p className="industrial-eyebrow">Account / identity and permissions</p><div className="public-account-head"><div><h1>Account status</h1><p>Values below come from the authenticated backend identity response.</p></div><button className="public-submit" type="button" disabled={loggingOut} aria-busy={loggingOut} onClick={() => void logout()}>{loggingOut ? 'Logging out…' : 'Logout'}</button></div>
    {user.can_invoke ? <FormFeedback kind="success">Backend reports agent invocation is currently permitted.</FormFeedback> : <FormFeedback>Backend does not currently permit agent invocation for this account.</FormFeedback>}
    <div className="public-account-grid"><section className="public-account-card"><h2>Identity</h2><p><strong>Email:</strong> {user.email}</p><p><strong>User ID:</strong> <code>{user.id}</code></p></section><section className="public-account-card"><h2>Access</h2><p><strong>Owner:</strong> {user.is_owner ? 'Yes' : 'No'}</p><p><strong>Demo account:</strong> {user.is_demo ? 'Yes' : 'No'}</p><p><strong>Can invoke:</strong> {user.can_invoke ? 'Yes' : 'No'}</p>{user.is_demo && <p><strong>Demo expiry:</strong> {user.demo_expires_at ? new Date(user.demo_expires_at).toLocaleString() : 'Not provided'}</p>}</section></div>
    {!user.can_invoke && <section className="public-account-card" style={{ marginTop: '1rem' }}><h2>Request demo access</h2><p>Registration alone does not enable agent execution. Approved demo access lasts 24 hours from approval.</p><Link className="public-inline-link" to="/request-demo">Request access</Link></section>}<p className="public-note" style={{ marginTop: '1.5rem' }}>This page displays permission state only. It does not provide agent execution.</p>
  </main></div>
}
export default AccountPage
