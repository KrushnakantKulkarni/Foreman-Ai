import { Link } from 'react-router-dom'

function RequestDemoPage() {
  return (
    <main className="placeholder-page">
      <p className="eyebrow">Foreman</p>
      <h1>Request Demo</h1>
      <p>This is a placeholder page. Demo request functionality will be implemented separately.</p>
      <Link className="page-link" to="/">
        Back to landing page
      </Link>
    </main>
  )
}

export default RequestDemoPage
