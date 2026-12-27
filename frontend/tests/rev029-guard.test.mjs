import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { ApiError } from '../src/api/errors.ts'
import { request } from '../src/api/client.ts'
import { fileProblem, isDocument, supportsEmbedding, uploadDocument, embedDocument, deleteDocument } from '../src/api/documents.ts'
import { guardDocumentMutation, documentMutationState, guardMutation, operationState, OperationGuardError, documentRetryScope, readDocumentRetryUntil, writeRetryUntil } from '../src/auth/mutationGuard.ts'
const user = '12345678-1234-1234-1234-123456789abc', a = '12345678-1234-1234-1234-123456789abd', b = '12345678-1234-1234-1234-123456789abe'
const doc = { id: a, filename: 'file.txt', content_type: 'text/plain', size_bytes: 3, chunk_count: 1, status: 'parsed', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }
const file = new File(['abc'], 'file.txt')
const authenticated = (path, options, spec) => request(path, options, 'test-token', spec)
let store, locks
beforeEach(() => {
  store = new Map(); locks = new Set()
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: key => store.delete(key) } })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks: { request: async (key, options, callback) => { assert.equal(options.ifAvailable, true); if (locks.has(key)) return callback(null); locks.add(key); try { return await callback({ name: key }) } finally { locks.delete(key) } } } } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
})
const response = (data, status) => new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
const upload = () => guardDocumentMutation(user, 'document_upload', undefined, sent => { sent(); return uploadDocument(authenticated, file) })
const embed = id => guardDocumentMutation(user, 'document_embed', id, sent => { sent(); return embedDocument(authenticated, id) })
const remove = id => guardDocumentMutation(user, 'document_delete', id, sent => { sent(); return deleteDocument(authenticated, id) })

test('malformed upload and embed success retain markers through the real client', async () => {
  globalThis.fetch = async () => response({ ...doc, size_bytes: 4 }, 201)
  await assert.rejects(upload(), e => e instanceof ApiError && e.problem.code === 'invalid_response')
  assert.equal(documentMutationState(user, 'document_upload'), 'blocked')
  globalThis.fetch = async () => response({ ...doc, status: 'parsed' }, 200)
  await assert.rejects(embed(a), e => e instanceof ApiError && e.problem.code === 'invalid_response')
  assert.equal(documentMutationState(user, 'document_embed', a), 'blocked')
})

test('only source-confirmed upload and deletion rejections clear the correct marker', async () => {
  for (const [code, status] of [['invalid_document', 422], ['empty_document', 422], ['unsupported_file_format', 415], ['invalid_filename', 422], ['encrypted_document', 422], ['demo_expired', 403]]) {
    globalThis.fetch = async () => response({ code }, status)
    await assert.rejects(upload(), e => e instanceof ApiError && e.problem.code === code)
    assert.equal(documentMutationState(user, 'document_upload'), 'ready')
  }
  globalThis.fetch = async () => response({ code: 'demo_required' }, 403)
  await assert.rejects(remove(b)); assert.equal(documentMutationState(user, 'document_delete', b), 'ready')
  await assert.rejects(embed(a)); assert.equal(documentMutationState(user, 'document_embed', a), 'blocked')
})

test('cleanup uncertainty retains its marker', async () => {
  globalThis.fetch = async () => response({ code: 'parser_cleanup_failed' }, 503)
  await assert.rejects(upload()); assert.equal(documentMutationState(user, 'document_upload'), 'blocked')
})

test('unresolved embedding A blocks embeddings and deletion A, but not deletion B or upload', async () => {
  globalThis.fetch = async () => { throw new TypeError('connection lost') }
  await assert.rejects(embed(a)); assert.equal(documentMutationState(user, 'document_embed', a), 'blocked')
  assert.equal(documentMutationState(user, 'document_embed', b), 'blocked')
  assert.equal(documentMutationState(user, 'document_delete', a), 'blocked')
  assert.equal(documentMutationState(user, 'document_delete', b), 'ready')
  assert.equal(documentMutationState(user, 'document_upload'), 'ready')
  globalThis.fetch = async () => new Response(null, { status: 204 })
  await remove(b); assert.equal(documentMutationState(user, 'document_delete', b), 'ready')
  assert.equal(documentMutationState(user, 'document_embed', a), 'blocked')
  await assert.rejects(remove(a), OperationGuardError); await assert.rejects(embed(b), OperationGuardError)
})

