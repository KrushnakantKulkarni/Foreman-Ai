import { useCallback, useEffect, useRef, useState } from 'react'

export function useRetryCooldown() {
  const retryUntilRef = useRef(0)
  const [retrySeconds, setRetrySeconds] = useState(0)

  const start = useCallback((seconds: number) => {
    if (!Number.isFinite(seconds) || seconds <= 0) return
    const until = Date.now() + Math.ceil(seconds) * 1000
    retryUntilRef.current = Math.max(retryUntilRef.current, until)
    setRetrySeconds(Math.max(1, Math.ceil((retryUntilRef.current - Date.now()) / 1000)))
  }, [])

  const isCoolingDown = useCallback(() => Date.now() < retryUntilRef.current, [])

  useEffect(() => {
    if (retrySeconds <= 0) return
    const timer = window.setTimeout(() => {
      const remaining = Math.max(0, Math.ceil((retryUntilRef.current - Date.now()) / 1000))
      if (remaining === 0) retryUntilRef.current = 0
      setRetrySeconds(remaining)
    }, 1000)
    return () => window.clearTimeout(timer)
  }, [retrySeconds])

  return { retrySeconds, start, isCoolingDown }
}
