import { BUILDER_PROFILE } from './builderProfile'
import DemoRequestForm from './DemoRequestForm'
import './IndustrialLanding.css'

function ClosingCTA({ portfolioMode = false }: { portfolioMode?: boolean }) {
  if (portfolioMode) {
    return (
      <section id="request-demo" className="industrial-container industrial-closing-portfolio" aria-labelledby="request-demo-heading">
        <div className="closing-cta-sage">
          <h2 id="request-demo-heading">Experience Foreman AI.</h2>
          <p className="closing-cta-sage__text">Request access to the interactive platform.</p>
          <DemoRequestForm />
          <a className="portfolio-demo-contact" href={BUILDER_PROFILE.requestDemoHref}>Prefer to contact the creator?</a>
          <p className="closing-cta-sage__note">
            Browser simulations on this page are illustrative and send no requests. Real governed execution runs only on the private platform — approved testers should use the private application link provided separately by the project owner.
          </p>
        </div>
      </section>
    )
  }

  return <section className="industrial-container industrial-closing" aria-labelledby="closing-heading"><p className="industrial-eyebrow">Ready when you are</p><h2 id="closing-heading">Give your agents a foreman.</h2><a className="industrial-button industrial-button--primary" href="#playground">Start a controlled run <span aria-hidden="true">↗</span></a></section>
}

export default ClosingCTA
