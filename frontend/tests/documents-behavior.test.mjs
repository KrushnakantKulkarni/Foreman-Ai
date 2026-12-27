import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import * as docs from '../src/api/documents.ts'
import { isAgentId, normalizeId } from '../src/api/contracts.ts'
import { ApiError, safeMessage } from '../src/api/errors.ts'
const id = '12345678-1234-1234-1234-123456789abc'
const doc = { id, filename: 'file.txt', content_type: 'text/plain', size_bytes: 3, chunk_count: 1, status: 'parsed', created_at: '2026-01-01', updated_at: '2026-01-01' }
const tick = () => new Promise(resolve => setTimeout(resolve, 0))
function find(node, predicate) { if (!node || typeof node !== 'object') return; if (Array.isArray(node)) { for (const child of node) { const found = find(child, predicate); if (found) return found } return } if (predicate(node)) return node; return find(node.props?.children, predicate) }
function harness({ page = 'detail', initial = doc, permission = true, overrides = {}, marker = 'ready', retryUntil = 0, userOverride = {}, routeState = {}, sessionEpoch = 7, operationStates = {} } = {}) {
  const slots = []; let cursor = 0; let effects = []; let cleanups = []; let activeDoc = initial; let state = { status: 'authenticated', user: { id, can_invoke: permission, is_owner: permission, is_demo: false, demo_expires_at: null, ...userOverride } }; let now = Date.now(); const timers = []
  class ClockDate extends Date { static now() { return now } }
  const react = { useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] }, useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } }, useEffect(effect) { effects.push(effect) }, useCallback(fn) { return fn } }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  let embeds = 0; let deletes = 0; let uploads = 0; let reads = 0; let navigations = 0
  const methods = { ...docs, listDocuments: async () => [], getDocument: async () => { reads++; return activeDoc }, embedDocument: async () => { embeds++ }, deleteDocument: async () => { deletes++ }, uploadDocument: async () => { uploads++; return doc }, ...overrides }
  const guard = { OperationGuardError: class extends Error {}, documentMutationState: (identity, operation) => operationStates[operation] ?? marker, subscribeOperations: () => () => {}, documentRetryScope: () => 'retry', readDocumentRetryUntil: () => retryUntil, writeRetryUntil: () => 1, subscribeRetry: () => () => {}, guardDocumentMutation: async (identity, kind, target, action) => action(() => {}) }
  const imports = { react, 'react/jsx-runtime': jsx, 'react-router-dom': { Link: 'a', useNavigate: () => () => { navigations++ }, useLocation: () => ({ state: routeState }), useParams: () => ({ documentId: id }) }, '../api/documents': methods, '../api/contracts': { isAgentId, normalizeId }, '../api/errors': { ApiError, safeMessage }, '../auth/mutationGuard': guard, '../auth/session': { getSessionEpoch: () => sessionEpoch }, '../auth/useAuth': { useAuth: () => ({ state, request: () => {}, reloadUser: async () => {} }) }, './Knowledge.css': {} }
  const source = readFileSync(new URL('../src/pages/Knowledge.tsx', import.meta.url), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(code, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, console, Date: ClockDate, Promise, AbortController, window: { setInterval: () => 1, clearInterval: () => {}, setTimeout: fn => { timers.push(fn); return timers.length }, clearTimeout: () => {} } })
  const render = () => { cursor = 0; effects = []; return page === 'detail' ? exports.KnowledgeDetail() : exports.KnowledgeList() }
  return { render, advance: ms => { now += ms; timers.splice(0).forEach(fn => fn()) }, start: async () => { render(); cleanups = effects.map(fn => fn()).filter(x => typeof x === 'function'); await tick(); await tick() }, unmount: () => cleanups.forEach(fn => fn()), setDoc: value => { activeDoc = value }, setState: value => { state = value }, counts: () => ({ embeds, deletes, uploads, reads, navigations }) }
}
const button = (tree, label) => find(tree, n => n.type === 'button' && n.props?.children === label)

test('processing, unknown and missing permission disable document mutations', async () => {
  for (const status of ['processing', 'unknown']) {
    const h = harness({ initial: { ...doc, status } }); await h.start(); const tree = h.render()
    assert.equal(button(tree, 'Generate embeddings'), undefined)
    assert.equal(button(tree, 'Delete document').props.disabled, true)
  }
  const h = harness({ permission: false }); await h.start(); const tree = h.render()
  assert.equal(button(tree, 'Generate embeddings').props.disabled, true)
  assert.equal(button(tree, 'Delete document').props.disabled, true)
})

