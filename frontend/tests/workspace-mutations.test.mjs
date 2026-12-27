import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import { ApiError, safeMessage } from '../src/api/errors.ts'
import { deleteAgent } from '../src/api/agents.ts'
import { request } from '../src/api/client.ts'

function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }

// Exercise the actual form handler with a minimal hook/element runtime, without a DOM dependency.
function createEditor(createAgent, initial = null, updateAgent = () => { throw Error('unexpected update') }) {
  const slots = []; let cursor = 0
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
    useEffect() {},
  }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  const router = { Link: 'a', useNavigate: () => () => {}, useParams: () => ({}), useLocation: () => ({}) }
  const agents = { createAgent, updateAgent }
  const imports = { react, 'react/jsx-runtime': jsx, 'react-router-dom': router, '../api/agents': agents, '../api/errors': { ApiError, safeMessage }, '../auth/useAuth': { useAuth: () => ({ request: () => {} }) }, './Workspace.css': {} }
  const source = readFileSync(new URL('../src/pages/Workspace.tsx', import.meta.url), 'utf8').replace('function AgentEditor(', 'export function AgentEditor(').replace('const agentCount =', 'export const agentCount =')
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(compiled, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, console })
  const render = () => { cursor = 0; return exports.AgentEditor({ initial }) }
  render.agentCount = exports.agentCount
  return render
}
function find(node, predicate) {
  if (!node || typeof node !== 'object') return undefined
  if (Array.isArray(node)) { for (const child of node) { const match = find(child, predicate); if (match) return match } return undefined }
  if (predicate(node)) return node
  const children = node.props?.children
  for (const child of Array.isArray(children) ? children : [children]) { const match = find(child, predicate); if (match) return match }
}

test('create form suppresses duplicate submission and warns after ambiguous failure', async () => {
  const gate = deferred(); let calls = 0
  const render = createEditor(() => { calls++; return gate.promise })
  let tree = render()
  find(tree, node => node.props?.id === 'agent-name').props.onChange({ target: { value: 'Example' } })
  find(tree, node => node.props?.id === 'agent-instructions').props.onChange({ target: { value: 'Instructions' } })
  tree = render()
  const submit = find(tree, node => node.type === 'form').props.onSubmit
  const first = submit({ preventDefault() {} }); await submit({ preventDefault() {} })
  assert.equal(calls, 1)
  gate.reject(new TypeError('connection lost')); await first
  assert.equal(calls, 1)
  tree = render()
  assert.ok(find(tree, node => typeof node.props?.children === 'string' && node.props.children.includes('Check the agent list or detail before submitting again')))
})

test('delete requires a fresh read after an ambiguous failure and blocks duplicate submits', async () => {
  const slots = []; let cursor = 0; let effects = []
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
    useEffect(effect) { effects.push(effect) },
  }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  const agent = { id: '12345678-1234-1234-1234-123456789abc', name: 'Example', instructions: 'Instructions', allowed_tools: [], created_at: '2026-01-01', updated_at: '2026-01-01' }
  const gate = deferred(); let deletes = 0; let reads = 0
  const imports = {
    react, 'react/jsx-runtime': jsx,
    'react-router-dom': { Link: 'a', useNavigate: () => () => {}, useParams: () => ({ id: agent.id }), useLocation: () => ({}) },
    '../api/agents': { getAgent: async () => { reads++; return agent }, deleteAgent: (request, id) => deleteAgent(request, id) },
    '../api/errors': { ApiError, safeMessage },
    '../auth/useAuth': { useAuth: () => ({ request: () => { deletes++; return gate.promise } }) }, './Workspace.css': {},
  }
  const source = readFileSync(new URL('../src/pages/Workspace.tsx', import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(compiled, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, console, AbortController })
  const render = () => { cursor = 0; effects = []; return exports.AgentDetail() }
  render(); effects.forEach(effect => effect()); await new Promise(resolve => setTimeout(resolve, 0))
  let tree = render()
  const confirm = find(tree, node => node.type === 'button' && node.props?.children === 'Confirm deletion').props.onClick
  confirm(); confirm(); assert.equal(deletes, 1)
  gate.reject(new TypeError('connection lost')); await new Promise(resolve => setTimeout(resolve, 0))
  tree = render(); assert.equal(deletes, 1)
  const check = find(tree, node => node.type === 'button' && node.props?.children === 'Check agent')
  assert.ok(check); check.props.onClick(); await new Promise(resolve => setTimeout(resolve, 0))
  assert.equal(reads, 2); assert.equal(deletes, 1)
  tree = render(); assert.ok(find(tree, node => node.type === 'button' && node.props?.children === 'Confirm deletion'))
})


