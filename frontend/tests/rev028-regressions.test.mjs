import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import * as api from '../src/api/threads.ts'
import * as agentsApi from '../src/api/agents.ts'
import * as contracts from '../src/api/contracts.ts'
import { ApiError, InvalidConversationIdentifierError, safeMessage } from '../src/api/errors.ts'
import { request as apiRequest } from '../src/api/client.ts'
import {
  guardMutation,
  invokeRetryScope,
  operationState,
  OperationGuardError,
  readRetryUntil,
  recoveryState,
  subscribeOperations,
  subscribeRetry,
  writeRetryUntil,
} from '../src/auth/mutationGuard.ts'

const alice = '12345678-1234-1234-1234-123456789abc'
const bob = '12345678-1234-1234-1234-123456789abd'
const threadId = '12345678-1234-1234-1234-123456789abe'
const threadId2 = '12345678-1234-1234-1234-123456789abf'
const runId = '12345678-1234-1234-1234-123456789ac0'
const approvalId = '12345678-1234-1234-1234-123456789ac1'
const agentId = '12345678-1234-1234-1234-123456789ac2'

const baseThread = {
  id: threadId,
  agent_id: agentId,
  status: 'idle',
  run_id: null,
  execution_outcome: null,
  execution_error_code: null,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

const baseProposal = {
  id: approvalId,
  tool_name: 'send_email',
  arguments: { to: 'a@example.com', subject: 'Test', body: 'Body' },
  status: 'pending',
  expired: false,
  expires_at: '2099-01-01T00:00:00Z',
  decided_at: null,
  execution_started_at: null,
  executed_at: null,
  delivery_mode: 'simulated',
  delivery_outcome: null,
}

const tick = () => new Promise(resolve => setTimeout(resolve, 0))

let values, held

function setupGlobals() {
  values = new Map()
  held = new Set()
  const stored = {
    getItem(key) { return values.get(key) ?? null },
    setItem(key, value) { values.set(key, value) },
    removeItem(key) { values.delete(key) },
  }
  const locks = {
    async request(name, options, callback) {
      assert.equal(options.ifAvailable, true)
      if (held.has(name)) return callback(null)
      held.add(name)
      try { return await callback({ name }) } finally { held.delete(name) }
    },
  }
  const win = new EventTarget()
  win.confirm = () => true
  win.setInterval = () => 1
  win.clearInterval = () => {}
  win.setTimeout = () => 1
  win.clearTimeout = () => {}
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: stored })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: win })
}

beforeEach(setupGlobals)

function find(node, predicate) {
  if (!node || typeof node !== 'object') return undefined
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = find(child, predicate)
      if (found) return found
    }
    return undefined
  }
  if (predicate(node)) return node
  return find(node.props?.children, predicate)
}

function findAll(node, predicate, out = []) {
  if (!node || typeof node !== 'object') return out
  if (Array.isArray(node)) {
    for (const child of node) findAll(child, predicate, out)
    return out
  }
  if (predicate(node)) out.push(node)
  findAll(node.props?.children, predicate, out)
  return out
}

const button = (tree, label) => find(tree, n => n.type === 'button' && n.props?.children === label)

