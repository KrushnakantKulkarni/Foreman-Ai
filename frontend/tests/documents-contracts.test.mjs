import { test } from 'node:test'
import assert from 'node:assert/strict'
import { request } from '../src/api/client.ts'
import { fileProblem, isDocument, listDocuments, getDocument, uploadDocument, embedDocument, deleteDocument } from '../src/api/documents.ts'
import { returnPath } from '../src/auth/returnPath.ts'
const id = '12345678-1234-1234-1234-123456789abc'
const doc = { id, filename: 'readme.MD', content_type: 'text/markdown', size_bytes: 3, chunk_count: 1, status: 'parsed', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }
const file = new File(['abc'], 'readme.MD', { type: 'application/octet-stream' })

test('five document endpoints use authenticated boundary and semantic response validators', async () => {
  const calls = []; const auth = async (...args) => { calls.push(args) }
  await listDocuments(auth); await getDocument(auth, id.toUpperCase()); await uploadDocument(auth, file); await embedDocument(auth, id.toUpperCase()); await deleteDocument(auth, id)
  assert.deepEqual(calls.map(([path, options, spec]) => [path, options.method ?? 'GET', spec.expectedStatus]), [['/documents?limit=20&offset=0', 'GET', 200], [`/documents/${id}`, 'GET', 200], ['/documents', 'POST', 201], [`/documents/${id}/embed`, 'POST', 200], [`/documents/${id}`, 'DELETE', 204]])
  assert.equal(calls[0][2].validate([doc]), true); assert.equal(calls[0][2].validate([{ ...doc, chunk_count: 0 }]), true)
  assert.equal(calls[1][2].validate(doc), true); assert.equal(calls[1][2].validate({ ...doc, id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa' }), false)
  assert.equal(calls[2][2].validate(doc), true)
  for (const changed of [{ filename: 'other.md' }, { size_bytes: 4 }, { content_type: 'text/plain' }, { status: 'ready' }]) assert.equal(calls[2][2].validate({ ...doc, ...changed }), false)
  assert.equal(calls[3][2].validate({ ...doc, status: 'ready' }), true)
  assert.equal(calls[3][2].validate(doc), false); assert.equal(calls[3][2].validate({ ...doc, id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', status: 'ready' }), false)
  assert.equal(calls[3][1].body, undefined); assert.equal(calls[4][1].body, undefined)
  const entries = [...calls[2][1].body.entries()]; assert.equal(entries.length, 1); assert.equal(entries[0][0], 'file'); assert.equal(entries[0][1].name, file.name)
  for (const fn of [() => getDocument(auth, '../auth'), () => listDocuments(auth, 51), () => listDocuments(auth, 20, -1), () => deleteDocument(auth, 'bad')]) assert.throws(fn)
  assert.equal(returnPath(`/workspace/knowledge-base/${id}`), `/workspace/knowledge-base/${id}`)
})

test('native multipart omits Content-Type while JSON requests retain it', async () => {
  const original = globalThis.fetch; const seen = []
  globalThis.fetch = async (url, options) => { seen.push(options); return new Response(null, { status: 204 }) }
  try {
    const body = new FormData(); body.append('file', file)
    await request('/documents', { method: 'POST', body }, 'token', { expectedStatus: 204 })
    await request('/json', { method: 'POST', body: JSON.stringify({ a: 1 }) }, 'token', { expectedStatus: 204 })
    assert.equal(seen[0].headers.has('Content-Type'), false)
    const browserRequest = new Request('http://localhost/api/documents', { method: 'POST', body })
    assert.match(browserRequest.headers.get('Content-Type'), /^multipart\/form-data; boundary=/)
    assert.deepEqual([...((await browserRequest.formData()).keys())], ['file'])
    assert.equal(seen[0].headers.get('Authorization'), 'Bearer token')
    assert.equal(seen[1].headers.get('Content-Type'), 'application/json')
    assert.equal(seen[0].credentials, 'include')
  } finally { globalThis.fetch = original }
})

test('file validation enforces filename, extension and size without MIME reliance', () => {
  assert.equal(fileProblem(file), null)
  for (const name of ['report.PDF', 'notes.txt', 'notes.markdown']) assert.equal(fileProblem({ name, size: 5242880 }), null)
  for (const name of ['CON.txt', 'report.txt.', ' ../bad.txt', 'dir/file.txt', 'a\u0000.txt', 'a.exe', '.pdf', ' x.txt', 'x.txt ', 'x'.repeat(252) + '.txt']) assert.notEqual(fileProblem({ name, size: 1 }), null)
  assert.notEqual(fileProblem({ name: 'a.txt', size: 0 }), null)
  assert.notEqual(fileProblem({ name: 'a.txt', size: 5242881 }), null)
  assert.equal(isDocument({ ...doc, status: 'unrecognized' }), true)
})
