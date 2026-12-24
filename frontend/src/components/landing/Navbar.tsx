import { Link } from 'react-router-dom'
import './Navbar.css'

function Navbar() {
  return (
    <header className="site-header">
      <nav className="site-nav" aria-label="Primary navigation">
        <Link className="brand" to="/" aria-label="Foreman home">
          Foreman
        </Link>

        <div className="nav-links">
          <a href="/#product">Product</a>
          <a href="/#human-approval">Human Approval</a>
          <a href="/#execution">Execution</a>
        </div>

        <div className="nav-actions">
          <Link to="/login">Login</Link>
          <Link className="nav-action-primary" to="/request-demo">
            Request Demo
          </Link>
        </div>
      </nav>
    </header>
  )
}

export default Navbar
