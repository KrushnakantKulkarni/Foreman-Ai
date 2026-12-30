import ArchitectureSection from '../components/landing/ArchitectureSection'
import BuilderSection from '../components/landing/BuilderSection'
import ClosingCTA from '../components/landing/ClosingCTA'
import DemosSection from '../components/landing/DemosSection'
import GovernedContext from '../components/landing/GovernedContext'
import IndustrialFooter from '../components/landing/IndustrialFooter'
import IndustrialHero from '../components/landing/IndustrialHero'
import IndustrialNavbar from '../components/landing/IndustrialNavbar'
import ExecutionRoom from '../components/landing/ExecutionRoom'
import SimulationProvider from '../components/landing/simulation/SimulationProvider'
import '../components/landing/IndustrialLanding.css'

function LandingPage({ portfolioMode = false }: { portfolioMode?: boolean }) {
  return (
    <SimulationProvider>
      <div className="industrial-page">
        <IndustrialNavbar portfolioMode={portfolioMode} />
        <main id="top">
          <div className="industrial-container"><IndustrialHero /></div>
          <ExecutionRoom />
          <GovernedContext />
          <section id="evidence" className="industrial-container industrial-section industrial-section--evidence" aria-labelledby="evidence-heading">
            <div className="industrial-section-head"><div><p className="industrial-eyebrow">03 / execution evidence</p><h2 id="evidence-heading">Every decision leaves a trace.</h2></div><p>Local records stay distinct so the active run never overwrites the past.</p></div>
            <p className="evidence-note">History is generated only by the browser-local simulation above. It is illustrative evidence, not production telemetry or immutable audit storage.</p>
          </section>
          <ArchitectureSection />
          {portfolioMode && <DemosSection />}
          {portfolioMode && <BuilderSection />}
          <ClosingCTA portfolioMode={portfolioMode} />
        </main>
        <IndustrialFooter portfolioMode={portfolioMode} />
      </div>
    </SimulationProvider>
  )
}

export default LandingPage
