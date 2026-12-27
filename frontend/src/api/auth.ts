import { request, csrfCookie } from './client'
import {
  isCurrentUser,
  isRegisterResponse,
  isTokenResponse,
  type CurrentUser,
  type LoginRequest,
  type RegisterRequest,
  type RegisterResponse,
  type TokenResponse,
} from './contracts'

export class MissingRefreshCsrfError extends Error {
  constructor() { super('Missing CSRF cookie for session refresh'); this.name = 'MissingRefreshCsrfError' }
}

export const register = (body: RegisterRequest, signal?: AbortSignal) =>
  request<RegisterResponse>(
    '/auth/register',
    { method: 'POST', body: JSON.stringify(body), signal },
    undefined,
    { expectedStatus: 201, validate: isRegisterResponse },
  )

export const login = (body: LoginRequest) =>
  request<TokenResponse>(
    '/auth/login',
    { method: 'POST', body: JSON.stringify(body) },
    undefined,
    { expectedStatus: 200, validate: isTokenResponse },
  )

export const me = (token: string, signal?: AbortSignal) =>
  request<CurrentUser>(
    '/auth/me',
    { signal },
    token,
    { expectedStatus: 200, validate: isCurrentUser },
  )

export const refresh = () => {
  const csrf = csrfCookie()
  if (!csrf) return Promise.reject(new MissingRefreshCsrfError())
  return request<TokenResponse>(
    '/auth/refresh',
    { method: 'POST', headers: { 'X-CSRF-Token': csrf } },
    undefined,
    { expectedStatus: 200, validate: isTokenResponse },
  )
}

export const logout = () => {
  const csrf = csrfCookie()
  if (!csrf) return Promise.reject(new Error('Missing CSRF cookie'))
  return request<void>(
    '/auth/logout',
    { method: 'POST', headers: { 'X-CSRF-Token': csrf } },
    undefined,
    { expectedStatus: 204 },
  )
}
