import { useEffect, useRef } from 'react'
import { useSimulation } from './simulation/useSimulation'
import './IndustrialLanding.css'

function AuthorizationInspector() {
  const { state, decide } = useSimulation()
  const inspectorRef = useRef<HTMLDivElement>(null)
  const visible = state.phase === 'waiting'

  useEffect(() => {
    if (!visible) return
    inspectorRef.current?.focus()
  }, [visible])

  if (!visible) return null

  return (
    <section ref={inspectorRef} className="authorization-inspector" tabIndex={-1} aria-labelledby="authorization-title" aria-live="polite">
      <div className="inspector-kicker"><span className="industrial-eyebrow">Human authorization required</span><span className="industrial-mono">Sensitive action / paused</span></div>
      <div className="inspector-grid">
        <div>
          <h3 id="authorization-title">Proposed email action</h3>
          <p>The selected tool can create an external side effect. Review the exact proposal before deciding.</p>
        </div>
        <dl className="email-detail">
          <div><dt>Recipient</dt><dd>operations@example.test</dd></div>
          <div><dt>Subject</dt><dd>Weekly retrieval summary</dd></div>
          <div><dt>Body</dt><dd>The requested context was retrieved and is ready for review.</dd></div>
        </dl>
      </div>
      <div className="inspector-actions">
        <button className="industrial-button industrial-button--primary" type="button" onClick={() => decide(true)}>Approve simulated send</button>
        <button className="industrial-button" type="button" onClick={() => decide(false)}>Reject action</button>
        <span className="industrial-mono">Approval is simulated. No email is delivered.</span>
      </div>
    </section>
  )
}

export default AuthorizationInspector
