import { request } from './client'
import { isDemoAccepted, type DemoAccepted, type DemoRequest } from './contracts'
import { isAgentId, normalizeId } from './contracts'
import type { AuthenticatedRequest } from './agents'

export const submitDemoRequest = (body: DemoRequest, signal?: AbortSignal) =>
  request<DemoAccepted>(
    '/demo-requests',
    { method: 'POST', body: JSON.stringify(body), signal },
    undefined,
    { expectedStatus: 202, validate: isDemoAccepted },
  )

export type PendingDemoRequest = { id: string; email: string; name: string; reason: string; status: 'pending'; created_at: string }
export type DemoDecision = { id: string; status: 'approved' | 'denied' }
const record = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)
export const isPendingDemoRequest = (v: unknown): v is PendingDemoRequest => record(v) && isAgentId(v.id) && typeof v.email === 'string' && typeof v.name === 'string' && typeof v.reason === 'string' && v.status === 'pending' && typeof v.created_at === 'string' && Number.isFinite(Date.parse(v.created_at))
export function listDemoRequests(auth: AuthenticatedRequest, limit = 50, offset = 0, signal?: AbortSignal) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 100 || !Number.isInteger(offset) || offset < 0 || offset > 10000) throw new Error('Invalid pagination')
  return auth<PendingDemoRequest[]>(`/demo-requests?limit=${limit}&offset=${offset}`, { signal }, { expectedStatus: 200, validate: (v): v is PendingDemoRequest[] => Array.isArray(v) && v.length <= limit && v.every(isPendingDemoRequest) })
}
export function decideDemoRequest(auth: AuthenticatedRequest, id: string, decision: 'approve' | 'deny') {
  if (!isAgentId(id) || (decision !== 'approve' && decision !== 'deny')) throw new Error('Invalid decision')
  const normalized = normalizeId(id)
  return auth<DemoDecision>(`/demo-requests/${normalized}/${decision}`, { method: 'POST' }, { expectedStatus: 200, validate: (v): v is DemoDecision => record(v) && isAgentId(v.id) && normalizeId(v.id) === normalized && v.status === (decision === 'approve' ? 'approved' : 'denied') })
}
