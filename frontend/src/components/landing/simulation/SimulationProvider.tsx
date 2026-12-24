import { useEffect, useMemo, useReducer, useRef } from 'react'
import { SCENARIOS } from './scenarios'
import { INITIAL_SIMULATION_STATE, simulationReducer } from './reducer'
import { SimulationContext } from './context'
import type { SimulationAction, SimulationEvent, ScenarioId } from './types'

const event = (message: string, tone: SimulationEvent['tone'] = 'neutral'): SimulationEvent => ({
  id: `${Date.now()}-${Math.random()}`,
  time: new Date().toLocaleTimeString([], { hour12: false }),
  message,
  tone,
})

function SimulationProvider({ children }: { children: React.ReactNode }) {
  const [state, dispatch] = useReducer(simulationReducer, INITIAL_SIMULATION_STATE)
  const timers = useRef<ReturnType<typeof setTimeout>[]>([])

  const clearTimers = () => {
    timers.current.forEach(clearTimeout)
    timers.current = []
  }

  useEffect(() => {
    clearTimers()
    if (state.phase !== 'running' || !state.run) return
    const runId = state.run.id
    const schedule = (delay: number, action: SimulationAction) => {
      const timer = setTimeout(() => dispatch(action), delay)
      timers.current.push(timer)
    }

    if (state.step === 'request') {
      schedule(420, { type: 'ADVANCE_CONTEXT', runId, event: event('Retrieving illustrative tenant-scoped context.') })
    } else if (state.step === 'context') {
      schedule(620, { type: 'ATTACH_CONTEXT', runId, event: event(`Three illustrative fragments attached; tool selected: ${SCENARIOS[state.scenario].tool}.`, 'success') })
    } else if (state.step === 'tool' && state.scenario === 'email') {
      schedule(260, { type: 'WAIT_FOR_AUTHORIZATION', runId, event: event('Sensitive action paused. Human authorization required.', 'warning') })
    } else if (state.step === 'tool' && state.scenario === 'retrieval') {
      schedule(480, { type: 'COMPLETE_RETRIEVAL', runId, event: event('Read-only retrieval completed.', 'success') })
    }
    return clearTimers
  }, [state.phase, state.step, state.run, state.scenario])

  useEffect(() => clearTimers, [])

  const value = useMemo(() => ({
    state,
    selectScenario: (scenario: ScenarioId) => { clearTimers(); dispatch({ type: 'SELECT_SCENARIO', scenario }) },
    start: () => dispatch({ type: 'START', event: event('Request accepted; interpreting intent.') }),
    reset: () => { clearTimers(); dispatch({ type: 'RESET' }) },
    decide: (approved: boolean) => {
      if (state.phase !== 'waiting' || !state.run) return
      clearTimers()
      dispatch({ type: 'DECIDE', runId: state.run.id, approved, events: [event(`Human decision ${approved ? 'approved' : 'rejected'}.`, approved ? 'success' : 'danger'), event(approved ? 'Simulated send completed.' : 'Sensitive action blocked.', approved ? 'success' : 'danger')] })
    },
  }), [state])

  return <SimulationContext.Provider value={value}>{children}</SimulationContext.Provider>
}

export default SimulationProvider
