import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import * as api from '../src/api/threads.ts'
import * as contracts from '../src/api/contracts.ts'
import { ApiError, safeMessage } from '../src/api/errors.ts'
const id = '12345678-1234-1234-1234-123456789abc', run = '12345678-1234-1234-1234-123456789abd', aid = '12345678-1234-1234-1234-123456789abe'
const thread = { id, agent_id: id, status: 'waiting_approval', run_id: run, execution_outcome: null, execution_error_code: null, created_at: '2026-01-01', updated_at: '2026-01-01' }
const row = { id: aid, tool_name: 'send_email', arguments: { to: 'a', subject: 'b', body: 'c' }, status: 'pending', expired: false, expires_at: '2099-01-01', decided_at: null, execution_started_at: null, executed_at: null, delivery_mode: 'simulated', delivery_outcome: null }
const realRow = { ...row, arguments: { to: 'verified@example.com', subject: 'Demo subject', body: 'Plain text body' }, delivery_mode: 'real' }
const batch = { thread_id: id, run_id: run, status: 'waiting_approval', actionable: true, approvals: [row] }
const tick = () => new Promise(resolve => setTimeout(resolve, 0))
function find(node, predicate) {
  if (!node || typeof node !== 'object') return undefined
  if (Array.isArray(node)) { for (const n of node) { const found = find(n, predicate); if (found) return found } return }
  if (predicate(node)) return node
  return find(node.props?.children, predicate)
}
function harness(overrides = {}, permission = true) {
  const slots = []; let cursor = 0; let effects = []; let cleanups = []
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
    useEffect(effect) { effects.push(effect) }, useCallback(fn) { return fn },
  }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  let decisions = 0; let expirations = 0; let recoveries = 0; let invocations = 0; let currentThread = thread; let currentBatch = batch
  const getThread = async () => currentThread
  const getApprovals = async () => currentBatch
  const methods = { ...api, getThread, getApprovals, getMessages: async () => [], resume: async () => { decisions++ }, expire: async () => { expirations++ }, recover: async () => { recoveries++ }, invoke: async () => { invocations++ }, ...overrides }
  let marker = false; const listeners = new Set()
  const guard = { OperationGuardError: class extends Error {}, operationState: () => marker ? 'blocked' : 'ready', recoveryState: () => 'ready', invokeRetryScope: () => null, readRetryUntil: () => 0, writeRetryUntil: (_s, sec) => Date.now() + sec * 1000, subscribeRetry: () => () => {}, subscribeOperations: fn => { listeners.add(fn); return () => listeners.delete(fn) }, guardMutation: async (user, scope, operation, runId, action) => { if (marker) throw Error('blocked'); marker = true; listeners.forEach(fn => fn()); let sent = false; try { const result = await action(() => { sent = true }); marker = false; return result } catch (error) { if (!sent) marker = false; throw error } finally { listeners.forEach(fn => fn()) } } }
  const imports = { '../auth/mutationGuard': guard, '../api/contracts': contracts, react, 'react/jsx-runtime': jsx, 'react-router-dom': { Link: 'a', useNavigate: () => () => {}, useParams: () => ({ threadId: id }) }, '../api/agents': {}, '../api/errors': { ApiError, safeMessage }, '../api/threads': methods, '../auth/useAuth': { useAuth: () => ({ request: () => {}, state: { status: 'authenticated', user: { id, can_invoke: permission, is_owner: true, is_demo: false, demo_expires_at: null } } }) }, './Conversations.css': {} }
  const source = readFileSync(new URL('../src/pages/Conversations.tsx', import.meta.url), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(code, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, console, Date, Promise, AbortController, crypto: { randomUUID: () => 'op-key' }, window: { confirm: () => true, setInterval: () => 1, clearInterval: () => {}, setTimeout: () => 1, clearTimeout: () => {} } })
  const render = () => { cursor = 0; effects = []; return exports.ConversationDetail() }
  return { render, start: async () => { render(); cleanups = effects.map(effect => effect()).filter(value => typeof value === 'function'); await tick(); await tick() }, unmount: () => cleanups.forEach(cleanup => cleanup()), setThread: x => { currentThread = x }, setBatch: x => { currentBatch = x }, counts: () => ({ decisions, expirations, recoveries, invocations }) }
}
const button = (tree, label) => find(tree, n => n.type === 'button' && n.props?.children === label)