test('explicit embedding suppresses duplicates and checks current state before dispatch', async () => {
  let calls = 0; let release
  const pending = new Promise(resolve => { release = resolve })
  const h = harness({ overrides: { embedDocument: () => { calls++; return pending } } }); await h.start(); const click = button(h.render(), 'Generate embeddings').props.onClick
  click(); click(); await tick(); assert.equal(calls, 1); release({ ...doc, status: 'ready' }); await tick()
  const stale = harness(); await stale.start(); const staleClick = button(stale.render(), 'Generate embeddings').props.onClick; stale.setDoc({ ...doc, status: 'processing' }); staleClick(); await tick(); assert.equal(stale.counts().embeds, 0)
})

test('upload selection rejects invalid files and suppresses duplicate submissions', async () => {
  let calls = 0; let release
  const pending = new Promise(resolve => { release = resolve })
  const h = harness({ page: 'list', overrides: { uploadDocument: () => { calls++; return pending } } }); await h.start(); let tree = h.render()
  find(tree, n => n.props?.id === 'knowledge-file').props.onChange({ target: { files: [new File(['x'], 'bad.exe')] } }); tree = h.render()
  assert.ok(find(tree, n => n.props?.id === 'file-error')); assert.equal(button(tree, 'Upload document').props.disabled, true)
  find(tree, n => n.props?.id === 'knowledge-file').props.onChange({ target: { files: [new File(['abc'], 'file.txt')] } }); tree = h.render()
  const submit = find(tree, n => n.type === 'form').props.onSubmit; submit({ preventDefault() {} }); submit({ preventDefault() {} }); assert.equal(calls, 1); release(doc); await tick(); assert.equal(h.counts().navigations, 1)
})

test('unresolved guard blocks embed and delete even for ready state', async () => {
  const h = harness({ initial: { ...doc, status: 'ready' }, marker: 'blocked' }); await h.start()
  assert.equal(button(h.render(), 'Delete document').props.disabled, true)
  assert.ok(find(h.render(), n => n.type?.name === 'ProtectionNotice' && n.props.status === 'blocked'))
})

test('late metadata after route unmount is not rendered', async () => {
  let release; const pending = new Promise(resolve => { release = resolve })
  const h = harness({ overrides: { getDocument: () => pending } }); await h.start(); h.unmount(); release(doc); await tick()
  assert.equal(find(h.render(), n => n.props?.children === 'file.txt'), undefined)
})


test('list distinguishes empty and failed reads and blocks ordinary-user upload', async () => {
  const empty = harness({ page: 'list', permission: false }); await empty.start(); let tree = empty.render()
  assert.ok(find(tree, n => n.props?.children === 'No documents on this page.'))
  find(tree, n => n.props?.id === 'knowledge-file').props.onChange({ target: { files: [new File(['abc'], 'file.txt')] } }); tree = empty.render()
  assert.equal(button(tree, 'Upload document').props.disabled, true)
  const failed = harness({ page: 'list', overrides: { listDocuments: async () => { throw new TypeError('network') } } }); await failed.start(); tree = failed.render()
  assert.ok(find(tree, n => n.props?.children === 'Documents could not be loaded. Refresh to retry.'))
  assert.ok(button(tree, 'Refresh list'))
})

test('named deletion requires confirmation and rechecks processing state', async () => {
  const h = harness(); await h.start(); let tree = h.render()
  const dialog = find(tree, n => n.type === 'dialog'); let opened = 0
  dialog.props.ref.current = { showModal: () => { opened++ }, close: () => {} }
  button(tree, 'Delete document').props.onClick(); assert.equal(opened, 1)
  assert.ok(find(tree, n => n.props?.id === 'document-delete-title'))
  h.setDoc({ ...doc, status: 'processing' }); button(tree, 'Confirm deletion').props.onClick(); await tick()
  assert.equal(h.counts().deletes, 0)
})


