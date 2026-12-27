import { refresh } from '../api/auth'

const logoutMarkerKey = 'foreman-auth-logout-unconfirmed'
const sessionEpochKey = 'foreman-auth-session-epoch'
const noticeKey = 'foreman-auth-notice'

export type LogoutMarker = {
  id: string
  epoch: number
}

export type SessionNotice = {
  type: 'logout' | 'logout-confirmed' | 'session-replaced'
  source: string
  epoch: number
  logoutId?: string
}

function newId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `${Date.now()}-${Math.random().toString(36).slice(2)}`
}

function hasWebLocks(): boolean {
  return typeof navigator !== 'undefined' && Boolean(navigator.locks) && typeof navigator.locks.request === 'function'
}

function parseEpoch(raw: string | null): number | null {
  if (!raw) return null
  const value = Number(raw)
  return Number.isInteger(value) && value >= 0 ? value : null
}

function readPersistentEpoch(): { ok: true; epoch: number | null } | { ok: false } {
  if (typeof localStorage === 'undefined' || typeof localStorage.getItem !== 'function') {
    return { ok: false }
  }
  try {
    return { ok: true, epoch: parseEpoch(localStorage.getItem(sessionEpochKey)) }
  } catch {
    return { ok: false }
  }
}

function readStoredEpoch(): number | null {
  const result = readPersistentEpoch()
  return result.ok ? result.epoch : null
}

function writeStoredEpoch(epoch: number): boolean {
  if (typeof localStorage === 'undefined' || typeof localStorage.setItem !== 'function') {
    return false
  }
  try {
    localStorage.setItem(sessionEpochKey, String(epoch))
    return true
  } catch {
    return false
  }
}

function readPersistentMarker(): { ok: true; marker: LogoutMarker | null } | { ok: false } {
  if (typeof localStorage === 'undefined' || typeof localStorage.getItem !== 'function') {
    return { ok: false }
  }
  try {
    const raw = localStorage.getItem(logoutMarkerKey)
    if (!raw || raw.trim().length === 0) return { ok: true, marker: null }
    try {
      const parsed: unknown = JSON.parse(raw)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        const record = parsed as Partial<LogoutMarker>
        if (typeof record.id === 'string' && record.id.trim().length > 0 && typeof record.epoch === 'number' && Number.isInteger(record.epoch) && record.epoch >= 0) {
          return { ok: true, marker: { id: record.id, epoch: record.epoch } }
        }
      }
    } catch {
      /* Preserve legacy non-JSON logout markers conservatively. */
    }
    return { ok: true, marker: { id: raw, epoch: 0 } }
  } catch {
    return { ok: false }
  }
}

function hasPersistentCoordination(): boolean {
  return (
    typeof localStorage !== 'undefined' &&
    typeof localStorage.getItem === 'function' &&
    typeof localStorage.setItem === 'function' &&
    typeof localStorage.removeItem === 'function' &&
    readPersistentEpoch().ok &&
    readPersistentMarker().ok
  )
}

export function readLogoutMarker(): LogoutMarker | null {
  const result = readPersistentMarker()
  return result.ok ? result.marker : null
}

function writeLogoutMarker(marker: LogoutMarker): void {
  try {
    localStorage.setItem(logoutMarkerKey, JSON.stringify(marker))
  } catch {
    /* Memory-only blocking still applies in this tab. */
  }
}

function removeLogoutMarker(): void {
  try {
    localStorage.removeItem(logoutMarkerKey)
  } catch {
    /* The marker is advisory when storage is unavailable. */
  }
}

export function logoutMarkersEqual(a: LogoutMarker | null, b: LogoutMarker | null): boolean {
  if (a === null || b === null) return a === b
  return a.id === b.id && a.epoch === b.epoch
}

function isMarkerNewer(candidate: LogoutMarker, current: LogoutMarker): boolean {
  if (candidate.epoch !== current.epoch) return candidate.epoch > current.epoch
  return candidate.id > current.id
}

