import { useEffect, useRef } from 'react'
import { gsap } from 'gsap'
import './IndustrialLanding.css'

function IndustrialHero() {
  const heroRef = useRef<HTMLElement>(null)

  useEffect(() => {
    const root = heroRef.current
    if (!root) return
    const media = gsap.matchMedia(root)
    media.add('(prefers-reduced-motion: no-preference)', () => {
      gsap.from(root.querySelectorAll('.industrial-hero__copy, .industrial-hero__instrument'), {
        duration: 0.75,
        ease: 'power2.out',
        opacity: 0,
        y: 18,
        stagger: 0.12,
      })
    })
    return () => media.revert()
  }, [])

  return (
    <section ref={heroRef} className="industrial-hero" aria-labelledby="hero-heading">
      <div className="industrial-hero__copy">
        <p className="industrial-eyebrow"><span aria-hidden="true" /> Governed agent execution</p>
        <h1 id="hero-heading">Intelligence.<br /><em>Under control.</em></h1>
        <p className="industrial-hero__body">
          Foreman turns capable agents into accountable operators — retrieving the right context,
          selecting the right tool and stopping when a human must decide.
        </p>
        <div className="industrial-actions">
          <a className="industrial-button industrial-button--primary" href="#playground">
            Open execution room <span aria-hidden="true">↗</span>
          </a>
          <a className="industrial-button" href="#architecture">Inspect the system</a>
        </div>
      </div>

      <div className="industrial-hero__instrument industrial-panel" aria-label="Governance path overview">
        <div className="industrial-instrument__head">
          <span>Governance path</span><span className="industrial-mono">Local / simulated</span>
        </div>
        <svg className="hero-governance-map" viewBox="0 0 540 300" role="img" aria-label="Request flows through context and tool proposal to a human authorization boundary">
          <path className="map-rule" d="M30 72H510M30 150H510M30 228H510" />
          <path className="map-link" d="M84 150H180M260 150H350M430 150H510" />
          <path className="map-link map-link--soft" d="M220 150V72H470V150M390 150V228H470V150" />
          <path className="map-signal" d="M84 150H180M260 150H350M430 150H510" />
          <g className="map-node"><rect x="30" y="124" width="54" height="52" /><text x="42" y="147">REQ</text><text x="42" y="163" className="map-small">intent</text></g>
          <g className="map-node"><rect x="180" y="124" width="80" height="52" /><text x="194" y="147">CONTEXT</text><text x="194" y="163" className="map-small">retrieval</text></g>
          <g className="map-node"><rect x="350" y="124" width="80" height="52" /><text x="364" y="147">PROPOSE</text><text x="364" y="163" className="map-small">tool gate</text></g>
          <g className="map-node map-node--boundary"><rect x="454" y="124" width="56" height="52" /><text x="458" y="147">HUMAN</text><text x="458" y="163" className="map-small">decide</text></g>
          <text x="32" y="63" className="map-annotation">agent request</text>
          <text x="222" y="63" className="map-annotation">tenant context</text>
          <text x="390" y="251" className="map-annotation">sensitive boundary</text>
        </svg>
        <div className="industrial-instrument__foot">
          <span><i className="industrial-signal-dot" /> Boundary enforced locally</span>
          <span className="industrial-mono">5 states / 1 decision</span>
        </div>
      </div>
      <div className="industrial-hero__readout">
        <span>Product evidence / stateful execution</span>
        <strong>RETRIEVAL · TOOLS · AUTHORIZATION · HISTORY</strong>
      </div>
    </section>
  )
}

export default IndustrialHero
