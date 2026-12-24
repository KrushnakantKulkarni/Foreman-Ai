export type ScenarioId = 'retrieval' | 'email'

export type SimulationPhase = 'ready' | 'running' | 'waiting' | 'complete' | 'rejected'

export type SimulationStep = 'request' | 'context' | 'tool' | 'approval' | 'result'

export type SimulationOutcome = 'pending' | 'retrieved' | 'approved' | 'blocked'

export type EventTone = 'neutral' | 'success' | 'warning' | 'danger'

export type SimulationEvent = {
  id: string
  time: string
  message: string
  tone?: EventTone
}

export type CompletedRun = {
  id: string
  scenario: ScenarioId
  title: string
  outcome: Exclude<SimulationOutcome, 'pending'>
  detail: string
  events: SimulationEvent[]
}

export type SimulationRun = {
  id: string
  scenario: ScenarioId
  title: string
  events: SimulationEvent[]
}

export type SimulationState = {
  scenario: ScenarioId
  phase: SimulationPhase
  step: SimulationStep
  outcome: SimulationOutcome
  run: SimulationRun | null
  sequence: number
  history: CompletedRun[]
}

export type SimulationAction =
  | { type: 'SELECT_SCENARIO'; scenario: ScenarioId }
  | { type: 'START'; event: SimulationEvent }
  | { type: 'ADVANCE_CONTEXT'; runId: string; event: SimulationEvent }
  | { type: 'ATTACH_CONTEXT'; runId: string; event: SimulationEvent }
  | { type: 'SELECT_TOOL'; runId: string; event: SimulationEvent }
  | { type: 'WAIT_FOR_AUTHORIZATION'; runId: string; event: SimulationEvent }
  | { type: 'COMPLETE_RETRIEVAL'; runId: string; event: SimulationEvent }
  | { type: 'DECIDE'; runId: string; approved: boolean; events: SimulationEvent[] }
  | { type: 'RESET' }
