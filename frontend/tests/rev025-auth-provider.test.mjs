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