let localEpoch = Math.max(0, readStoredEpoch() ?? 0)
let localBoundary: { epoch: number; source: string } = { epoch: localEpoch, source: '' }
let activeLogout: LogoutMarker | null = readLogoutMarker()
let restorationBlocked = activeLogout !== null
let refreshFlight: { promise: Promise<{ token: string; epoch: number; startedEpoch: number }>; waiters: Array<{ current: () => boolean; epoch?: number }> } | null = null
let activeRefreshInLock = false
let fallbackQueue: Promise<void> = Promise.resolve()
const logoutStatusListeners = new Set<(unconfirmed: boolean) => void>()

function notifyLogoutStatus(unconfirmed: boolean): void {
  logoutStatusListeners.forEach((listener) => listener(unconfirmed))
}

export function subscribeLogoutStatus(listener: (unconfirmed: boolean) => void): () => void {
  logoutStatusListeners.add(listener)
  return () => { logoutStatusListeners.delete(listener) }
}

export function isRefreshInLockActive(): boolean {
  return activeRefreshInLock
}

const tabId = newId()
const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('foreman-auth')

export class StaleAuthOperationError extends Error {
  constructor() { super('Authentication operation was superseded'); this.name = 'StaleAuthOperationError' }
}

export class CoordinationUnavailableError extends Error {
  constructor() { super('Cross-tab refresh coordination is unavailable'); this.name = 'CoordinationUnavailableError' }
}

export function getSessionEpoch(): number {
  const stored = readStoredEpoch()
  if (stored !== null && stored > localEpoch) localEpoch = stored
  return localEpoch
}

export function advanceSharedEpoch(): number {
  const stored = readStoredEpoch()
  const base = Math.max(localEpoch, stored ?? 0, localBoundary.epoch)
  const next = base + 1
  localEpoch = next
  localBoundary = { epoch: next, source: tabId }
  writeStoredEpoch(next)
  return next
}

function advanceSharedEpochPersisted(): { epoch: number; persisted: boolean } {
  const stored = readStoredEpoch()
  const base = Math.max(localEpoch, stored ?? 0, localBoundary.epoch)
  const next = base + 1
  localEpoch = next
  localBoundary = { epoch: next, source: tabId }
  return { epoch: next, persisted: writeStoredEpoch(next) }
}

function isNoticeStale(notice: SessionNotice): boolean {
  if (notice.type === 'logout-confirmed') return false
  const sharedEpoch = readStoredEpoch()
  const effectiveEpoch = Math.max(localBoundary.epoch, sharedEpoch ?? 0)
  if (notice.epoch < effectiveEpoch) return true
  if (notice.epoch === localBoundary.epoch && localBoundary.source !== '' && notice.source < localBoundary.source) {
    return true
  }
  return false
}

function parseSessionNotice(raw: unknown): SessionNotice | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const value = raw as Partial<SessionNotice>
  if (value.type !== 'logout' && value.type !== 'logout-confirmed' && value.type !== 'session-replaced') return null
  if (typeof value.source !== 'string' || value.source.trim().length === 0 || value.source === tabId) return null
  if (typeof value.epoch !== 'number' || !Number.isInteger(value.epoch) || value.epoch < 0) return null
  if (value.type === 'logout' || value.type === 'logout-confirmed') {
    if (typeof value.logoutId !== 'string' || value.logoutId.trim().length === 0) return null
    return { type: value.type, source: value.source, epoch: value.epoch, logoutId: value.logoutId }
  }
  return { type: value.type, source: value.source, epoch: value.epoch }
}

function acceptSessionNotice(notice: SessionNotice): boolean {
  const stale = isNoticeStale(notice)
  if (notice.epoch > localEpoch) localEpoch = notice.epoch
  if (stale) return false
  if (notice.type === 'logout' || notice.type === 'session-replaced') {
    localBoundary = { epoch: notice.epoch, source: notice.source }
  }
  return true
}

export function isRestorationBlocked(): boolean { return restorationBlocked }

export function isActiveLogout(logoutId: string): boolean {
  const stored = readLogoutMarker()
  if (stored !== null && stored.id !== logoutId) return false
  return activeLogout !== null && activeLogout.id === logoutId
}