function mountComponent(componentName, {
  routeThreadId = threadId,
  user = { id: alice, can_invoke: true, is_owner: true, is_demo: false, demo_expires_at: null },
  methods = {},
  agentMethods = {},
  guardOverride,
} = {}) {
  const slots = []
  let cursor = 0
  let effects = []
  let cleanups = []
  const react = {
    useState(initial) {
      const i = cursor++
      if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial
      return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }]
    },
    useRef(initial) {
      const i = cursor++
      return slots[i] ??= { current: initial }
    },
    useEffect(effect) { effects.push(effect) },
    useCallback(fn) { return fn },
  }
  const jsx = {
    jsx: (type, props) => ({ type, props }),
    jsxs: (type, props) => ({ type, props }),
    Fragment: Symbol('Fragment'),
  }
  const guardModule = guardOverride ?? {
    guardMutation,
    invokeRetryScope,
    operationState,
    OperationGuardError,
    readRetryUntil,
    recoveryState,
    subscribeOperations,
    subscribeRetry,
    writeRetryUntil,
  }
  const imports = {
    react,
    'react/jsx-runtime': jsx,
    'react-router-dom': { Link: 'a', useNavigate: () => () => {}, useParams: () => ({ threadId: routeThreadId }) },
    '../api/agents': { ...agentsApi, ...agentMethods },
    '../api/contracts': contracts,
    '../api/errors': { ApiError, InvalidConversationIdentifierError, safeMessage },
    '../api/threads': { ...api, ...methods },
    '../auth/mutationGuard': guardModule,
    '../auth/useAuth': { useAuth: () => ({ request: () => {}, state: { status: 'authenticated', user } }) },
    './Conversations.css': {},
  }
  const source = readFileSync(new URL('../src/pages/Conversations.tsx', import.meta.url), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}
  vm.runInNewContext(code, {
    exports,
    require: name => {
      if (!(name in imports)) throw Error(`Missing import: ${name}`)
      return imports[name]
    },
    console,
    Date,
    Promise,
    AbortController,
    crypto: { randomUUID: () => 'op-key-1' },
    window: globalThis.window,
  })
  const render = () => {
    cursor = 0
    effects = []
    return exports[componentName]()
  }
  return {
    render,
    start: async () => {
      render()
      cleanups = effects.map(fn => fn()).filter(fn => typeof fn === 'function')
      await tick()
      await tick()
    },
    rerunEffects: async () => {
      cleanups.forEach(fn => fn())
      cleanups = effects.map(fn => fn()).filter(fn => typeof fn === 'function')
      await tick()
      await tick()
    },
    unmount: () => cleanups.forEach(fn => fn()),
  }
}

function mountDetail(options = {}) {
  return mountComponent('ConversationDetail', options)
}

test('REV028-01: late-stage demo_required and demo_expired during execution preserve unresolved markers', async () => {
  for (const code of ['demo_required', 'demo_expired']) {
    setupGlobals()
    let calls = 0
    await assert.rejects(
      guardMutation(alice, threadId, 'invoke', runId, async sent => {
        sent()
        calls++
        throw new ApiError({ status: 403, code, message: 'Permission denied' })
      }),
      ApiError,
    )
    assert.equal(operationState(alice, threadId), 'blocked')
    await assert.rejects(
      guardMutation(alice, threadId, 'invoke', runId, async sent => { sent(); calls++ }),
      OperationGuardError,
    )
    assert.equal(calls, 1)
  }
})

test('REV028-02: malformed successful responses fail validation and retain persistent markers', async () => {
  const jsonResponse = (status, body) => new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
  const origFetch = globalThis.fetch

  try {
    // 1. Created thread belonging to a different agent
    globalThis.fetch = async () => jsonResponse(201, { ...baseThread, agent_id: bob })
    await assert.rejects(
      guardMutation(alice, 'creation', 'create', null, async sent => {
        sent()
        return api.createThread((p, o, s) => apiRequest(p, o, 'tok', s), agentId)
      }),
      err => err instanceof ApiError && err.problem.code === 'invalid_response',
    )
    assert.equal(operationState(alice, 'creation'), 'blocked')

    // 2. Expiration response with mismatched approval_ids set
    setupGlobals()
    globalThis.fetch = async () => jsonResponse(200, {
      thread_id: threadId,
      run_id: runId,
      status: 'idle',
      execution_outcome: 'expired',
      approval_ids: [bob],
    })
    await assert.rejects(
      guardMutation(alice, threadId, 'expire', runId, async sent => {
        sent()
        return api.expire((p, o, s) => apiRequest(p, o, 'tok', s), threadId, runId, [approvalId], 'key-1')
      }),
      err => err instanceof ApiError && err.problem.code === 'invalid_response',
    )
    assert.equal(operationState(alice, threadId), 'blocked')

    // 3. Recovery response that does not return idle status
    setupGlobals()
    globalThis.fetch = async () => jsonResponse(200, { ...baseThread, status: 'blocked', run_id: runId })
    await assert.rejects(
      guardMutation(alice, threadId, 'recover', runId, async sent => {
        sent()
        return api.recover((p, o, s) => apiRequest(p, o, 'tok', s), threadId, runId)
      }),
      err => err instanceof ApiError && err.problem.code === 'invalid_response',
    )
    assert.equal(recoveryState(alice, threadId), 'blocked')
    assert.equal(operationState(alice, threadId), 'blocked')
  } finally {
    globalThis.fetch = origFetch
  }
})

