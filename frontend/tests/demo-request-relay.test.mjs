import { test, beforeEach, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { Readable } from 'node:stream'
import handler from '../api/demo-request.mjs'

const payload = { name: ' Applicant ', email: ' applicant@example.com ', reason: ' Evaluate ' }
const secret = 'synthetic-relay-test-only-' + 'a'.repeat(40)
const destination = 'https://backend.example.test/internal/demo-requests/intake'
let calls
let upstream
let savedFetch
let savedConfig

beforeEach(() => {
  savedFetch = globalThis.fetch
  savedConfig = [process.env.DEMO_REQUEST_UPSTREAM_URL, process.env.DEMO_REQUEST_PROXY_SECRET]
  process.env.DEMO_REQUEST_UPSTREAM_URL = destination
  process.env.DEMO_REQUEST_PROXY_SECRET = secret
  calls = []
  upstream = () => new Response('{"status":"accepted"}', { status: 202, headers: { 'content-type': 'application/json' } })
  globalThis.fetch = async (...args) => { calls.push(args); return upstream(...args) }
})
afterEach(() => {
  globalThis.fetch = savedFetch
  for (const [index, name] of ['DEMO_REQUEST_UPSTREAM_URL', 'DEMO_REQUEST_PROXY_SECRET'].entries()) {
    if (savedConfig[index] === undefined) delete process.env[name]
    else process.env[name] = savedConfig[index]
  }
})

async function invoke({ method = 'POST', body = JSON.stringify(payload), chunks, headers = [], base = true } = {}) {
  const req = Readable.from(chunks ?? [Buffer.from(body)])
  req.method = method
  req.rawHeaders = [...(base ? ['content-type', 'application/json', 'x-vercel-forwarded-for', '192.0.2.1'] : []), ...headers]
  Object.defineProperty(req, 'body', { get() { throw new Error('Eager body access') } })
  const res = { headers: {}, setHeader(key, value) { this.headers[key.toLowerCase()] = value }, end(value) { this.text = value } }
  await handler(req, res)
  assert.equal(res.headers['cache-control'], 'no-store')
  assert.match(res.headers['content-type'], /application\/json/)
  for (const sensitive of [secret, destination, 'applicant@example.com', 'Evaluate']) assert.ok(!res.text.includes(sensitive))
  req.destroy()
  return { status: res.statusCode, json: JSON.parse(res.text), headers: res.headers }
}

for (const method of ['GET', 'HEAD', 'OPTIONS', 'PUT', 'DELETE']) test(`rejects ${method}`, async () => {
  const result = await invoke({ method })
  assert.equal(result.status, 405)
  assert.equal(result.headers.allow, 'POST')
  assert.equal(calls.length, 0)
})

for (const content of ['', 'text/plain', 'application/problem+json']) test(`content type ${content}`, async () => {
  assert.equal((await invoke({ base: false, headers: ['content-type', content, 'x-vercel-forwarded-for', '192.0.2.1'] })).status, 415)
  assert.equal(calls.length, 0)
})

for (const body of ['{', 'null', '[]', '{}', '"string"', Buffer.from([255])]) test(`invalid JSON ${String(body)}`, async () => {
  assert.equal((await invoke({ body })).status, 422)
  assert.equal(calls.length, 0)
})

for (const changes of [
  { name: null }, { email: 42 }, { reason: [] }, { name: ' ' }, { reason: '' },
  { email: 'bad' }, { email: 'a@@b' }, { name: 'x'.repeat(101) }, { reason: 'x'.repeat(1001) },
  { email: 'x'.repeat(256) + '@example.com' }, { extra: true }, { website: 'bot' },
  { website: ' ' }, { website: null }, { website: false },
]) test(`invalid fields ${JSON.stringify(Object.keys(changes))} ${JSON.stringify(changes).length}`, async () => {
  assert.equal((await invoke({ body: JSON.stringify({ ...payload, ...changes }) })).status, 422)
  assert.equal(calls.length, 0)
})

test('only validated fields and server-generated headers reach fixed upstream', async () => {
  const result = await invoke({ headers: ['authorization', 'Bearer attacker', 'cookie', 'session=attacker',
    'x-foreman-demo-relay-secret', 'attacker', 'x-foreman-demo-client-ip', '203.0.113.1', 'x-forwarded-for', '203.0.113.2'],
    body: JSON.stringify({ ...payload, website: '' }) })
  assert.equal(result.status, 202)
  assert.deepEqual(result.json, { status: 'accepted' })
  assert.equal(calls.length, 1)
  const [url, options] = calls[0]
  assert.equal(String(url), destination)
  assert.equal(options.method, 'POST')
  assert.equal(options.redirect, 'error')
  assert.deepEqual(options.headers, { 'Content-Type': 'application/json', 'X-Foreman-Demo-Relay-Secret': secret, 'X-Foreman-Demo-Client-IP': '192.0.2.1' })
  assert.deepEqual(JSON.parse(options.body), { name: 'Applicant', email: 'applicant@example.com', reason: 'Evaluate' })
})

test('Unicode preserved and counted as code points', async () => {
  const name = '😀'.repeat(100)
  assert.equal((await invoke({ body: JSON.stringify({ name, email: '用户@例子.公司', reason: '日本語' }) })).status, 202)
  assert.equal(JSON.parse(calls[0][1].body).name, name)
})

for (const identity of ['', 'bad', '192.0.2.1,192.0.2.2', 'fe80::1%eth0', ' 192.0.2.1', '[::1]']) test(`identity ${identity}`, async () => {
  assert.equal((await invoke({ base: false, headers: ['content-type', 'application/json', 'x-vercel-forwarded-for', identity] })).status, 422)
  assert.equal(calls.length, 0)
})
test('missing identity has no forwarding-header fallback', async () => {
  assert.equal((await invoke({ base: false, headers: ['content-type', 'application/json', 'x-forwarded-for', '192.0.2.1', 'x-foreman-demo-client-ip', '192.0.2.1'] })).status, 422)
  assert.equal(calls.length, 0)
})
test('duplicate managed identity rejected', async () => {
  assert.equal((await invoke({ headers: ['X-Vercel-Forwarded-For', '192.0.2.1'] })).status, 422)
  assert.equal(calls.length, 0)
})
test('IPv6 and mapped IPv6 forwarded for backend normalization', async () => {
  for (const identity of ['2001:db8::1', '::ffff:192.0.2.1']) {
    assert.equal((await invoke({ base: false, headers: ['content-type', 'application/json; charset=utf-8', 'x-vercel-forwarded-for', identity] })).status, 202)
    assert.equal(calls.at(-1)[1].headers['X-Foreman-Demo-Client-IP'], identity)
  }
})

for (const size of [16384, 16385]) for (const declared of [undefined, '1']) test(`stream ${size}, declared ${declared}`, async () => {
  const raw = Buffer.from(JSON.stringify(payload))
  const body = Buffer.concat([raw, Buffer.alloc(size - raw.length, 32)])
  const chunks = Array.from({ length: Math.ceil(size / 1024) }, (_, i) => body.subarray(i * 1024, (i + 1) * 1024))
  assert.equal((await invoke({ chunks, headers: declared ? ['content-length', declared] : [] })).status, size === 16384 ? 202 : 413)
  assert.equal(calls.length, size === 16384 ? 1 : 0)
})

for (const url of [undefined, 'http://backend.example.test/internal/demo-requests/intake',
  'https://user:pass@backend.example.test/internal/demo-requests/intake', 'https://backend.example.test/wrong',
  destination + '?x=1', destination + '#fragment', destination + '?', destination + '/']) test(`configuration URL ${url}`, async () => {
  if (url === undefined) delete process.env.DEMO_REQUEST_UPSTREAM_URL
  else process.env.DEMO_REQUEST_UPSTREAM_URL = url
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 0)
})
for (const value of [undefined, '', 'x'.repeat(42), 'x'.repeat(257), 'x'.repeat(43) + '\n', 'é'.repeat(50)]) test(`secret configuration ${value?.length}`, async () => {
  if (value === undefined) delete process.env.DEMO_REQUEST_PROXY_SECRET
  else process.env.DEMO_REQUEST_PROXY_SECRET = value
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 0)
})

