import { Database, ExternalLink, PlayCircle, Workflow } from 'lucide-react'
import { PROJECT_DEMOS, type DemoIconKey } from './demos'
import './IndustrialLanding.css'

function DemoIcon({ icon }: { icon: DemoIconKey }) {
  if (icon === 'overview') return <PlayCircle size={32} strokeWidth={1.5} aria-hidden="true" />
  if (icon === 'execution') return <Workflow size={32} strokeWidth={1.5} aria-hidden="true" />
  return <Database size={32} strokeWidth={1.5} aria-hidden="true" />
}

function DemosSection() {
  return (
    <section id="demos" className="industrial-container industrial-section industrial-section--demos" aria-labelledby="demos-heading">
      <div className="industrial-section-head demos-head">
        <div>
          <p className="industrial-eyebrow">05 / project demonstrations</p>
          <h2 id="demos-heading">See Foreman in action.</h2>
        </div>
        <p>Browser simulations above illustrate the flow locally. Upcoming recordings show verified backend execution — no autoplay or tracking embeds.</p>
      </div>
      <div className="demos-grid">
        {PROJECT_DEMOS.map((demo) => {
          const published = Boolean(demo.videoUrl)
          return (
            <article className="demo-card industrial-panel" key={demo.id}>
              <div className="demo-card__media" aria-hidden={demo.thumbnailUrl ? undefined : true}>
                {demo.thumbnailUrl ? (
                  <img src={demo.thumbnailUrl} alt={`${demo.title} video thumbnail`} loading="lazy" />
                ) : (
                  <span className="demo-card__icon">
                    <DemoIcon icon={demo.icon} />
                  </span>
                )}
              </div>
              <div className="demo-card__body">
                <h3>{demo.title}</h3>
                <p className="demo-card__desc">{demo.description}</p>
                <div className="demo-card__meta">
                  <span className="demo-card__duration">{demo.duration}</span>
                  {!published && <span className="demo-card__badge">Upcoming</span>}
                </div>
                {published && demo.videoUrl && (
                  <div className="demo-card__actions">
                    <a
                      className="builder-link"
                      href={demo.videoUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      <ExternalLink size={14} strokeWidth={1.75} aria-hidden="true" />
                      Watch video
                    </a>
                    {demo.transcriptUrl && (
                      <a
                        className="builder-link"
                        href={demo.transcriptUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        Captions / transcript
                      </a>
                    )}
                  </div>
                )}
              </div>
            </article>
          )
        })}
      </div>
    </section>
  )
}

export default DemosSection