test('changed approval batch requires renewed review before dispatch', async () => {
  const h = harness(); await h.start(); let tree = h.render()
  assert.equal(button(tree, 'Approve batch').props.disabled, false)
  h.setBatch({ ...batch, approvals: [{ ...row, arguments: { ...row.arguments, body: 'changed' } }] })
  button(tree, 'Approve batch').props.onClick(); await tick(); await tick()
  assert.equal(h.counts().decisions, 0)
  tree = h.render(); const notice = find(tree, n => n.type?.name === 'ErrorNotice')
  assert.ok(notice); assert.match(notice.props.error.message, /changed/i)
})

test('rejection remains available without invocation permission when batch completeness is established', async () => {
  const h = harness({}, false); h.setBatch({ ...batch, actionable: true, approvals: [{ ...row, expired: false }] }); await h.start()
  const tree = h.render()
  assert.equal(button(tree, 'Approve batch').props.disabled, true)
  assert.equal(button(tree, 'Reject batch').props.disabled, false)
  assert.equal(button(tree, 'Resolve expired batch').props.disabled, true)
  button(tree, 'Reject batch').props.onClick(); await tick(); await tick()
  assert.equal(h.counts().decisions, 1)
})

test('unsupported interrupted recovery is excluded', async () => {
  const h = harness(); h.setThread({ ...thread, status: 'blocked', execution_error_code: 'interrupted_execution' }); h.setBatch({ ...batch, status: 'blocked', actionable: false, approvals: [] }); await h.start()
  assert.equal(button(h.render(), 'Recover execution'), undefined)
})

test('duplicate invocation is blocked and uncertain failure requires reconciliation', async () => {
  let calls = 0; let reject
  const pending = new Promise((resolve, fail) => { reject = fail })
  const h = harness({ invoke: () => { calls++; return pending } }); h.setThread({ ...thread, status: 'idle' }); h.setBatch({ ...batch, status: 'idle', actionable: false, approvals: [] }); await h.start()
  let tree = h.render(); find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'Hello' } })
  tree = h.render(); const submit = find(tree, n => n.type === 'form').props.onSubmit
  submit({ preventDefault() {} }); submit({ preventDefault() {} }); assert.equal(calls, 1)
  reject(new TypeError('network')); await tick(); await tick(); tree = h.render()
  assert.ok(button(tree, 'I reviewed the refreshed state'))
  assert.equal(button(tree, 'Send message').props.disabled, true)
  button(tree, 'I reviewed the refreshed state').props.onClick()
  tree = h.render(); assert.equal(button(tree, 'Send message').props.disabled, true)
  find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await tick(); assert.equal(calls, 1)
})


test('late history response is discarded after the conversation unmounts', async () => {
  let release
  const pending = new Promise(resolve => { release = resolve })
  const h = harness({ getMessages: () => pending }); await h.start(); h.unmount()
  release([{ role: 'user', content: 'Old conversation secret' }]); await tick(); await tick()
  assert.equal(find(h.render(), n => n.props?.children === 'Old conversation secret'), undefined)
})

test('malformed email proposal disables approval', async () => {
  const h = harness(); h.setBatch({ ...batch, approvals: [{ ...row, arguments: { to: 'a' } }] }); await h.start()
  assert.equal(button(h.render(), 'Approve batch').props.disabled, true)
})

test('eligible blocked run offers explicit recovery without invoking', async () => {
  const h = harness(); h.setThread({ ...thread, status: 'blocked', execution_error_code: 'other_error' }); h.setBatch({ ...batch, status: 'blocked', actionable: false, approvals: [] }); await h.start()
  button(h.render(), 'Recover execution').props.onClick(); await tick(); await tick()
  assert.equal(h.counts().recoveries, 1); assert.equal(h.counts().invocations, 0)
})

function collectText(node) {
  if (node == null || typeof node === 'boolean') return ''
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(collectText).join(' ')
  if (typeof node.type === 'function') return collectText(node.type(node.props ?? {}))
  return collectText(node.props?.children)
}
const flush = async () => { for (let i = 0; i < 6; i++) await tick() }

test('simulated and real email proposals are visually distinct and display mode, recipient, subject and body', async () => {
  const sim = harness(); await sim.start()
  const simTree = sim.render()
  const simText = collectText(simTree)
  assert.match(simText, /Simulated email/)
  assert.match(simText, /no external email provider will be contacted/i)
  assert.ok(find(simTree, n => typeof n.props?.className === 'string' && n.props.className.includes('conversation-proposal--simulated')))

  const real = harness(); real.setBatch({ ...batch, approvals: [realRow] }); await real.start()
  const realTree = real.render()
  const realText = collectText(realTree)
  assert.match(realText, /Real email/)
  assert.match(realText, /verified@example\.com/)
  assert.match(realText, /Demo subject/)
  assert.match(realText, /Plain text body/)
  assert.match(realText, /does not confirm inbox delivery/i)
  assert.ok(find(realTree, n => typeof n.props?.className === 'string' && n.props.className.includes('conversation-proposal--real')))
})

