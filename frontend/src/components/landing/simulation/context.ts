import { createContext } from 'react'
import type { ScenarioId, SimulationState } from './types'

export type SimulationContextValue = {
  state: SimulationState
  selectScenario: (scenario: ScenarioId) => void
  start: () => void
  reset: () => void
  decide: (approved: boolean) => void
}

export const SimulationContext = createContext<SimulationContextValue | null>(null)