export function blockRestoration(persistLogout = false, logoutId?: string, epoch?: number): LogoutMarker | null {
  restorationBlocked = true
  if (!persistLogout) return null
  const currentStored = readLogoutMarker()
  const candidateEpoch = epoch ?? advanceSharedEpoch()
  const candidate: LogoutMarker = {
    id: logoutId && logoutId.trim().length > 0 ? logoutId : newId(),
    epoch: candidateEpoch,
  }
  // Never overwrite a newer shared or active logout marker with an older/delayed one.
  if (currentStored !== null && !isMarkerNewer(candidate, currentStored) && candidate.id !== currentStored.id) {
    activeLogout = currentStored
    return currentStored
  }
  if (activeLogout !== null && !isMarkerNewer(candidate, activeLogout) && candidate.id !== activeLogout.id) {
    return activeLogout
  }
  activeLogout = candidate
  writeLogoutMarker(candidate)
  notifyLogoutStatus(true)
  return candidate
}

export function markLogoutUnconfirmed(logoutId?: string, epoch?: number): LogoutMarker {
  return blockRestoration(true, logoutId, epoch) ?? { id: newId(), epoch: advanceSharedEpoch() }
}

export function clearUnconfirmedLogout(logoutId?: string): boolean {
  if (!logoutId || logoutId.trim().length === 0) return false
  const stored = readLogoutMarker()
  if (stored !== null && stored.id !== logoutId) return false
  if (activeLogout !== null && activeLogout.id !== logoutId) return false
  if (stored !== null && stored.id === logoutId) {
    removeLogoutMarker()
  }
  if (activeLogout !== null && activeLogout.id === logoutId) {
    activeLogout = null
  }
  notifyLogoutStatus(false)
  return true
}

export function allowRestoration(): void {
  restorationBlocked = false
  activeLogout = null
  removeLogoutMarker()
  notifyLogoutStatus(false)
}

export function finalizeLoginSession(expectedEpoch: number, expectedMarker: LogoutMarker | null): boolean {
  const currentEpoch = getSessionEpoch()
  if (currentEpoch !== expectedEpoch) return false
  const currentMarker = readLogoutMarker()
  if (expectedMarker !== null) {
    // Only clear the exact marker that existed before login started; never clear a newer one.
    if (currentMarker !== null && !logoutMarkersEqual(currentMarker, expectedMarker)) return false
    if (currentMarker !== null && currentMarker.id === expectedMarker.id) {
      removeLogoutMarker()
    }
    if (activeLogout !== null && activeLogout.id === expectedMarker.id) {
      activeLogout = null
    }
    notifyLogoutStatus(false)
  } else if (currentMarker !== null) {
    // A logout marker appeared while login was in flight; do not clear it or establish session.
    return false
  }
  restorationBlocked = false
  activeLogout = null
  return true
}

export function hasUnconfirmedLogout(): boolean {
  return readLogoutMarker() !== null
}

export function publishSessionNotice(
  type: SessionNotice['type'],
  options?: { logoutId?: string; epoch?: number },
): SessionNotice {
  const epoch = options?.epoch ?? advanceSharedEpoch()
  if (epoch > localEpoch) localEpoch = epoch
  if (type === 'logout' || type === 'session-replaced') {
    if (epoch >= localBoundary.epoch) localBoundary = { epoch, source: tabId }
  }
  const notice: SessionNotice = options?.logoutId
    ? { type, source: tabId, epoch, logoutId: options.logoutId }
    : { type, source: tabId, epoch }
  if (channel) {
    channel.postMessage(notice)
  } else {
    try {
      localStorage.setItem(noticeKey, JSON.stringify({ ...notice, nonce: Math.random() }))
    } catch {
      /* Cross-tab notices are unavailable when browser storage is blocked. */
    }
  }
  return notice
}

