import { Link } from 'react-router-dom'
import ApprovalDemo from '../components/landing/ApprovalDemo'
import ExecutionVisualization from '../components/landing/ExecutionVisualization'
import ExecutionTrace from '../components/landing/ExecutionTrace'
import Hero from '../components/landing/Hero'
import Navbar from '../components/landing/Navbar'

function LandingPage() {
  return (
    <div className="app-shell">
      <Navbar />
      <main className="landing-page">
        <Hero />

        <div className="landing-sections">
          <section id="product" className="landing-section" aria-labelledby="product-heading">
            <p className="eyebrow">Product</p>
            <h2 id="product-heading">Product overview</h2>
            <ExecutionVisualization />
          </section>

          <section
            id="human-approval"
            className="landing-section"
            aria-labelledby="human-approval-heading"
          >
            <p className="eyebrow">Human Approval</p>
            <h2 id="human-approval-heading">Human approval boundary</h2>
            <p>Foreman pauses sensitive actions for human authorization.</p>
            <ApprovalDemo />
          </section>

          <section id="execution" className="landing-section" aria-labelledby="execution-heading">
            <p className="eyebrow">Execution</p>
            <h2 id="execution-heading">Governed execution</h2>
            <ExecutionTrace />
          </section>
        </div>

        <p className="landing-placeholder-link">
          <Link to="/request-demo">Explore the Request Demo placeholder</Link>
        </p>
      </main>
    </div>
  )
}

export default LandingPage
