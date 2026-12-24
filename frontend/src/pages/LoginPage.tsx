import { Link } from 'react-router-dom'

function LoginPage() {
  return (
    <main className="placeholder-page">
      <p className="eyebrow">Foreman</p>
      <h1>Login</h1>
      <p>This is a placeholder page. Authentication will be implemented separately.</p>
      <Link className="page-link" to="/">
        Back to landing page
      </Link>
    </main>
  )
}

export default LoginPage
