import { ApiError } from './errors'

const API = '/api'
const JSON_CONTENT_TYPE = /^application\/json(?:\s*;|$)/i

export type ResponseSpec<T> = {
  expectedStatus: number
  validate?: (value: unknown) => value is T
}

function parseRetryAfter(header: string | null): number | undefined {
  if (!header) return undefined
  const trimmed = header.trim()
  if (!trimmed) return undefined
  const numeric = Number(trimmed)
  if (Number.isFinite(numeric)) return numeric > 0 ? Math.ceil(numeric) : undefined
  const dateMs = Date.parse(trimmed)
  if (!Number.isFinite(dateMs)) return undefined
  const seconds = Math.ceil((dateMs - Date.now()) / 1000)
  return seconds > 0 ? seconds : undefined
}

function invalidResponse(status: number, requestId?: string): ApiError {
  return new ApiError({
    status,
    code: 'invalid_response',
    requestId,
    message: 'The service returned an unexpected response.',
  })
}

export function csrfCookie(): string | null {
  const entry = document.cookie
    .split(';')
    .map((item) => item.trim())
    .find((item) => item.startsWith('csrf_token='))
  if (!entry) return null
  try {
    const value = decodeURIComponent(entry.slice('csrf_token='.length))
    return value || null
  } catch {
    return null
  }
}

export async function request<T>(
  path: string,
  options: RequestInit = {},
  token?: string,
  spec?: ResponseSpec<T>,
): Promise<T> {
  const headers = new Headers(options.headers)
  if (options.body && !(typeof FormData !== 'undefined' && options.body instanceof FormData) && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const response = await fetch(`${API}${path}`, { ...options, headers, credentials: 'include' })
  const requestId = response.headers.get('X-Request-ID') || undefined
  const retryAfter = parseRetryAfter(response.headers.get('Retry-After'))

  if (!response.ok) {
    let data: unknown
    if (response.status !== 204) {
      try { data = await response.json() } catch { data = undefined }
    }
    const value = data && typeof data === 'object' && !Array.isArray(data) ? data as Record<string, unknown> : {}
    const detail = value.detail && typeof value.detail === 'object' && !Array.isArray(value.detail) ? value.detail as Record<string, unknown> : {}
    const rawCode = typeof detail.code === 'string' && detail.code ? detail.code : (typeof value.code === 'string' && value.code ? value.code : undefined)
    const rawRequestId = typeof value.request_id === 'string' && value.request_id ? value.request_id : requestId
    throw new ApiError({
      status: response.status,
      code: rawCode,
      requestId: rawRequestId,
      errors: value.errors ?? detail.errors ?? (Array.isArray(value.detail) ? value.detail : undefined),
      retryAfter,
      message: 'Request failed',
    })
  }

  if (spec && response.status !== spec.expectedStatus) {
    throw invalidResponse(response.status, requestId)
  }

  if (response.status === 204) {
    return undefined as T
  }

  const contentType = (response.headers.get('Content-Type') ?? '').trim()
  if (spec?.validate && !JSON_CONTENT_TYPE.test(contentType)) {
    throw invalidResponse(response.status, requestId)
  }

  let data: unknown
  try { data = await response.json() } catch { throw invalidResponse(response.status, requestId) }

  if (spec?.validate && !spec.validate(data)) {
    throw invalidResponse(response.status, requestId)
  }
  return data as T
}
