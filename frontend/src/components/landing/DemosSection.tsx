import { PROJECT_DEMOS } from './demos'
import './IndustrialLanding.css'

function DemosSection() {
  return (
    <section id="demos" className="industrial-container industrial-section industrial-section--demos" aria-labelledby="demos-heading">
      <div className="industrial-section-head demos-head">
        <div>
          <p className="industrial-eyebrow">05 / project demonstrations</p>
          <h2 id="demos-heading">See Foreman in action.</h2>
        </div>
        <p>Browser simulations above illustrate the flow locally. These recordings show verified backend execution. Press play to watch with audio and English captions.</p>
      </div>
      <div className="demos-grid">
        {PROJECT_DEMOS.map((demo) => (
          <article className="demo-card industrial-panel" key={demo.id}>
            <div className="demo-card__media">
              <video
                controls
                playsInline
                preload="none"
                poster={demo.thumbnailUrl}
                src={demo.videoUrl}
                aria-labelledby={`demo-${demo.id}-title`}
                aria-describedby={`demo-${demo.id}-description`}
                width={1920}
                height={1080}
              >
                <track kind="captions" src={demo.transcriptUrl} srcLang="en" label="English" default />
                Your browser does not support video playback. Use the video link below.
              </video>
            </div>
            <div className="demo-card__body">
              <h3 id={`demo-${demo.id}-title`}>{demo.title}</h3>
              <p id={`demo-${demo.id}-description`} className="demo-card__desc">{demo.description}</p>
              <div className="demo-card__meta">
                <span className="demo-card__duration" aria-label={`Duration: ${demo.duration}`}>{demo.duration}</span>
              </div>
              <div className="demo-card__actions">
                <a className="builder-link" href={demo.videoUrl}>Open video<span className="portfolio-demo-form__sr">: {demo.title}</span></a>
                <a className="builder-link" href={demo.transcriptUrl}>English captions<span className="portfolio-demo-form__sr">: {demo.title}</span></a>
              </div>
            </div>
          </article>
        ))}
      </div>
    </section>
  )
}

export default DemosSection
