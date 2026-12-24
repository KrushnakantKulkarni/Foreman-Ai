import { useEffect, useRef } from 'react'
import { gsap } from 'gsap'
import { ScrollTrigger } from 'gsap/ScrollTrigger'
import './ApprovalDemo.css'

gsap.registerPlugin(ScrollTrigger)

function ApprovalDemo() {
  const demoRef = useRef<HTMLElement>(null)

  useEffect(() => {
    const root = demoRef.current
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

        gsap.from(select('.approval-demo__header, .approval-demo__conversation, .approval-demo__boundary'), {
          duration: 0.55,
          ease: 'power2.out',
          scrollTrigger: {
            once: true,
            start: 'top 85%',
            trigger: root,
          },
          stagger: 0.08,
          y: 16,
        })
      },
    )

    return () => {
      media.revert()
    }
  }, [])

  return (
    <article ref={demoRef} className="approval-demo" aria-labelledby="approval-demo-title">
      <header className="approval-demo__header">
        <div>
          <p className="approval-demo__eyebrow">Illustrative demonstration</p>
          <h3 id="approval-demo-title">Human approval required</h3>
        </div>
        <span className="approval-demo__status">Awaiting authorization</span>
      </header>

      <div className="approval-demo__conversation" aria-label="Illustrative Foreman conversation">
        <div className="approval-demo__message approval-demo__message--user">
          <p className="approval-demo__message-label">You</p>
          <p>Draft an email to the project team requesting a status update.</p>
        </div>

        <div className="approval-demo__message approval-demo__message--agent">
          <p className="approval-demo__message-label">Foreman agent</p>
          <p>
            I have prepared the email. Human approval is required before the proposed action can
            proceed.
          </p>
        </div>

        <section className="approval-demo__proposal" aria-labelledby="approval-demo-proposal-title">
          <div className="approval-demo__proposal-heading">
            <div>
              <p className="approval-demo__message-label">Proposed action</p>
              <h4 id="approval-demo-proposal-title">send_email</h4>
            </div>
            <span className="approval-demo__proposal-badge">Sensitive action</span>
          </div>

          <dl className="approval-demo__email-fields">
            <div>
              <dt>Recipient</dt>
              <dd>team@example.com</dd>
            </div>
            <div>
              <dt>Subject</dt>
              <dd>Project status update</dd>
            </div>
            <div>
              <dt>Body</dt>
              <dd className="approval-demo__email-body">
                Hi team,
                {'\n'}Please share your current progress and any blockers before our next project
                review.
                {'\n'}Thank you.
              </dd>
            </div>
          </dl>
        </section>
      </div>

      <footer className="approval-demo__boundary">
        <div>
          <p className="approval-demo__waiting">Waiting for human approval</p>
          <p className="approval-demo__explanation">
            Sensitive actions remain paused until a person authorizes them. These controls are
            disabled because this is a non-interactive illustration; no request is submitted and no
            email is sent.
          </p>
        </div>
        <div className="approval-demo__controls" aria-label="Illustrative approval choices">
          <button type="button" disabled>
            Approve
          </button>
          <button type="button" disabled>
            Reject
          </button>
        </div>
      </footer>
    </article>
  )
}

export default ApprovalDemo
