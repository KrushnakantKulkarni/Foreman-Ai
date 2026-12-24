import { Link } from 'react-router-dom'

function NotFoundPage() {
  return (
    <main className="placeholder-page">
      <p className="eyebrow">Foreman</p>
      <h1>Page not found</h1>
      <p>The page you requested does not exist.</p>
      <Link className="page-link" to="/">
        Return to landing page
      </Link>
    </main>
  )
}

export default NotFoundPage
