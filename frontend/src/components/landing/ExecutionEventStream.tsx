import { useSimulation } from './simulation/useSimulation'
import './IndustrialLanding.css'

function ExecutionEventStream() {
  const { state } = useSimulation()
  const events = state.run?.events ?? []
  return (
    <div className="industrial-console" aria-label="Illustrative execution event stream">
      <div className="industrial-console__head"><span>Event stream</span><span>{state.phase === 'ready' ? 'awaiting input' : 'local / simulated'}</span></div>
      <div className="industrial-console__lines" aria-live="polite">
        {events.length === 0 ? (
          <div><time>--:--:--</time><span>Run prepared. Select a scenario to begin.</span></div>
        ) : events.map((item) => (
          <div key={item.id} data-tone={item.tone}><time>{item.time}</time><span>{item.message}</span></div>
        ))}
      </div>
    </div>
  )
}

export default ExecutionEventStream
