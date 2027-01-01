import { Code2, FileDown, Globe, Mail } from 'lucide-react'
import builderPortrait from '../../assets/profile/krushnakant-kulkarni.webp'
import { BUILDER_PROFILE, confirmedProfileLinks, type ProfileLinkKey } from './builderProfile'
import './IndustrialLanding.css'

function BrandIcon({ kind }: { kind: 'github' | 'linkedin' }) {
  if (kind === 'github') {
    return (
      <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
        <path d="M12 2a10 10 0 0 0-3.16 19.49c.5.09.68-.22.68-.48v-1.7c-2.78.6-3.37-1.18-3.37-1.18-.45-1.15-1.11-1.46-1.11-1.46-.91-.62.07-.61.07-.61 1 .07 1.53 1.03 1.53 1.03.89 1.53 2.34 1.09 2.91.83.09-.65.35-1.09.63-1.34-2.22-.25-4.56-1.11-4.56-4.94 0-1.09.39-1.98 1.03-2.68-.1-.25-.45-1.27.1-2.65 0 0 .84-.27 2.75 1.02a9.5 9.5 0 0 1 5 0c1.91-1.29 2.75-1.02 2.75-1.02.55 1.38.2 2.4.1 2.65.64.7 1.03 1.59 1.03 2.68 0 3.84-2.34 4.69-4.57 4.94.36.31.68.92.68 1.85v2.74c0 .27.18.58.69.48A10 10 0 0 0 12 2Z" />
      </svg>
    )
  }
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <path d="M6.94 8.5H3.56V19h3.38V8.5ZM5.25 3A1.96 1.96 0 1 0 5.3 6.92 1.96 1.96 0 0 0 5.25 3ZM20.44 12.97c0-3.19-1.7-4.67-3.97-4.67-1.83 0-2.65 1-3.11 1.71V8.5H10c.04.96 0 10.5 0 10.5h3.36v-5.86c0-.31.02-.63.12-.85.25-.63.82-1.28 1.78-1.28 1.25 0 1.76.96 1.76 2.36V19h3.42v-6.03Z" />
    </svg>
  )
}

function LinkIcon({ kind }: { kind: ProfileLinkKey }) {
  const props = { size: 15, strokeWidth: 1.75, 'aria-hidden': true as const }
  if (kind === 'portfolio') return <Globe {...props} />
  if (kind === 'linkedin') return <BrandIcon kind="linkedin" />
  if (kind === 'github') return <BrandIcon kind="github" />
  if (kind === 'repository') return <Code2 {...props} />
  if (kind === 'resume') return <FileDown {...props} />
  return <Mail {...props} />
}

function BuilderSection() {
  const links = confirmedProfileLinks()

  return (
    <section id="builder" className="industrial-container industrial-section industrial-section--builder" aria-labelledby="builder-heading">
      <div className="builder-panel industrial-panel">
        <div className="builder-profile">
          <img className="builder-monogram" src={builderPortrait} alt="Krushnakant Kulkarni" width={256} height={256} loading="lazy" decoding="async" />
          <div className="builder-copy">
            <p className="industrial-eyebrow builder-eyebrow">06 / meet the builder</p>
            <div className="builder-heading-row">
              <h2 id="builder-heading" className="builder-name">{BUILDER_PROFILE.name}</h2>
              <span className="builder-title">{BUILDER_PROFILE.title}</span>
            </div>
            <p className="builder-description">{BUILDER_PROFILE.description}</p>
          </div>
        </div>
        {links.length > 0 && (
          <div className="builder-links" aria-label="Creator links">
            {links.map((link) => (
              <a
                key={link.key}
                className="builder-link"
                href={link.href}
                target={link.external ? '_blank' : undefined}
                rel={link.external ? 'noopener noreferrer' : undefined}
              >
                <LinkIcon kind={link.key} />
                <span>{link.label}</span>
              </a>
            ))}
          </div>
        )}
      </div>
    </section>
  )
}

export default BuilderSection