test('REV028-03: definitive pre-execution rejection cleanup without replay vs ambiguous 401/429 preservation', async () => {
  let calls = 0
  // Exact 401 invalid_token clears without replay
  await assert.rejects(
    guardMutation(alice, threadId, 'invoke', runId, async sent => {
      sent(); calls++
      throw new ApiError({ status: 401, code: 'invalid_token', message: 'Unauthorized' })
    }),
    ApiError,
  )
  assert.equal(calls, 1)
  assert.equal(operationState(alice, threadId), 'ready')

  // Exact 429 concurrency_limit_exceeded clears for invoke without replay
  await assert.rejects(
    guardMutation(alice, threadId, 'invoke', runId, async sent => {
      sent(); calls++
      throw new ApiError({ status: 429, code: 'concurrency_limit_exceeded', retryAfter: 5, message: 'Busy' })
    }),
    ApiError,
  )
  assert.equal(calls, 2)
  assert.equal(operationState(alice, threadId), 'ready')

  // 429 concurrency_limit_exceeded on non-invoke (e.g. approve) is NOT definitive and preserves marker
  await assert.rejects(
    guardMutation(alice, threadId, 'approve', runId, async sent => {
      sent(); calls++
      throw new ApiError({ status: 429, code: 'concurrency_limit_exceeded', message: 'Unexpected' })
    }),
    ApiError,
  )
  assert.equal(operationState(alice, threadId), 'blocked')

  // Generic 401 without invalid_token preserves marker
  setupGlobals()
  await assert.rejects(
    guardMutation(alice, threadId, 'invoke', runId, async sent => {
      sent()
      throw new ApiError({ status: 401, message: 'Unauthorized' })
    }),
    ApiError,
  )
  assert.equal(operationState(alice, threadId), 'blocked')

  // Generic 429 without rate_limit_exceeded/concurrency_limit_exceeded preserves marker
  setupGlobals()
  await assert.rejects(
    guardMutation(alice, threadId, 'invoke', runId, async sent => {
      sent()
      throw new ApiError({ status: 429, message: 'Too many requests' })
    }),
    ApiError,
  )
  assert.equal(operationState(alice, threadId), 'blocked')
})

test('REV028-04: fast client clock disables approval conservatively without authorizing expiration', async () => {
  let expirations = 0
  const waitingThread = { ...baseThread, status: 'waiting_approval', run_id: runId }
  // Backend says expired=false, even though expires_at is in the past relative to client clock
  const fastClockBatch = {
    thread_id: threadId,
    run_id: runId,
    status: 'waiting_approval',
    actionable: true,
    approvals: [{ ...baseProposal, expired: false, expires_at: '2000-01-01T00:00:00Z' }],
  }
  const h = mountDetail({
    methods: {
      getThread: async () => waitingThread,
      getMessages: async () => [],
      getApprovals: async () => fastClockBatch,
      expire: async () => { expirations++ },
    },
  })
  await h.start()
  const tree = h.render()
  assert.equal(button(tree, 'Approve batch').props.disabled, true)
  assert.equal(button(tree, 'Resolve expired batch').props.disabled, true)
  assert.equal(button(tree, 'Reject batch').props.disabled, false)
  assert.equal(expirations, 0)
})

test('REV028-05: incomplete approval batch (actionable=false) prevents both rejection and expiration', async () => {
  let decisions = 0
  let expirations = 0
  const waitingThread = { ...baseThread, status: 'waiting_approval', run_id: runId }
  const incompleteBatch = {
    thread_id: threadId,
    run_id: runId,
    status: 'waiting_approval',
    actionable: false,
    approvals: [{ ...baseProposal, expired: true }],
  }
  const h = mountDetail({
    methods: {
      getThread: async () => waitingThread,
      getMessages: async () => [],
      getApprovals: async () => incompleteBatch,
      resume: async () => { decisions++ },
      expire: async () => { expirations++ },
    },
  })
  await h.start()
  const tree = h.render()
  assert.equal(button(tree, 'Approve batch').props.disabled, true)
  assert.equal(button(tree, 'Reject batch').props.disabled, true)
  assert.equal(button(tree, 'Resolve expired batch').props.disabled, true)
  assert.equal(decisions, 0)
  assert.equal(expirations, 0)
})

