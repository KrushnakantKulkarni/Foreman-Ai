import { Link } from 'react-router-dom'
import { confirmedProfileLinks } from './builderProfile'
import './IndustrialLanding.css'

function IndustrialFooter({ portfolioMode = false }: { portfolioMode?: boolean }) {
  const creatorLinks = portfolioMode ? confirmedProfileLinks() : []
  return (
    <footer className="industrial-footer">
      <div className={`industrial-container industrial-footer__grid${portfolioMode ? ' industrial-footer__grid--portfolio' : ''}`}>
        <div>
          {portfolioMode ? (
            <a className="industrial-brand" href="#top">FOREMAN <span>/ AI</span></a>
          ) : (
            <Link className="industrial-brand" to="/">FOREMAN <span>/ AI</span></Link>
          )}
          <p>Governed agent execution for teams that need capability and control in the same room.</p>
        </div>
        <div>
          <b>Explore</b>
          <a href="#playground">Execution room</a>
          <a href="#context">Context retrieval</a>
          <a href="#evidence">Execution history</a>
          <a href="#architecture">Architecture</a>
          {portfolioMode && <a href="#demos">Demos</a>}
          {portfolioMode && <a href="#builder">Builder</a>}
        </div>
        {portfolioMode && (
          <div>
            <b>Creator</b>
            {creatorLinks.map((link) => (
              <a
                key={link.key}
                href={link.href}
                target={link.external ? '_blank' : undefined}
                rel={link.external ? 'noopener noreferrer' : undefined}
              >
                {link.label}
              </a>
            ))}
          </div>
        )}
        <div>
          <b>Principles</b>
          <span>Human authorization</span>
          <span>Tenant-scoped context</span>
          <span>Local simulation only</span>
        </div>
      </div>
      <div className="industrial-container industrial-footer__bottom">
        <span>FOREMAN / AI</span>
        <span>{portfolioMode ? 'Public portfolio surface. Browser simulations only; no live backend actions.' : 'Prototype research surface. No external actions.'}</span>
      </div>
    </footer>
  )
}

export default IndustrialFooter
