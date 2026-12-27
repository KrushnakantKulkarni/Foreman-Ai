import { InvalidAgentIdentifierError } from './errors'
import type { ResponseSpec } from './client'
import { isAgentId, isAgentResponse, normalizeId, type AgentCreate, type AgentResponse, type AgentUpdate } from './contracts'

// The caller supplies the authenticated boundary; this module never handles tokens.
export type AuthenticatedRequest = <T>(path: string, options: RequestInit, spec: ResponseSpec<T>) => Promise<T>

const agent = { expectedStatus: 200, validate: isAgentResponse }
const agentPath = (id: string) => {
  if (!isAgentId(id)) {
    throw new InvalidAgentIdentifierError()
  }
  return `/agents/${encodeURIComponent(normalizeId(id))}`
}

export const listAgents = (request: AuthenticatedRequest, signal?: AbortSignal) =>
  request<AgentResponse[]>('/agents', { signal }, {
    expectedStatus: 200,
    validate: (value): value is AgentResponse[] => Array.isArray(value) && value.every(isAgentResponse),
  })
export const getAgent = (request: AuthenticatedRequest, id: string, signal?: AbortSignal) =>
  request<AgentResponse>(agentPath(id), { signal }, agent)
export const createAgent = (request: AuthenticatedRequest, body: AgentCreate) =>
  request<AgentResponse>('/agents', { method: 'POST', body: JSON.stringify(body) }, { ...agent, expectedStatus: 201 })
export const updateAgent = (request: AuthenticatedRequest, id: string, body: AgentUpdate) =>
  request<AgentResponse>(agentPath(id), { method: 'PATCH', body: JSON.stringify(body) }, agent)
export const deleteAgent = (request: AuthenticatedRequest, id: string) =>
  request<void>(agentPath(id), { method: 'DELETE' }, { expectedStatus: 204 })
