import { isIP } from 'node:net'
import { Buffer } from 'node:buffer'
import { TextDecoder } from 'node:util'
import process from 'node:process'

// Prebuilt Node handler requires shouldAddHelpers:false: read the raw stream,
// never req.body. Hosted overwrite/spoof resistance must be verified in preview.
function header(req, name) {
  const values = []
  for (let i = 0; i < req.rawHeaders.length; i += 2) {
    if (req.rawHeaders[i].toLowerCase() === name) values.push(req.rawHeaders[i + 1])
  }
  return values.length === 1 ? values[0] : undefined
}

function reply(res, status, code, retry) {
  res.statusCode = status
  res.setHeader('Content-Type', 'application/json; charset=utf-8')
  res.setHeader('Cache-Control', 'no-store')
  if (status === 405) res.setHeader('Allow', 'POST')
  if (retry) res.setHeader('Retry-After', retry)
  res.end(JSON.stringify(status === 202 ? { status: 'accepted' } : { code }))
}

async function readBody(stream, maximum) {
  const chunks = []
  let size = 0
  const source = stream.iterator ? stream.iterator({ destroyOnReturn: false }) : stream
  for await (const chunk of source) {
    if (!(chunk instanceof Uint8Array)) throw new Error('Invalid stream')
    size += chunk.byteLength
    if (size > maximum) throw new RangeError('Body too large')
    chunks.push(chunk)
  }
  return new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks, size))
}

function payloadFrom(text) {
  const value = JSON.parse(text)
  if (!value || Array.isArray(value) || typeof value !== 'object'
      || Object.keys(value).some(key => !['name', 'email', 'reason', 'website'].includes(key))
      || ('website' in value && value.website !== '')) throw new Error('Invalid input')
  const result = {}
  for (const [key, maximum] of [['name', 100], ['email', 255], ['reason', 1000]]) {
    if (typeof value[key] !== 'string') throw new Error('Invalid input')
    result[key] = value[key].trim()
    if (!result[key] || [...result[key]].length > maximum) throw new Error('Invalid input')
  }
  // Full email validation and normalization remain authoritative at the backend.
  if (!/^[^\s@]+@[^\s@]+$/u.test(result.email)) throw new Error('Invalid input')
  return result
}

export default async function handler(req, res) {
  if (req.method !== 'POST') return reply(res, 405, 'method_not_allowed')
  const contentType = header(req, 'content-type')
  if (!contentType || contentType.split(';', 1)[0].trim().toLowerCase() !== 'application/json') {
    return reply(res, 415, 'unsupported_media_type')
  }
  // Only Vercel's managed identity is authoritative; no forwarding-header fallbacks.
  const identity = header(req, 'x-vercel-forwarded-for')
  if (!identity || identity.length > 45 || identity.includes('%') || !isIP(identity)) {
    return reply(res, 422, 'invalid_client_identity')
  }
  let payload
  try {
    payload = payloadFrom(await readBody(req, 16384))
  } catch (error) {
    return reply(res, error instanceof RangeError ? 413 : 422, 'invalid_request')
  }
  let upstream
  const secret = process.env.DEMO_REQUEST_PROXY_SECRET
  try {
    const configured = process.env.DEMO_REQUEST_UPSTREAM_URL
    upstream = new URL(configured)
    if (upstream.protocol !== 'https:' || upstream.username || upstream.password
        || upstream.pathname !== '/internal/demo-requests/intake' || upstream.search || upstream.hash
        || configured.includes('?') || configured.includes('#')
        || !secret || !/^[\x21-\x7e]{43,256}$/.test(secret)) throw new Error('Invalid configuration')
  } catch {
    return reply(res, 503, 'intake_unavailable')
  }
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 8000)
  let response
  try {
    const operation = async () => {
      response = await fetch(upstream, {
        method: 'POST', redirect: 'error', signal: controller.signal,
        headers: {
          'Content-Type': 'application/json',
          'X-Foreman-Demo-Relay-Secret': secret,
          'X-Foreman-Demo-Client-IP': identity,
        },
        body: JSON.stringify(payload),
      })
      const text = await readBody(response.body ?? [], 4096)
      if (response.redirected) throw new Error('Unexpected redirect')
      if (response.status === 202) {
        if (response.headers.get('content-type')?.split(';', 1)[0].trim().toLowerCase() !== 'application/json') {
          throw new Error('Unexpected content type')
        }
        const accepted = JSON.parse(text)
        if (!accepted || accepted.status !== 'accepted' || Object.keys(accepted).length !== 1
            || !/^\s*\{\s*"status"\s*:\s*"accepted"\s*\}\s*$/.test(text)) {
          throw new Error('Unexpected response')
        }
        return [202]
      }
      if (response.status === 429) {
        const retry = response.headers.get('retry-after')
        return [429, 'rate_limit_exceeded', /^[1-9]\d{0,4}$/.test(retry ?? '') && Number(retry) <= 86400 ? retry : undefined]
      }
      if ([400, 422, 413, 415].includes(response.status)) return [response.status, 'invalid_request']
      return [503, 'intake_unavailable']
    }
    // Also bounds response consumption if the peer stalls after sending headers.
    const deadline = new Promise((_, reject) => {
      controller.signal.addEventListener('abort', () => reject(new Error('Upstream timeout')), { once: true })
    })
    const result = await Promise.race([operation(), deadline])
    return reply(res, ...result)
  } catch {
    controller.abort()
    return reply(res, 503, 'intake_unavailable')
  } finally {
    clearTimeout(timeout)
    if (controller.signal.aborted && response?.body) void response.body.cancel().catch(() => {})
  }
}
