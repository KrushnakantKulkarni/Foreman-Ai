import { registerHooks } from 'node:module'
import { existsSync, readFileSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, resolve as pathResolve } from 'node:path'
import assert from 'node:assert/strict'
import { beforeEach, describe, it } from 'node:test'

// Minimal React hook runtime so we can execute the real AuthProvider.tsx
// lifecycle code directly under `node --test` without adding dependencies.
const hookState = {
  slots: [],
  cursor: 0,
  effects: [],
  cleanups: [],
  latestValue: null,
  reset() {
    this.cleanups.splice(0).forEach((fn) => fn())
    this.slots = []
    this.cursor = 0
    this.effects = []
    this.latestValue = null
  },
}

globalThis.__REACT_TEST_STUB__ = {
  createContext: (fallback) => ({ Provider: Symbol('Provider'), _currentValue: fallback }),
  useState(initial) {
    const idx = hookState.cursor++
    if (!(idx in hookState.slots)) hookState.slots[idx] = typeof initial === 'function' ? initial() : initial
    const setter = (next) => {
      hookState.slots[idx] = typeof next === 'function' ? next(hookState.slots[idx]) : next
      renderProvider()
    }
    return [hookState.slots[idx], setter]
  },
  useRef(initial) {
    const idx = hookState.cursor++
    if (!(idx in hookState.slots)) hookState.slots[idx] = { current: initial }
    return hookState.slots[idx]
  },
  useCallback(fn) {
    hookState.cursor++
    return fn
  },
  useMemo(fn) {
    hookState.cursor++
    return fn()
  },
  useEffect(fn) {
    hookState.cursor++
    hookState.effects.push(fn)
  },
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react') {
      return { url: 'virtual:react-test-stub', shortCircuit: true }
    }
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && context.parentURL?.startsWith('file:')) {
      const parentDir = dirname(fileURLToPath(context.parentURL))
      const candidate = pathResolve(parentDir, specifier)
      if (!existsSync(candidate)) {
        if (existsSync(`${candidate}.ts`)) return nextResolve(pathToFileURL(`${candidate}.ts`).href, context)
        if (existsSync(`${candidate}.tsx`)) return nextResolve(pathToFileURL(`${candidate}.tsx`).href, context)
      }
    }
    return nextResolve(specifier, context)
  },
  load(url, context, nextLoad) {
    if (url === 'virtual:react-test-stub') {
      return {
        format: 'module',
        shortCircuit: true,
        source: `
          const r = globalThis.__REACT_TEST_STUB__;
          export const createContext = r.createContext;
          export const useState = r.useState;
          export const useRef = r.useRef;
          export const useCallback = r.useCallback;
          export const useMemo = r.useMemo;
          export const useEffect = r.useEffect;
        `,
      }
    }
    if (url.endsWith('/AuthProvider.tsx')) {
      const raw = readFileSync(fileURLToPath(url), 'utf8')
      const transformed = raw.replace(
        'return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>',
        'void children; void AuthContext; return value',
      )
      return { format: 'module-typescript', shortCircuit: true, source: transformed }
    }
    return nextLoad(url, context)
  },
})

function createMemoryStorage() {
  const store = new Map()
  return {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => { store.set(key, String(value)) },
    removeItem: (key) => { store.delete(key) },
    clear: () => { store.clear() },
  }
}

class FakeBroadcastChannel {
  static channels = new Map()
  constructor(name) {
    this.name = name
    this.listeners = new Set()
    if (!FakeBroadcastChannel.channels.has(name)) FakeBroadcastChannel.channels.set(name, new Set())
    FakeBroadcastChannel.channels.get(name).add(this)
  }
  postMessage(data) {
    for (const peer of FakeBroadcastChannel.channels.get(this.name) ?? []) {
      peer.listeners.forEach((fn) => fn({ data }))
    }
  }
  addEventListener(_type, fn) { this.listeners.add(fn) }
  removeEventListener(_type, fn) { this.listeners.delete(fn) }
}

