import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { listDemoRequests, decideDemoRequest, submitDemoRequest } from '../src/api/demo.ts'
import { guardMutation, operationState, OperationGuardError } from '../src/auth/mutationGuard.ts'
import { ApiError } from '../src/api/errors.ts'
import { request } from '../src/api/client.ts'
import { returnPath } from '../src/auth/returnPath.ts'

const id = '12345678-1234-1234-1234-123456789abc', other = '12345678-1234-1234-1234-123456789abd'
const item = { id, email: 'person@example.test', name: 'Person', reason: 'Testing', status: 'pending', created_at: '2026-01-01T00:00:00Z' }
let store, locks
beforeEach(() => {
  store = new Map(); locks = new Set()
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) } })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks: { request: async (key, options, fn) => { if (locks.has(key)) return fn(null); locks.add(key); try { return await fn({ name: key }) } finally { locks.delete(key) } } } } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
})
const auth = (path, options, spec) => request(path, options, 'owner-token', spec)
const response = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

test('list and decisions validate paths, bounds, status, identity and pending metadata', async () => {
  const calls = []; const stub = async (...args) => { calls.push(args) }
  await listDemoRequests(stub); await listDemoRequests(stub, 100, 10000); await decideDemoRequest(stub, id.toUpperCase(), 'approve'); await decideDemoRequest(stub, id, 'deny')
  assert.deepEqual(calls.map(([p, o, s]) => [p, o.method ?? 'GET', s.expectedStatus, o.body]), [['/demo-requests?limit=50&offset=0', 'GET', 200, undefined], ['/demo-requests?limit=100&offset=10000', 'GET', 200, undefined], [`/demo-requests/${id}/approve`, 'POST', 200, undefined], [`/demo-requests/${id}/deny`, 'POST', 200, undefined]])
  assert.equal(calls[0][2].validate([item]), true)
  for (const bad of [{ ...item, id: 'bad' }, { ...item, status: 'denied' }, { ...item, email: null }, { ...item, created_at: 'bad' }, { ...item, reason: null }]) assert.equal(calls[0][2].validate([bad]), false)
  assert.equal(calls[2][2].validate({ id: id.toUpperCase(), status: 'approved' }), true)
  for (const bad of [{ id: other, status: 'approved' }, { id, status: 'denied' }, { id: 'bad', status: 'approved' }]) assert.equal(calls[2][2].validate(bad), false)
  assert.equal(calls[3][2].validate({ id, status: 'denied' }), true)
  for (const f of [() => listDemoRequests(stub, 0), () => listDemoRequests(stub, 101), () => listDemoRequests(stub, 50, -1), () => listDemoRequests(stub, 50, 10001), () => decideDemoRequest(stub, 'bad', 'approve')]) assert.throws(f)
  assert.equal(returnPath('/workspace/owner'), '/workspace/owner')
})

test('guarded decisions share a request scope and retain unknown outcomes without applicant data', async () => {
  let release, calls = 0
  const pending = new Promise((resolve, reject) => { release = reject })
  const first = guardMutation(id, `owner:${other}`, 'demo_approve', null, async sent => { sent(); calls++; return pending })
  await assert.rejects(guardMutation(id, `owner:${other}`, 'demo_deny', null, async sent => { sent(); calls++ }), OperationGuardError)
  release(new TypeError('lost')); await assert.rejects(first)
  assert.equal(operationState(id, `owner:${other}`), 'blocked'); assert.equal(operationState(other, `owner:${other}`), 'ready'); assert.equal(operationState(id, `owner:${id}`), 'ready')
  assert.equal(JSON.stringify([...store]).includes('person@example.test'), false)
  await assert.rejects(guardMutation(id, `owner:${other}`, 'demo_deny', null, async sent => { sent(); calls++ }), OperationGuardError)
  assert.equal(calls, 1)
})

test('real client validates decision success before clearing and only definitive errors clear', async () => {
  const attempt = () => guardMutation(id, `owner:${other}`, 'demo_approve', null, sent => { sent(); return decideDemoRequest(auth, other, 'approve') })
  for (const [code, status] of [['owner_required', 403], ['demo_request_not_found', 404], ['demo_request_already_decided', 409], ['demo_account_not_found', 409]]) {
    globalThis.fetch = async () => response({ code }, status); await assert.rejects(attempt()); assert.equal(operationState(id, `owner:${other}`), 'ready')
  }
  globalThis.fetch = async () => response({ id: other, status: 'denied' }); await assert.rejects(attempt()); assert.equal(operationState(id, `owner:${other}`), 'blocked')
  store.clear(); globalThis.fetch = async () => response({ id: other, status: 'approved' }); await attempt(); assert.equal(operationState(id, `owner:${other}`), 'ready')
  store.clear(); globalThis.fetch = async () => { throw new TypeError('lost') }; await assert.rejects(attempt()); assert.equal(operationState(id, `owner:${other}`), 'blocked')
  store.clear(); await assert.rejects(guardMutation(id, `owner:${other}`, 'demo_deny', null, async sent => { sent(); throw new ApiError({ status: 429, code: 'rate_limit_exceeded', message: '' }) })); assert.equal(operationState(id, `owner:${other}`), 'blocked')
})

test('public submission remains a 202 unauthenticated JSON request', async () => {
  let sent; globalThis.fetch = async (url, options) => { sent = { url, options }; return response({ status: 'accepted' }, 202) }
  await submitDemoRequest({ name: 'Person', email: 'person@example.test', reason: 'Testing' })
  assert.equal(sent.url, '/api/demo-requests'); assert.equal(sent.options.headers.has('Authorization'), false); assert.equal(sent.options.headers.get('Content-Type'), 'application/json')
})

test('stale authentication and missing coordination fail closed without replay', async () => {
  let calls = 0
  const stale = new Error('session replaced'); stale.name = 'StaleAuthOperationError'
  await assert.rejects(guardMutation(id, `owner:${other}`, 'demo_deny', null, async sent => { sent(); calls++; throw stale }))
  assert.equal(operationState(id, `owner:${other}`), 'blocked'); assert.equal(calls, 1)
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {} })
  await assert.rejects(guardMutation(id, `owner:${id}`, 'demo_approve', null, async sent => { sent(); calls++ }), OperationGuardError)
  assert.equal(calls, 1)
})

test('a stale second-tab confirmation dispatches zero conflicting POSTs after approval', async () => {
  const tabB = await import('../src/auth/mutationGuard.ts?plan030-tab-b')
  const posts = []
  globalThis.fetch = async path => { posts.push(path); return response({ id: other, status: 'approved' }) }
  const staleConfirmation = () => tabB.guardMutation(id, `owner:${other.toUpperCase()}`, 'demo_deny', null, sent => {
    sent(); return decideDemoRequest(auth, other, 'deny')
  })
  await guardMutation(id, `owner:${other}`, 'demo_approve', null, sent => {
    sent(); return decideDemoRequest(auth, other, 'approve')
  })
  await assert.rejects(staleConfirmation(), tabB.OperationGuardError)
  assert.deepEqual(posts, [`/api/demo-requests/${other}/approve`])
  assert.equal(tabB.demoDecisionCompleted(id, other), true)
  assert.equal(tabB.demoDecisionCompleted(other, other), false)
})
