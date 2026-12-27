import { useCallback, useEffect, useRef, useState } from 'react'
import { publicRetryScope, readRetryUntil, subscribeRetry, writeRetryUntil } from '../../auth/mutationGuard'

export function useRetryCooldown(scope?: string) {
  const scopeKey = scope ? publicRetryScope(scope) : null
  const initialUntil = readRetryUntil(scopeKey)
  const retryUntilRef = useRef(initialUntil)
  const [retrySeconds, setRetrySeconds] = useState(() => (
    initialUntil > Date.now() ? Math.max(1, Math.ceil((initialUntil - Date.now()) / 1000)) : 0
  ))

  const syncFromStorage = useCallback(() => {
    const until = Math.max(retryUntilRef.current, readRetryUntil(scopeKey))
    retryUntilRef.current = until > Date.now() ? until : 0
    setRetrySeconds(retryUntilRef.current > Date.now() ? Math.max(1, Math.ceil((retryUntilRef.current - Date.now()) / 1000)) : 0)
  }, [scopeKey])

  useEffect(() => {
    if (!scopeKey) return
    return subscribeRetry(syncFromStorage)
  }, [scopeKey, syncFromStorage])

  const start = useCallback((seconds: number) => {
    if (!Number.isFinite(seconds) || seconds <= 0) return
    const until = writeRetryUntil(scopeKey, seconds)
    retryUntilRef.current = Math.max(retryUntilRef.current, until)
    setRetrySeconds(Math.max(1, Math.ceil((retryUntilRef.current - Date.now()) / 1000)))
  }, [scopeKey])

  const isCoolingDown = useCallback(() => {
    const until = Math.max(retryUntilRef.current, readRetryUntil(scopeKey))
    return Date.now() < until
  }, [scopeKey])

  useEffect(() => {
    if (retrySeconds <= 0) return
    const timer = window.setTimeout(() => {
      const until = Math.max(retryUntilRef.current, readRetryUntil(scopeKey))
      const remaining = Math.max(0, Math.ceil((until - Date.now()) / 1000))
      if (remaining === 0) retryUntilRef.current = 0
      setRetrySeconds(remaining)
    }, 1000)
    return () => window.clearTimeout(timer)
  }, [retrySeconds, scopeKey])

  return { retrySeconds, start, isCoolingDown }
}
