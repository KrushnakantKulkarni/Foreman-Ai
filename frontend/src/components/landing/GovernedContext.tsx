import { useState } from 'react'
import './IndustrialLanding.css'

const sources = [
  { id: 'runbook', name: 'runbook-authorizations.md', meta: 'illustrative source / operations', text: 'High-impact outbound actions pause before execution.', fragment: 'Relevant fragment: “Outbound actions require an explicit human decision.”' },
  { id: 'policy', name: 'workspace-policy.yml', meta: 'illustrative source / governance', text: 'Approval state remains attached to the local execution.', fragment: 'Relevant fragment: “Context is limited to the selected tenant scope.”' },
  { id: 'trace', name: 'retrieval-trace.json', meta: 'illustrative source / local simulation', text: 'Retrieved context is exposed before tool selection.', fragment: 'Relevant fragment: “The selected scenario receives bounded context evidence.”' },
]

function GovernedContext() {
  const [open, setOpen] = useState<string | null>(null)
  return (
    <section id="context" className="industrial-section industrial-section--context" aria-labelledby="context-heading">
      <div className="industrial-container industrial-split">
        <div>
          <p className="industrial-eyebrow">02 / governed context</p>
          <h2 id="context-heading">Retrieval is evidence, not decoration.</h2>
          <p className="industrial-body-copy">Foreman exposes the illustrative fragments that shape the next step. The agent sees a bounded context window, not an invisible cloud of assumptions.</p>
          <div className="context-callout"><span className="industrial-signal-dot" /> Simulated retrieval / read only</div>
        </div>
        <div className="retrieval-card industrial-panel">
          <div className="card-top"><span>Context window</span><span className="industrial-state-success">3 illustrative matches</span></div>
          {sources.map((source) => {
            const isOpen = open === source.id
            return <article className="source-item" key={source.id}>
              <b>{source.name}</b><small>{source.meta}</small><p>{source.text}</p>
              <button type="button" className="source-toggle" aria-expanded={isOpen} aria-controls={`${source.id}-fragment`} onClick={() => setOpen(isOpen ? null : source.id)}>{isOpen ? 'Hide fragment −' : 'Inspect fragment +'}</button>
              {isOpen && <div id={`${source.id}-fragment`} className="source-fragment">{source.fragment}</div>}
            </article>
          })}
          <div className="retrieval-card__foot">SIMULATED CONTEXT SET / not a production measurement</div>
        </div>
      </div>
    </section>
  )
}

export default GovernedContext
