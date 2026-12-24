import { useSimulation } from './simulation/useSimulation'
import { SCENARIO_ORDER, SCENARIOS } from './simulation/scenarios'
import IndustrialExecutionVisualization from './IndustrialExecutionVisualization'
import AuthorizationInspector from './AuthorizationInspector'
import ExecutionEventStream from './ExecutionEventStream'
import ExecutionHistory from './ExecutionHistory'
import './IndustrialLanding.css'

const stepOrder = ['request', 'context', 'tool', 'approval', 'result'] as const

function statusFor(phase: string) {
  if (phase === 'waiting') return ['WAITING', 'is-waiting']
  if (phase === 'complete') return ['SIMULATED', 'is-complete']
  if (phase === 'rejected') return ['REJECTED', 'is-rejected']
  if (phase === 'running') return ['RUNNING', 'is-running']
  return ['READY', '']
}

function ExecutionRoom() {
  const { state, selectScenario, start, reset } = useSimulation()
  const [status, statusClass] = statusFor(state.phase)
  const currentIndex = stepOrder.indexOf(state.step)
  const isBusy = state.phase === 'running' || state.phase === 'waiting'

  return (
    <section id="playground" className="industrial-container industrial-section industrial-section--playground" aria-labelledby="playground-heading">
      <span id="product" className="industrial-anchor-alias" aria-hidden="true" />
      <span id="human-approval" className="industrial-anchor-alias" aria-hidden="true" />
      <span id="execution" className="industrial-anchor-alias" aria-hidden="true" />
      <div className="industrial-section-head"><div><p className="industrial-eyebrow">01 / execution room</p><h2 id="playground-heading">A controlled run, in plain sight.</h2></div><p>Choose an illustrative task. Every step stays in this browser.</p></div>
      <div className="playground industrial-panel">
        <aside className="scenario-rail" aria-label="Simulation scenarios">
          <div className="rail-label">Scenario selector</div>
          {SCENARIO_ORDER.map((scenario, index) => {
            const item = SCENARIOS[scenario]
            return <button className={`scenario ${state.scenario === scenario ? 'is-selected' : ''}`} type="button" key={scenario} onClick={() => selectScenario(scenario)} aria-pressed={state.scenario === scenario}><span>{String(index + 1).padStart(2, '0')}</span><b>{item.railTitle}</b><small>{item.description}</small></button>
          })}
          <div className="rail-foot">Demonstration mode<br /><strong>No external requests</strong></div>
        </aside>
        <div className="execution-room__body">
          <div className="execution-top"><div><span className="industrial-mono">Run / {state.run?.id ?? 'FM-LOCAL-000'}</span><h3>{SCENARIOS[state.scenario].title}</h3></div><div className={`industrial-status ${statusClass}`}><i /> <span>{status}</span></div></div>
          <div className="pipeline" aria-label="Execution steps">{stepOrder.map((step, index) => <div className={`pipeline-step ${step === state.step ? 'is-active' : ''} ${index < currentIndex ? 'is-complete' : ''}`} key={step}><span>{String(index + 1).padStart(2, '0')}</span>{step === 'request' ? 'Request' : step === 'context' ? 'Context' : step === 'tool' ? 'Tool' : step === 'approval' ? 'Approval' : 'Result'}</div>)}</div>
          <div className={`state-banner ${state.phase === 'waiting' ? 'is-waiting' : state.phase === 'complete' ? 'is-complete' : state.phase === 'rejected' ? 'is-rejected' : ''}`}>{state.phase === 'ready' ? 'Ready for a local simulation.' : state.phase === 'running' ? 'Interpreting request and building execution state.' : state.phase === 'waiting' ? 'Paused at human authorization. No sensitive execution has occurred.' : state.phase === 'rejected' ? 'Authorization denied; execution blocked.' : 'Illustrative execution outcome recorded.'}</div>
          <IndustrialExecutionVisualization />
          <ExecutionEventStream />
          <div className="execution-controls"><button className="industrial-button industrial-button--primary" type="button" onClick={start} disabled={isBusy}>Run simulation <span aria-hidden="true">↗</span></button><button className="industrial-button" type="button" onClick={reset}>Reset</button><span className="boundary-note">{SCENARIOS[state.scenario].boundary}</span></div>
          <AuthorizationInspector />
        </div>
      </div>
      <ExecutionHistory />
    </section>
  )
}

export default ExecutionRoom
