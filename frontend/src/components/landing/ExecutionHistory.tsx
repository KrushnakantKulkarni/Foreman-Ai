import { useSimulation } from './simulation/useSimulation'
import './IndustrialLanding.css'

function outcomeLabel(outcome: string) {
  if (outcome === 'retrieved') return 'COMPLETE'
  if (outcome === 'approved') return 'SIMULATED'
  return 'REJECTED'
}

function ExecutionHistory() {
  const { state } = useSimulation()
  return (
    <div className="history-panel industrial-panel">
      <div className="history-panel__head"><span>Local execution history</span><span className="industrial-mono">Simulated / current session</span></div>
      {state.history.length === 0 ? (
        <p className="empty-history">No completed runs yet. Use the execution room above.</p>
      ) : (
        <div className="history-list">
          {state.history.map((run, index) => (
            <details className="history-row" key={run.id}>
              <summary>
                <span className="history-index">{String(state.history.length - index).padStart(2, '0')}</span>
                <span><b>{run.id} / {run.title}</b><small>{run.scenario === 'email' ? 'SENSITIVE ACTION' : 'READ-ONLY RETRIEVAL'} / {run.detail}</small></span>
                <span className={`history-pill ${run.outcome === 'blocked' ? 'is-rejected' : ''}`}>{outcomeLabel(run.outcome)}</span>
              </summary>
              <div className="history-detail">
                {run.events.map((item) => <div key={item.id}><time>{item.time}</time> {item.message}</div>)}
              </div>
            </details>
          ))}
        </div>
      )}
    </div>
  )
}

export default ExecutionHistory