function createLockStub() {
  let queue = Promise.resolve()
  return {
    request(_name, _options, callback) {
      const run = queue.then(() => callback())
      queue = run.then(() => undefined, () => undefined)
      return run
    },
  }
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

const storage = createMemoryStorage()
let lockStub = createLockStub()

Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage })
Object.defineProperty(globalThis, 'BroadcastChannel', { configurable: true, value: FakeBroadcastChannel })
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { get locks() { return lockStub } } })
Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: 'csrf_token=csrf-1' } })

const session = await import('../src/auth/session.ts')
const { AuthProvider } = await import('../src/auth/AuthProvider.tsx')
const peerChannel = new FakeBroadcastChannel('foreman-auth')

function renderProvider({ runEffects = false } = {}) {
  hookState.cursor = 0
  hookState.effects = []
  hookState.latestValue = AuthProvider({ children: null })
  if (runEffects) {
    hookState.cleanups.splice(0).forEach((fn) => fn())
    for (const effect of hookState.effects) {
      const cleanup = effect()
      if (typeof cleanup === 'function') hookState.cleanups.push(cleanup)
    }
  }
  return hookState.latestValue
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 10))
const validUser = {
  id: 'u-1',
  email: 'op@example.com',
  is_owner: false,
  is_demo: true,
  demo_expires_at: '2026-12-28T00:00:00Z',
  can_invoke: true,
}

const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'Content-Type': 'application/json' },
})

beforeEach(() => {
  hookState.reset()
  storage.clear()
  lockStub = createLockStub()
  session.allowRestoration()
})

