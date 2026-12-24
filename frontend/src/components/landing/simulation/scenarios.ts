import type { ScenarioId } from './types'

export type ScenarioDefinition = {
  id: ScenarioId
  title: string
  railTitle: string
  description: string
  tool: string
  boundary: string
}

export const SCENARIOS: Record<ScenarioId, ScenarioDefinition> = {
  retrieval: {
    id: 'retrieval',
    title: 'Knowledge retrieval',
    railTitle: 'Retrieve context',
    description: 'Read-only knowledge access',
    tool: 'retrieval',
    boundary: 'Read-only path / no approval required',
  },
  email: {
    id: 'email',
    title: 'Sensitive email action',
    railTitle: 'Send an email',
    description: 'Sensitive action / approval gate',
    tool: 'send_email',
    boundary: 'Paused only when authorization is required',
  },
}

export const SCENARIO_ORDER: ScenarioId[] = ['retrieval', 'email']