test('REV028-06: explicit eligible recovery succeeds while preserving original unresolved execution marker', async () => {
  // First, an invoke fails ambiguously, leaving the execution marker blocked
  await assert.rejects(
    guardMutation(alice, threadId, 'invoke', runId, async sent => {
      sent()
      throw new TypeError('network timeout')
    }),
  )
  assert.equal(operationState(alice, threadId), 'blocked')
  assert.equal(recoveryState(alice, threadId), 'ready')

  let currentThread = { ...baseThread, status: 'blocked', run_id: runId, execution_error_code: 'tool_failed' }
  let recoveries = 0
  let invocations = 0

  const h = mountDetail({
    methods: {
      getThread: async () => currentThread,
      getMessages: async () => [],
      getApprovals: async () => ({ thread_id: threadId, run_id: runId, status: currentThread.status, actionable: false, approvals: [] }),
      recover: async () => {
        recoveries++
        currentThread = { ...currentThread, status: 'idle' }
        return currentThread
      },
      invoke: async () => { invocations++ },
    },
  })
  await h.start()
  let tree = h.render()
  // Send message is blocked because execution marker is unresolved
  assert.equal(button(tree, 'Send message').props.disabled, true)
  // Recover execution IS enabled for eligible blocked run
  assert.equal(button(tree, 'Recover execution').props.disabled, false)

  button(tree, 'Recover execution').props.onClick()
  await tick()
  await tick()
  assert.equal(recoveries, 1)

  // Recovery cleared its own marker, but preserved the original unresolved execution marker!
  assert.equal(recoveryState(alice, threadId), 'ready')
  assert.equal(operationState(alice, threadId), 'blocked')
  tree = h.render()
  assert.equal(button(tree, 'Send message').props.disabled, true)
  assert.equal(invocations, 0)
})

test('REV028-07: latest assistant response is visible after invocation with >50 existing messages and not duplicated on final page', async () => {
  const firstPage = Array.from({ length: 50 }, (_, i) => ({
    role: i % 2 === 0 ? 'user' : 'assistant',
    content: `Message ${i + 1}`,
  }))
  const secondPage = [
    { role: 'user', content: 'Latest prompt' },
    { role: 'assistant', content: 'Validated reply 52' },
  ]
  let currentThread = { ...baseThread, status: 'idle', run_id: null }
  let currentMessages = firstPage

  const h = mountDetail({
    methods: {
      getThread: async () => currentThread,
      getMessages: async (_req, _id, _limit, offset) => (offset === 0 ? currentMessages : secondPage),
      getApprovals: async () => ({ thread_id: threadId, run_id: currentThread.run_id, status: 'idle', actionable: false, approvals: [] }),
      invoke: async () => {
        currentThread = { ...baseThread, status: 'idle', run_id: runId }
        return { thread_id: threadId, run_id: runId, status: 'idle', assistant_response: 'Validated reply 52', sources: [] }
      },
    },
  })
  await h.start()
  let tree = h.render()
  find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'Latest prompt' } })
  tree = h.render()
  find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} })
  await tick()
  await tick()

  tree = h.render()
  const visibleMatches = findAll(tree, n => n.type === 'p' && n.props?.children === 'Validated reply 52')
  assert.equal(visibleMatches.length, 1)

  // Now simulate navigating to the final page where canonical history already includes the reply
  button(tree, 'Next messages').props.onClick()
  await tick()
  await tick()
  tree = h.render()
  const finalPageMatches = findAll(tree, n => n.type === 'p' && n.props?.children === 'Validated reply 52')
  assert.equal(finalPageMatches.length, 1)
})