test('failed documents offer explicit retry only when protection permits', async () => {
  const eligible = harness({ initial: { ...doc, status: 'failed' } }); await eligible.start()
  assert.equal(button(eligible.render(), 'Retry embedding').props.disabled, false)
  const blocked = harness({ initial: { ...doc, status: 'failed' }, marker: 'blocked' }); await blocked.start()
  assert.equal(button(blocked.render(), 'Retry embedding').props.disabled, true)
  const ready = harness({ initial: { ...doc, status: 'ready' } }); await ready.start()
  assert.equal(button(ready.render(), 'Generate embeddings'), undefined)
})

test('embedding retry-after disables the action', async () => {
  const h = harness({ retryUntil: Date.now() + 60000 }); await h.start()
  assert.equal(button(h.render(), 'Generate embeddings').props.disabled, true)
})

test('quota and budget failures show safe distinct feedback', async () => {
  const quota = new ApiError({ status: 409, code: 'document_quota_exceeded', message: 'secret' })
  const upload = harness({ page: 'list', overrides: { uploadDocument: async () => { throw quota } } }); await upload.start(); let tree = upload.render()
  find(tree, n => n.props?.id === 'knowledge-file').props.onChange({ target: { files: [new File(['abc'], 'file.txt')] } }); tree = upload.render()
  find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await tick(); tree = upload.render()
  let notice = find(tree, n => n.type?.name === 'Notice' && n.props.error === quota); assert.ok(notice)
  assert.match(find(notice.type(notice.props), n => n.type === 'p').props.children, /quota/i)
  const budget = new ApiError({ status: 429, code: 'platform_budget_exceeded', message: 'secret' })
  const h = harness({ overrides: { embedDocument: async () => { throw budget } } }); await h.start(); button(h.render(), 'Generate embeddings').props.onClick(); await tick(); tree = h.render()
  notice = find(tree, n => n.type?.name === 'Notice' && n.props.error === budget); assert.ok(notice)
  assert.match(find(notice.type(notice.props), n => n.type === 'p').props.children, /platform.*budget/i)
})


test('idle demo expires at its boundary and disables upload without dispatch', async () => {
  const expires = new Date(Date.now() + 1000).toISOString()
  const h = harness({ page: 'list', userOverride: { is_owner: false, is_demo: true, can_invoke: true, demo_expires_at: expires } }); await h.start(); let tree = h.render()
  find(tree, n => n.props?.id === 'knowledge-file').props.onChange({ target: { files: [new File(['abc'], 'file.txt')] } }); tree = h.render()
  assert.equal(button(tree, 'Upload document').props.disabled, false)
  h.advance(2000); tree = h.render(); assert.equal(button(tree, 'Upload document').props.disabled, true)
  find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await tick(); assert.equal(h.counts().uploads, 0)
})

test('legacy document metadata is visible while unsafe embedding is disabled and deletion remains available', async () => {
  for (const changes of [{ filename: 'legacy' }, { size_bytes: 0 }, { chunk_count: 0 }, { chunk_count: 1001 }]) {
    const h = harness({ initial: { ...doc, ...changes } }); await h.start(); const tree = h.render()
    assert.equal(button(tree, 'Generate embeddings').props.disabled, true)
    assert.equal(button(tree, 'Delete document').props.disabled, false)
  }
})

test('upload success is announced only to the owning identity', async () => {
  const message = { uploadIdentity: id, uploadEpoch: 7, message: 'Document uploaded and parsed. Generate embeddings separately.' }
  const owner = harness({ routeState: message }); await owner.start()
  assert.ok(find(owner.render(), n => n.props?.role === 'status' && typeof n.props?.children === 'string' && n.props.children.includes('Document uploaded and parsed')))
  const other = harness({ routeState: message, userOverride: { id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa' } }); await other.start()
  assert.equal(find(other.render(), n => n.props?.role === 'status' && typeof n.props?.children === 'string' && n.props.children.includes('Document uploaded and parsed')), undefined)
  const replaced = harness({ routeState: message, sessionEpoch: 8 }); await replaced.start()
  assert.equal(find(replaced.render(), n => n.props?.role === 'status' && typeof n.props?.children === 'string' && n.props.children.includes('Document uploaded and parsed')), undefined)
})


test('independent deletion remains available while embedding admission is blocked', async () => {
  const h = harness({ operationStates: { document_embed: 'blocked', document_delete: 'ready' } }); await h.start(); const tree = h.render()
  assert.equal(button(tree, 'Generate embeddings').props.disabled, true)
  assert.equal(button(tree, 'Delete document').props.disabled, false)
})