describe('AuthProvider runtime lifecycle (REV025-01..05)', () => {
  it('rejects a retained request callback after account replacement before dispatch', async () => {
    let identity = validUser; let agentCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh' || url === '/api/auth/login') return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(identity)
      if (url === '/api/agents') { agentCalls++; return json([]) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const oldRequest = hookState.latestValue.request
    identity = { ...validUser, id: 'u-2', email: 'second@example.com' }
    await hookState.latestValue.signIn('second@example.com', 'password')
    await assert.rejects(oldRequest('/agents', {}, { expectedStatus: 200, validate: Array.isArray }), session.StaleAuthOperationError)
    assert.equal(agentCalls, 0)
  })

  it('does not dispatch a queued refresh after the shared epoch changes', async () => {
    let refreshes = 0; const gate = deferred(); const entered = deferred()
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') { refreshes++; return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') return json(validUser)
      if (url === '/api/agents') return new Response(null, { status: 401 })
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const holding = session.withAuthLock(async () => { entered.resolve(); await gate.promise }, () => true)
    await entered.promise
    const pending = hookState.latestValue.request('/agents', {}, { expectedStatus: 200, validate: Array.isArray })
    await flush(); session.advanceSharedEpoch(); gate.resolve(); await holding
    await assert.rejects(pending, session.StaleAuthOperationError)
    assert.equal(refreshes, 1)
  })

  it('coordinates a new request while refreshed identity is being validated', async () => {
    let refreshes = 0; let reads = 0; const gate = deferred(); const entered = deferred()
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') { refreshes++; return json({ access_token: `token-${refreshes}`, token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') { if (refreshes > 1) { entered.resolve(); await gate.promise } return json(validUser) }
      if (url === '/api/agents') { reads++; return reads === 1 ? new Response(null, { status: 401 }) : json([]) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const request = hookState.latestValue.request
    const first = request('/agents', {}, { expectedStatus: 200, validate: Array.isArray })
    await entered.promise
    assert.equal(hookState.latestValue.state.status, 'initializing')
    const second = request('/agents', {}, { expectedStatus: 200, validate: Array.isArray })
    gate.resolve(); await Promise.all([first, second])
    assert.equal(refreshes, 2); assert.equal(reads, 3); assert.equal(hookState.latestValue.state.status, 'authenticated')
  })

  it('settles failed identity validation even after the initiating read is canceled', async () => {
    let refreshes = 0; const gate = deferred(); const entered = deferred()
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') { refreshes++; return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') { if (refreshes > 1) { entered.resolve(); await gate.promise; return json({ id: 'invalid' }) } return json(validUser) }
      if (url === '/api/agents') return new Response(null, { status: 401 })
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const controller = new AbortController()
    const pending = hookState.latestValue.request('/agents', { signal: controller.signal }, { expectedStatus: 200, validate: Array.isArray })
    await entered.promise; controller.abort(); gate.resolve()
    await assert.rejects(pending)
    assert.equal(hookState.latestValue.state.status, 'unavailable')
  })

  it('hides protected state on a replacement notice during refresh and rejects a different identity', async () => {
    let refreshes = 0; const gate = deferred(); const entered = deferred()
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') { refreshes++; if (refreshes > 1) { entered.resolve(); await gate.promise } return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') return json(refreshes > 1 ? { ...validUser, id: 'u-2', email: 'second@example.com' } : validUser)
      if (url === '/api/agents') return new Response(null, { status: 401 })
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const controller = new AbortController()
    const pending = hookState.latestValue.request('/agents', { signal: controller.signal }, { expectedStatus: 200, validate: Array.isArray })
    await entered.promise
    peerChannel.postMessage({ type: 'session-replaced', source: 'other-tab', epoch: session.getSessionEpoch() + 1 })
    assert.equal(hookState.latestValue.state.status, 'initializing')
    controller.abort(); gate.resolve()
    await assert.rejects(pending, session.StaleAuthOperationError)
    assert.equal(hookState.latestValue.state.status, 'anonymous')
  })

  it('does not replay mutations after an ambiguous network failure', async () => {
    let writes = 0; let refreshes = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') { refreshes++; return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') return json(validUser)
      if (url === '/api/agents') { writes++; throw new TypeError('connection lost') }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    for (const method of ['POST', 'PATCH', 'DELETE']) {
      await assert.rejects(hookState.latestValue.request('/agents', { method }, { expectedStatus: 204 }))
    }
    assert.equal(writes, 3); assert.equal(refreshes, 1)
  })

  it('stops after a second GET authentication rejection', async () => {
    let reads = 0; let refreshes = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') { refreshes++; return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') return json(validUser)
      if (url === '/api/agents') { reads++; return new Response(null, { status: 401 }) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    await assert.rejects(hookState.latestValue.request('/agents', {}, { expectedStatus: 200, validate: Array.isArray }))
    assert.equal(reads, 2); assert.equal(refreshes, 2); assert.equal(hookState.latestValue.state.status, 'anonymous')
  })
  it('replays a rejected GET once after identity-checked refresh and never replays mutations', async () => {
    let refreshes = 0; let reads = 0; let writes = 0
    globalThis.fetch = async (url, options) => {
      if (url === '/api/auth/refresh') { refreshes++; return json({ access_token: `token-${refreshes}`, token_type: 'bearer', expires_in: 900 }) }
      if (url === '/api/auth/me') return json(validUser)
      if (url === '/api/agents' && options.method === 'POST') { writes++; return new Response(null, { status: 401 }) }
      if (url === '/api/agents') { reads++; return reads === 1 ? new Response(null, { status: 401 }) : json([]) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const result = await hookState.latestValue.request('/agents', {}, { expectedStatus: 200, validate: Array.isArray })
    assert.deepEqual(result, []); assert.equal(reads, 2); assert.equal(refreshes, 2)
    await assert.rejects(() => hookState.latestValue.request('/agents', { method: 'POST', body: '{}' }, { expectedStatus: 201 }))
    assert.equal(writes, 1); assert.equal(refreshes, 2)
  })

  it('discards a protected read completed after logout', async () => {
    const gate = deferred()
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(validUser)
      if (url === '/api/auth/logout') return new Response(null, { status: 204 })
      if (url === '/api/agents') { await gate.promise; return json([]) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const pending = hookState.latestValue.request('/agents', {}, { expectedStatus: 200, validate: Array.isArray })
    void hookState.latestValue.signOut(); gate.resolve()
    await assert.rejects(pending, session.StaleAuthOperationError)
  })
  it('StrictMode double-mount performs only one refresh and one /auth/me', async () => {
    let refreshCalls = 0
    let meCalls = 0
    const gate = deferred()
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') {
        refreshCalls += 1
        await gate.promise
        return json({ access_token: 'tok-restore', token_type: 'bearer', expires_in: 900 })
      }
      if (url === '/api/auth/me') {
        meCalls += 1
        return json(validUser)
      }
      throw new Error(`unexpected ${url}`)
    }

    renderProvider({ runEffects: true })
    // Simulate StrictMode unmount + remount before refresh settles.
    renderProvider({ runEffects: true })
    await flush()
    gate.resolve()
    await flush()

    assert.equal(refreshCalls, 1)
    assert.equal(meCalls, 1)
    assert.equal(hookState.latestValue.state.status, 'authenticated')
    assert.equal(hookState.latestValue.state.user.email, 'op@example.com')
  })

  it('restore fails safely to unavailable when Web Locks are missing', async () => {
    lockStub = undefined
    let refreshCalls = 0
    globalThis.fetch = async () => {
      refreshCalls += 1
      return json({ access_token: 'never', token_type: 'bearer', expires_in: 900 })
    }

    renderProvider({ runEffects: true })
    await flush()

    assert.equal(refreshCalls, 0)
    assert.equal(hookState.latestValue.state.status, 'unavailable')
  })

  it('superseded signIn before and during /auth/me rejects with StaleAuthOperationError and never establishes session', async () => {
    const loginGate = deferred()
    const meGate = deferred()
    let meCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/login') {
        await loginGate.promise
        return json({ access_token: 'tok-login', token_type: 'bearer', expires_in: 900 })
      }
      if (url === '/api/auth/me') {
        meCalls += 1
        await meGate.promise
        return json(validUser)
      }
      if (url === '/api/auth/logout') return new Response(null, { status: 204 })
      throw new Error(`unexpected ${url}`)
    }

    const auth = renderProvider({ runEffects: true })
    await flush()

    // Case 1: superseded during login request.
    session.markLogoutUnconfirmed('pre-logout')
    const p1 = auth.signIn('op@example.com', 'pw')
    void auth.signOut()
    loginGate.resolve()
    await assert.rejects(() => p1, session.StaleAuthOperationError)
    assert.equal(meCalls, 0)
    assert.equal(hookState.latestValue.state.status, 'anonymous')

    // Case 2: superseded while /auth/me is in flight.
    session.markLogoutUnconfirmed('pre-logout-2')
    const p2 = hookState.latestValue.signIn('op@example.com', 'pw')
    await flush()
    assert.equal(meCalls, 1)
    void hookState.latestValue.signOut()
    meGate.resolve()
    await assert.rejects(() => p2, session.StaleAuthOperationError)
    assert.equal(hookState.latestValue.state.status, 'anonymous')
    assert.equal(session.isRestorationBlocked(), true)
  })

  it('signIn with failing or malformed /auth/me does not establish authentication or clear logout marker', async () => {
    session.markLogoutUnconfirmed('keep-marker')
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/login') return json({ access_token: 'tok-login', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json({ id: 'u-1', email: 'bad' })
      throw new Error(`unexpected ${url}`)
    }

    const auth = renderProvider({ runEffects: true })
    await flush()

    await assert.rejects(() => auth.signIn('op@example.com', 'pw'), (err) => err.problem?.code === 'invalid_response')
    assert.notEqual(hookState.latestValue.state.status, 'authenticated')
    assert.equal(session.hasUnconfirmedLogout(), true)
    assert.equal(session.isRestorationBlocked(), true)
  })

  it('signOut clears state immediately, deduplicates concurrent calls, and preserves marker on failure', async () => {
    const logoutGate = deferred()
    let logoutCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return json({ access_token: 'tok-1', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(validUser)
      if (url === '/api/auth/logout') {
        logoutCalls += 1
        await logoutGate.promise
        return json({ ok: true }, 200) // Invalid status (must be 204).
      }
      throw new Error(`unexpected ${url}`)
    }

    renderProvider({ runEffects: true })
    await flush()
    assert.equal(hookState.latestValue.state.status, 'authenticated')

    const o1 = hookState.latestValue.signOut()
    assert.equal(hookState.latestValue.state.status, 'anonymous', 'protected state must clear immediately')
    const o2 = hookState.latestValue.signOut()
    logoutGate.resolve()
    const [r1, r2] = await Promise.all([o1, o2])

    assert.equal(logoutCalls, 1)
    assert.equal(r1, false)
    assert.equal(r2, false)
    assert.equal(session.hasUnconfirmedLogout(), true)
    assert.equal(session.isRestorationBlocked(), true)
  })

  it('stale cross-tab logout-confirmed and older logout notice do not break newer marker or session', async () => {
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/login') return json({ access_token: 'tok-new', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(validUser)
      throw new Error(`unexpected ${url}`)
    }

    const auth = renderProvider({ runEffects: true })
    await flush()
    await auth.signIn('op@example.com', 'pw')
    assert.equal(hookState.latestValue.state.status, 'authenticated')

    // Older logout notice must not invalidate the newly authenticated session.
    peerChannel.postMessage({ type: 'logout', source: 'other-tab', epoch: 0, logoutId: 'stale-logout' })
    await flush()
    assert.equal(hookState.latestValue.state.status, 'authenticated')

    // Newer logout marker must not be cleared by stale logout-confirmed.
    const newerMarker = session.markLogoutUnconfirmed('newer-logout')
    peerChannel.postMessage({ type: 'logout-confirmed', source: 'other-tab', epoch: 999, logoutId: 'stale-logout' })
    await flush()
    assert.equal(session.readLogoutMarker()?.id, newerMarker.id)

    // Matching logout-confirmed clears it.
    peerChannel.postMessage({ type: 'logout-confirmed', source: 'other-tab', epoch: 1000, logoutId: newerMarker.id })
    await flush()
    assert.equal(session.hasUnconfirmedLogout(), false)
  })
})

