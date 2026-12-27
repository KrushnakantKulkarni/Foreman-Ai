import { ApiError } from '../api/errors'
import { isAgentId, normalizeId } from '../api/contracts'

type Operation = 'create' | 'invoke' | 'approve' | 'reject' | 'expire' | 'recover'
export type OperationState = 'ready' | 'blocked' | 'unavailable'
const prefix = 'foreman-operation-v1:'
const recoveryPrefix = 'foreman-recovery-v1:'
const retryPrefix = 'foreman-retry-v1:'
const notice = 'foreman-operation-changed'
const retryNotice = 'foreman-retry-changed'
export class OperationGuardError extends Error {
  constructor(message: string) { super(message); this.name = 'OperationGuardError' }
}
function storageKey(identity: string, scope: string): string {
  if (!isAgentId(identity) || (scope !== 'creation' && !isAgentId(scope))) throw new OperationGuardError('Operation protection is unavailable. No request was sent.')
  return `${prefix}${normalizeId(identity)}:${scope === 'creation' ? 'creation' : normalizeId(scope)}`
}
function recoveryKey(identity: string, scope: string): string {
  if (!isAgentId(identity) || !isAgentId(scope)) throw new OperationGuardError('Operation protection is unavailable. No request was sent.')
  return `${recoveryPrefix}${normalizeId(identity)}:${normalizeId(scope)}`
}
function storage(): Storage {
  try {
    if (typeof localStorage === 'undefined' || typeof localStorage.getItem !== 'function' || typeof localStorage.setItem !== 'function' || typeof localStorage.removeItem !== 'function') throw new Error()
    return localStorage
  } catch { throw new OperationGuardError('Operation protection is unavailable. No request was sent.') }
}
function locksAvailable(): boolean { return typeof navigator !== 'undefined' && !!navigator.locks && typeof navigator.locks.request === 'function' }
function announce() { if (typeof window !== 'undefined') window.dispatchEvent(new Event(notice)) }
function announceRetry() { if (typeof window !== 'undefined') window.dispatchEvent(new Event(retryNotice)) }
export function operationState(identity: string, scope: string): OperationState {
  try {
    if (!locksAvailable()) return 'unavailable'
    const store = storage()
    if (store.getItem(storageKey(identity, scope)) !== null) return 'blocked'
    if (scope !== 'creation' && store.getItem(recoveryKey(identity, scope)) !== null) return 'blocked'
    return 'ready'
  } catch { return 'unavailable' }
}
export function recoveryState(identity: string, scope: string): OperationState {
  try {
    if (!locksAvailable()) return 'unavailable'
    return storage().getItem(recoveryKey(identity, scope)) === null ? 'ready' : 'blocked'
  } catch { return 'unavailable' }
}
export function subscribeOperations(callback: () => void): () => void {
  window.addEventListener('storage', callback); window.addEventListener(notice, callback)
  return () => { window.removeEventListener('storage', callback); window.removeEventListener(notice, callback) }
}
export function invokeRetryScope(identity: string): string | null {
  return isAgentId(identity) ? `${retryPrefix}${normalizeId(identity)}:invoke` : null
}
export function publicRetryScope(operation: string): string {
  return `${retryPrefix}public:${operation}`
}
export function readRetryUntil(scopeKey: string | null): number {
  if (!scopeKey) return 0
  try {
    const raw = storage().getItem(scopeKey)
    if (!raw) return 0
    const parsed = JSON.parse(raw) as { retry_until?: unknown }
    if (typeof parsed?.retry_until !== 'number' || !Number.isFinite(parsed.retry_until)) return 0
    if (parsed.retry_until <= Date.now()) {
      try { storage().removeItem(scopeKey) } catch { /* ignore */ }
      return 0
    }
    return parsed.retry_until
  } catch { return 0 }
}
export function writeRetryUntil(scopeKey: string | null, retryAfterSeconds: number): number {
  if (!Number.isFinite(retryAfterSeconds) || retryAfterSeconds <= 0) return 0
  const until = Date.now() + Math.ceil(retryAfterSeconds) * 1000
  if (!scopeKey) return until
  try {
    const store = storage()
    const existing = readRetryUntil(scopeKey)
    const next = Math.max(existing, until)
    store.setItem(scopeKey, JSON.stringify({ retry_until: next }))
    announceRetry()
    return next
  } catch { return until }
}
export function subscribeRetry(callback: () => void): () => void {
  window.addEventListener('storage', callback); window.addEventListener(retryNotice, callback)
  return () => { window.removeEventListener('storage', callback); window.removeEventListener(retryNotice, callback) }
}
const rejections: Record<string, number> = {
  validation_error: 422, invalid_idempotency_key: 400, invalid_token: 401,
  agent_not_found: 404, thread_not_found: 404, thread_busy: 409, thread_not_waiting: 409,
  approval_not_resumable: 409, execution_run_mismatch: 409, execution_not_recoverable: 409,
  checkpoint_inconsistent: 409, unsupported_history: 409, unsupported_agent_tools: 409,
  rate_limit_exceeded: 429,
}
function rejected(error: unknown, operation: Operation): boolean {
  if (!(error instanceof ApiError) || !error.problem.code) return false
  if (error.problem.code === 'concurrency_limit_exceeded') {
    return operation === 'invoke' && error.problem.status === 429
  }
  return rejections[error.problem.code] === error.problem.status
}
export async function guardMutation<T>(identity: string, scope: string, operation: Operation, runId: string | null, action: (sent: () => void) => Promise<T>): Promise<T> {
  const lockKey = storageKey(identity, scope)
  const markerKey = operation === 'recover' ? recoveryKey(identity, scope) : lockKey
  const normalizedRunId = runId !== null ? normalizeId(runId) : null
  if (!locksAvailable() || (runId !== null && !isAgentId(runId))) throw new OperationGuardError('Operation protection is unavailable. No request was sent.')
  return navigator.locks.request(lockKey, { mode: 'exclusive', ifAvailable: true }, async lock => {
    if (!lock) throw new OperationGuardError('Another tab is processing this operation. No request was sent.')
    const store = storage()
    try {
      if (store.getItem(markerKey) !== null) {
        throw new OperationGuardError(operation === 'recover'
          ? 'An earlier recovery is unresolved. Refresh the authoritative state; duplicate recovery is blocked.'
          : 'An earlier operation is unresolved. Refresh the authoritative state; another mutation is blocked.')
      }
      const marker = JSON.stringify({ operation, run_id: normalizedRunId })
      store.setItem(markerKey, marker)
      if (store.getItem(markerKey) !== marker) throw new Error()
      if (operation !== 'recover' && scope !== 'creation' && store.getItem(recoveryKey(identity, scope)) !== null) {
        try { store.removeItem(markerKey) } catch { /* ignore */ }
        throw new OperationGuardError('An earlier recovery is unresolved. Refresh the authoritative state; another mutation is blocked.')
      }
    } catch (error) {
      if (error instanceof OperationGuardError) throw error
      throw new OperationGuardError('Operation protection is unavailable. No request was sent.')
    }
    announce()
    let sent = false
    let clear = false
    try {
      const result = await action(() => { sent = true })
      clear = true
      return result
    } catch (error) {
      clear = !sent || rejected(error, operation)
      throw error
    } finally {
      if (clear) {
        try { store.removeItem(markerKey) } catch { /* Keeping a marker blocks unsafe retries. */ }
      }
      announce()
    }
  })
}
