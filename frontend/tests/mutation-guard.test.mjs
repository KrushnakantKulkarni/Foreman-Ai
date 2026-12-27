import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { ApiError } from '../src/api/errors.ts'
import { guardMutation, operationState, OperationGuardError } from '../src/auth/mutationGuard.ts'

const alice = '12345678-1234-1234-1234-123456789abc', bob = '12345678-1234-1234-1234-123456789abd'
const thread = '12345678-1234-1234-1234-123456789abe', run = '12345678-1234-1234-1234-123456789abf'
let values, held, stored, fail
function setup() {
  values = new Map(); held = new Set(); fail = ''
  stored = {
    getItem(key) { if (fail === 'read') throw Error('storage denied'); return values.get(key) ?? null },
    setItem(key, value) { if (fail === 'write') throw Error('storage denied'); values.set(key, value) },
    removeItem(key) { if (fail === 'remove') throw Error('storage denied'); values.delete(key) },
  }
  const locks = { async request(name, options, callback) {
    assert.equal(options.ifAvailable, true)
    if (held.has(name)) return callback(null)
    held.add(name)
    try { return await callback({ name }) } finally { held.delete(name) }
  } }
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: stored })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
}
beforeEach(setup)
const call = (kind, action, scope = thread, identity = alice, runId = run) => guardMutation(identity, scope, kind, runId, action)

test('a timed out operation remains blocked after navigation and module reload, including idle reconciliation', async () => {
  let dispatches = 0
  await assert.rejects(call('invoke', async sent => { sent(); dispatches++; throw new TypeError('timeout') }))
  assert.equal(operationState(alice, thread), 'blocked')
  const reloaded = await import('../src/auth/mutationGuard.ts?reloaded')
  assert.equal(reloaded.operationState(alice, thread), 'blocked')
  const authoritativeThread = { id: thread, status: 'idle', run_id: run }
  const authoritativeApprovals = { thread_id: thread, approvals: [] }
  const history = [{ role: 'assistant', content: 'actual history' }]
  assert.equal(authoritativeThread.status, 'idle'); assert.equal(authoritativeApprovals.thread_id, thread); assert.equal(history.length, 1)
  await assert.rejects(reloaded.guardMutation(alice, thread, 'invoke', run, async sent => { sent(); dispatches++ }), reloaded.OperationGuardError)
  assert.equal(dispatches, 1); assert.equal(reloaded.operationState(alice, thread), 'blocked')
})

test('two tabs cannot dispatch concurrently and an uncertain first request remains blocked', async () => {
  let release; let dispatches = 0
  const pending = new Promise((resolve, reject) => { release = reject })
  const first = call('approve', async sent => { sent(); dispatches++; return pending })
  await assert.rejects(call('reject', async sent => { sent(); dispatches++ }), OperationGuardError)
  assert.equal(dispatches, 1)
  release(new TypeError('timeout')); await assert.rejects(first)
  await assert.rejects(call('expire', async sent => { sent(); dispatches++ }), OperationGuardError)
  assert.equal(dispatches, 1)
})

test('each mutation writes a minimal marker before dispatch and clears after a definitive success', async () => {
  for (const kind of ['create', 'invoke', 'approve', 'reject', 'expire', 'recover']) {
    const scope = kind === 'create' ? 'creation' : thread
    const runId = kind === 'create' ? null : run
    await call(kind, async sent => {
      const raw = [...values.values()][0]
      assert.deepEqual(JSON.parse(raw), { operation: kind, run_id: runId })
      assert.equal(raw.includes('secret message'), false)
      assert.equal(operationState(alice, scope), 'blocked')
      sent(); return { ok: true }
    }, scope, alice, runId)
    assert.equal(operationState(alice, scope), 'ready')
  }
})

test('only definitive rejections clear; unknown idempotency outcomes remain blocked', async () => {
  await assert.rejects(call('invoke', async sent => { sent(); throw new ApiError({ status: 409, code: 'thread_busy', message: 'x' }) }))
  assert.equal(operationState(alice, thread), 'ready')
  await assert.rejects(call('invoke', async sent => { sent(); throw new ApiError({ status: 409, code: 'idempotency_outcome_unknown', message: 'x' }) }))
  assert.equal(operationState(alice, thread), 'blocked')
})

test('logout or account replacement cannot remove the prior user marker or block another user', async () => {
  await assert.rejects(call('create', async sent => { sent(); throw new TypeError('timeout') }, 'creation', alice, null))
  assert.equal(operationState(bob, 'creation'), 'ready')
  await call('create', async sent => { sent(); return true }, 'creation', bob, null)
  assert.equal(operationState(alice, 'creation'), 'blocked')
  assert.equal(operationState(bob, 'creation'), 'ready')
})

test('unavailable storage or Web Locks blocks dispatch', async () => {
  let dispatches = 0
  for (const mode of ['read', 'write']) {
    fail = mode
    await assert.rejects(call('invoke', async sent => { sent(); dispatches++ }), OperationGuardError)
  }
  fail = ''; Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {} })
  assert.equal(operationState(alice, thread), 'unavailable')
  await assert.rejects(call('invoke', async sent => { sent(); dispatches++ }), OperationGuardError)
  assert.equal(dispatches, 0)
})

test('cleanup failure leaves protection blocked and never replays a mutation', async () => {
  let dispatches = 0
  await call('recover', async sent => { sent(); dispatches++; fail = 'remove'; return true })
  fail = ''
  assert.equal(operationState(alice, thread), 'blocked')
  await assert.rejects(call('recover', async sent => { sent(); dispatches++ }), OperationGuardError)
  assert.equal(dispatches, 1)
})

test('cancelled preflight clears its marker without dispatch', async () => {
  await assert.rejects(call('approve', async () => { throw Error('changed proposal') }))
  assert.equal(operationState(alice, thread), 'ready')
})


test('logout during an in-flight operation preserves its marker for the original account', async () => {
  let release; let calls = 0
  const waiting = new Promise((resolve, reject) => { release = reject })
  const request = call('invoke', async sent => { sent(); calls++; return waiting })
  const stale = new Error('session replaced'); stale.name = 'StaleAuthOperationError'
  release(stale); await assert.rejects(request)
  assert.equal(operationState(alice, thread), 'blocked')
  assert.equal(operationState(bob, thread), 'ready')
  await assert.rejects(call('invoke', async sent => { sent(); calls++ }), OperationGuardError)
  assert.equal(calls, 1)
})

test('a failed marker verification retains the marker and never dispatches', async () => {
  let reads = 0; let calls = 0
  const get = stored.getItem
  stored.getItem = key => { reads++; if (reads === 2) throw Error('read failed'); return get(key) }
  await assert.rejects(call('invoke', async sent => { sent(); calls++ }), OperationGuardError)
  stored.getItem = get
  assert.equal(calls, 0); assert.equal(operationState(alice, thread), 'blocked')
})
