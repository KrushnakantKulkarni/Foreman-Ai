import './IndustrialLanding.css'

function ArchitectureSection() {
  return (
    <section id="architecture" className="industrial-section industrial-section--architecture" aria-labelledby="architecture-heading">
      <div className="industrial-container">
        <div className="industrial-section-head">
          <div><p className="industrial-eyebrow">04 / system foundation</p><h2 id="architecture-heading">Capability is only useful when the boundary is explicit.</h2></div>
          <p>Conceptual architecture based on established Foreman components. This is not live infrastructure monitoring.</p>
        </div>
        <div className="architecture-map industrial-panel">
          <svg viewBox="0 0 930 390" role="img" aria-label="Conceptual architecture showing FastAPI and LangGraph connected to PostgreSQL persistence and pgvector retrieval, with human authorization gating only sensitive tool execution">
            <defs><marker id="industrial-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0 0L8 4L0 8Z" /></marker></defs>
            <path className="architecture-link" d="M130 175H280M470 175H610M610 175V90H730M610 175V260H730M470 175V335H760" markerEnd="url(#industrial-arrow)" />
            <rect className="architecture-box architecture-box--api" x="40" y="135" width="180" height="80" /><text x="62" y="165">API BOUNDARY</text><text x="62" y="190" className="architecture-sub">FastAPI / async edge</text>
            <rect className="architecture-box" x="280" y="135" width="190" height="80" /><text x="302" y="165">ORCHESTRATION</text><text x="302" y="190" className="architecture-sub">LangGraph / stateful run</text>
            <rect className="architecture-box architecture-box--database" x="730" y="35" width="170" height="265" /><text x="750" y="65">POSTGRESQL</text><text x="750" y="88" className="architecture-sub">persistence / checkpoints</text>
            <rect className="architecture-box architecture-box--child" x="750" y="190" width="130" height="80" /><text x="768" y="220">PGVECTOR</text><text x="768" y="245" className="architecture-sub">retrieval extension</text>
            <rect className="architecture-box architecture-box--auth" x="505" y="300" width="210" height="70" /><text x="527" y="323">HUMAN BOUNDARY</text><text x="527" y="346" className="architecture-sub">sensitive tool execution only</text>
            <rect className="architecture-box architecture-box--tool" x="760" y="315" width="130" height="55" /><text x="778" y="340">TOOL RUN</text><text x="778" y="358" className="architecture-sub">approved side effect</text>
            <text x="40" y="385" className="architecture-note">TENANT-SCOPED DATA ACCESS / application-enforced · checkpoints persist in PostgreSQL</text>
          </svg>
          <div className="architecture-mobile-list" aria-label="Conceptual architecture relationships">
            <p><b>FastAPI</b> forms the application boundary.</p><p><b>LangGraph</b> manages stateful orchestration and checkpoints persist in PostgreSQL.</p><p><b>PostgreSQL</b> persists application state; <b>pgvector</b> supports retrieval within it.</p><p>Read-only retrieval and persistence do not wait on human authorization.</p><p><b>Human authorization</b> gates only sensitive tool execution. Tenant-scoped access is application-enforced.</p>
          </div>
        </div>
      </div>
    </section>
  )
}

export default ArchitectureSection
