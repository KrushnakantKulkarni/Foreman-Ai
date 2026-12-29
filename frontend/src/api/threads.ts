import { isAgentId, normalizeId } from './contracts'
import { InvalidConversationIdentifierError } from './errors'
import type { AuthenticatedRequest } from './agents'

export type EmailDeliveryMode = 'simulated' | 'real'
export type EmailDeliveryOutcome = 'simulated' | 'provider_accepted' | 'rejected' | 'uncertain'
export type EmailDelivery = { approval_id: string; delivery_mode: EmailDeliveryMode; delivery_outcome: EmailDeliveryOutcome }
export type Thread = { id: string; agent_id: string; status: string; run_id: string | null; execution_outcome: string | null; execution_error_code: string | null; created_at: string; updated_at: string }
export type Message = { role: 'user' | 'assistant'; content: string }
export type Proposal = { id: string; tool_name: string; arguments: Record<string, string>; status: string; expired: boolean; expires_at: string; decided_at: string | null; execution_started_at: string | null; executed_at: string | null; delivery_mode: EmailDeliveryMode | null; delivery_outcome: EmailDeliveryOutcome | null }
export type Approvals = { thread_id: string; run_id: string | null; status: string; actionable: boolean; approvals: Proposal[] }
export type Source = { reference: string; chunk_id: string; upload_id: string | null; filename: string; page_number: number | null; chunk_index: number }
export type Invocation = { thread_id: string; run_id: string; status: 'idle' | 'waiting_approval'; assistant_response?: string | null; approval_ids?: string[]; sources?: Source[] }
export type Resolution = { thread_id: string; run_id: string; status: 'idle'; approval_decision?: boolean; execution_outcome?: string; approval_ids?: string[]; email_deliveries?: EmailDelivery[] }
const record = (x: unknown): x is Record<string, unknown> => !!x && typeof x === 'object' && !Array.isArray(x)
const date = (x: unknown): x is string => typeof x === 'string' && Number.isFinite(Date.parse(x))
const nullableDate = (x: unknown) => x === null || date(x)
const nullableString = (x: unknown) => x === null || typeof x === 'string'
const nullableId = (x: unknown) => x === null || isAgentId(x)
const ids = (x: unknown): x is string[] => Array.isArray(x) && x.length >= 1 && x.length <= 10 && x.every(isAgentId) && new Set(x).size === x.length
const isEmailMode = (x: unknown): x is EmailDeliveryMode => x === 'simulated' || x === 'real'
const isEmailOutcome = (x: unknown): x is EmailDeliveryOutcome => x === 'simulated' || x === 'provider_accepted' || x === 'rejected' || x === 'uncertain'
const validModeOutcomePair = (mode: EmailDeliveryMode, outcome: EmailDeliveryOutcome | null) => outcome === null || outcome === 'rejected' || (mode === 'simulated' ? outcome === 'simulated' : outcome === 'provider_accepted' || outcome === 'uncertain')
const isEmailDelivery = (x: unknown): x is EmailDelivery => record(x) && isAgentId(x.approval_id) && isEmailMode(x.delivery_mode) && isEmailOutcome(x.delivery_outcome) && validModeOutcomePair(x.delivery_mode, x.delivery_outcome)
const validDeliveries = (x: unknown, expectedIds?: string[]) => {
  if (!Array.isArray(x) || x.length < 1 || x.length > 10 || !x.every(isEmailDelivery)) return false
  const seen = new Set(x.map(d => normalizeId(d.approval_id)))
  if (seen.size !== x.length) return false
  if (expectedIds) {
    const allowed = new Set(expectedIds.map(normalizeId))
    if (!x.every(d => allowed.has(normalizeId(d.approval_id)))) return false
  }
  return true
}
export const isThread = (x: unknown): x is Thread => record(x) && isAgentId(x.id) && isAgentId(x.agent_id) && typeof x.status === 'string' && nullableId(x.run_id) && nullableString(x.execution_outcome) && nullableString(x.execution_error_code) && date(x.created_at) && date(x.updated_at)
const isMessage = (x: unknown): x is Message => record(x) && (x.role === 'user' || x.role === 'assistant') && typeof x.content === 'string'
const isProposal = (x: unknown): x is Proposal => {
  if (!(record(x) && isAgentId(x.id) && typeof x.tool_name === 'string' && record(x.arguments) && Object.values(x.arguments).every(v => typeof v === 'string') && typeof x.status === 'string' && typeof x.expired === 'boolean' && date(x.expires_at) && nullableDate(x.decided_at) && nullableDate(x.execution_started_at) && nullableDate(x.executed_at))) return false
  if (x.tool_name === 'send_email') return isEmailMode(x.delivery_mode) && (x.delivery_outcome === null || isEmailOutcome(x.delivery_outcome)) && validModeOutcomePair(x.delivery_mode, x.delivery_outcome)
  return x.delivery_mode === null && x.delivery_outcome === null
}
export const isApprovals = (x: unknown): x is Approvals => record(x) && isAgentId(x.thread_id) && nullableId(x.run_id) && typeof x.status === 'string' && typeof x.actionable === 'boolean' && Array.isArray(x.approvals) && x.approvals.every(isProposal)
const isSource = (x: unknown): x is Source => record(x) && typeof x.reference === 'string' && /^\[S[1-9]\d*\]$/.test(x.reference) && isAgentId(x.chunk_id) && nullableId(x.upload_id) && typeof x.filename === 'string' && (x.page_number === null || Number.isInteger(x.page_number)) && Number.isInteger(x.chunk_index)
export const isInvocation = (x: unknown): x is Invocation => record(x) && isAgentId(x.thread_id) && isAgentId(x.run_id) && (x.status === 'waiting_approval' ? ids(x.approval_ids) : x.status === 'idle' && (x.assistant_response === null || typeof x.assistant_response === 'string') && (x.sources === undefined || Array.isArray(x.sources) && x.sources.every(isSource)))
const resolution = (x: unknown, expectedIds?: string[]): x is Resolution => record(x) && isAgentId(x.thread_id) && isAgentId(x.run_id) && x.status === 'idle' && (typeof x.approval_decision === 'boolean' || x.execution_outcome === 'expired' && ids(x.approval_ids)) && (x.email_deliveries === undefined || validDeliveries(x.email_deliveries, expectedIds))
const sameIdSet = (actual: string[] | undefined, expected: string[]) => {
  if (!actual || actual.length !== expected.length) return false
  const expectedSet = new Set(expected.map(normalizeId))
  const actualSet = new Set(actual.map(normalizeId))
  return expectedSet.size === expected.length && actualSet.size === expectedSet.size && actual.every(x => expectedSet.has(normalizeId(x)))
}
const path = (id: string) => { if (!isAgentId(id)) throw new InvalidConversationIdentifierError(); return `/threads/${encodeURIComponent(normalizeId(id))}` }
const page = (limit: number, offset: number) => { if (!Number.isInteger(limit) || limit < 1 || limit > 100 || !Number.isInteger(offset) || offset < 0 || offset > 10000) throw new Error('Invalid pagination'); return `limit=${limit}&offset=${offset}` }
const post = (body: object, key?: string): RequestInit => ({ method: 'POST', headers: key ? { 'Idempotency-Key': key } : undefined, body: JSON.stringify(body) })
const keyCheck = (key: string) => { if (!/^[\x21-\x7e]{1,128}$/.test(key)) throw new Error('Invalid operation key') }
const batchCheck = (run: string, approvals: string[]) => { if (!isAgentId(run) || !ids(approvals)) throw new Error('Invalid approval batch') }
export const listThreads = (request: AuthenticatedRequest, limit = 50, offset = 0, signal?: AbortSignal) => request<Thread[]>(`/threads?${page(limit, offset)}`, { signal }, { expectedStatus: 200, validate: (v): v is Thread[] => Array.isArray(v) && v.every(isThread) })
export const createThread = (request: AuthenticatedRequest, agent_id: string) => {
  if (!isAgentId(agent_id)) throw new Error('Invalid agent identifier')
  const agentId = normalizeId(agent_id)
  return request<Thread>('/threads', post({ agent_id: agentId }), { expectedStatus: 201, validate: (v): v is Thread => isThread(v) && normalizeId(v.agent_id) === agentId })
}
export const getThread = (request: AuthenticatedRequest, id: string, signal?: AbortSignal) => {
  const tid = isAgentId(id) ? normalizeId(id) : id
  return request<Thread>(path(id), { signal }, { expectedStatus: 200, validate: (v): v is Thread => isThread(v) && normalizeId(v.id) === tid })
}
export const getMessages = (request: AuthenticatedRequest, id: string, limit = 50, offset = 0, signal?: AbortSignal) => request<Message[]>(`${path(id)}/messages?${page(limit, offset)}`, { signal }, { expectedStatus: 200, validate: (v): v is Message[] => Array.isArray(v) && v.every(isMessage) })
export const getApprovals = (request: AuthenticatedRequest, id: string, signal?: AbortSignal) => {
  const tid = isAgentId(id) ? normalizeId(id) : id
  return request<Approvals>(`${path(id)}/approvals`, { signal }, { expectedStatus: 200, validate: (v): v is Approvals => isApprovals(v) && normalizeId(v.thread_id) === tid })
}
export const invoke = (request: AuthenticatedRequest, id: string, message: string, key: string) => {
  if (!message.trim() || Array.from(message).length > 20000) throw new Error('Invalid message'); keyCheck(key)
  const tid = isAgentId(id) ? normalizeId(id) : id
  return request<Invocation>(`${path(id)}/invoke`, post({ message }, key), { expectedStatus: 200, validate: (v): v is Invocation => isInvocation(v) && normalizeId(v.thread_id) === tid })
}
export const resume = (request: AuthenticatedRequest, id: string, run_id: string, approval_ids: string[], decision: boolean, key: string) => {
  batchCheck(run_id, approval_ids); keyCheck(key); if (typeof decision !== 'boolean') throw new Error('Invalid decision')
  const tid = isAgentId(id) ? normalizeId(id) : id; const rid = normalizeId(run_id); const normalizedIds = approval_ids.map(normalizeId)
  return request<Resolution>(`${path(id)}/resume`, post({ run_id: rid, approval_ids: normalizedIds, decision }, key), { expectedStatus: 200, validate: (v): v is Resolution => resolution(v, normalizedIds) && normalizeId(v.thread_id) === tid && normalizeId(v.run_id) === rid && v.approval_decision === decision })
}
export const expire = (request: AuthenticatedRequest, id: string, run_id: string, approval_ids: string[], key: string) => {
  batchCheck(run_id, approval_ids); keyCheck(key)
  const tid = isAgentId(id) ? normalizeId(id) : id; const rid = normalizeId(run_id); const normalizedIds = approval_ids.map(normalizeId)
  return request<Resolution>(`${path(id)}/approvals/expire`, post({ run_id: rid, approval_ids: normalizedIds }, key), { expectedStatus: 200, validate: (v): v is Resolution => resolution(v) && normalizeId(v.thread_id) === tid && normalizeId(v.run_id) === rid && v.execution_outcome === 'expired' && sameIdSet(v.approval_ids, normalizedIds) })
}
export const recover = (request: AuthenticatedRequest, id: string, run_id: string) => {
  if (!isAgentId(run_id)) throw new Error('Invalid run identifier')
  const tid = isAgentId(id) ? normalizeId(id) : id; const rid = normalizeId(run_id)
  return request<Thread>(`${path(id)}/recover`, post({ run_id: rid }), { expectedStatus: 200, validate: (v): v is Thread => isThread(v) && normalizeId(v.id) === tid && v.run_id !== null && normalizeId(v.run_id) === rid && v.status === 'idle' })
}

