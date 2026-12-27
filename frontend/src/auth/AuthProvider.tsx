import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { ApiError } from '../api/errors'
import { request as apiRequest } from '../api/client'
import type { AuthenticatedRequest } from '../api/agents'
import { login as loginRequest, logout as logoutRequest, me, MissingRefreshCsrfError, register } from '../api/auth'
import type { CurrentUser, RegisterRequest } from '../api/contracts'
import { AuthContext } from './authContext'
import type { AuthState } from './types'
import {
  advanceSharedEpoch,
  blockRestoration,
  clearUnconfirmedLogout,
  finalizeLoginSession,
  getSessionEpoch,
  hasUnconfirmedLogout,
  isActiveLogout,
  isRefreshInLockActive,
  isRestorationBlocked,
  logoutMarkersEqual,
  markLogoutUnconfirmed,
  publishSessionNotice,
  readLogoutMarker,
  rotateAccessTokenWithEpoch,
  StaleAuthOperationError,
  subscribeSessionNotices,
  withAuthLock,
} from './session'

let authGeneration = 0
let accessToken: string | null = null
let accessTokenEpoch: number | null = null
let accessIdentity: string | null = null
let restoration: { promise: Promise<{ token: string; user: CurrentUser; epoch: number }>; waiters: Array<() => boolean> } | null = null
let logoutFlight: { generation: number; promise: Promise<boolean> } | null = null
let agentRefresh: { generation: number; identity: string; promise: Promise<{ token: string; epoch: number }> } | null = null

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: 'initializing' })
  const mounted = useRef(true)

  const setAnonymous = useCallback(() => {
    authGeneration += 1
    accessToken = null
    accessTokenEpoch = null
    accessIdentity = null
    if (mounted.current) setState({ status: 'anonymous' })
  }, [])

  const setUnavailable = useCallback(() => {
    authGeneration += 1
    accessToken = null
    accessTokenEpoch = null
    accessIdentity = null
    if (mounted.current) setState({ status: 'unavailable' })
  }, [])

  const restore = useCallback(async () => {
    const current = authGeneration
    const startedEpoch = getSessionEpoch()
    const isCurrent = () => authGeneration === current && !isRestorationBlocked()
    if (isRestorationBlocked()) { setAnonymous(); return }
    if (!restoration) {
      const waiters: Array<() => boolean> = [isCurrent]
      const hasCurrentWaiter = () => !isRestorationBlocked() && waiters.some((check) => check())
      const promise = (async () => {
        const { token, epoch } = await rotateAccessTokenWithEpoch(hasCurrentWaiter)
        if (!hasCurrentWaiter() || getSessionEpoch() !== epoch || hasUnconfirmedLogout()) throw new StaleAuthOperationError()
        const user = await me(token)
        if (!hasCurrentWaiter() || getSessionEpoch() !== epoch || hasUnconfirmedLogout()) throw new StaleAuthOperationError()
        return { token, user, epoch }
      })().finally(() => { restoration = null })
      restoration = { promise, waiters }
    } else {
      restoration.waiters.push(isCurrent)
    }
    try {
      const result = await restoration.promise
      if (isCurrent() && getSessionEpoch() === result.epoch && !hasUnconfirmedLogout()) {
        accessToken = result.token
        accessTokenEpoch = result.epoch
        accessIdentity = result.user.id
        if (mounted.current) setState({ status: 'authenticated', user: result.user })
      }
    } catch (error) {
      if (authGeneration !== current) return
      if (error instanceof StaleAuthOperationError) {
        if (isRestorationBlocked() || getSessionEpoch() !== startedEpoch) setAnonymous()
        return
      }
      if (error instanceof MissingRefreshCsrfError) setAnonymous()
      else if (error instanceof ApiError && error.problem.status === 401) setAnonymous()
      else setUnavailable()
    }
  }, [setAnonymous, setUnavailable])

  useEffect(() => {
    mounted.current = true
    void Promise.resolve().then(restore)
    const unsubscribe = subscribeSessionNotices((notice) => {
      if (notice.type === 'logout-confirmed') {
        clearUnconfirmedLogout(notice.logoutId)
        return
      }
      if (notice.type === 'logout') {
        const applied = markLogoutUnconfirmed(notice.logoutId, notice.epoch)
        // Ignore a delayed notice if a newer shared logout marker is already active.
        if (applied.id !== notice.logoutId) return
        setAnonymous()
        return
      }
      // session-replaced: clear any in-memory session immediately, but do NOT
      // cancel an active queued logout — that logout must acquire the lock,
      // read the latest CSRF cookie, and revoke the rotated server cookie.
      // Likewise, if this tab already holds the exclusive cookie lock with an
      // in-flight refresh, this notice came from an earlier rotation; clear any
      // old in-memory token and let the winning refresh finish its mutation.
      if (isRefreshInLockActive()) {
        accessToken = null
        accessTokenEpoch = null
        accessIdentity = null
        if (mounted.current) setState({ status: 'initializing' })
        return
      }
      blockRestoration(false)
      if (logoutFlight && logoutFlight.generation === authGeneration) return
      setAnonymous()
    })
    return () => {
      mounted.current = false
      unsubscribe()
    }
  }, [restore, setAnonymous])

  const signIn = useCallback(async (email: string, password: string) => {
    const current = ++authGeneration
    accessToken = null
    accessTokenEpoch = null
    accessIdentity = null
    if (mounted.current) setState({ status: 'initializing' })
    const isCurrent = () => authGeneration === current
    const preLoginMarker = readLogoutMarker()
    try {
      const { result, loginEpoch, postLoginMarker } = await withAuthLock(async () => {
        const response = await loginRequest({ email, password })
        // Always reconcile the actual server-side cookie rotation immediately,
        // even if this initiating login caller has been superseded.
        const postMarker = readLogoutMarker()
        const epoch = advanceSharedEpoch()
        publishSessionNotice('session-replaced', { epoch })
        if (!isCurrent() || !logoutMarkersEqual(postMarker, preLoginMarker)) {
          throw new StaleAuthOperationError()
        }
        return { result: response, loginEpoch: epoch, postLoginMarker: postMarker }
      }, isCurrent)

      if (!isCurrent() || getSessionEpoch() !== loginEpoch) {
        throw new StaleAuthOperationError()
      }

      const user = await me(result.access_token)
      if (!isCurrent() || !finalizeLoginSession(loginEpoch, postLoginMarker)) {
        throw new StaleAuthOperationError()
      }

      accessToken = result.access_token
      accessTokenEpoch = loginEpoch
      accessIdentity = user.id
      if (mounted.current) setState({ status: 'authenticated', user })
    } catch (error) {
      if (isCurrent()) {
        accessToken = null
        accessTokenEpoch = null
        accessIdentity = null
        if (isSignInUnavailable(error)) {
          if (mounted.current) setState({ status: 'unavailable' })
        } else {
          if (mounted.current) setState({ status: 'anonymous' })
        }
      }
      throw error
    }
  }, [])

  const signOut = useCallback(async () => {
    if (logoutFlight && logoutFlight.generation === authGeneration) {
      return logoutFlight.promise
    }
    const current = ++authGeneration
    const logoutEpoch = advanceSharedEpoch()
    const marker = markLogoutUnconfirmed(undefined, logoutEpoch)
    accessToken = null
    accessTokenEpoch = null
    accessIdentity = null
    if (mounted.current) setState({ status: 'anonymous' })
    publishSessionNotice('logout', { logoutId: marker.id, epoch: marker.epoch })
    const promise = (async () => {
      try {
        await withAuthLock(async () => {
          await logoutRequest()
          // Always advance the shared boundary after the server actually revoked cookies.
          const confirmedEpoch = advanceSharedEpoch()
          // Confirm and clean up only if this exact logout marker is still the active one.
          if (authGeneration !== current || !isActiveLogout(marker.id)) {
            throw new StaleAuthOperationError()
          }
          clearUnconfirmedLogout(marker.id)
          publishSessionNotice('logout-confirmed', { logoutId: marker.id, epoch: confirmedEpoch })
        }, () => authGeneration === current && isActiveLogout(marker.id))
        return true
      } catch {
        return false
      } finally {
        if (logoutFlight?.generation === current) logoutFlight = null
      }
    })()
    logoutFlight = { generation: current, promise }
    return promise
  }, [])

  const reloadUser = useCallback(async (expectedIdentity?: string) => {
    const current = authGeneration
    const token = accessToken
    const tokenEpoch = accessTokenEpoch
    const isCurrent = () => authGeneration === current && !isRestorationBlocked()
    if (!token || tokenEpoch === null || hasUnconfirmedLogout() || getSessionEpoch() !== tokenEpoch) {
      setAnonymous()
      return
    }
    try {
      const user = await me(token)
      if (authGeneration !== current) return
      if (expectedIdentity !== undefined && user.id !== expectedIdentity) { setAnonymous(); return }
      if (!isCurrent() || hasUnconfirmedLogout() || getSessionEpoch() !== tokenEpoch) {
        setAnonymous()
        return
      }
      if (mounted.current) setState({ status: 'authenticated', user })
    } catch (error) {
      if (authGeneration !== current) return
      if (hasUnconfirmedLogout() || getSessionEpoch() !== tokenEpoch) {
        setAnonymous()
        return
      }
      if (!(error instanceof ApiError) || error.problem.status !== 401) {
        setUnavailable()
        return
      }
      try {
        const refreshed = await rotateAccessTokenWithEpoch(isCurrent, tokenEpoch)
        if (!isCurrent() || hasUnconfirmedLogout() || getSessionEpoch() !== refreshed.epoch) {
          throw new StaleAuthOperationError()
        }
        const user = await me(refreshed.token)
        if (!isCurrent() || hasUnconfirmedLogout() || getSessionEpoch() !== refreshed.epoch) {
          throw new StaleAuthOperationError()
        }
        if (expectedIdentity !== undefined && user.id !== expectedIdentity) throw new StaleAuthOperationError()
        accessToken = refreshed.token
        accessTokenEpoch = refreshed.epoch
        accessIdentity = user.id
        if (mounted.current) setState({ status: 'authenticated', user })
      } catch (refreshError) {
        if (authGeneration !== current) return
        if (refreshError instanceof StaleAuthOperationError) { setAnonymous(); return }
        if (refreshError instanceof ApiError && refreshError.problem.status === 401) setAnonymous()
        else setUnavailable()
      }
    }
  }, [setAnonymous, setUnavailable])

  const generation = authGeneration
  const identity = state.status === 'authenticated' ? state.user.id : null
  const revalidateOwner = useCallback(async () => {
    if (identity === null || generation !== authGeneration || identity !== accessIdentity || !mounted.current) return
    ++authGeneration
    setState({ status: 'initializing' })
    await reloadUser(identity)
  }, [generation, identity, reloadUser])
  const request = useCallback<AuthenticatedRequest>(async (path, options, spec) => {
    let token = accessToken
    let epoch = accessTokenEpoch
    const current = () => authGeneration === generation && identity !== null && !isRestorationBlocked() && !hasUnconfirmedLogout()
    const valid = () => current() && identity === accessIdentity && epoch !== null && getSessionEpoch() === epoch && accessTokenEpoch === epoch
    if (!current() || options.signal?.aborted) throw new StaleAuthOperationError()
    if (agentRefresh?.generation === generation && agentRefresh.identity === identity) {
      const refreshed = await agentRefresh.promise
      token = refreshed.token
      epoch = refreshed.epoch
    }
    if (options.signal?.aborted) throw new StaleAuthOperationError()
    if (!token || !valid()) {
      if (current()) setAnonymous()
      throw new StaleAuthOperationError()
    }
    try {
      const result = await apiRequest(path, options, token, spec)
      if (!valid() || options.signal?.aborted) throw new StaleAuthOperationError()
      return result
    } catch (error) {
      if (!valid() || options.signal?.aborted) throw new StaleAuthOperationError()
      if (!(error instanceof ApiError) || error.problem.status !== 401) throw error
      if ((options.method ?? 'GET').toUpperCase() !== 'GET') { setAnonymous(); throw error }
      if (!agentRefresh || agentRefresh.generation !== generation || agentRefresh.identity !== identity) {
        const promise = (async () => {
          try {
            const refreshed = await rotateAccessTokenWithEpoch(current, epoch!)
            if (!current() || getSessionEpoch() !== refreshed.epoch) throw new StaleAuthOperationError()
            const user = await me(refreshed.token)
            if (!current() || getSessionEpoch() !== refreshed.epoch || user.id !== identity) throw new StaleAuthOperationError()
            accessToken = refreshed.token
            accessTokenEpoch = refreshed.epoch
            accessIdentity = user.id
            if (mounted.current) setState({ status: 'authenticated', user })
            return refreshed
          } catch (refreshError) {
            if (authGeneration === generation) {
              if (refreshError instanceof StaleAuthOperationError || refreshError instanceof MissingRefreshCsrfError || refreshError instanceof ApiError && refreshError.problem.status === 401) setAnonymous()
              else setUnavailable()
            }
            throw refreshError
          }
        })()
        agentRefresh = { generation, identity: identity!, promise }
        if (mounted.current) setState({ status: 'initializing' })
        void promise.finally(() => { if (agentRefresh?.promise === promise) agentRefresh = null }).catch(() => {})
      }
      const refreshed = await agentRefresh.promise
      token = refreshed.token
      epoch = refreshed.epoch
      if (!valid() || options.signal?.aborted) throw new StaleAuthOperationError()
      try {
        const result = await apiRequest(path, options, token, spec)
        if (!valid() || options.signal?.aborted) throw new StaleAuthOperationError()
        return result
      } catch (replayError) {
        if (valid() && replayError instanceof ApiError && replayError.problem.status === 401) setAnonymous()
        throw replayError
      }
    }
  }, [generation, identity, setAnonymous, setUnavailable])

  const value = useMemo(() => ({ state, request, register: (body: RegisterRequest, signal?: AbortSignal) => register(body, signal), signIn, signOut, reloadUser: () => reloadUser(), revalidateOwner }), [state, request, signIn, signOut, reloadUser, revalidateOwner])
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

function isSignInUnavailable(error: unknown) {
  return error instanceof TypeError || (error instanceof ApiError && (error.problem.status >= 500 || error.problem.code === 'invalid_response'))
}
