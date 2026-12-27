import './ts-loader.mjs'
import assert from 'node:assert/strict'
import { afterEach, beforeEach, describe, it } from 'node:test'

const originalFetch = globalThis.fetch
const originalDocument = globalThis.document

let cookieValue = ''

beforeEach(() => {
  cookieValue = 'csrf_token=test-csrf-value'
  Object.defineProperty(globalThis, 'document', {
    configurable: true,
    value: {
      get cookie() { return cookieValue },
      set cookie(value) { cookieValue = value },
    },
  })
})

afterEach(() => {
  globalThis.fetch = originalFetch
  if (originalDocument === undefined) {
    delete globalThis.document
  } else {
    Object.defineProperty(globalThis, 'document', { configurable: true, value: originalDocument })
  }
})

const authApi = await import('../src/api/auth.ts')
const demoApi = await import('../src/api/demo.ts')
const clientApi = await import('../src/api/client.ts')
const errorsApi = await import('../src/api/errors.ts')

function jsonResponse(body, { status = 200, headers = {} } = {}) {
  return new Response(typeof body === 'string' ? body : JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  })
}

function assertInvalidResponse(error, leakedSecret) {
  assert.ok(error instanceof errorsApi.ApiError, 'expected ApiError')
  assert.equal(error.problem.code, 'invalid_response')
  assert.equal(errorsApi.safeMessage(error), 'The service returned an unexpected response. Try again later.')
  if (leakedSecret) {
    assert.ok(!error.message.includes(leakedSecret), 'error message leaked secret')
    assert.ok(!JSON.stringify(error.problem).includes(leakedSecret), 'error problem leaked secret')
  }
}

