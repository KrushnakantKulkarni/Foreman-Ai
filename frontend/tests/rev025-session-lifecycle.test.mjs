import './ts-loader.mjs'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { beforeEach, describe, it } from 'node:test'

function createMemoryStorage() {
  const store = new Map()
  return {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => { store.set(key, String(value)) },
    removeItem: (key) => { store.delete(key) },
    clear: () => { store.clear() },
    _raw: store,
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
  let requestCount = 0
  return {
    get count() { return requestCount },
    request(_name, _options, callback) {
      requestCount += 1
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
const peerChannel = new FakeBroadcastChannel('foreman-auth')

function captureNotices() {
  const received = []
  const listener = (event) => received.push(event.data)
  peerChannel.addEventListener('message', listener)
  return {
    received,
    stop: () => peerChannel.removeEventListener('message', listener),
  }
}

beforeEach(() => {
  storage.clear()
  lockStub = createLockStub()
  session.allowRestoration()
})

describe('REV025-01 refresh single-flight, Web Locks, and cross-tab notices', () => {
  it('coalesces concurrent same-tab refreshes into one HTTP call', async () => {
    const gate = deferred()
    let calls = 0
    globalThis.fetch = async () => {
      calls += 1
      await gate.promise
      return new Response(JSON.stringify({ access_token: 'rotated-1', token_type: 'bearer', expires_in: 900 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    const notices = captureNotices()
    const p1 = session.rotateAccessToken(() => true)
    const p2 = session.rotateAccessToken(() => true)
    gate.resolve()
    const [t1, t2] = await Promise.all([p1, p2])
    notices.stop()

    assert.equal(calls, 1)
    assert.equal(t1, 'rotated-1')
    assert.equal(t2, 'rotated-1')
    assert.equal(notices.received.filter((n) => n.type === 'session-replaced').length, 1)
  })

  it('rejects stale refresh caller while letting a still-current waiter use the rotated token', async () => {
    const gate = deferred()
    let caller1Current = true
    let calls = 0
    globalThis.fetch = async () => {
      calls += 1
      await gate.promise
      return new Response(JSON.stringify({ access_token: 'rotated-2', token_type: 'bearer', expires_in: 900 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    const notices = captureNotices()
    const p1 = session.rotateAccessToken(() => caller1Current)
    const p2 = session.rotateAccessToken(() => true)
    caller1Current = false
    gate.resolve()

    await assert.rejects(() => p1, session.StaleAuthOperationError)
    const t2 = await p2
    notices.stop()

    assert.equal(calls, 1)
    assert.equal(t2, 'rotated-2')
    assert.equal(notices.received.filter((n) => n.type === 'session-replaced').length, 1)
  })

  it('reconciles server cookie rotation via session-replaced even when refresh callers were superseded', async () => {
    const started = deferred()
    const gate = deferred()
    let current = true
    globalThis.fetch = async () => {
      started.resolve()
      await gate.promise
      return new Response(JSON.stringify({ access_token: 'stale-rotated', token_type: 'bearer', expires_in: 900 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    const notices = captureNotices()
    const epochBefore = session.getSessionEpoch()
    const flight = session.rotateAccessToken(() => current)
    // Wait until HTTP refresh is actually in flight before superseding the caller.
    await started.promise
    current = false
    gate.resolve()

    await assert.rejects(() => flight, session.StaleAuthOperationError)
    notices.stop()

    assert.equal(session.getSessionEpoch(), epochBefore + 1, 'shared epoch must advance after server cookie rotation')
    const replaced = notices.received.filter((n) => n.type === 'session-replaced')
    assert.equal(replaced.length, 1, 'must broadcast session-replaced to reconcile actual cookie rotation')
    assert.equal(replaced[0].epoch, epochBefore + 1)
  })

  it('fails safely with CoordinationUnavailableError when Web Locks are missing', async () => {
    lockStub = undefined
    let called = false
    globalThis.fetch = async () => {
      called = true
      return new Response(null, { status: 200 })
    }

    await assert.rejects(() => session.rotateAccessToken(() => true), session.CoordinationUnavailableError)
    assert.equal(called, false)
  })

  it('serializes withAuthLock via fallback queue when Web Locks are missing', async () => {
    lockStub = undefined
    const order = []
    const gate = deferred()

    const first = session.withAuthLock(async () => {
      order.push('first-start')
      await gate.promise
      order.push('first-end')
      return 1
    }, () => true)
    const second = session.withAuthLock(async () => {
      order.push('second')
      return 2
    }, () => true)

    await Promise.resolve()
    gate.resolve()
    assert.deepEqual(await Promise.all([first, second]), [1, 2])
    assert.deepEqual(order, ['first-start', 'first-end', 'second'])
  })

  it('ignores malformed and older-epoch cross-tab session notices', () => {
    const seen = []
    const unsubscribe = session.subscribeSessionNotices((notice) => seen.push(notice))

    const latest = session.publishSessionNotice('session-replaced')
    // Older logout notice must be ignored.
    peerChannel.postMessage({ type: 'logout', source: 'tab-other', epoch: latest.epoch - 1, logoutId: 'old-logout' })
    // Malformed logout-confirmed without logoutId must be ignored.
    peerChannel.postMessage({ type: 'logout-confirmed', source: 'tab-other', epoch: latest.epoch + 10 })
    // Malformed epoch must be ignored.
    peerChannel.postMessage({ type: 'session-replaced', source: 'tab-other', epoch: -1 })
    // Valid newer logout notice must be delivered.
    peerChannel.postMessage({ type: 'logout', source: 'tab-other', epoch: latest.epoch + 1, logoutId: 'new-logout' })

    unsubscribe()
    assert.equal(seen.length, 1)
    assert.equal(seen[0].type, 'logout')
    assert.equal(seen[0].logoutId, 'new-logout')
  })
})

describe('REV025-03 logout marker isolation and failed-logout restoration block', () => {
  it('prevents stale logout IDs and older epochs from clearing or overwriting a newer logout marker', () => {
    const oldMarker = session.markLogoutUnconfirmed('logout-old', 10)
    const newMarker = session.markLogoutUnconfirmed('logout-new', 11)

    assert.equal(session.hasUnconfirmedLogout(), true)
    assert.equal(session.isRestorationBlocked(), true)
    assert.equal(session.isActiveLogout(oldMarker.id), false)
    assert.equal(session.isActiveLogout(newMarker.id), true)

    // Delayed older logout notice must NOT overwrite the newer shared marker.
    const preserved = session.markLogoutUnconfirmed('logout-delayed', 9)
    assert.equal(preserved.id, newMarker.id)
    assert.equal(session.readLogoutMarker()?.id, newMarker.id)

    // Missing or stale logoutId must NOT clear the newer marker.
    assert.equal(session.clearUnconfirmedLogout(), false)
    assert.equal(session.clearUnconfirmedLogout(oldMarker.id), false)
    assert.equal(session.hasUnconfirmedLogout(), true)
    assert.equal(session.readLogoutMarker()?.id, newMarker.id)

    // Matching logoutId clears the marker while leaving in-memory restoration blocked until explicit login.
    assert.equal(session.clearUnconfirmedLogout(newMarker.id), true)
    assert.equal(session.hasUnconfirmedLogout(), false)
    assert.equal(session.isRestorationBlocked(), true)
  })

  it('blocks automatic refresh while failed-logout restoration protection is active', async () => {
    session.markLogoutUnconfirmed('logout-failed')
    let called = false
    globalThis.fetch = async () => {
      called = true
      return new Response(null, { status: 200 })
    }

    await assert.rejects(() => session.rotateAccessToken(() => true), session.StaleAuthOperationError)
    assert.equal(called, false)
  })

  it('rechecks persistent logout markers written directly to storage while waiting for the refresh lock', async () => {
    // Release an earlier holder of the lock after a logout marker is written behind this tab's back.
    const lockGate = deferred()
    const holder = session.withAuthLock(() => lockGate.promise, () => true)

    let refreshCalls = 0
    globalThis.fetch = async () => {
      refreshCalls += 1
      return new Response(JSON.stringify({ access_token: 'must-not-run', token_type: 'bearer', expires_in: 900 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    const pendingRefresh = session.rotateAccessTokenWithEpoch(() => true)
    // Simulate another tab persisting a logout marker with NO BroadcastChannel notification yet.
    storage.setItem('foreman-auth-logout-unconfirmed', JSON.stringify({ id: 'other-tab-logout', epoch: 99 }))
    lockGate.resolve()

    await holder
    await assert.rejects(() => pendingRefresh, session.StaleAuthOperationError)
    assert.equal(refreshCalls, 0, 'refresh must not run once persistent logout marker exists inside lock')
  })

  it('fails closed with CoordinationUnavailableError when persistent storage is unavailable', async () => {
    const brokenStorage = {
      getItem: () => { throw new Error('SecurityError') },
      setItem: () => { throw new Error('SecurityError') },
      removeItem: () => { throw new Error('SecurityError') },
    }
    Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: brokenStorage })
    let refreshCalls = 0
    globalThis.fetch = async () => {
      refreshCalls += 1
      return new Response(JSON.stringify({ access_token: 'must-not-run', token_type: 'bearer', expires_in: 900 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    try {
      await assert.rejects(() => session.rotateAccessTokenWithEpoch(() => true), session.CoordinationUnavailableError)
      assert.equal(refreshCalls, 0)
    } finally {
      Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage })
    }
  })

  it('binds refreshed access token to its actual mutation epoch even if shared epoch advances before caller resumes', async () => {
    let mutationEpochDuringRefresh = null
    globalThis.fetch = async () => {
      return new Response(JSON.stringify({ access_token: 'tok-bound', token_type: 'bearer', expires_in: 900 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    const baseLock = lockStub
    lockStub = {
      request(name, options, callback) {
        return baseLock.request(name, options, async () => {
          const out = await callback()
          mutationEpochDuringRefresh = out.epoch
          // Simulate another tab advancing shared epoch right after lock release, before caller resumes.
          storage.setItem('foreman-auth-session-epoch', String(out.epoch + 5))
          return out
        })
      },
    }

    const rotated = await session.rotateAccessTokenWithEpoch(() => true)
    assert.equal(rotated.token, 'tok-bound')
    assert.equal(rotated.epoch, mutationEpochDuringRefresh, 'token must remain bound to its actual mutation epoch')
    assert.ok(session.getSessionEpoch() > rotated.epoch, 'caller can detect supersession because epochs differ')
  })

  it('fails closed if persisting the rotated mutation epoch fails after refresh', async () => {
    const writeFailsStorage = {
      getItem: (key) => storage.getItem(key),
      setItem: () => { throw new Error('QuotaExceededError') },
      removeItem: (key) => storage.removeItem(key),
    }
    globalThis.fetch = async () => new Response(JSON.stringify({ access_token: 'tok-unpersisted', token_type: 'bearer', expires_in: 900 }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })

    const notices = captureNotices()
    Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: writeFailsStorage })
    try {
      await assert.rejects(() => session.rotateAccessTokenWithEpoch(() => true), session.CoordinationUnavailableError)
      assert.equal(notices.received.filter((n) => n.type === 'session-replaced').length, 1, 'still reconciles server rotation')
    } finally {
      notices.stop()
      Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage })
    }
  })
})

describe('REV025-02, REV025-03, REV025-04 AuthProvider and page lifecycle guards', () => {
  it('AuthProvider enforces identity validation and shared boundary checks before establishing session', () => {
    const source = readFileSync(new URL('../src/auth/AuthProvider.tsx', import.meta.url), 'utf8')
    const meIndex = source.indexOf('const user = await me(result.access_token)')
    const finalizeIndex = source.indexOf('finalizeLoginSession(loginEpoch, postLoginMarker)', meIndex)
    const tokenIndex = source.indexOf('accessToken = result.access_token', meIndex)
    assert.ok(meIndex > -1, 'signIn must call me()')
    assert.ok(finalizeIndex > meIndex, 'finalizeLoginSession must run only after me() validates identity')
    assert.ok(tokenIndex > meIndex, 'accessToken must be stored only after me() validates identity')
    assert.match(source, /if \(!isCurrent\(\) \|\| !finalizeLoginSession\(loginEpoch, postLoginMarker\)\) \{\s*throw new StaleAuthOperationError\(\)/)
    assert.match(source, /if \(!isCurrent\(\) \|\| !logoutMarkersEqual\(postMarker, preLoginMarker\)\)/)
  })

  it('AuthProvider clears state immediately on logout, deduplicates concurrent signOut, and guards stale confirmations', () => {
    const source = readFileSync(new URL('../src/auth/AuthProvider.tsx', import.meta.url), 'utf8')
    assert.match(source, /if \(logoutFlight && logoutFlight\.generation === authGeneration\)/)
    assert.match(source, /if \(authGeneration !== current \|\| !isActiveLogout\(marker\.id\)\)/)
    assert.match(source, /clearUnconfirmedLogout\(marker\.id\)/)
    assert.match(source, /publishSessionNotice\('logout-confirmed', \{ logoutId: marker\.id, epoch: confirmedEpoch \}\)/)
  })

  it('Login, Register, RequestDemo, and AccountPage enforce synchronous duplicate-submission and cooldown guards', () => {
    for (const file of ['../src/pages/LoginPage.tsx', '../src/pages/RegisterPage.tsx', '../src/pages/RequestDemoPage.tsx']) {
      const source = readFileSync(new URL(file, import.meta.url), 'utf8')
      assert.match(source, /if \(submitLock\.current \|\| cooldown\.isCoolingDown\(\)\) return/, `${file} missing synchronous guard`)
      assert.match(source, /submitLock\.current = true/, `${file} missing submitLock acquire`)
      assert.match(source, /submitLock\.current = false/, `${file} missing submitLock release`)
      assert.match(source, /cooldown\.start\(cause\.problem\.retryAfter\)/, `${file} missing Retry-After cooldown`)
      assert.match(source, /disabled=\{busy \|\| cooldown\.retrySeconds > 0\}/, `${file} missing disabled cooldown state`)
    }
    const account = readFileSync(new URL('../src/pages/AccountPage.tsx', import.meta.url), 'utf8')
    assert.match(account, /if \(logoutLock\.current\) return/)
    assert.equal(account.match(/disabled=\{loggingOut\}/g)?.length, 2, 'both AccountPage logout buttons must be disabled while logging out')

    const login = readFileSync(new URL('../src/pages/LoginPage.tsx', import.meta.url), 'utf8')
    assert.match(login, /subscribeLogoutStatus\(/)
    assert.match(login, /setLogoutConfirmed\(!unconfirmed\)/)
  })

  it('subscribeLogoutStatus notifies only on real transitions and matching confirmations', () => {
    const events = []
    const unsub = session.subscribeLogoutStatus((flag) => events.push(flag))
    try {
      const marker = session.markLogoutUnconfirmed('live-marker', 50)
      assert.deepEqual(events, [true])
      assert.equal(session.clearUnconfirmedLogout('wrong-id'), false)
      assert.deepEqual(events, [true])
      assert.equal(session.clearUnconfirmedLogout(marker.id), true)
      assert.deepEqual(events, [true, false])
    } finally {
      unsub()
    }
  })
})
