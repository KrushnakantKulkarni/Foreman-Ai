import { useEffect, useRef } from 'react'
import { gsap } from 'gsap'
import { ScrollTrigger } from 'gsap/ScrollTrigger'
import './ExecutionVisualization.css'

gsap.registerPlugin(ScrollTrigger)

function ExecutionVisualization() {
  const visualizationRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const root = visualizationRef.current
    if (!root) return

    const media = gsap.matchMedia(root)
    const select = gsap.utils.selector(root)
    media.add(
      {
        reduce: '(prefers-reduced-motion: reduce)',
        motion: '(prefers-reduced-motion: no-preference)',
      },
      ({ conditions }) => {
        if (conditions?.reduce) return

        gsap.from(
          select(
            '.execution-visualization__intro, .execution-visualization__diagram, .execution-visualization__relationships',
          ),
          {
            duration: 0.55,
            ease: 'power2.out',
            scrollTrigger: {
              once: true,
              start: 'top 85%',
              trigger: root,
            },
            stagger: 0.08,
            y: 16,
          },
        )
      },
    )

    return () => {
      media.revert()
    }
  }, [])

  return (
    <div
      ref={visualizationRef}
      className="execution-visualization"
      aria-labelledby="execution-model-title"
    >
      <header className="execution-visualization__intro">
        <p className="execution-visualization__eyebrow">Conceptual execution model</p>
        <h3 id="execution-model-title">Governed execution has a visible approval boundary.</h3>
        <p>
          Foreman agents can retrieve knowledge, while sensitive actions pause for human
          authorization. Rejected actions are not executed. This illustrative model does not
          represent live system activity.
        </p>
      </header>

      <div className="execution-visualization__diagram" aria-hidden="true">
        <svg viewBox="0 0 1000 600" role="presentation" focusable="false">
          <defs>
            <marker
              id="execution-arrow"
              markerHeight="7"
              markerWidth="7"
              orient="auto-start-reverse"
              refX="6"
              refY="3.5"
              viewBox="0 0 7 7"
            >
              <path d="M0,0 L7,3.5 L0,7 Z" />
            </marker>
            <filter id="execution-glow" x="-50%" y="-50%" width="200%" height="200%">
              <feGaussianBlur stdDeviation="5" result="blur" />
              <feMerge>
                <feMergeNode in="blur" />
                <feMergeNode in="SourceGraphic" />
              </feMerge>
            </filter>
          </defs>

          <g className="execution-visualization__connectors">
            <path d="M178 280 H380" markerEnd="url(#execution-arrow)" />
            <path d="M407 231 L300 140" markerEnd="url(#execution-arrow)" />
            <path d="M373 101 H622" markerEnd="url(#execution-arrow)" />
            <path d="M671 140 L515 241" markerEnd="url(#execution-arrow)" />
            <path d="M532 280 H720" markerEnd="url(#execution-arrow)" />
            <path d="M820 320 V382" markerEnd="url(#execution-arrow)" />
            <path d="M760 482 L680 517" markerEnd="url(#execution-arrow)" />
            <path d="M880 482 L925 517" markerEnd="url(#execution-arrow)" />
          </g>

          <g className="execution-visualization__connector-labels">
            <text x="255" y="265">request</text>
            <text x="335" y="190">retrieve</text>
            <text x="470" y="88">context returned</text>
            <text x="660" y="265">propose</text>
            <text x="835" y="365">authorize?</text>
            <text x="650" y="510">approved</text>
            <text x="900" y="510">rejected</text>
          </g>

          <g className="execution-visualization__node execution-visualization__node--user">
            <circle cx="120" cy="280" r="58" />
            <text x="120" y="276">User</text>
            <text x="120" y="297">request</text>
          </g>

          <g
            className="execution-visualization__node execution-visualization__node--agent"
            filter="url(#execution-glow)"
          >
            <circle cx="460" cy="280" r="72" />
            <text x="460" y="276">Foreman</text>
            <text x="460" y="297">agent execution</text>
          </g>

          <g className="execution-visualization__node execution-visualization__node--knowledge">
            <rect height="62" rx="12" width="170" x="195" y="70" />
            <text className="execution-visualization__knowledge-label" x="280" y="98">
              search_knowledge_base
            </text>
            <text x="280" y="119">retrieval path</text>
          </g>

          <g className="execution-visualization__node execution-visualization__node--context">
            <rect height="62" rx="12" width="170" x="630" y="70" />
            <text x="715" y="98">retrieved context</text>
            <text x="715" y="119">returned to agent</text>
          </g>

          <g className="execution-visualization__node execution-visualization__node--sensitive">
            <rect height="62" rx="12" width="190" x="730" y="250" />
            <text x="825" y="278">proposed send_email</text>
            <text x="825" y="299">sensitive action</text>
          </g>

          <g className="execution-visualization__approval-boundary">
            <rect height="92" rx="16" width="210" x="715" y="390" />
            <text x="820" y="421">HUMAN APPROVAL</text>
            <text x="820" y="446">authorization required</text>
            <text x="820" y="467">before execution</text>
          </g>

          <g className="execution-visualization__node execution-visualization__node--approved">
            <rect height="50" rx="12" width="190" x="520" y="525" />
            <text x="615" y="555">authorized execution</text>
          </g>

          <g className="execution-visualization__node execution-visualization__node--rejected">
            <rect height="50" rx="12" width="150" x="850" y="525" />
            <text x="925" y="555">not executed</text>
          </g>
        </svg>
      </div>

      <ol className="execution-visualization__relationships" aria-label="Execution relationships">
        <li>
          <strong>User request</strong> flows to <strong>Foreman agent execution</strong>.
        </li>
        <li>
          The agent calls <strong>search_knowledge_base</strong>; retrieved context returns to the
          agent without an approval step.
        </li>
        <li>
          The agent proposes <strong>send_email</strong>, which pauses at the <strong>human approval</strong>{' '}
          boundary.
        </li>
        <li>
          Human approval permits the simulated email tool to execute; human rejection means the
          proposed action is <strong>not executed</strong>.
        </li>
      </ol>
    </div>
  )
}

export default ExecutionVisualization
