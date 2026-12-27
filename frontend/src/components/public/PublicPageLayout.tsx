import { Link } from 'react-router-dom'
import type { ReactNode } from 'react'
import './PublicPages.css'

export default function PublicPageLayout({ eyebrow, title, description, children }: { eyebrow: string; title: string; description: string; children: ReactNode }) {
  return <div className="industrial-page public-page"><header className="industrial-nav"><nav className="industrial-nav__inner" aria-label="Primary navigation"><Link className="industrial-brand" to="/">FOREMAN <span>/ AI</span></Link><div className="public-nav-links"><Link to="/login">Login</Link><Link to="/request-demo">Request demo</Link></div></nav></header><main className="public-shell"><section className="public-intro"><p className="industrial-eyebrow">{eyebrow}</p><h1>{title}</h1><p>{description}</p></section><section className="public-form-panel" aria-label={`${title} form`}>{children}</section></main></div>
}