test('422 maps agent fields and tool errors without an ambiguous warning', async () => {
  const error = new ApiError({ status: 422, message: 'Request failed', errors: [
    { loc: ['body', 'name'], msg: 'Invalid input' },
    { loc: ['body', 'instructions'], msg: 'Invalid input' },
    { loc: ['body', 'allowed_tools', 0], msg: 'Invalid input' },
  ] })
  const render = createEditor(async () => { throw error })
  let tree = render()
  find(tree, node => node.props?.id === 'agent-name').props.onChange({ target: { value: 'Example' } })
  find(tree, node => node.props?.id === 'agent-instructions').props.onChange({ target: { value: 'Instructions' } })
  tree = render()
  await find(tree, node => node.type === 'form').props.onSubmit({ preventDefault() {} })
  tree = render()
  for (const id of ['name-error', 'instructions-error', 'tools-error']) assert.ok(find(tree, node => node.props?.id === id))
  assert.equal(find(tree, node => typeof node.props?.children === 'string' && node.props.children.includes('Changes may have been applied')), undefined)
})

test('unmapped 422 gives safe form feedback', async () => {
  const render = createEditor(async () => { throw new ApiError({ status: 422, message: 'secret', errors: [{ loc: ['body'], msg: 'secret' }] }) })
  let tree = render()
  find(tree, node => node.props?.id === 'agent-name').props.onChange({ target: { value: 'Example' } })
  find(tree, node => node.props?.id === 'agent-instructions').props.onChange({ target: { value: 'Instructions' } })
  await find(render(), node => node.type === 'form').props.onSubmit({ preventDefault() {} })
  tree = render()
  assert.ok(find(tree, node => typeof node.props?.children === 'string' && node.props.children.includes('Check your entries')))
  assert.equal(find(tree, node => typeof node.props?.children === 'string' && node.props.children.includes('Changes may have been applied')), undefined)
})


test('agent count uses singular only for one', () => {
  const { agentCount } = createEditor(() => {})
  assert.equal(agentCount(0), '0 agents')
  assert.equal(agentCount(1), '1 agent')
  assert.equal(agentCount(2), '2 agents')
})

test('editing retains selected tools outside the candidate list', () => {
  const render = createEditor(() => {}, { id: '12345678-1234-1234-1234-123456789abc', name: 'Example', instructions: 'Instructions', allowed_tools: ['existing_tool'] })
  const tree = render()
  const checkbox = find(tree, node => node.type === 'input' && node.props?.type === 'checkbox' && node.props.checked)
  assert.ok(checkbox)
  assert.ok(find(tree, node => node.type === 'strong' && node.props?.children === 'existing_tool'))
})

async function problem(code) {
  const originalFetch = globalThis.fetch
  globalThis.fetch = async () => new Response(JSON.stringify({ type: 'about:blank', title: 'Conflict', status: 409, code, request_id: 'request-123' }), { status: 409, headers: { 'Content-Type': 'application/problem+json' } })
  try {
    await request('/agents/example', { method: 'PATCH' })
    assert.fail('Expected conflict')
  } catch (error) {
    assert.ok(error instanceof ApiError)
    assert.equal(error.problem.status, 409)
    assert.equal(error.problem.code, code)
    assert.equal(error.problem.requestId, 'request-123')
    return error
  } finally { globalThis.fetch = originalFetch }
}

