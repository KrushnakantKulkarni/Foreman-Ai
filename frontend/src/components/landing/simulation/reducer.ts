import { SCENARIOS } from './scenarios'
import type { SimulationAction, SimulationEvent, SimulationState } from './types'

export const INITIAL_SIMULATION_STATE: SimulationState = {
  scenario: 'retrieval',
  phase: 'ready',
  step: 'request',
  outcome: 'pending',
  run: null,
  sequence: 0,
  history: [],
}

const appendEvent = (run: SimulationState['run'], event: SimulationEvent) =>
  run ? { ...run, events: [...run.events, event] } : run

const withRunGuard = (state: SimulationState, runId: string) =>
  state.run?.id === runId ? state : null

const addCompletedRun = (state: SimulationState, outcome: 'retrieved' | 'approved' | 'blocked', detail: string, events: SimulationEvent[]) => {
  if (!state.run) return state
  const completed = {
    id: state.run.id,
    scenario: state.run.scenario,
    title: state.run.title,
    outcome,
    detail,
    events,
  }
  return {
    ...state,
    run: null,
    history: [completed, ...state.history].slice(0, 20),
  }
}

export function simulationReducer(state: SimulationState, action: SimulationAction): SimulationState {
  switch (action.type) {
    case 'SELECT_SCENARIO':
      return {
        ...state,
        scenario: action.scenario,
        phase: 'ready',
        step: 'request',
        outcome: 'pending',
        run: null,
      }

    case 'START': {
      if (state.phase === 'running' || state.phase === 'waiting') return state
      const nextSequence = state.sequence + 1
      const definition = SCENARIOS[state.scenario]
      const run = {
        id: `FM-LOCAL-${String(nextSequence).padStart(3, '0')}`,
        scenario: state.scenario,
        title: definition.title,
        events: [action.event],
      }
      return {
        ...state,
        sequence: nextSequence,
        phase: 'running',
        step: 'request',
        outcome: 'pending',
        run,
      }
    }

    case 'ADVANCE_CONTEXT': {
      if (!withRunGuard(state, action.runId) || state.phase !== 'running') return state
      return { ...state, step: 'context', run: appendEvent(state.run, action.event) }
    }

    case 'ATTACH_CONTEXT': {
      if (!withRunGuard(state, action.runId) || state.phase !== 'running') return state
      return { ...state, step: 'tool', run: appendEvent(state.run, action.event) }
    }

    case 'SELECT_TOOL': {
      if (!withRunGuard(state, action.runId) || state.phase !== 'running') return state
      return { ...state, step: 'tool', run: appendEvent(state.run, action.event) }
    }

    case 'WAIT_FOR_AUTHORIZATION': {
      if (!withRunGuard(state, action.runId) || state.phase !== 'running' || state.scenario !== 'email') {
        return state
      }
      return { ...state, phase: 'waiting', step: 'approval', run: appendEvent(state.run, action.event) }
    }

    case 'COMPLETE_RETRIEVAL': {
      if (!withRunGuard(state, action.runId) || state.phase !== 'running' || state.scenario !== 'retrieval') {
        return state
      }
      const run = appendEvent(state.run, action.event)
      const completedState = { ...state, phase: 'complete' as const, step: 'result' as const, outcome: 'retrieved' as const, run }
      return addCompletedRun(completedState, 'retrieved', 'Read-only retrieval completed', run?.events ?? [])
    }

    case 'DECIDE': {
      if (!withRunGuard(state, action.runId) || state.phase !== 'waiting') return state
      const outcome = action.approved ? 'approved' : 'blocked'
      const phase = action.approved ? 'complete' : 'rejected'
      const detail = action.approved
        ? 'Approval recorded; simulated send completed'
        : 'Authorization denied; execution blocked'
      const completedState = {
        ...state,
        phase: phase as 'complete' | 'rejected',
        step: 'result' as const,
        outcome: outcome as 'approved' | 'blocked',
        run: state.run ? { ...state.run, events: [...state.run.events, ...action.events] } : null,
      }
      return addCompletedRun(completedState, outcome, detail, completedState.run?.events ?? [])
    }

    case 'RESET':
      return {
        ...state,
        phase: 'ready',
        step: 'request',
        outcome: 'pending',
        run: null,
      }

    default:
      return state
  }
}