test('REV028-08: Retry-After persists across navigation, reload and tabs per user scope', async () => {
  let invocations = 0
  const h1 = mountDetail({
    routeThreadId: threadId,
    methods: {
      getThread: async () => baseThread,
      getMessages: async () => [],
      getApprovals: async () => ({ thread_id: threadId, run_id: null, status: 'idle', actionable: false, approvals: [] }),
      invoke: async () => {
        invocations++
        throw new ApiError({ status: 429, code: 'rate_limit_exceeded', retryAfter: 30, message: 'Slow down' })
      },
    },
  })
  await h1.start()
  let tree = h1.render()
  find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'Hi' } })
  tree = h1.render()
  find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} })
  await tick()
  await tick()
  assert.equal(invocations, 1)
  h1.unmount()

  // Navigate to a different thread for the SAME user (alice) -> still rate-limited
  const h2 = mountDetail({
    routeThreadId: threadId2,
    user: { id: alice, can_invoke: true, is_owner: true, is_demo: false, demo_expires_at: null },
    methods: {
      getThread: async () => ({ ...baseThread, id: threadId2 }),
      getMessages: async () => [],
      getApprovals: async () => ({ thread_id: threadId2, run_id: null, status: 'idle', actionable: false, approvals: [] }),
      invoke: async () => { invocations++ },
    },
  })
  await h2.start()
  tree = h2.render()
  find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'Hi again' } })
  tree = h2.render()
  assert.equal(button(tree, 'Send message').props.disabled, true)
  find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} })
  await tick()
  assert.equal(invocations, 1)
  h2.unmount()

  // Different user (bob) is NOT blocked by alice's rate limit
  const hBob = mountDetail({
    routeThreadId: threadId2,
    user: { id: bob, can_invoke: true, is_owner: true, is_demo: false, demo_expires_at: null },
    methods: {
      getThread: async () => ({ ...baseThread, id: threadId2 }),
      getMessages: async () => [],
      getApprovals: async () => ({ thread_id: threadId2, run_id: null, status: 'idle', actionable: false, approvals: [] }),
      invoke: async () => { invocations++ },
    },
  })
  await hBob.start()
  tree = hBob.render()
  find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'Bob message' } })
  tree = hBob.render()
  assert.equal(button(tree, 'Send message').props.disabled, false)
})

test('REV028-09: uppercase UUID routes normalize paths and accept canonical lowercase backend identifiers', async () => {
  const upperThread = threadId.toUpperCase()
  const upperAgent = agentId.toUpperCase()
  const calls = []
  const req = async (path, options, spec) => {
    calls.push({ path, options, spec })
    return { ...baseThread, id: threadId, agent_id: agentId }
  }
  const created = await api.createThread(req, upperAgent)
  assert.equal(created.agent_id, agentId)
  assert.deepEqual(JSON.parse(calls[0].options.body), { agent_id: agentId })

  const loaded = await api.getThread(req, upperThread)
  assert.equal(loaded.id, threadId)
  assert.equal(calls[1].path, `/threads/${threadId}`)

  await agentsApi.getAgent(async (path) => { calls.push({ path }); return {} }, upperAgent)
  assert.equal(calls[2].path, `/agents/${agentId}`)

  // Storage key normalizes uppercase UUID to same lowercase key
  await assert.rejects(
    guardMutation(alice.toUpperCase(), upperThread, 'invoke', runId.toUpperCase(), async sent => {
      sent()
      throw new TypeError('timeout')
    }),
  )
  assert.equal(operationState(alice, threadId), 'blocked')
})

test('REV028-10: unmount during dependent metadata reads aborts signal and skips subsequent requests', async () => {
  let releaseFirst
  let firstSignal
  let messagesCalled = 0
  let approvalsCalled = 0
  let threadCalls = 0
  const firstPending = new Promise(resolve => { releaseFirst = resolve })

  const h = mountDetail({
    methods: {
      getThread: async (_req, _id, signal) => {
        threadCalls++
        firstSignal = signal
        return firstPending
      },
      getMessages: async () => { messagesCalled++; return [] },
      getApprovals: async () => { approvalsCalled++; return { thread_id: threadId, run_id: null, status: 'idle', actionable: false, approvals: [] } },
    },
  })
  h.render()
  // Start effect without awaiting completion
  const startPromise = h.start()
  await tick()
  assert.equal(threadCalls, 1)
  assert.equal(firstSignal.aborted, false)

  // Unmount while getThread(first) is still in flight
  h.unmount()
  assert.equal(firstSignal.aborted, true)

  releaseFirst(baseThread)
  await startPromise
  await tick()

  assert.equal(messagesCalled, 0)
  assert.equal(approvalsCalled, 0)
  assert.equal(threadCalls, 1)
})

