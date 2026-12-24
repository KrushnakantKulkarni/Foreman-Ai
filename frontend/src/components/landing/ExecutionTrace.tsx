import { useEffect, useRef } from 'react'
import { gsap } from 'gsap'
import { ScrollTrigger } from 'gsap/ScrollTrigger'
import './ExecutionTrace.css'

gsap.registerPlugin(ScrollTrigger)

function ExecutionTrace() {
  const traceRef = useRef<HTMLElement>(null)

  useEffect(() => {
    const root = traceRef.current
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

        gsap.from(select('.execution-trace__entry'), {
          duration: 0.4,
          ease: 'power2.out',
          scrollTrigger: {
            once: true,
            start: 'top 85%',
            trigger: root,
          },
          stagger: 0.06,
          y: 10,
        })
      },
    )

    return () => {
      media.revert()
    }
  }, [])

  return (
    <article ref={traceRef} className="execution-trace" aria-labelledby="execution-trace-title">
      <header className="execution-trace__header">
        <div className="execution-trace__window-dots" aria-hidden="true">
          <span />
          <span />
          <span />
        </div>
        <div>
          <p className="execution-trace__eyebrow">Illustrative execution trace</p>
          <h3 id="execution-trace-title">Approved sensitive-action path</h3>
        </div>
        <span className="execution-trace__read-only">Read-only example</span>
      </header>

      <div className="execution-trace__notice">
        This example demonstrates an approved execution path. It is not live telemetry, and no
        actual email is sent.
      </div>

      <ol
        className="execution-trace__entries"
        role="list"
        aria-label="Illustrative execution lifecycle"
      >
        <li className="execution-trace__entry">
          <span className="execution-trace__step" aria-hidden="true">
            01
          </span>
          <div>
            <p className="execution-trace__event">Request received</p>
            <p>User requests a project status update email for the project team.</p>
          </div>
        </li>

        <li className="execution-trace__entry">
          <span className="execution-trace__step" aria-hidden="true">
            02
          </span>
          <div>
            <p className="execution-trace__event">Tool proposed</p>
            <p>
              Foreman agent proposes <code>send_email</code> for team@example.com with subject
              “Project status update.”
            </p>
          </div>
        </li>

        <li className="execution-trace__entry execution-trace__entry--boundary">
          <span className="execution-trace__step" aria-hidden="true">
            03
          </span>
          <div>
            <p className="execution-trace__event">Approval required</p>
            <p>Sensitive action paused for human authorization before any simulated execution.</p>
          </div>
        </li>

        <li className="execution-trace__entry execution-trace__entry--authorized">
          <span className="execution-trace__step" aria-hidden="true">
            04
          </span>
          <div>
            <p className="execution-trace__event">Authorization granted</p>
            <p>Illustrative human approval recorded for this separate example path.</p>
          </div>
        </li>

        <li className="execution-trace__entry execution-trace__entry--execution">
          <span className="execution-trace__step" aria-hidden="true">
            05
          </span>
          <div>
            <p className="execution-trace__event">Simulated execution</p>
            <p>Authorized simulated email tool invoked in the illustrative scenario.</p>
          </div>
        </li>

        <li className="execution-trace__entry">
          <span className="execution-trace__step" aria-hidden="true">
            06
          </span>
          <div>
            <p className="execution-trace__event">Outcome recorded</p>
            <p>Illustrative execution outcome recorded; this does not claim an email was delivered.</p>
          </div>
        </li>
      </ol>
    </article>
  )
}

export default ExecutionTrace