it('REV029 preserves a document marker when logout supersedes an in-flight upload', async () => {
  const guard = await import('../src/auth/mutationGuard.ts')
  const documents = await import('../src/api/documents.ts')
  const owner = { ...validUser, id: '12345678-1234-1234-1234-123456789abc' }
  const gate = deferred(); let uploads = 0
  const held = new Set()
  lockStub = { async request(name, options, callback) {
    if (options.ifAvailable) { if (held.has(name)) return callback(null); held.add(name); try { return await callback({ name }) } finally { held.delete(name) } }
    return callback({ name })
  } }
  const previousWindow = globalThis.window
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
  try {
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(owner)
      if (url === '/api/auth/logout') return new Response(null, { status: 204 })
      if (url === '/api/documents') { uploads++; await gate.promise; return json({ id: owner.id, filename: 'a.txt', content_type: 'text/plain', size_bytes: 1, chunk_count: 1, status: 'parsed', created_at: '2026-01-01', updated_at: '2026-01-01' }, 201) }
      throw new Error(`unexpected ${url}`)
    }
    renderProvider({ runEffects: true }); await flush()
    const boundary = hookState.latestValue.request
    const pending = guard.guardDocumentMutation(owner.id, 'document_upload', undefined, sent => { sent(); return documents.uploadDocument(boundary, new File(['x'], 'a.txt')) })
    await flush(); const logout = hookState.latestValue.signOut(); gate.resolve()
    await assert.rejects(pending, session.StaleAuthOperationError); await logout
    assert.equal(uploads, 1); assert.equal(guard.documentMutationState(owner.id, 'document_upload'), 'blocked')
    assert.equal(guard.documentMutationState('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'document_upload'), 'ready')
  } finally {
    if (previousWindow === undefined) delete globalThis.window
    else Object.defineProperty(globalThis, 'window', { configurable: true, value: previousWindow })
  }
})

it('REV029 uses the authenticated boundary for validation rejection and malformed upload success', async () => {
  const guard = await import('../src/auth/mutationGuard.ts')
  const documents = await import('../src/api/documents.ts')
  const owner = { ...validUser, id: '12345678-1234-1234-1234-123456789abc' }
  let uploads = 0; let malformed = false
  lockStub = { async request(name, options, callback) { return callback(options.ifAvailable ? { name } : undefined) } }
  const previousWindow = globalThis.window
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
  try {
    globalThis.fetch = async (url, options) => {
      if (url === '/api/auth/refresh') return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(owner)
      if (url === '/api/documents') {
        uploads++; assert.equal(options.headers.get('Authorization'), 'Bearer token')
        if (!malformed) return json({ code: 'invalid_document' }, 422)
        return json({ id: owner.id, filename: 'a.txt', content_type: 'text/plain', size_bytes: 2, chunk_count: 1, status: 'parsed', created_at: '2026-01-01', updated_at: '2026-01-01' }, 201)
      }
      throw new Error(`unexpected ${url}`)
    }
    renderProvider({ runEffects: true }); await flush()
    const attempt = () => guard.guardDocumentMutation(owner.id, 'document_upload', undefined, sent => { sent(); return documents.uploadDocument(hookState.latestValue.request, new File(['x'], 'a.txt')) })
    await assert.rejects(attempt); assert.equal(guard.documentMutationState(owner.id, 'document_upload'), 'ready')
    malformed = true; await assert.rejects(attempt); assert.equal(guard.documentMutationState(owner.id, 'document_upload'), 'blocked')
    assert.equal(uploads, 2)
  } finally {
    if (previousWindow === undefined) delete globalThis.window
    else Object.defineProperty(globalThis, 'window', { configurable: true, value: previousWindow })
  }
})

it('owner decision superseded by logout retains its request marker and is not replayed', async () => {
  const guard = await import('../src/auth/mutationGuard.ts')
  const demo = await import('../src/api/demo.ts')
  const owner = { ...validUser, is_owner: true, id: '12345678-1234-1234-1234-123456789abc' }
  const requestId = '12345678-1234-1234-1234-123456789abd', gate = deferred(), held = new Set()
  let decisions = 0
  lockStub = { async request(name, options, callback) {
    if (options.ifAvailable) { if (held.has(name)) return callback(null); held.add(name); try { return await callback({ name }) } finally { held.delete(name) } }
    return callback({ name })
  } }
  const previousWindow = globalThis.window
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
  try {
    globalThis.fetch = async (url, options) => {
      if (url === '/api/auth/refresh') return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(owner)
      if (url === '/api/auth/logout') return new Response(null, { status: 204 })
      if (url === `/api/demo-requests/${requestId}/approve`) { decisions++; assert.equal(options.headers.get('Authorization'), 'Bearer token'); await gate.promise; return json({ id: requestId, status: 'approved' }) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const boundary = hookState.latestValue.request
    const pending = guard.guardMutation(owner.id, `owner:${requestId}`, 'demo_approve', null, sent => { sent(); return demo.decideDemoRequest(boundary, requestId, 'approve') })
    await flush(); const logout = hookState.latestValue.signOut(); gate.resolve()
    await assert.rejects(pending, session.StaleAuthOperationError); await logout
    assert.equal(decisions, 1); assert.equal(guard.operationState(owner.id, `owner:${requestId}`), 'blocked')
  } finally {
    if (previousWindow === undefined) delete globalThis.window
    else Object.defineProperty(globalThis, 'window', { configurable: true, value: previousWindow })
  }
})

it('owner revalidation blocks route reentry until authoritative identity resolves or fails', async () => {
  const demo = await import('../src/api/demo.ts')
  const owner = { ...validUser, is_owner: true, id: '12345678-1234-1234-1234-123456789abc' }
  for (const fails of [false, true]) {
    const gate = deferred(), entered = deferred()
    let meCalls = 0, listCalls = 0
    globalThis.fetch = async url => {
      if (url === '/api/auth/refresh') return json({ access_token: 'token', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') {
        if (++meCalls === 1) return json(owner)
        entered.resolve()
        await gate.promise
        if (fails) throw new TypeError('identity unavailable')
        return json({ ...owner, is_owner: false })
      }
      if (url.startsWith('/api/demo-requests?')) { listCalls++; return json({ code: 'owner_required' }, 403) }
      throw new Error('unexpected request')
    }
    renderProvider({ runEffects: true }); await flush()
    const ownerSession = hookState.latestValue
    await assert.rejects(demo.listDemoRequests(ownerSession.request), error => error.problem?.code === 'owner_required')
    const revalidation = ownerSession.revalidateOwner()
    await entered.promise
    assert.equal(hookState.latestValue.state.status, 'initializing')
    await assert.rejects(demo.listDemoRequests(ownerSession.request), session.StaleAuthOperationError)
    await assert.rejects(demo.listDemoRequests(hookState.latestValue.request), session.StaleAuthOperationError)
    gate.resolve()
    await revalidation
    const finalState = hookState.latestValue.state
    assert.equal(finalState.status, fails ? 'unavailable' : 'authenticated')
    if (!fails) assert.equal(finalState.user.is_owner, false)
    assert.equal(listCalls, 1)
  }
})
