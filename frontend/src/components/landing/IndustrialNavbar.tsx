import { Link } from 'react-router-dom'
import './IndustrialLanding.css'

function IndustrialNavbar() {
  return (
    <header className="industrial-nav">
      <nav className="industrial-nav__inner" aria-label="Primary navigation">
        <Link className="industrial-brand" to="/" aria-label="Foreman AI home">
          FOREMAN <span>/ AI</span>
        </Link>
        <div className="industrial-nav__links">
          <a href="#playground">Execution room</a>
          <a href="#context">Context</a>
          <a href="#architecture">Architecture</a>
        </div>
        <a className="industrial-nav__cta" href="#playground">
          Run a simulation <span aria-hidden="true">↗</span>
        </a>
      </nav>
    </header>
  )
}

export default IndustrialNavbar
