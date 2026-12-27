import { registerHooks } from 'node:module'
import { existsSync, readFileSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, resolve as pathResolve } from 'node:path'
import assert from 'node:assert/strict'
import { beforeEach, describe, it } from 'node:test'

// Deterministic multi-tab harness: each tab imports its own isolated copy of
// session.ts and AuthProvider.tsx (via `?tab=<id>`) with separate React hook
// state, while sharing ONE localStorage, ONE Web Locks queue, and ONE
// controllable BroadcastChannel bus that can delay or reorder delivery.

const tabHooks = new Map()
const tabBus = {
  autoDeliver: true,
  pending: [],
  channels: new Map(), // channelName -> Set<{ tabId, listeners }>
  reset() {
    this.autoDeliver = true
    this.pending = []
    this.channels.clear()
  },
  deliverAll() {
    const queue = this.pending.splice(0)
    for (const msg of queue) this._deliverOne(msg)
  },
  deliverAt(index) {
    const [msg] = this.pending.splice(index, 1)
    if (msg) this._deliverOne(msg)
  },
  _deliverOne({ name, data, senderTab }) {
    for (const entry of this.channels.get(name) ?? []) {
      if (entry.tabId === senderTab) continue
      entry.listeners.forEach((fn) => fn({ data }))
    }
  },
}

function makeReactStub(tabId) {
  const state = {
    slots: [],
    cursor: 0,
    effects: [],
    cleanups: [],
    latestValue: null,
    renderFn: null,
    reset() {
      this.cleanups.splice(0).forEach((fn) => fn())
      this.slots = []
      this.cursor = 0
      this.effects = []
      this.latestValue = null
    },
  }
  const api = {
    createContext: (fallback) => ({ Provider: Symbol('Provider'), _currentValue: fallback }),
    useState(initial) {
      const idx = state.cursor++
      if (!(idx in state.slots)) state.slots[idx] = typeof initial === 'function' ? initial() : initial
      const setter = (next) => {
        state.slots[idx] = typeof next === 'function' ? next(state.slots[idx]) : next
        state.renderFn?.()
      }
      return [state.slots[idx], setter]
    },
    useRef(initial) {
      const idx = state.cursor++
      if (!(idx in state.slots)) state.slots[idx] = { current: initial }
      return state.slots[idx]
    },
    useCallback(fn) { state.cursor++; return fn },
    useMemo(fn) { state.cursor++; return fn() },
    useEffect(fn) { state.cursor++; state.effects.push(fn) },
  }
  tabHooks.set(tabId, { state, api })
  return { state, api }
}

function makeTabChannelClass(tabId) {
  return class TabBroadcastChannel {
    constructor(name) {
      this.name = name
      this.listeners = new Set()
      this.entry = { tabId, listeners: this.listeners }
      if (!tabBus.channels.has(name)) tabBus.channels.set(name, new Set())
      tabBus.channels.get(name).add(this.entry)
    }
    postMessage(data) {
      const msg = { name: this.name, data: structuredClone(data), senderTab: tabId }
      if (tabBus.autoDeliver) tabBus._deliverOne(msg)
      else tabBus.pending.push(msg)
    }
    addEventListener(_type, fn) { this.listeners.add(fn) }
    removeEventListener(_type, fn) { this.listeners.delete(fn) }
  }
}