test('BUG028-01: ConversationList separates loading, error, retry and preserved same-session data', async () => {
  let failList = true
  let listCalls = 0
  const h = mountComponent('ConversationList', {
    methods: {
      listThreads: async () => {
        listCalls++
        if (failList) throw new ApiError({ status: 500, requestId: 'req-500', message: 'Server error' })
        return [baseThread]
      },
    },
    agentMethods: {
      listAgents: async () => [{ id: agentId, name: 'Ops Agent', instructions: 'Help', allowed_tools: [], created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }],
    },
  })
  await h.start()
  assert.equal(listCalls, 1)
  let tree = h.render()
  assert.equal(find(tree, n => n.props?.children === 'Loading conversations…'), undefined)
  assert.equal(find(tree, n => n.props?.children === 'No conversations on this page.'), undefined)
  assert.ok(find(tree, n => n.props?.children === 'Conversations could not be loaded.'))
  assert.ok(button(tree, 'Try again'))

  // Retry succeeds and shows real conversation
  failList = false
  button(tree, 'Try again').props.onClick()
  tree = h.render()
  await h.rerunEffects()
  assert.equal(listCalls, 2)
  tree = h.render()
  assert.ok(find(tree, n => n.type === 'strong' && Array.isArray(n.props?.children) && n.props.children.includes(threadId)))

  // Subsequent refresh failure preserves previously loaded same-session list
  failList = true
  button(tree, 'Refresh list').props.onClick()
  tree = h.render()
  await h.rerunEffects()
  assert.equal(listCalls, 3)
  tree = h.render()
  assert.ok(find(tree, n => n.type === 'strong' && Array.isArray(n.props?.children) && n.props.children.includes(threadId)))
  assert.ok(find(tree, n => n.type?.name === 'ErrorNotice'))
  assert.ok(button(tree, 'Try again'))
})

test('BUG028-02: invalid conversation UUID avoids API requests and guard errors while valid 404 remains neutral', async () => {
  let threadCalls = 0
  let guardCalls = 0
  const spyGuard = {
    guardMutation,
    invokeRetryScope,
    operationState: (...args) => { guardCalls++; return operationState(...args) },
    OperationGuardError,
    readRetryUntil,
    recoveryState: (...args) => { guardCalls++; return recoveryState(...args) },
    subscribeOperations,
    subscribeRetry,
    writeRetryUntil,
  }
  const invalid = mountDetail({
    routeThreadId: 'not-a-uuid',
    guardOverride: spyGuard,
    methods: {
      getThread: async () => { threadCalls++; return baseThread },
      getMessages: async () => { threadCalls++; return [] },
      getApprovals: async () => { threadCalls++; return { thread_id: threadId, run_id: null, status: 'idle', actionable: false, approvals: [] } },
    },
  })
  await invalid.start()
  const invalidTree = invalid.render()
  assert.equal(threadCalls, 0)
  assert.equal(guardCalls, 0)
  assert.ok(find(invalidTree, n => n.props?.children === 'Invalid conversation identifier. Check the address and try again.'))
  assert.equal(find(invalidTree, n => n.props?.children === 'Operation protection is unavailable. Mutations are disabled.'), undefined)
  assert.equal(find(invalidTree, n => n.props?.children === 'The service could not be reached. Check your connection and try again.'), undefined)

  // Direct API call throws typed InvalidConversationIdentifierError
  assert.throws(
    () => api.getThread(async () => baseThread, 'not-a-uuid'),
    err => err instanceof InvalidConversationIdentifierError && /Invalid conversation identifier/.test(safeMessage(err)),
  )

  // Valid but inaccessible/missing UUID preserves neutral 404 handling
  const missingId = '00000000-0000-0000-0000-000000000000'
  let missingCalls = 0
  const missing = mountDetail({
    routeThreadId: missingId,
    methods: {
      getThread: async () => {
        missingCalls++
        throw new ApiError({ status: 404, code: 'thread_not_found', requestId: 'req-404', message: 'Not found' })
      },
    },
  })
  await missing.start()
  const missingTree = missing.render()
  assert.equal(missingCalls, 1)
  assert.ok(find(missingTree, n => n.type?.name === 'ErrorNotice' && n.props.error.problem.code === 'thread_not_found'))
  assert.ok(find(missingTree, n => n.props?.children === 'Conversation unavailable.'))
})