test('cross-tab contention and old account-wide markers fail closed', async () => {
  let reject; const pending = new Promise((resolve, fail) => { reject = fail })
  const running = guardDocumentMutation(user, 'document_embed', a, async sent => { sent(); return pending })
  await assert.rejects(remove(b), OperationGuardError)
  reject(new TypeError('lost')); await assert.rejects(running)
  store.clear(); store.set(`foreman-operation-v1:${user}:documents`, '{"operation":"document_embed"}')
  assert.equal(documentMutationState(user, 'document_delete', b), 'blocked')
  assert.equal(documentMutationState(user, 'document_upload'), 'blocked')
})

test('legacy metadata remains readable but ineligible for embedding', () => {
  for (const legacy of [{ filename: 'legacy' }, { size_bytes: 0 }, { chunk_count: 0 }, { content_type: 'application/unknown' }, { chunk_count: 1001 }]) {
    const candidate = { ...doc, ...legacy }; assert.equal(isDocument(candidate), true); assert.equal(supportsEmbedding(candidate), false)
  }
  for (const name of ['x.constructor', 'x.__proto__']) assert.notEqual(fileProblem({ name, size: 1 }), null)
  for (const name of ['x.PDF', 'x.TXT', 'x.Md', 'x.MARKDOWN']) assert.equal(fileProblem({ name, size: 1 }), null)
})

test('persisted retry-after is checked by a remounted or second-tab operation before dispatch', async () => {
  let sends = 0; const scope = documentRetryScope(user)
  globalThis.fetch = async () => { sends++; return new Response(JSON.stringify({ code: 'rate_limit_exceeded' }), { status: 429, headers: { 'content-type': 'application/json', 'retry-after': '60' } }) }
  await assert.rejects(guardDocumentMutation(user, 'document_embed', a, async sent => {
    try { sent(); await embedDocument(authenticated, a) } catch (e) { if (e instanceof ApiError && e.problem.retryAfter) writeRetryUntil(scope, e.problem.retryAfter); throw e }
  }))
  assert.equal(documentMutationState(user, 'document_embed', a), 'ready')
  const reloaded = await import('../src/auth/mutationGuard.ts?rev029-reload')
  await assert.rejects(reloaded.guardDocumentMutation(user, 'document_embed', b, async sent => {
    if (Date.now() < reloaded.readDocumentRetryUntil(scope)) throw new reloaded.OperationGuardError('cooldown')
    sent(); await embedDocument(authenticated, b)
  }), reloaded.OperationGuardError)
  assert.equal(sends, 1); assert.ok(readDocumentRetryUntil(scope) > Date.now())
})


test('provider, budget and cleanup uncertainty never clear an embedding marker', async () => {
  for (const [code, status] of [['embedding_provider_unavailable', 503], ['embedding_cleanup_unconfirmed', 503], ['budget_reservation_uncertain', 503], ['embedding_conflict', 409], ['demo_expired', 403]]) {
    store.clear(); globalThis.fetch = async () => response({ code }, status)
    await assert.rejects(embed(a)); assert.equal(documentMutationState(user, 'document_embed', a), 'blocked')
  }
})

test('malformed markers and failed persistence fail closed', async () => {
  store.set(`foreman-document-v2:${user}:embed`, JSON.stringify({ document_id: a }))
  assert.equal(documentMutationState(user, 'document_delete', b), 'blocked')
  store.clear(); let calls = 0
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem() { throw Error('denied') }, setItem() { throw Error('denied') }, removeItem() { throw Error('denied') } } })
  await assert.rejects(guardDocumentMutation(user, 'document_upload', undefined, async sent => { sent(); calls++ }), OperationGuardError)
  assert.equal(calls, 0); assert.equal(documentMutationState(user, 'document_upload'), 'unavailable')
})


test('a tab running the previous guard remains blocked by the compatibility flag', async () => {
  globalThis.fetch = async () => { throw new TypeError('lost') }
  await assert.rejects(embed(a))
  assert.equal(operationState(user, 'documents'), 'blocked')
  let oldDispatches = 0
  await assert.rejects(guardMutation(user, 'documents', 'document_upload', null, async sent => { sent(); oldDispatches++ }), OperationGuardError)
  globalThis.fetch = async () => new Response(null, { status: 204 })
  await remove(b)
  assert.equal(operationState(user, 'documents'), 'blocked')
  assert.equal(documentMutationState(user, 'document_embed', a), 'blocked')
  assert.equal(oldDispatches, 0)
})