test('mode change between review and confirm blocks approval dispatch', async () => {
  const h = harness(); await h.start()
  const tree = h.render()
  h.setBatch({ ...batch, approvals: [realRow] })
  button(tree, 'Approve batch').props.onClick(); await tick(); await tick()
  assert.equal(h.counts().decisions, 0)
  const notice = find(h.render(), n => n.type?.name === 'ErrorNotice')
  assert.ok(notice); assert.match(notice.props.error.message, /changed/i)
})

test('oversized real email payload disables approval', async () => {
  const h = harness()
  h.setBatch({ ...batch, approvals: [{ ...realRow, arguments: { ...realRow.arguments, subject: 'x'.repeat(201) } }] })
  await h.start()
  assert.equal(button(h.render(), 'Approve batch').props.disabled, true)
})

test('persisted email delivery outcomes remain visible after leaving waiting_approval', async () => {
  const cases = [
    { mode: 'simulated', outcome: 'simulated', label: /Simulated/, detail: /no external email provider was contacted/i },
    { mode: 'real', outcome: 'provider_accepted', label: /Accepted by email provider/, detail: /does not confirm inbox delivery/i },
    { mode: 'real', outcome: 'rejected', label: /Rejected/, detail: /no email was sent/i },
    { mode: 'real', outcome: 'uncertain', label: /Outcome uncertain/, detail: /Do not retry/i },
  ]
  for (const c of cases) {
    const h = harness()
    h.setThread({ ...thread, status: c.outcome === 'uncertain' ? 'blocked' : 'idle', execution_outcome: c.outcome })
    h.setBatch({
      ...batch,
      status: c.outcome === 'uncertain' ? 'blocked' : 'idle',
      actionable: false,
      approvals: [{ ...realRow, status: c.outcome === 'rejected' ? 'rejected' : 'executed', delivery_mode: c.mode, delivery_outcome: c.outcome, decided_at: '2026-12-29T10:00:00Z', executed_at: c.outcome === 'rejected' ? null : '2026-12-29T10:00:01Z' }],
    })
    await h.start()
    const text = collectText(h.render())
    assert.match(text, /Email delivery results/)
    assert.match(text, c.label)
    assert.match(text, c.detail)
  }
})

test('missing demo permission directs user to request demo access', async () => {
  const h = harness({}, false); await h.start()
  const tree = h.render()
  assert.ok(find(tree, n => n.type === 'a' && n.props?.to === '/request-demo'))
})

test('B009 error codes explain authorization, quotas, disabled mode and uncertain delivery', async () => {
  const expected = [
    [403, 'email_demo_required', /demo access/i],
    [403, 'email_recipient_not_authorized', /recipient is not authorized/i],
    [422, 'email_invalid_payload', /255.*200.*4,000/i],
    [409, 'email_user_quota_exhausted', /allowance is exhausted/i],
    [429, 'email_daily_quota_exhausted', /daily email delivery limit/i],
    [503, 'email_delivery_disabled', /currently disabled/i],
    [502, 'email_delivery_uncertain', /Do not retry/i],
  ]
  for (const [status, code, pattern] of expected) {
    let refreshes = 0
    let activeThread = thread
    let activeBatch = { ...batch, approvals: [realRow] }
    const h = harness({
      getThread: async () => activeThread,
      getApprovals: async () => { refreshes++; return activeBatch },
      resume: async () => {
        if (code === 'email_delivery_uncertain') {
          activeThread = { ...thread, status: 'blocked', execution_outcome: 'outcome_unknown' }
          activeBatch = { ...batch, status: 'blocked', actionable: false, approvals: [{ ...realRow, status: 'executing', delivery_outcome: 'uncertain', decided_at: '2026-12-29T10:00:00Z' }] }
        }
        throw new ApiError({ status, code, message: code, requestId: 'req-1' })
      },
    })
    await h.start()
    const before = refreshes
    button(h.render(), 'Approve batch').props.onClick(); await flush()
    const tree = h.render()
    const errText = collectText(tree)
    assert.match(errText, pattern)
    assert.ok(refreshes > before)
    if (code === 'email_demo_required') {
      const notice = find(tree, n => n.type?.name === 'ErrorNotice')
      assert.ok(notice && find(notice.type(notice.props), n => n.type === 'a' && n.props?.to === '/request-demo'))
    }
    if (code === 'email_delivery_uncertain') {
      assert.ok(button(tree, 'I reviewed the refreshed state'))
      assert.match(errText, /Email delivery results/)
      assert.match(errText, /Outcome uncertain/)
    }
  }
})
