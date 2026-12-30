import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import * as api from '../src/api/threads.ts'
import * as contracts from '../src/api/contracts.ts'
import * as errors from '../src/api/errors.ts'

const id = '12345678-1234-1234-1234-123456789abc'
const run = '12345678-1234-1234-1234-123456789abd'
const source = readFileSync(new URL('../src/pages/Conversations.tsx', import.meta.url), 'utf8')
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
const element = (type, props) => ({ type, props })

function flatten(node) {
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(flatten).join(' ')
  if (typeof node?.type === 'function') return flatten(node.type(node.props))
  return node?.props ? flatten(node.props.children) : ''
}

function* elements(node) {
  if (Array.isArray(node)) {
    for (const child of node) yield* elements(child)
  } else if (node?.props) {
    yield node
    yield* elements(node.props.children)
  }
}
const find = (tree, predicate) => [...elements(tree)].find(predicate)
const button = (tree, label) => find(tree, node => node.type === 'button' && node.props.children === label)
const settle = () => new Promise(resolve => setImmediate(resolve))

async function renderThread(thread, { marker = 'ready', changedStatus, canInvoke = true, methods, inspect } = {}) {
  const slots = []
  const effects = []
  let cursor = 0
  let reads = 0
  const react = {
    useState(initial) {
      const slot = cursor++
      if (!(slot in slots)) slots[slot] = typeof initial === 'function' ? initial() : initial
      return [slots[slot], next => { slots[slot] = typeof next === 'function' ? next(slots[slot]) : next }]
    },
    useRef(initial) { return slots[cursor++] ??= { current: initial } },
    useEffect(effect) { effects.push(effect) },
    useCallback(callback) { return callback },
  }
  const unsubscribe = () => () => {}
  const imports = {
    react,
    'react/jsx-runtime': { jsx: element, jsxs: element, Fragment: Symbol('Fragment') },
    'react-router-dom': { Link: 'a', useParams: () => ({ threadId: id }) },
    '../auth/useAuth': { useAuth: () => ({ request: () => {}, state: { status: 'authenticated', user: { id, can_invoke: canInvoke, is_owner: true } } }) },
    '../api/agents': {},
    '../api/contracts': contracts,
    '../api/errors': errors,
    '../api/threads': { ...api, getThread: async () => {
      if (!thread) throw new Error('Unavailable')
      return { ...thread, id, status: ++reads === 2 && changedStatus ? changedStatus : thread.status }
    }, getMessages: async () => [], getApprovals: async () => { throw new Error('Unavailable') }, ...methods },
    '../auth/mutationGuard': {
      OperationGuardError: class extends Error {},
      operationState: () => marker, recoveryState: () => 'ready', invokeRetryScope: () => null,
      readRetryUntil: () => 0, subscribeOperations: unsubscribe, subscribeRetry: unsubscribe,
      guardMutation: async (_user, _scope, _operation, _run, action) => action(() => {}),
    },
    './Conversations.css': {},
  }
  const exports = {}
  vm.runInNewContext(code, { exports, require: name => imports[name], AbortController, crypto: { randomUUID: () => id }, window: { setInterval: () => 1, clearInterval: () => {} } })
  const render = () => { cursor = 0; return exports.ConversationDetail() }
  const initial = flatten(render())
  const cleanups = effects.map(effect => effect())
  try {
    await settle()
    const refreshed = flatten(render())
    await inspect?.(render)
    return { initial, refreshed }
  } finally {
    for (const cleanup of cleanups) cleanup?.()
  }
}

test('snapshot renders running, blocked and unknown backend statuses without inventing outcomes', async () => {
  for (const status of ['running', 'blocked', 'new_backend_state']) {
    const { refreshed } = await renderThread({ status, run_id: run, execution_error_code: status === 'blocked' ? 'interrupted_execution' : null })
    assert.ok(refreshed.includes(`Thread status ${status}`))
    assert.ok(refreshed.includes(run))
    assert.match(refreshed, /No outcome reported/)
    if (status === 'blocked') assert.match(refreshed, /interrupted_execution.*operator maintenance/)
  }
})

test('waiting state emphasizes the gate even when approval evidence is unavailable', async () => {
  const { refreshed } = await renderThread({ status: 'waiting_approval', run_id: run })
  assert.match(refreshed, /Waiting for approval.*Human authorization required.*Approval details are unavailable/)
  assert.doesNotMatch(refreshed, /Approve batch/)
})

test('idle without run or outcome retains unresolved operation warnings', async () => {
  const { refreshed } = await renderThread({ status: 'idle', run_id: null }, { marker: 'blocked' })
  assert.match(refreshed, /operation for this conversation is unresolved/)
  assert.match(refreshed, /Thread status idle.*No run ID available.*No outcome reported/)
})

test('loading, unavailable, and changing evidence are distinguishable', async () => {
  const unavailable = await renderThread(null)
  assert.match(unavailable.initial, /Loading conversation/)
  assert.match(unavailable.refreshed, /Conversation unavailable/)
  const { refreshed } = await renderThread({ status: 'running', run_id: run, execution_outcome: 'expired' }, { changedStatus: 'idle' })
  assert.match(refreshed, /Reported outcome expired/)
  assert.match(refreshed, /Execution changed while loading/)
})

