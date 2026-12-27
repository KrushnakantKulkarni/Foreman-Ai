import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import * as api from '../src/api/threads.ts'
import * as contracts from '../src/api/contracts.ts'
import * as guard from '../src/auth/mutationGuard.ts'
import { ApiError, safeMessage } from '../src/api/errors.ts'
const id = '12345678-1234-1234-1234-123456789abc', threadId = '12345678-1234-1234-1234-123456789abd'
const thread = { id: threadId, agent_id: id, status: 'idle', run_id: null, execution_outcome: null, execution_error_code: null, created_at: '2026-01-01', updated_at: '2026-01-01' }
const approvals = { thread_id: threadId, run_id: null, status: 'idle', actionable: false, approvals: [] }
const tick = () => new Promise(resolve => setTimeout(resolve, 0))
function find(node, predicate) {
  if (!node || typeof node !== 'object') return
  if (Array.isArray(node)) { for (const n of node) { const found = find(n, predicate); if (found) return found } return }
  if (predicate(node)) return node
  return find(node.props?.children, predicate)
}
function mount(methods, module = guard) {
  const slots = []; let cursor = 0; let effects = []; let cleanups = []
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
    useEffect(effect) { effects.push(effect) }, useCallback(fn) { return fn },
  }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  const imports = { react, 'react/jsx-runtime': jsx, 'react-router-dom': { Link: 'a', useNavigate: () => () => {}, useParams: () => ({ threadId }) }, '../api/agents': {}, '../api/contracts': contracts, '../api/errors': { ApiError, safeMessage }, '../api/threads': { ...api, ...methods }, '../auth/mutationGuard': module, '../auth/useAuth': { useAuth: () => ({ request: () => {}, state: { status: 'authenticated', user: { id, can_invoke: true, is_owner: true, is_demo: false, demo_expires_at: null } } }) }, './Conversations.css': {} }
  const source = readFileSync(new URL('../src/pages/Conversations.tsx', import.meta.url), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(code, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, console, Date, Promise, AbortController, crypto: { randomUUID: () => 'key' }, window: globalThis.window })
  const render = () => { cursor = 0; effects = []; return exports.ConversationDetail() }
  return { render, start: async () => { render(); cleanups = effects.map(fn => fn()).filter(x => typeof x === 'function'); await tick(); await tick() }, unmount: () => cleanups.forEach(fn => fn()) }
}
test('navigation and reload retain an unresolved invocation after idle-state reconciliation', async () => {
  const map = new Map(); const held = new Set(); let invokes = 0; let reads = 0
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: key => map.get(key) ?? null, setItem: (key, value) => map.set(key, value), removeItem: key => map.delete(key) } })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks: { request: async (name, options, fn) => { if (held.has(name)) return fn(null); held.add(name); try { return await fn({ name }) } finally { held.delete(name) } } } } })
  const win = new EventTarget(); win.confirm = () => true; win.setInterval = () => 1; win.clearInterval = () => {}; win.setTimeout = () => 1; win.clearTimeout = () => {}
  Object.defineProperty(globalThis, 'window', { configurable: true, value: win })
  const methods = { getThread: async () => { reads++; return thread }, getMessages: async () => [], getApprovals: async () => approvals, invoke: async () => { invokes++; throw new TypeError('timeout') } }
  const first = mount(methods); await first.start(); let tree = first.render()
  find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'private message' } })
  tree = first.render(); find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await tick(); await tick()
  assert.equal(invokes, 1); first.unmount()
  const reloadedGuard = await import('../src/auth/mutationGuard.ts?ui-reload')
  const second = mount(methods, reloadedGuard); await second.start(); tree = second.render()
  assert.ok(reads >= 4)
  assert.ok(find(tree, n => typeof n.props?.children === 'string' && n.props.children.includes('idle state does not confirm')))
  find(tree, n => n.props?.id === 'conversation-message').props.onChange({ target: { value: 'private message' } })
  tree = second.render(); find(tree, n => n.type === 'form').props.onSubmit({ preventDefault() {} }); await tick()
  assert.equal(invokes, 1)
  assert.equal(JSON.stringify([...map]).includes('private message'), false)
  second.unmount()
})