export function coherentBatch(thread: Thread, data: Approvals | null): data is Approvals {
  return !!data && thread.status === 'waiting_approval' && !!thread.run_id && normalizeId(data.thread_id) === normalizeId(thread.id) && data.run_id !== null && normalizeId(data.run_id) === normalizeId(thread.run_id) && data.status === 'waiting_approval' && data.actionable === true && ids(data.approvals.map(a => a.id)) && data.approvals.every(a => a.status === 'pending' && a.decided_at === null && a.execution_started_at === null && a.executed_at === null && a.delivery_outcome === null)
}
const hasSingleRecipient = (to: string) => to.length <= 255 && !/[\s,;<>]/.test(to) && to.indexOf('@') > 0 && to.indexOf('@') === to.lastIndexOf('@') && to.indexOf('@') < to.length - 1
const isPrintableSubject = (subject: string) => subject.length <= 200 && !/[\p{Cc}\p{Cs}\p{Zl}\p{Zp}]/u.test(subject)
const isPlainTextBody = (body: string) => body.length <= 4000 && !/[\p{Cs}\p{Zl}\p{Zp}]/u.test(body) && !/[^\P{Cc}\n\r\t]/u.test(body)
export const validEmailArguments = (mode: EmailDeliveryMode, args: Record<string, string>) => {
  if (Object.keys(args).length !== 3 || !['to', 'subject', 'body'].every(k => typeof args[k] === 'string' && !!args[k].trim())) return false
  if (mode !== 'real') return true
  return hasSingleRecipient(args.to) && isPrintableSubject(args.subject) && isPlainTextBody(args.body)
}
export const validProposal = (a: Proposal) => a.tool_name === 'send_email' && isEmailMode(a.delivery_mode) && validEmailArguments(a.delivery_mode, a.arguments)
export const expiredProposal = (a: Proposal, now = Date.now()) => a.expired || Date.parse(a.expires_at) <= now
