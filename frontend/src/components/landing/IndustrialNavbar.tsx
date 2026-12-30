import { Link } from 'react-router-dom'
import './IndustrialLanding.css'

function IndustrialNavbar({ portfolioMode = false }: { portfolioMode?: boolean }) {
  return (
    <header className="industrial-nav">
      <nav className="industrial-nav__inner" aria-label="Primary navigation">
        {portfolioMode ? (
          <a className="industrial-brand" href="#top" aria-label="Foreman AI home">
            FOREMAN <span>/ AI</span>
          </a>
        ) : (
          <Link className="industrial-brand" to="/" aria-label="Foreman AI home">
            FOREMAN <span>/ AI</span>
          </Link>
        )}
        <div className="industrial-nav__links">
          <a href="#playground">Execution room</a>
          <a href="#context">Context</a>
          <a href="#architecture">Architecture</a>
          {portfolioMode ? (
            <>
              <a href="#demos">Demos</a>
              <a href="#builder">Builder</a>
            </>
          ) : (
            <Link to="/request-demo">Request demo</Link>
          )}
        </div>
        {portfolioMode ? (
          <a className="industrial-nav__demo-btn" href="#request-demo">
            Request demo
          </a>
        ) : (
          <>
            <Link className="industrial-nav__account" to="/login">Login / account</Link>
            <a className="industrial-nav__cta" href="#playground">
              Run a simulation <span aria-hidden="true">↗</span>
            </a>
          </>
        )}
        <details className="industrial-nav__mobile">
          <summary>Menu</summary>
          <div className="industrial-nav__mobile-links">
            <a href="#playground">Execution room</a>
            <a href="#context">Context</a>
            <a href="#architecture">Architecture</a>
            {portfolioMode ? (
              <>
                <a href="#demos">Demos</a>
                <a href="#builder">Builder</a>
                <a href="#request-demo">Request demo</a>
              </>
            ) : (
              <>
                <Link to="/login">Login</Link>
                <Link to="/register">Register</Link>
                <Link to="/request-demo">Request demo</Link>
                <Link to="/account">Account</Link>
              </>
            )}
          </div>
        </details>
      </nav>
    </header>
  )
}

export default IndustrialNavbar