const tabChannels = new Map()
globalThis.__MULTITAB__ = {
  react: (tabId) => tabHooks.get(tabId).api,
  channel: (tabId) => {
    if (!tabChannels.has(tabId)) tabChannels.set(tabId, makeTabChannelClass(tabId))
    return tabChannels.get(tabId)
  },
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    const parentUrl = context.parentURL ?? ''
    const tabMatch = /[?&]tab=([^&]+)/.exec(parentUrl)
    const tabId = tabMatch ? tabMatch[1] : null

    if (specifier === 'react' && tabId) {
      return { url: `virtual:react?tab=${tabId}`, shortCircuit: true }
    }
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && parentUrl.startsWith('file:')) {
      const parentDir = dirname(fileURLToPath(parentUrl.split('?')[0]))
      const candidate = pathResolve(parentDir, specifier)
      let target = null
      if (!existsSync(candidate)) {
        if (existsSync(`${candidate}.ts`)) target = pathToFileURL(`${candidate}.ts`).href
        else if (existsSync(`${candidate}.tsx`)) target = pathToFileURL(`${candidate}.tsx`).href
      }
      if (target) {
        if (tabId && (target.endsWith('/session.ts') || target.endsWith('/AuthProvider.tsx'))) {
          return { url: `${target}?tab=${tabId}`, shortCircuit: true }
        }
        return nextResolve(target, context)
      }
    }
    return nextResolve(specifier, context)
  },
  load(url, context, nextLoad) {
    const reactMatch = /^virtual:react\?tab=(.+)$/.exec(url)
    if (reactMatch) {
      const tabId = reactMatch[1]
      return {
        format: 'module',
        shortCircuit: true,
        source: `
          const r = globalThis.__MULTITAB__.react(${JSON.stringify(tabId)});
          export const createContext = r.createContext;
          export const useState = r.useState;
          export const useRef = r.useRef;
          export const useCallback = r.useCallback;
          export const useMemo = r.useMemo;
          export const useEffect = r.useEffect;
        `,
      }
    }
    const cleanUrl = url.split('?')[0]
    const tabMatch = /[?&]tab=([^&]+)/.exec(url)
    if (tabMatch && cleanUrl.endsWith('/session.ts')) {
      const tabId = tabMatch[1]
      const raw = readFileSync(fileURLToPath(cleanUrl), 'utf8')
      const patched = raw.replace(
        "const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('foreman-auth')",
        `const _TabBC = globalThis.__MULTITAB__.channel(${JSON.stringify(tabId)}); const channel = new _TabBC('foreman-auth')`,
      )
      return { format: 'module-typescript', shortCircuit: true, source: patched }
    }
    if (tabMatch && cleanUrl.endsWith('/AuthProvider.tsx')) {
      const raw = readFileSync(fileURLToPath(cleanUrl), 'utf8')
      const patched = raw.replace(
        'return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>',
        'void children; void AuthContext; return value',
      )
      return { format: 'module-typescript', shortCircuit: true, source: patched }
    }
    return nextLoad(url, context)
  },
})

function createSharedStorage() {
  const store = new Map()
  return {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => { store.set(key, String(value)) },
    removeItem: (key) => { store.delete(key) },
    clear: () => { store.clear() },
  }
}

function createSharedLocks() {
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

const sharedStorage = createSharedStorage()
let sharedLocks = createSharedLocks()

Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: sharedStorage })
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { get locks() { return sharedLocks } } })
Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: 'csrf_token=csrf-shared' } })

let nextTabCounter = 0
async function createTab(label = 't') {
  const tabId = `${label}-${++nextTabCounter}`
  const { state } = makeReactStub(tabId)
  const sessionUrl = `${pathToFileURL(pathResolve(dirname(fileURLToPath(import.meta.url)), '../src/auth/session.ts')).href}?tab=${tabId}`
  const providerUrl = `${pathToFileURL(pathResolve(dirname(fileURLToPath(import.meta.url)), '../src/auth/AuthProvider.tsx')).href}?tab=${tabId}`
  const session = await import(sessionUrl)
  const { AuthProvider } = await import(providerUrl)
  const render = (runEffects = false) => {
    state.cursor = 0
    state.effects = []
    state.latestValue = AuthProvider({ children: null })
    if (runEffects) {
      state.cleanups.splice(0).forEach((fn) => fn())
      for (const effect of state.effects) {
        const cleanup = effect()
        if (typeof cleanup === 'function') state.cleanups.push(cleanup)
      }
    }
    return state.latestValue
  }
  state.renderFn = () => render(false)
  return {
    tabId,
    state,
    session,
    mount: () => render(true),
    auth: () => state.latestValue,
    unmount: () => state.cleanups.splice(0).forEach((fn) => fn()),
  }
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 10))
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const user = (email = 'op@example.com') => ({
  id: 'u-1',
  email,
  is_owner: false,
  is_demo: true,
  demo_expires_at: '2026-12-28T00:00:00Z',
  can_invoke: true,
})