describe('REV025-05 HTTP status and runtime shape validation', () => {
  it('accepts valid responses at exact expected HTTP statuses', async () => {
    const validToken = { access_token: 'tok.abc.123', token_type: 'bearer', expires_in: 900 }
    const validUser = {
      id: '11111111-1111-1111-1111-111111111111',
      email: 'operator@example.com',
      is_owner: false,
      is_demo: true,
      demo_expires_at: '2026-12-28T00:00:00Z',
      can_invoke: true,
    }

    globalThis.fetch = async (url) => {
      if (url === '/api/auth/register') return jsonResponse({ id: 'u-1', email: 'a@example.com' }, { status: 201 })
      if (url === '/api/auth/login') return jsonResponse(validToken, { status: 200, headers: { 'Content-Type': 'application/json; charset=utf-8' } })
      if (url === '/api/auth/refresh') return jsonResponse(validToken, { status: 200 })
      if (url === '/api/auth/me') return jsonResponse(validUser, { status: 200 })
      if (url === '/api/demo-requests') return jsonResponse({ status: 'accepted' }, { status: 202 })
      if (url === '/api/auth/logout') return new Response(null, { status: 204 })
      throw new Error(`unexpected url ${url}`)
    }

    const reg = await authApi.register({ email: 'a@example.com', password: 'correct-horse-battery' })
    assert.deepEqual(reg, { id: 'u-1', email: 'a@example.com' })

    const loginRes = await authApi.login({ email: 'a@example.com', password: 'pw' })
    assert.deepEqual(loginRes, validToken)

    const refreshRes = await authApi.refresh()
    assert.deepEqual(refreshRes, validToken)

    const meRes = await authApi.me(loginRes.access_token)
    assert.deepEqual(meRes, validUser)

    const demoRes = await demoApi.submitDemoRequest({ name: 'Op', email: 'a@example.com', reason: 'Eval' })
    assert.deepEqual(demoRes, { status: 'accepted' })

    const logoutRes = await authApi.logout()
    assert.equal(logoutRes, undefined)
  })

  it('rejects wrong HTTP success statuses for every auth/demo endpoint', async () => {
    const cases = [
      {
        name: 'register 200 instead of 201',
        run: () => authApi.register({ email: 'a@example.com', password: 'correct-horse-battery' }),
        respond: () => jsonResponse({ id: 'u-1', email: 'a@example.com' }, { status: 200 }),
      },
      {
        name: 'login 201 instead of 200',
        run: () => authApi.login({ email: 'a@example.com', password: 'pw' }),
        respond: () => jsonResponse({ access_token: 'secret-tok', token_type: 'bearer', expires_in: 900 }, { status: 201 }),
        secret: 'secret-tok',
      },
      {
        name: 'login 204 instead of 200',
        run: () => authApi.login({ email: 'a@example.com', password: 'pw' }),
        respond: () => new Response(null, { status: 204 }),
      },
      {
        name: 'refresh 202 instead of 200',
        run: () => authApi.refresh(),
        respond: () => jsonResponse({ access_token: 'secret-ref', token_type: 'bearer', expires_in: 900 }, { status: 202 }),
        secret: 'secret-ref',
      },
      {
        name: 'me 204 instead of 200',
        run: () => authApi.me('tok'),
        respond: () => new Response(null, { status: 204 }),
      },
      {
        name: 'demo 200 instead of 202',
        run: () => demoApi.submitDemoRequest({ name: 'Op', email: 'a@example.com', reason: 'Eval' }),
        respond: () => jsonResponse({ status: 'accepted' }, { status: 200 }),
      },
      {
        name: 'logout 200 instead of 204',
        run: () => authApi.logout(),
        respond: () => jsonResponse({ ok: true }, { status: 200 }),
      },
    ]

    for (const tc of cases) {
      globalThis.fetch = async () => tc.respond()
      await assert.rejects(tc.run, (error) => {
        assertInvalidResponse(error, tc.secret)
        return true
      }, tc.name)
    }
  })

  it('rejects malformed JSON bodies, wrong Content-Type, and invalid shapes without leaking secrets', async () => {
    const cases = [
      {
        name: 'html content type on login',
        run: () => authApi.login({ email: 'a@example.com', password: 'pw' }),
        respond: () => new Response('<html>secret-html-body</html>', { status: 200, headers: { 'Content-Type': 'text/html' } }),
        secret: 'secret-html-body',
      },
      {
        name: 'unparseable json on refresh',
        run: () => authApi.refresh(),
        respond: () => new Response('{secret-broken', { status: 200, headers: { 'Content-Type': 'application/json' } }),
        secret: 'secret-broken',
      },
      {
        name: 'login wrong token_type',
        run: () => authApi.login({ email: 'a@example.com', password: 'pw' }),
        respond: () => jsonResponse({ access_token: 'secret-jwt-1', token_type: 'basic', expires_in: 900 }),
        secret: 'secret-jwt-1',
      },
      {
        name: 'login non-positive expires_in',
        run: () => authApi.login({ email: 'a@example.com', password: 'pw' }),
        respond: () => jsonResponse({ access_token: 'secret-jwt-2', token_type: 'bearer', expires_in: 0 }),
        secret: 'secret-jwt-2',
      },
      {
        name: 'login whitespace in access_token',
        run: () => authApi.login({ email: 'a@example.com', password: 'pw' }),
        respond: () => jsonResponse({ access_token: 'secret bad', token_type: 'bearer', expires_in: 900 }),
        secret: 'secret bad',
      },
      {
        name: 'register missing email',
        run: () => authApi.register({ email: 'a@example.com', password: 'correct-horse-battery' }),
        respond: () => jsonResponse({ id: 'u-1', email: 'not-an-email' }, { status: 201 }),
      },
      {
        name: 'me invalid demo_expires_at',
        run: () => authApi.me('tok'),
        respond: () => jsonResponse({
          id: 'u-1',
          email: 'a@example.com',
          is_owner: false,
          is_demo: true,
          demo_expires_at: 'not-a-date',
          can_invoke: true,
        }),
      },
      {
        name: 'me non-boolean can_invoke',
        run: () => authApi.me('tok'),
        respond: () => jsonResponse({
          id: 'u-1',
          email: 'a@example.com',
          is_owner: false,
          is_demo: false,
          demo_expires_at: null,
          can_invoke: 'yes',
        }),
      },
      {
        name: 'demo wrong status string',
        run: () => demoApi.submitDemoRequest({ name: 'Op', email: 'a@example.com', reason: 'Eval' }),
        respond: () => jsonResponse({ status: 'approved' }, { status: 202 }),
      },
      {
        name: 'array payload on register',
        run: () => authApi.register({ email: 'a@example.com', password: 'correct-horse-battery' }),
        respond: () => jsonResponse(['secret-arr'], { status: 201 }),
        secret: 'secret-arr',
      },
    ]

    for (const tc of cases) {
      globalThis.fetch = async () => tc.respond()
      await assert.rejects(tc.run, (error) => {
        assertInvalidResponse(error, tc.secret)
        return true
      }, tc.name)
    }
  })

  it('parses Retry-After seconds and HTTP-date safely and ignores non-positive values', async () => {
    const future = new Date(Date.now() + 15_000).toUTCString()

    globalThis.fetch = async () => jsonResponse({ detail: { code: 'account_locked' } }, { status: 401, headers: { 'Retry-After': '12.2' } })
    await assert.rejects(() => authApi.login({ email: 'a@example.com', password: 'pw' }), (error) => {
      assert.equal(error.problem.retryAfter, 13)
      return true
    })

    globalThis.fetch = async () => jsonResponse({ detail: { code: 'rate_limited' } }, { status: 429, headers: { 'Retry-After': future } })
    await assert.rejects(() => authApi.register({ email: 'a@example.com', password: 'correct-horse-battery' }), (error) => {
      assert.ok(typeof error.problem.retryAfter === 'number' && error.problem.retryAfter >= 10 && error.problem.retryAfter <= 20)
      return true
    })

    globalThis.fetch = async () => jsonResponse({ detail: { code: 'rate_limited' } }, { status: 429, headers: { 'Retry-After': '-5' } })
    await assert.rejects(() => demoApi.submitDemoRequest({ name: 'A', email: 'a@example.com', reason: 'B' }), (error) => {
      assert.equal(error.problem.retryAfter, undefined)
      return true
    })
  })

  it('handles malformed CSRF cookie safely without throwing URIError', () => {
    cookieValue = 'other=1;csrf_token=%E0%A4%A'
    assert.equal(clientApi.csrfCookie(), null)
    cookieValue = 'other=1; csrf_token=abc%3D123'
    assert.equal(clientApi.csrfCookie(), 'abc=123')
  })

  it('maps StaleAuthOperationError to a safe non-network message', () => {
    const err = new Error('internal')
    err.name = 'StaleAuthOperationError'
    assert.equal(errorsApi.safeMessage(err), 'This authentication request was superseded. Try again if needed.')
  })
})
