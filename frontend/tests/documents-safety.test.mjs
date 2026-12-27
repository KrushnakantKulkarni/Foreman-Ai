import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { ApiError } from '../src/api/errors.ts'
import { guardMutation, operationState, OperationGuardError, documentRetryScope, readDocumentRetryUntil } from '../src/auth/mutationGuard.ts'
const user = '12345678-1234-1234-1234-123456789abc', other = '12345678-1234-1234-1234-123456789abd'
let store, held, fail
beforeEach(() => {
  store = new Map(); held = new Set(); fail = false
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: k => { if (fail) throw Error(); return store.get(k) ?? null }, setItem: (k, v) => { if (fail) throw Error(); store.set(k, v) }, removeItem: k => { if (fail) throw Error(); store.delete(k) } } })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks: { request: async (key, options, fn) => { assert.equal(options.ifAvailable, true); if (held.has(key)) return fn(null); held.add(key); try { return await fn({ name: key }) } finally { held.delete(key) } } } } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
})
const guarded = (kind, fn, identity = user) => guardMutation(identity, 'documents', kind, null, fn)

test('embedding coordinates concurrent uploads and deletes across tabs', async () => {
  let reject; let calls = 0; const pending = new Promise((resolve, fail) => { reject = fail })
  const first = guarded('document_embed', async sent => { sent(); calls++; return pending })
  await assert.rejects(guarded('document_delete', async sent => { sent(); calls++ }), OperationGuardError)
  await assert.rejects(guarded('document_upload', async sent => { sent(); calls++ }), OperationGuardError)
  reject(new TypeError('lost')); await assert.rejects(first)
  assert.equal(operationState(user, 'documents'), 'blocked')
  assert.equal(operationState(other, 'documents'), 'ready')
  const reloaded = await import('../src/auth/mutationGuard.ts?documents-reload')
  await assert.rejects(reloaded.guardMutation(user, 'documents', 'document_embed', null, async sent => { sent(); calls++ }), reloaded.OperationGuardError)
  assert.equal(calls, 1); assert.equal(JSON.stringify([...store]).includes('file.txt'), false)
})

test('only source-confirmed document rejections clear markers', async () => {
  for (const [kind, code, status] of [['document_upload', 'document_quota_exceeded', 409], ['document_upload', 'upload_capacity_exceeded', 429], ['document_embed', 'embedding_capacity_exceeded', 429], ['document_delete', 'document_not_found', 404]]) {
    await assert.rejects(guarded(kind, async sent => { sent(); throw new ApiError({ status, code, message: 'failed' }) }))
    assert.equal(operationState(user, 'documents'), 'ready')
  }
  for (const code of ['demo_expired', 'embedding_conflict', 'embedding_provider_unavailable', 'budget_reservation_uncertain', 'invalid_response']) {
    store.clear()
    await assert.rejects(guarded('document_embed', async sent => { sent(); throw new ApiError({ status: code === 'demo_expired' ? 403 : 503, code, message: 'failed' }) }))
    assert.equal(operationState(user, 'documents'), 'blocked')
  }
})

test('failed persistence or malformed cooldown fails closed without dispatch', async () => {
  let calls = 0; fail = true
  await assert.rejects(guarded('document_upload', async sent => { sent(); calls++ }), OperationGuardError)
  assert.equal(calls, 0); assert.equal(operationState(user, 'documents'), 'unavailable')
  fail = false; store.set(documentRetryScope(user), '{bad')
  assert.throws(() => readDocumentRetryUntil(documentRetryScope(user)), OperationGuardError)
})

test('validated success clears marker without storing filename or file content', async () => {
  const result = await guarded('document_upload', async sent => { sent(); const raw = JSON.stringify([...store]); assert.equal(raw.includes('secret.txt'), false); assert.equal(raw.includes('private content'), false); return 'ok' })
  assert.equal(result, 'ok'); assert.equal(operationState(user, 'documents'), 'ready')
})


test('session replacement during an uncertain upload isolates markers by identity', async () => {
  let reject; let calls = 0; const pending = new Promise((resolve, fail) => { reject = fail })
  const request = guarded('document_upload', async sent => { sent(); calls++; return pending })
  const stale = new Error('session replaced'); stale.name = 'StaleAuthOperationError'; reject(stale); await assert.rejects(request)
  assert.equal(operationState(user, 'documents'), 'blocked'); assert.equal(operationState(other, 'documents'), 'ready')
  await assert.rejects(guarded('document_upload', async sent => { sent(); calls++ }), OperationGuardError)
  assert.equal(calls, 1)
})