for (const status of [200, 201, 204, 301, 302, 307, 401, 403, 404, 500, 503]) test(`upstream status ${status}`, async () => {
  upstream = () => new Response(status === 204 ? null : '{"private":"data"}', { status })
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 1)
})
for (const status of [400, 422, 413, 415]) test(`public upstream error ${status}`, async () => {
  upstream = () => new Response('private', { status })
  assert.equal((await invoke()).status, status)
  assert.equal(calls.length, 1)
})
for (const body of ['{', 'null', '{"status":"wrong"}', '{"status":"accepted","error":true}',
  '{"status":"denied","status":"accepted"}', 'x'.repeat(4097), '[]']) test(`bad success body ${body.length}`, async () => {
  upstream = () => new Response(body, { status: 202, headers: { 'content-type': 'application/json' } })
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 1)
})
for (const retry of ['1', '86400', '0', '-1', '86401', 'garbage', '1.5']) test(`Retry-After ${retry}`, async () => {
  upstream = () => new Response('private', { status: 429, headers: { 'retry-after': retry, 'x-private': 'hidden' } })
  const result = await invoke()
  assert.equal(result.status, 429)
  assert.equal(result.headers['retry-after'], ['1', '86400'].includes(retry) ? retry : undefined)
  assert.equal(result.headers['x-private'], undefined)
})
test('network ambiguity never retries', async () => {
  upstream = () => { throw new Error(secret + destination) }
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 1)
})
test('eight-second deadline includes stalled response consumption', async t => {
  const original = globalThis.setTimeout
  t.mock.method(globalThis, 'setTimeout', (callback, milliseconds) => {
    assert.equal(milliseconds, 8000)
    return original(callback, 10)
  })
  upstream = () => new Response(new ReadableStream({ start(controller) { controller.enqueue(new TextEncoder().encode('{')) } }), { status: 202 })
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 1)
  assert.equal(calls[0][1].signal.aborted, true)
})

test('deadline also bounds a stalled fetch', async t => {
  const original = globalThis.setTimeout
  t.mock.method(globalThis, 'setTimeout', (callback, milliseconds) => {
    assert.equal(milliseconds, 8000)
    return original(callback, 10)
  })
  upstream = () => new Promise(() => {})
  assert.equal((await invoke()).status, 503)
  assert.equal(calls.length, 1)
})

test('invalid UTF-8 upstream success rejected', async () => {
  upstream = () => new Response(new Uint8Array([255]), { status: 202, headers: { 'content-type': 'application/json' } })
  assert.equal((await invoke()).status, 503)
})

test('wrong upstream success media type rejected', async () => {
  upstream = () => new Response('{"status":"accepted"}', { status: 202, headers: { 'content-type': 'text/plain' } })
  assert.equal((await invoke()).status, 503)
})

test('duplicate content type rejected', async () => {
  assert.equal((await invoke({ headers: ['content-type', 'application/json'] })).status, 415)
  assert.equal(calls.length, 0)
})