export function subscribeSessionNotices(listener: (notice: SessionNotice) => void): () => void {
  const receive = (raw: unknown) => {
    const notice = parseSessionNotice(raw)
    if (!notice || !acceptSessionNotice(notice)) return
    listener(notice)
  }
  if (channel) {
    const onMessage = (event: MessageEvent<unknown>) => receive(event.data)
    channel.addEventListener('message', onMessage)
    return () => channel.removeEventListener('message', onMessage)
  }
  if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
    return () => {}
  }
  const onStorage = (event: StorageEvent) => {
    if (event.key !== noticeKey || !event.newValue) return
    try {
      receive(JSON.parse(event.newValue) as unknown)
    } catch {
      /* Ignore malformed non-sensitive notifications. */
    }
  }
  window.addEventListener('storage', onStorage)
  return () => window.removeEventListener('storage', onStorage)
}

function checkRefreshBlocked(): boolean {
  if (restorationBlocked) return true
  const persistent = readPersistentMarker()
  if (!persistent.ok) throw new CoordinationUnavailableError()
  if (persistent.marker !== null) {
    restorationBlocked = true
    activeLogout = persistent.marker
    return true
  }
  return false
}

export async function rotateAccessTokenWithEpoch(isCurrent: () => boolean, expectedEpoch?: number): Promise<{ token: string; epoch: number }> {
  if (!hasWebLocks() || !hasPersistentCoordination()) throw new CoordinationUnavailableError()
  if (!isCurrent() || checkRefreshBlocked()) throw new StaleAuthOperationError()
  if (!refreshFlight) {
    const waiters = [{ current: isCurrent, epoch: expectedEpoch }]
    const hasCurrentWaiter = () => !checkRefreshBlocked() && waiters.some((waiter) => waiter.current())
    const promise = navigator.locks.request('foreman-cookie-auth', { mode: 'exclusive' }, async () => {
      // Fail closed if persistent coordination disappeared while waiting for the lock.
      if (!hasWebLocks() || !hasPersistentCoordination()) throw new CoordinationUnavailableError()
      // Recheck persistent logout markers inside the lock even if BroadcastChannel is delayed.
      const startedEpoch = getSessionEpoch()
      if (!hasCurrentWaiter() || !waiters.some((waiter) => waiter.current() && (waiter.epoch === undefined || waiter.epoch === startedEpoch))) throw new StaleAuthOperationError()
      activeRefreshInLock = true
      let result: Awaited<ReturnType<typeof refresh>>
      try {
        result = await refresh()
      } finally {
        activeRefreshInLock = false
      }
      // Always reconcile the actual server-side cookie rotation immediately,
      // even if all initiating callers became stale while HTTP was in flight.
      const { epoch: mutationEpoch, persisted } = advanceSharedEpochPersisted()
      publishSessionNotice('session-replaced', { epoch: mutationEpoch })
      if (!persisted) throw new CoordinationUnavailableError()
      if (!hasCurrentWaiter()) throw new StaleAuthOperationError()
      return { token: result.access_token, epoch: mutationEpoch, startedEpoch }
    }).finally(() => { refreshFlight = null })
    refreshFlight = { promise, waiters }
  } else {
    refreshFlight.waiters.push({ current: isCurrent, epoch: expectedEpoch })
  }
  const rotated = await refreshFlight.promise
  if (!isCurrent() || checkRefreshBlocked() || (expectedEpoch !== undefined && expectedEpoch !== rotated.startedEpoch)) throw new StaleAuthOperationError()
  return { token: rotated.token, epoch: rotated.epoch }
}

export async function rotateAccessToken(isCurrent: () => boolean): Promise<string> {
  return (await rotateAccessTokenWithEpoch(isCurrent)).token
}

export async function withAuthLock<T>(task: () => Promise<T>, isCurrent: () => boolean): Promise<T> {
  if (!isCurrent()) throw new StaleAuthOperationError()
  const run = async () => {
    if (!isCurrent()) throw new StaleAuthOperationError()
    return task()
  }
  if (hasWebLocks()) return navigator.locks.request('foreman-cookie-auth', { mode: 'exclusive' }, run)
  const previous = fallbackQueue
  let release!: () => void
  fallbackQueue = new Promise<void>((resolve) => { release = resolve })
  await previous
  try { return await run() } finally { release() }
}
