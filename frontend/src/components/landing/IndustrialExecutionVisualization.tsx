import { useSimulation } from './simulation/useSimulation'
import type { SimulationStep } from './simulation/types'
import './IndustrialLanding.css'

const steps: SimulationStep[] = ['request', 'context', 'tool', 'approval', 'result']

function nodeState(current: SimulationStep, node: SimulationStep, phase: string) {
  const currentIndex = steps.indexOf(current)
  const nodeIndex = steps.indexOf(node)
  if (phase === 'rejected' && (node === 'approval' || node === 'result')) return 'is-rejected'
  if (phase === 'waiting' && node === 'approval') return 'is-waiting'
  if (phase === 'complete' && node === 'result') return 'is-complete'
  return nodeIndex === currentIndex ? 'is-active' : nodeIndex < currentIndex ? 'is-complete' : ''
}

function IndustrialExecutionVisualization() {
  const { state } = useSimulation()
  const waiting = state.phase === 'waiting'
  const signalClass = waiting ? ' is-paused' : state.phase === 'complete' ? ' is-complete' : state.phase === 'rejected' ? ' is-rejected' : ''

  return (
    <div className="execution-canvas" aria-label="State-aware illustrative execution schematic">
      <div className="canvas-meta"><span>Live execution schematic</span><span>{waiting ? 'Awaiting decision' : state.phase}</span></div>
      <svg className="execution-svg" viewBox="0 0 760 250" role="img" aria-label="Execution path with retrieval and human authorization boundary">
        <path className="exec-grid" d="M0 54H760M0 125H760M0 196H760M95 0V250M250 0V250M420 0V250M590 0V250" />
        <path className="exec-link" d="M95 125H250M250 125H420M420 125H590M590 125H710" />
        <path className="exec-link exec-link--branch" d="M420 125V55H590M420 125V195H590" />
        <path className={`exec-signal${signalClass}`} d="M95 125H250M250 125H420M420 125H590M590 125H710" />
        <g className={`exec-node ${nodeState(state.step, 'request', state.phase)}`}><rect x="30" y="88" width="130" height="74" /><text x="47" y="113">REQUEST</text><text x="47" y="137" className="node-value">interpret intent</text><circle cx="145" cy="103" r="4" /></g>
        <g className={`exec-node ${nodeState(state.step, 'context', state.phase)}`}><rect x="185" y="88" width="130" height="74" /><text x="202" y="113">CONTEXT</text><text x="202" y="137" className="node-value">tenant retrieval</text><circle cx="300" cy="103" r="4" /></g>
        <g className={`exec-node ${nodeState(state.step, 'tool', state.phase)}`}><rect x="355" y="88" width="130" height="74" /><text x="372" y="113">TOOL PROPOSAL</text><text x="372" y="137" className="node-value">{state.scenario === 'email' ? 'send_email' : 'retrieval'}</text><circle cx="470" cy="103" r="4" /></g>
        <g className={`exec-node exec-node--boundary ${nodeState(state.step, 'approval', state.phase)}`}><rect x="525" y="88" width="130" height="74" /><text x="542" y="113">HUMAN GATE</text><text x="542" y="137" className="node-value">authorization</text><circle cx="640" cy="103" r="4" /></g>
        <g className={`exec-outcome ${nodeState(state.step, 'result', state.phase)}`}><rect x="670" y="101" width="72" height="48" /><text x="682" y="121">RESULT</text><text x="682" y="137" className="node-value">{state.outcome}</text></g>
        <text x="530" y="43" className="svg-note">approve branch</text><text x="530" y="230" className="svg-note">reject / blocked branch</text>
      </svg>
      <ol className="execution-mobile-path" aria-label="Execution path details">
        <li className={nodeState(state.step, 'request', state.phase)}><b>01 / Request</b><span>Interpret intent</span></li>
        <li className={nodeState(state.step, 'context', state.phase)}><b>02 / Context</b><span>Tenant-scoped illustrative retrieval</span></li>
        <li className={nodeState(state.step, 'tool', state.phase)}><b>03 / Tool proposal</b><span>{state.scenario === 'email' ? 'send_email' : 'retrieval'}</span></li>
        <li className={`is-boundary ${nodeState(state.step, 'approval', state.phase)}`}><b>04 / Human gate</b><span>{waiting ? 'Waiting for explicit authorization' : 'Authorization boundary'}</span></li>
        <li className={nodeState(state.step, 'result', state.phase)}><b>05 / Result</b><span>{state.outcome}</span></li>
      </ol>
    </div>
  )
}

export default IndustrialExecutionVisualization