beforeEach(() => {
  sharedStorage.clear()
  sharedLocks = createSharedLocks()
  tabBus.reset()
})

describe('Multi-tab shared session boundary & delayed notification scenarios', () => {
  it('fresh Tab B login and logout are NOT ignored by Tab A whose epoch is already high', async () => {
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return json({ access_token: 'tok-ref', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/login') return json({ access_token: 'tok-login', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(user('alice@example.com'))
      if (url === '/api/auth/logout') return new Response(null, { status: 204 })
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    tabA.mount()
    await flush()
    // Advance Tab A through several refresh rotations so its epoch is > 1.
    for (let i = 0; i < 5; i++) {
      await tabA.session.rotateAccessToken(() => true)
    }
    assert.ok(tabA.session.getSessionEpoch() >= 6)
    assert.equal(tabA.auth().state.status, 'authenticated')

    // Now open a brand-new Tab B (fresh module state; shared localStorage!).
    const tabB = await createTab('B')
    tabB.mount()
    await flush()
    assert.equal(tabB.auth().state.status, 'authenticated')

    // Tab B logs in -> must NOT be ignored by Tab A!
    await tabB.auth().signIn('bob@example.com', 'pw')
    await flush()
    assert.equal(tabB.auth().state.status, 'authenticated')
    assert.equal(tabA.auth().state.status, 'anonymous', 'Tab A must honor fresh Tab B login')

    // Tab B logs out -> must NOT be ignored by Tab A!
    const tabA2 = await createTab('A2')
    tabA2.mount()
    await flush()
    assert.equal(tabA2.auth().state.status, 'authenticated')

    const confirmed = await tabB.auth().signOut()
    await flush()
    assert.equal(confirmed, true)
    assert.equal(tabA2.auth().state.status, 'anonymous', 'Tab A2 must honor fresh Tab B logout')
    assert.equal(tabA2.session.isRestorationBlocked(), true)

    tabA.unmount(); tabB.unmount(); tabA2.unmount()
  })

  it('stale successful refresh reconciles server cookie rotation to other tabs while cancelling local caller', async () => {
    const started = deferred()
    const refreshGate = deferred()
    let refreshCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') {
        refreshCalls += 1
        if (refreshCalls === 2) {
          started.resolve()
          await refreshGate.promise
          return json({ access_token: 'tok-rotated-stale', token_type: 'bearer', expires_in: 900 })
        }
        return json({ access_token: `tok-${refreshCalls}`, token_type: 'bearer', expires_in: 900 })
      }
      if (url === '/api/auth/me') return json(user())
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    const tabB = await createTab('B')
    // Authenticate Tab B cleanly so it holds an active in-memory session.
    tabB.mount()
    await flush()
    assert.equal(tabB.auth().state.status, 'authenticated')

    // Tab A starts a refresh; wait until HTTP is actually in flight, then supersede caller.
    let callerCurrent = true
    const staleRefresh = tabA.session.rotateAccessToken(() => callerCurrent)
    await started.promise
    callerCurrent = false
    refreshGate.resolve()

    await assert.rejects(() => staleRefresh, tabA.session.StaleAuthOperationError)
    await flush()
    // Tab B MUST still be notified of the actual server-side cookie rotation!
    assert.equal(tabB.auth().state.status, 'anonymous')

    tabA.unmount(); tabB.unmount()
  })

  it('new logout in Tab B during Tab A /auth/me aborts Tab A login even when BroadcastChannel is delayed', async () => {
    tabBus.autoDeliver = false
    const meGate = deferred()
    let logoutCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/login') return json({ access_token: 'tok-bob', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') {
        await meGate.promise
        return json(user('bob@example.com'))
      }
      if (url === '/api/auth/logout') {
        logoutCalls += 1
        return new Response(null, { status: 500 }) // Simulate failed logout so marker MUST survive!
      }
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    const tabB = await createTab('B')
    tabA.mount()
    tabB.mount()
    await flush()

    const loginPromise = tabA.auth().signIn('bob@example.com', 'pw')
    await flush() // login HTTP completed, /auth/me is now blocked on meGate.

    // Tab B starts a new logout while Tab A's /auth/me is in flight; notice delivery is DELAYED.
    const logoutPromise = tabB.auth().signOut()
    const logoutConfirmed = await logoutPromise
    assert.equal(logoutConfirmed, false)
    assert.equal(logoutCalls, 1)
    const newerMarker = tabB.session.readLogoutMarker()
    assert.ok(newerMarker, 'Tab B failed logout must persist a marker')

    // Now Tab A's /auth/me resolves BEFORE the delayed BroadcastChannel message arrives!
    meGate.resolve()
    await assert.rejects(() => loginPromise, tabA.session.StaleAuthOperationError)
    assert.notEqual(tabA.auth().state.status, 'authenticated', 'Tab A must not establish stale session')
    assert.equal(tabB.session.readLogoutMarker()?.id, newerMarker.id, 'Tab A must NOT clear Tab B newer logout marker')

    // Even after delayed messages arrive, state remains safely logged out with marker intact.
    tabBus.deliverAll()
    await flush()
    assert.equal(tabA.auth().state.status, 'anonymous')
    assert.equal(tabA.session.readLogoutMarker()?.id, newerMarker.id)

    tabA.unmount(); tabB.unmount()
  })

  it('queued logout in Tab B is NOT aborted by stale session-replaced from in-flight login in Tab A', async () => {
    const loginGate = deferred()
    let logoutCalled = false
    let csrfSeenByLogout = null
    globalThis.fetch = async (url, init) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/login') {
        await loginGate.promise
        // Server rotated CSRF cookie on login.
        globalThis.document.cookie = 'csrf_token=csrf-after-login'
        return json({ access_token: 'tok-new', token_type: 'bearer', expires_in: 900 })
      }
      if (url === '/api/auth/me') return json(user('bob@example.com'))
      if (url === '/api/auth/logout') {
        logoutCalled = true
        csrfSeenByLogout = new Headers(init?.headers).get('X-CSRF-Token')
        return new Response(null, { status: 204 })
      }
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    const tabB = await createTab('B')
    tabA.mount()
    tabB.mount()
    await flush()

    // Tab A holds the lock inside POST /auth/login.
    const loginPromise = tabA.auth().signIn('bob@example.com', 'pw')
    await flush()
    // Tab B starts logout and queues behind Tab A on the exclusive Web Lock.
    const logoutPromise = tabB.auth().signOut()
    await flush()

    // Tab A's login returns 200 (cookie rotated) and emits session-replaced.
    loginGate.resolve()
    await assert.rejects(() => loginPromise, tabA.session.StaleAuthOperationError)
    const confirmed = await logoutPromise

    assert.equal(logoutCalled, true, 'queued logout must proceed to revoke the rotated cookie')
    assert.equal(csrfSeenByLogout, 'csrf-after-login', 'logout must read the latest rotated CSRF cookie')
    assert.equal(confirmed, true)
    assert.notEqual(tabA.auth().state.status, 'authenticated')
    assert.equal(tabB.session.hasUnconfirmedLogout(), false)

    tabA.unmount(); tabB.unmount()
  })

  it('delayed old logout and logout-confirmed notices cannot overwrite newer marker or break newer session', async () => {
    tabBus.autoDeliver = false
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/login') return json({ access_token: 'tok-fresh', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') return json(user('alice@example.com'))
      if (url === '/api/auth/logout') return new Response(null, { status: 500 })
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    const tabB = await createTab('B')
    const tabC = await createTab('C')
    tabA.mount(); tabB.mount(); tabC.mount()
    await flush()

    // Step 1: Tab A does Logout #1 (fails), queuing its `logout` notice (delayed!).
    await tabA.auth().signOut()
    const marker1 = tabA.session.readLogoutMarker()
    assert.ok(marker1)

    // Step 2: Tab C establishes a newer login session.
    await tabC.auth().signIn('alice@example.com', 'pw')
    await flush()
    assert.equal(tabC.auth().state.status, 'authenticated')

    // Deliver delayed old logout #1 notice from Tab A -> Tab C MUST ignore it!
    tabBus.deliverAt(0)
    await flush()
    assert.equal(tabC.auth().state.status, 'authenticated', 'delayed old logout must not invalidate newer session')
    assert.equal(tabC.session.readLogoutMarker(), null, 'delayed old logout must not write old marker back')

    // Step 3: Tab B starts a newer Logout #2 (fails), writing marker2.
    await tabB.auth().signOut()
    const marker2 = tabB.session.readLogoutMarker()
    assert.ok(marker2 && marker2.id !== marker1.id)

    // Deliver a delayed old logout-confirmed for marker1 (even with higher epoch).
    tabA.session.publishSessionNotice('logout-confirmed', { logoutId: marker1.id, epoch: marker2.epoch + 10 })
    tabBus.deliverAll()
    await flush()

    assert.equal(tabB.session.readLogoutMarker()?.id, marker2.id, 'delayed confirmation for old logout must not clear newer marker')
    assert.equal(tabB.session.isRestorationBlocked(), true)

    tabA.unmount(); tabB.unmount(); tabC.unmount()
  })

  it('reloadUser ignores identity responses belonging to a superseded session epoch even with delayed broadcasts', async () => {
    tabBus.autoDeliver = false
    const meGate = deferred()
    let refreshCalls = 0
    let meCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') {
        refreshCalls += 1
        return refreshCalls === 1
          ? json({ access_token: 'tok-a', token_type: 'bearer', expires_in: 900 })
          : new Response(null, { status: 401 })
      }
      if (url === '/api/auth/login') return json({ access_token: 'tok-b', token_type: 'bearer', expires_in: 900 })
      if (url === '/api/auth/me') {
        meCalls += 1
        if (meCalls === 2) {
          await meGate.promise
          return json(user('stale-alice@example.com'))
        }
        return json(user('initial-alice@example.com'))
      }
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    const tabB = await createTab('B')
    tabA.mount()
    await flush()
    assert.equal(tabA.auth().state.status, 'authenticated')
    assert.equal(tabA.auth().state.user.email, 'initial-alice@example.com')

    tabB.mount()
    await flush()
    assert.equal(tabB.auth().state.status, 'anonymous')

    // Start reloadUser in Tab A (meCalls === 2 blocks on meGate).
    const reloadPromise = tabA.auth().reloadUser()
    await flush()
    assert.equal(meCalls, 2)

    // Meanwhile, Tab B logs in and advances the shared epoch; BroadcastChannel is delayed.
    await tabB.auth().signIn('bob@example.com', 'pw')
    assert.ok(tabB.session.getSessionEpoch() > tabA.session.getSessionEpoch() || sharedStorage.getItem('foreman-auth-session-epoch') !== '1')

    // Now Tab A's stale /auth/me resolves BEFORE the broadcast arrives!
    meGate.resolve()
    await reloadPromise
    await flush()

    assert.equal(tabA.auth().state.status, 'anonymous', 'reloadUser must reject identity from superseded epoch and clear stale session')

    tabA.unmount(); tabB.unmount()
  })

  it('reloadUser rejects post-refresh identity when another tab logs out during /auth/me with delayed broadcast', async () => {
    tabBus.autoDeliver = false
    const meGate = deferred()
    let refreshCalls = 0
    let meCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') {
        refreshCalls += 1
        if (refreshCalls === 2) return new Response(null, { status: 401 })
        return json({ access_token: `tok-ref-${refreshCalls}`, token_type: 'bearer', expires_in: 900 })
      }
      if (url === '/api/auth/me') {
        meCalls += 1
        if (meCalls === 2) return new Response(null, { status: 401 })
        if (meCalls === 3) {
          await meGate.promise
          return json(user('stale-after-refresh@example.com'))
        }
        return json(user('initial@example.com'))
      }
      if (url === '/api/auth/logout') return new Response(null, { status: 500 })
      throw new Error(`unexpected ${url}`)
    }

    const tabA = await createTab('A')
    const tabB = await createTab('B')
    tabA.mount()
    await flush()
    assert.equal(tabA.auth().state.status, 'authenticated')
    tabB.mount()
    await flush()
    assert.equal(tabB.auth().state.status, 'anonymous')

    // Tab A calls reloadUser -> 401 -> refreshes -> starts second /auth/me (blocked on meGate).
    const reloadPromise = tabA.auth().reloadUser()
    await flush()
    assert.equal(meCalls, 3)

    // Tab B starts a failed logout while Tab A's post-refresh /auth/me is in flight; notice delayed.
    const confirmed = await tabB.auth().signOut()
    assert.equal(confirmed, false)
    const marker = tabB.session.readLogoutMarker()
    assert.ok(marker)

    meGate.resolve()
    await reloadPromise
    await flush()

    assert.equal(tabA.auth().state.status, 'anonymous')
    assert.equal(tabA.session.readLogoutMarker()?.id, marker.id)

    tabA.unmount(); tabB.unmount()
  })

  it('simultaneous two-tab refresh retains the winning latest-epoch tab while dropping the superseded tab', async () => {
    tabBus.autoDeliver = false
    const tab2RefreshStarted = deferred()
    const tab2RefreshGate = deferred()
    let refreshCalls = 0
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') {
        refreshCalls += 1
        if (refreshCalls === 2) {
          tab2RefreshStarted.resolve()
          await tab2RefreshGate.promise
          return json({ access_token: 'tok-tab2-winner', token_type: 'bearer', expires_in: 900 })
        }
        return json({ access_token: 'tok-tab1-older', token_type: 'bearer', expires_in: 900 })
      }
      if (url === '/api/auth/me') return json(user('winner@example.com'))
      throw new Error(`unexpected ${url}`)
    }

    const tab1 = await createTab('T1')
    const tab2 = await createTab('T2')
    tab1.mount()
    tab2.mount()

    // Wait until Tab 1 completed refresh (epoch 1, notice queued) and Tab 2 is
    // holding the exclusive lock inside its already-dispatched refresh HTTP call.
    await tab2RefreshStarted.promise
    assert.equal(tab2.session.isRefreshInLockActive(), true)

    // Deliver Tab 1's earlier session-replaced(epoch 1) WHILE Tab 2 is inside refresh().
    tabBus.deliverAll()
    // Now let Tab 2's refresh finish (epoch 2) and broadcast session-replaced(epoch 2).
    tab2RefreshGate.resolve()
    await flush()
    tabBus.deliverAll()
    await flush()

    assert.equal(refreshCalls, 2)
    assert.equal(tab1.auth().state.status, 'anonymous', 'superseded earlier-epoch tab must drop session')
    assert.equal(tab2.auth().state.status, 'authenticated', 'winning latest-epoch tab must remain authenticated')

    tab1.unmount(); tab2.unmount()
  })

  it('confirmed logout updates unconfirmed-logout subscribers immediately in another open login tab while stale confirmations do not', async () => {
    let logoutStatus = 500
    globalThis.fetch = async (url) => {
      if (url === '/api/auth/refresh') return new Response(null, { status: 401 })
      if (url === '/api/auth/logout') return new Response(null, { status: logoutStatus })
      throw new Error(`unexpected ${url}`)
    }

    const tab1 = await createTab('L1')
    const tab2 = await createTab('L2')
    tab1.mount()
    tab2.mount()
    await flush()

    const events = []
    const unsub = tab2.session.subscribeLogoutStatus((unconfirmed) => events.push(unconfirmed))

    // Failed logout sets marker and notifies open login tab immediately.
    const failed = await tab1.auth().signOut()
    assert.equal(failed, false)
    await flush()
    const failedMarker = tab2.session.readLogoutMarker()
    assert.ok(failedMarker)
    assert.equal(events.at(-1), true)

    // Stale confirmation for a different logoutId must NOT clear warning or emit false.
    const countBeforeStale = events.length
    tab1.session.publishSessionNotice('logout-confirmed', { logoutId: 'stale-old-id', epoch: failedMarker.epoch + 5 })
    await flush()
    assert.equal(tab2.session.readLogoutMarker()?.id, failedMarker.id)
    assert.equal(events.length, countBeforeStale)

    // Confirmed logout clears marker and notifies open login tab immediately (false).
    logoutStatus = 204
    const confirmed = await tab1.auth().signOut()
    assert.equal(confirmed, true)
    await flush()
    assert.equal(tab2.session.hasUnconfirmedLogout(), false)
    assert.equal(events.at(-1), false)

    unsub()
    tab1.unmount(); tab2.unmount()
  })
})