const proposal = {
  id, tool_name: 'send_email', arguments: { to: 'recipient', subject: 'Subject', body: 'Fixture body' },
  status: 'pending', expired: false, expires_at: '2099-01-01', decided_at: null,
  execution_started_at: null, executed_at: null, delivery_mode: 'simulated', delivery_outcome: null,
}
const approvalBatch = { thread_id: id, run_id: run, status: 'waiting_approval', actionable: true, approvals: [proposal] }
const emptyBatch = { ...approvalBatch, status: 'idle', actionable: false, approvals: [] }

test('matching authorization has a level-two heading before history and retains the decision guards', async () => {
  const cases = [
    { canInvoke: true, marker: 'ready', row: proposal, disabled: [false, false, true] },
    { canInvoke: false, marker: 'ready', row: proposal, disabled: [true, false, true] },
    { canInvoke: true, marker: 'ready', row: { ...proposal, expired: true }, disabled: [true, false, false] },
    { canInvoke: true, marker: 'blocked', row: proposal, disabled: [true, true, true] },
  ]
  for (const { canInvoke, marker, row, disabled } of cases) {
    await renderThread({ status: 'waiting_approval', run_id: run }, {
      canInvoke, marker,
      methods: { getApprovals: async () => ({ ...approvalBatch, approvals: [row] }) },
      inspect(render) {
        const tree = render()
        const layout = find(tree, node => node.props.className === 'conversation-layout')
        const children = layout.props.children
        const panelIndex = children.findIndex(node => node?.props?.className === 'conversation-authorization')
        const historyIndex = children.findIndex(node => node?.props?.className === 'ws-panel conversation-history')
        assert.ok(panelIndex >= 0 && panelIndex < historyIndex)
        const panel = children[panelIndex]
        const heading = find(panel, node => node.props.id === panel.props['aria-labelledby'])
        assert.equal(heading?.type, 'h2')
        assert.equal(heading.props.children, 'Human authorization required')
        assert.match(flatten(panel), /Fixture body/)
        assert.deepEqual(['Approve batch', 'Reject batch', 'Resolve expired batch'].map(label => button(panel, label).props.disabled), disabled)
      },
    })
  }
})

test('failed and mismatched evidence replaces prior outcomes and differs from a matching empty result', async () => {
  const result = { ...emptyBatch, approvals: [{ ...proposal, status: 'executed', delivery_outcome: 'simulated' }] }
  let approvalRead = async () => result
  await renderThread({ status: 'idle', run_id: run }, {
    methods: { getApprovals: () => approvalRead() },
    async inspect(render) {
      assert.match(flatten(render()), /Email delivery results.*Fixture body/)
      for (const read of [
        async () => { throw new Error('Approval read failed') },
        async () => ({ ...result, run_id: id }),
        async () => ({ ...result, status: 'blocked' }),
      ]) {
        approvalRead = read
        button(render(), 'Refresh state').props.onClick()
        await settle()
        const text = flatten(render())
        assert.match(text, /Saved email outcomes are unavailable/)
        assert.doesNotMatch(text, /Fixture body|No email delivery outcomes reported/)
      }
      approvalRead = async () => emptyBatch
      button(render(), 'Refresh state').props.onClick()
      await settle()
      const text = flatten(render())
      assert.match(text, /No email delivery outcomes reported/)
      assert.doesNotMatch(text, /Fixture body|Saved email outcomes are unavailable/)
    },
  })
})

test('a successful retry clears refresh feedback while preserving mutation errors and uncertainty', async () => {
  let failRefresh = false
  const idle = { id, status: 'idle', run_id: run }
  await renderThread(idle, {
    methods: {
      getThread: async () => {
        if (failRefresh) throw new errors.ApiError({ status: 503, requestId: 'refresh-failure', message: 'Unavailable' })
        return idle
      },
      getApprovals: async () => emptyBatch,
      invoke: async () => {
        failRefresh = true
        throw new errors.ApiError({ status: 504, code: 'invoke_timeout', message: 'Timed out' })
      },
    },
    async inspect(render) {
      find(render(), node => node.props.id === 'conversation-message').props.onChange({ target: { value: 'Question' } })
      const submit = () => find(render(), node => node.type === 'form').props.onSubmit({ preventDefault() {} })
      await submit()
      let text = flatten(render())
      assert.match(text, /Request ID:\s+refresh-failure/)
      assert.match(text, /Conversation unavailable/)
      assert.match(text, /The invocation timed out/)
      assert.match(text, /The operation outcome is uncertain/)

      failRefresh = false
      button(render(), 'Refresh state').props.onClick()
      await settle()
      const tree = render()
      text = flatten(tree)
      assert.doesNotMatch(text, /refresh-failure|Conversation unavailable|service is temporarily unavailable/)
      assert.match(text, /Thread status idle/)
      assert.match(text, /The invocation timed out/)
      assert.match(text, /The operation outcome is uncertain/)
      assert.equal(button(tree, 'Send message').props.disabled, true)
      assert.equal(button(tree, 'I reviewed the refreshed state').props.disabled, false)
    },
  })
})