test('agent_busy preserves unsaved edit values and reports a definitive rejection', async () => {
  const error = await problem('agent_busy')
  const agent = { id: '12345678-1234-1234-1234-123456789abc', name: 'Example', instructions: 'Instructions', allowed_tools: ['existing_tool'] }
  let calls = 0
  const render = createEditor(() => {}, agent, async () => { calls++; throw error })
  let tree = render()
  find(tree, node => node.props?.id === 'agent-name').props.onChange({ target: { value: 'Unsaved name' } })
  find(tree, node => node.props?.id === 'agent-instructions').props.onChange({ target: { value: 'Unsaved instructions' } })
  await find(render(), node => node.type === 'form').props.onSubmit({ preventDefault() {} })
  tree = render()
  assert.equal(calls, 1)
  assert.equal(find(tree, node => node.props?.id === 'agent-name').props.value, 'Unsaved name')
  assert.equal(find(tree, node => node.props?.id === 'agent-instructions').props.value, 'Unsaved instructions')
  assert.ok(find(tree, node => node.type === 'input' && node.props?.type === 'checkbox' && node.props.checked))
  const feedback = find(tree, node => node.type?.name === 'Feedback')
  assert.match(find(feedback.type(feedback.props), node => node.type === 'p').props.children, /running or awaiting approval/)
  assert.equal(find(tree, node => typeof node.props?.children === 'string' && node.props.children.includes('Changes may have been applied')), undefined)
})

test('agent_has_threads preserves agent data and reports a definitive deletion rejection', async () => {
  const error = await problem('agent_has_threads')
  const slots = []; let cursor = 0; let effects = []; let deletes = 0; let reads = 0; let navigations = 0
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
    useEffect(effect) { effects.push(effect) },
  }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  const agent = { id: '12345678-1234-1234-1234-123456789abc', name: 'Example', instructions: 'Preserved instructions', allowed_tools: ['existing_tool'], created_at: '2026-01-01', updated_at: '2026-01-01' }
  const imports = {
    react, 'react/jsx-runtime': jsx,
    'react-router-dom': { Link: 'a', useNavigate: () => () => { navigations++ }, useParams: () => ({ id: agent.id }), useLocation: () => ({}) },
    '../api/agents': { getAgent: async () => { reads++; return agent }, deleteAgent: async () => { deletes++; throw error } },
    '../api/errors': { ApiError, safeMessage }, '../auth/useAuth': { useAuth: () => ({ request: () => {} }) }, './Workspace.css': {},
  }
  const source = readFileSync(new URL('../src/pages/Workspace.tsx', import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(compiled, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, console, AbortController })
  const render = () => { cursor = 0; effects = []; return exports.AgentDetail() }
  render(); effects.forEach(effect => effect()); await new Promise(resolve => setTimeout(resolve, 0))
  let tree = render()
  assert.match(find(tree, node => node.props?.id === 'delete-description').props.children, /conversation threads cannot be deleted/)
  find(tree, node => node.type === 'button' && node.props?.children === 'Confirm deletion').props.onClick()
  await new Promise(resolve => setTimeout(resolve, 0))
  tree = render()
  assert.equal(deletes, 1); assert.equal(reads, 1); assert.equal(navigations, 0)
  assert.ok(find(tree, node => node.props?.children === 'Preserved instructions'))
  assert.ok(find(tree, node => node.type === 'strong' && node.props?.children === 'existing_tool'))
  const feedback = find(tree, node => node.type?.name === 'Feedback')
  assert.match(find(feedback.type(feedback.props), node => node.type === 'p').props.children, /associated conversations cannot be deleted/)
  assert.equal(find(tree, node => node.type === 'button' && node.props?.children === 'Check agent'), undefined)
  assert.equal(find(tree, node => typeof node.props?.children === 'string' && node.props.children.includes('Deletion could not be confirmed')), undefined)
})
