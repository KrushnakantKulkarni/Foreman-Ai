import { ApiError } from '../api/errors'
import { isAgentId, normalizeId } from '../api/contracts'

type Operation = 'create' | 'invoke' | 'approve' | 'reject' | 'expire' | 'recover' | 'document_upload' | 'document_embed' | 'document_delete' | 'demo_approve' | 'demo_deny'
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
  const ownerScope = scope.startsWith('owner:') && isAgentId(scope.slice(6))
  if (!isAgentId(identity) || (scope !== 'creation' && scope !== 'documents' && !isAgentId(scope) && !ownerScope)) throw new OperationGuardError('Operation protection is unavailable. No request was sent.')
  return `${prefix}${normalizeId(identity)}:${ownerScope ? `owner:${normalizeId(scope.slice(6))}` : scope === 'creation' || scope === 'documents' ? scope : normalizeId(scope)}`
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
export function demoDecisionCompleted(identity: string, requestId: string): boolean {
  try { return storage().getItem(`${storageKey(identity, `owner:${requestId}`)}:completed`) !== null }
  catch { return false }
}
function announce() { if (typeof window !== 'undefined') window.dispatchEvent(new Event(notice)) }
function announceRetry() { if (typeof window !== 'undefined') window.dispatchEvent(new Event(retryNotice)) }
export function operationState(identity: string, scope: string): OperationState {
  try {
    if (!locksAvailable()) return 'unavailable'
    const store = storage()
    if (store.getItem(storageKey(identity, scope)) !== null) return 'blocked'
    if (isAgentId(scope) && store.getItem(recoveryKey(identity, scope)) !== null) return 'blocked'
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
export function documentRetryScope(identity: string): string | null {
  return isAgentId(identity) ? `${retryPrefix}${normalizeId(identity)}:document-embed` : null
}
export function readDocumentRetryUntil(scopeKey: string | null): number {
  if (!scopeKey || !locksAvailable()) throw new OperationGuardError('Embedding coordination is unavailable. No request was sent.')
  try {
    const raw = storage().getItem(scopeKey)
    if (raw === null) return 0
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || !('retry_until' in parsed) || typeof parsed.retry_until !== 'number' || !Number.isFinite(parsed.retry_until)) throw new Error()
    return parsed.retry_until
  } catch { throw new OperationGuardError('Embedding coordination is unavailable. No request was sent.') }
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
  if (operation === 'demo_approve' || operation === 'demo_deny') {
    return (error.problem.code === 'invalid_token' && error.problem.status === 401) || (error.problem.code === 'owner_required' && error.problem.status === 403) || (error.problem.code === 'demo_request_not_found' && error.problem.status === 404) || (['demo_request_already_decided', 'demo_account_not_found'].includes(error.problem.code) && error.problem.status === 409)
  }
  if (error.problem.code === 'concurrency_limit_exceeded') {
    return operation === 'invoke' && error.problem.status === 429
  }
  if (operation === 'document_upload') {
    const prePersistence: Record<string, number> = {
      invalid_document: 422, empty_document: 422, invalid_filename: 422, invalid_multipart: 422,
      unsupported_file_format: 415, unsupported_media_type: 415, file_too_large: 413,
      request_too_large: 413, multipart_headers_too_large: 413, extraction_limit_exceeded: 422,
      too_many_chunks: 422, encrypted_document: 422, page_limit_exceeded: 422, output_limit_exceeded: 422,
    }
    if (prePersistence[error.problem.code] === error.problem.status) return true
  }
  if ((operation === 'document_upload' || operation === 'document_delete') && ['demo_required', 'demo_expired'].includes(error.problem.code)) return error.problem.status === 403
  if (operation === 'document_upload' && error.problem.code === 'document_quota_exceeded') return error.problem.status === 409
  if (operation === 'document_upload' && error.problem.code === 'upload_capacity_exceeded') return error.problem.status === 429
  if (operation === 'document_embed' && error.problem.code === 'embedding_capacity_exceeded') return error.problem.status === 429
  if ((operation === 'document_embed' || operation === 'document_delete') && error.problem.code === 'document_not_found') return error.problem.status === 404
  return rejections[error.problem.code] === error.problem.status
}
export async function guardMutation<T>(identity: string, scope: string, operation: Operation, runId: string | null, action: (sent: () => void) => Promise<T>): Promise<T> {
  const lockKey = storageKey(identity, scope)
  const markerKey = operation === 'recover' ? recoveryKey(identity, scope) : lockKey
  const completionKey = operation === 'demo_approve' || operation === 'demo_deny' ? `${lockKey}:completed` : null
  const normalizedRunId = runId !== null ? normalizeId(runId) : null
  if (!locksAvailable() || (runId !== null && !isAgentId(runId))) throw new OperationGuardError('Operation protection is unavailable. No request was sent.')
  return navigator.locks.request(lockKey, { mode: 'exclusive', ifAvailable: true }, async lock => {
    if (!lock) throw new OperationGuardError('Another tab is processing this operation. No request was sent.')
    const store = storage()
    try {
      if (completionKey && store.getItem(completionKey) !== null) throw new OperationGuardError('This request was already decided. Refresh the pending list.')
      if (store.getItem(markerKey) !== null) {
        throw new OperationGuardError(operation === 'recover'
          ? 'An earlier recovery is unresolved. Refresh the authoritative state; duplicate recovery is blocked.'
          : 'An earlier operation is unresolved. Refresh the authoritative state; another mutation is blocked.')
      }
      const marker = JSON.stringify({ operation, run_id: normalizedRunId })
      store.setItem(markerKey, marker)
      if (store.getItem(markerKey) !== marker) throw new Error()
      if (operation !== 'recover' && isAgentId(scope) && store.getItem(recoveryKey(identity, scope)) !== null) {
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
      if (completionKey) {
        store.setItem(completionKey, '1')
        if (store.getItem(completionKey) !== '1') throw new Error('Could not persist decision completion')
      }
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


type DocumentOperation = 'document_upload' | 'document_embed' | 'document_delete'
// Older tabs treat this compatibility flag as a blocking legacy marker.
const documentCompatibility = JSON.stringify({ version: 2, scope: 'documents' })
function documentKeys(identity: string, documentId?: string) {
  if (!isAgentId(identity) || (documentId !== undefined && !isAgentId(documentId))) throw new OperationGuardError('Document coordination is unavailable. No request was sent.')
  const base = `foreman-document-v2:${normalizeId(identity)}:`
  return { lock: storageKey(identity, 'documents'), upload: `${base}upload`, embed: `${base}embed`, target: documentId === undefined ? null : `${base}document:${normalizeId(documentId)}` }
}
function documentBlocked(store: Storage, identity: string, operation: DocumentOperation, documentId?: string): boolean {
  const keys = documentKeys(identity, documentId)
  const legacy = store.getItem(keys.lock)
  if (legacy !== null && legacy !== documentCompatibility) return true
  if (operation === 'document_upload') return store.getItem(keys.upload) !== null
  if (!keys.target || !documentId) throw new OperationGuardError('Document coordination is unavailable. No request was sent.')
  if (store.getItem(keys.target) !== null) return true
  const embedding = store.getItem(keys.embed)
  if (embedding === null) return false
  if (operation === 'document_embed') return true
  try {
    const parsed: unknown = JSON.parse(embedding)
    if (!parsed || typeof parsed !== 'object' || !('operation' in parsed) || parsed.operation !== 'document_embed' || !('document_id' in parsed) || !isAgentId(parsed.document_id)) return true
    return normalizeId(parsed.document_id) === normalizeId(documentId)
  } catch { return true }
}
export function documentMutationState(identity: string, operation: DocumentOperation, documentId?: string): OperationState {
  try {
    if (!locksAvailable()) return 'unavailable'
    return documentBlocked(storage(), identity, operation, documentId) ? 'blocked' : 'ready'
  } catch { return 'unavailable' }
}
export async function guardDocumentMutation<T>(identity: string, operation: DocumentOperation, documentId: string | undefined, action: (sent: () => void) => Promise<T>): Promise<T> {
  const keys = documentKeys(identity, documentId)
  if (!locksAvailable() || (operation !== 'document_upload' && !keys.target)) throw new OperationGuardError('Document coordination is unavailable. No request was sent.')
  const markerKey = operation === 'document_upload' ? keys.upload : operation === 'document_embed' ? keys.embed : keys.target!
  return navigator.locks.request(keys.lock, { mode: 'exclusive', ifAvailable: true }, async lock => {
    if (!lock) throw new OperationGuardError('Another tab is processing a document operation. No request was sent.')
    const store = storage()
    try {
      if (documentBlocked(store, identity, operation, documentId)) throw new OperationGuardError('A conflicting document operation is unresolved. No request was sent.')
      if (store.getItem(keys.lock) === null) {
        store.setItem(keys.lock, documentCompatibility)
        if (store.getItem(keys.lock) !== documentCompatibility) throw new Error()
      }
      const marker = JSON.stringify({ operation, ...(documentId ? { document_id: normalizeId(documentId) } : {}) })
      store.setItem(markerKey, marker)
      if (store.getItem(markerKey) !== marker) throw new Error()
    } catch (error) {
      if (error instanceof OperationGuardError) throw error
      throw new OperationGuardError('Document coordination is unavailable. No request was sent.')
    }
    announce()
    let sent = false; let clear = false
    try { const result = await action(() => { sent = true }); clear = true; return result }
    catch (error) { clear = !sent || rejected(error, operation); throw error }
    finally { if (clear) { try { store.removeItem(markerKey) } catch { /* Keeping the marker blocks unsafe retries. */ } } announce() }
  })
}
