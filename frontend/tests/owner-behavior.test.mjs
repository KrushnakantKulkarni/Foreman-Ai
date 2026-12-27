import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import { ApiError, safeMessage } from '../src/api/errors.ts'

const id = '12345678-1234-1234-1234-123456789abc'
const item = { id, name: 'Applicant', email: 'person@example.test', reason: 'Reason', status: 'pending', created_at: '2026-01-01T00:00:00Z' }
const tick = () => new Promise(resolve => setTimeout(resolve, 0))
function find(node, predicate) { if (!node || typeof node !== 'object') return; if (Array.isArray(node)) { for (const child of node) { const found = find(child, predicate); if (found) return found } return } if (predicate(node)) return node; return find(node.props?.children, predicate) }
const button = (tree, label) => find(tree, n => n.type === 'button' && (Array.isArray(n.props?.children) ? n.props.children.join('') : n.props?.children) === label)
function harness({ list = async () => [item], decision = async () => ({ id, status: 'approved' }), state = { status: 'authenticated', user: { id, is_owner: true, can_invoke: false } }, protection = 'ready', completed = () => false, guardMutation = async (_identity, _scope, _operation, _run, fn) => fn(() => {}), notify } = {}) {
  const slots = []; let cursor = 0, effects = [], cleanups = [], reads = 0, sends = 0, opens = 0
  const react = { useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }] }, useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } }, useEffect(fn) { effects.push(fn) } }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
  class OperationGuardError extends Error {}
  let revalidations = 0, fallbackFocus = 0
  const request = () => {}
  const revalidateOwner = async () => { revalidations++ }
  const imports = { react, 'react-dom': { flushSync: fn => fn() }, 'react/jsx-runtime': jsx, '../api/demo': { listDemoRequests: (...args) => { reads++; return list(...args) }, decideDemoRequest: (...args) => { sends++; return decision(...args) } }, '../api/errors': { ApiError, safeMessage }, '../auth/mutationGuard': { OperationGuardError, demoDecisionCompleted: completed, operationState: () => protection, subscribeOperations: callback => { notify?.(callback); return () => {} }, guardMutation }, '../auth/useAuth': { useAuth: () => ({ state, request, revalidateOwner }) } }
  const source = readFileSync(new URL('../src/pages/Owner.tsx', import.meta.url), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  const exports = {}; vm.runInNewContext(code, { exports, require: name => { if (!(name in imports)) throw Error(name); return imports[name] }, Promise, AbortController, Date })
  const render = () => { cursor = 0; effects = []; return exports.OwnerPanel({ identity: id, request, revalidateOwner }) }
  const start = async () => { render(); cleanups = effects.map(fn => fn()).filter(x => typeof x === 'function'); await tick(); await tick() }
  const modal = { open: false, showModal() { this.open = true; opens++ }, close() { if (!this.open) return; this.open = false; find(render(), n => n.type === 'dialog')?.props.onClose() } }
  const show = () => {
    const tree = render()
    find(tree, n => n.type === 'dialog').props.ref.current = modal
    find(tree, n => n.type === 'h1').props.ref.current = { focus() { fallbackFocus++ } }
    return tree
  }
  return { render, show, start, modal, unmount: () => cleanups.forEach(fn => fn()), counts: () => ({ reads, sends, opens, revalidations, fallbackFocus }), owner: () => exports.default() }
}

test('non-owner and unresolved identities cannot mount the privileged panel', () => {
  for (const state of [{ status: 'authenticated', user: { id, is_owner: false, can_invoke: true } }, { status: 'initializing' }, { status: 'anonymous' }]) {
    const h = harness({ state }); const tree = h.owner(); assert.ok(find(tree, n => n.props?.children === 'Owner access is required.')); assert.equal(h.counts().reads, 0)
  }
  const owner = harness(); assert.equal(typeof owner.owner().type, 'function')
})

test('pending list loading, empty and error states remain distinct', async () => {
  let release; const waiting = new Promise(resolve => { release = resolve }); const h = harness({ list: () => waiting })
  const initial = h.render(); assert.ok(find(initial, n => n.props?.children === 'Loading pending requests…'))
  await h.start(); release([]); await tick(); assert.ok(find(h.render(), n => n.props?.children === 'No pending requests.'))
  const failed = harness({ list: async () => { throw new TypeError('network') } }); await failed.start(); assert.ok(find(failed.render(), n => n.props?.children === 'Pending requests could not be loaded. Refresh to retry.'))
})

test('confirmation cancellation sends nothing and duplicate confirmations dispatch once', async () => {
  let release; const waiting = new Promise(resolve => { release = resolve }); const h = harness({ decision: () => waiting }); await h.start()
  let tree = h.show(); button(tree, 'Approve').props.onClick({ currentTarget: { focus() {} } }); assert.equal(h.counts().opens, 1); assert.equal(h.counts().sends, 0)
  tree = h.show(); const cancel = button(tree, 'Cancel'); cancel.props.onClick(); assert.equal(h.counts().sends, 0); button(tree, 'Approve').props.onClick({ currentTarget: { focus() {} } }); tree = h.show()
  const confirm = button(tree, 'Confirm approval'); confirm.props.onClick(); confirm.props.onClick(); await tick(); assert.equal(h.counts().sends, 1)
  release({ id, status: 'approved' }); await tick(); assert.ok(find(h.render(), n => typeof n.props?.children === 'string' && n.props.children.includes('Request approved.')))
})

test('denial explains no revocation and unresolved protection disables both decisions', async () => {
  const blocked = harness({ protection: 'blocked' }); await blocked.start(); let tree = blocked.render(); assert.equal(button(tree, 'Approve').props.disabled, true); assert.equal(button(tree, 'Deny').props.disabled, true)
  const h = harness(); await h.start(); tree = h.show(); button(tree, 'Deny').props.onClick({ currentTarget: { focus() {} } }); tree = h.show(); assert.ok(find(tree, n => n.props?.children === 'Denial does not revoke existing demo access.')); assert.equal(h.counts().sends, 0)
})

test('owner rejection clears privileged content and lost decisions report uncertainty', async () => {
  const rejected = harness({ list: async () => { throw new ApiError({ status: 403, code: 'owner_required', message: '' }) } }); await rejected.start(); assert.ok(find(rejected.render(), n => n.props?.children === 'Owner access is required.')); assert.equal(find(rejected.render(), n => n.props?.children === 'Applicant'), undefined)
  const lost = harness({ decision: async () => { throw new TypeError('lost') } }); await lost.start(); let tree = lost.show(); button(tree, 'Approve').props.onClick({ currentTarget: { focus() {} } }); tree = lost.show(); button(tree, 'Confirm approval').props.onClick(); await tick(); tree = lost.render(); assert.ok(find(tree, n => typeof n.props?.children === 'string' && n.props.children.includes('outcome is uncertain')))
  button(tree, 'Refresh').props.onClick(); assert.ok(find(lost.render(), n => typeof n.props?.children === 'string' && n.props.children.includes('outcome is uncertain')))
})

test('late list response after unmount cannot expose applicant records', async () => {
  let release; const waiting = new Promise(resolve => { release = resolve }); const h = harness({ list: () => waiting }); await h.start(); h.unmount(); release([item]); await tick(); assert.equal(find(h.render(), n => n.props?.children === 'Applicant'), undefined)
})

test('pagination hides prior page data and respects its available page bounds', async () => {
  const h = harness({ list: async () => Array.from({ length: 50 }, () => item) }); await h.start(); let tree = h.render()
  assert.equal(button(tree, 'Previous').props.disabled, true); assert.equal(button(tree, 'Next').props.disabled, false)
  button(tree, 'Next').props.onClick(); tree = h.render(); assert.equal(find(tree, n => n.props?.children === 'Applicant'), undefined); assert.ok(find(tree, n => n.props?.children === 'Loading pending requests…'))
})

test('definitive conflicts and missing accounts are explained without inventing a decision', async () => {
  for (const code of ['demo_request_already_decided', 'demo_account_not_found']) {
    const h = harness({ decision: async () => { throw new ApiError({ status: 409, code, message: '' }) } }); await h.start(); let tree = h.show()
    button(tree, 'Approve').props.onClick({ currentTarget: { focus() {} } }); tree = h.show(); button(tree, 'Confirm approval').props.onClick(); await tick(); tree = h.render()
    assert.ok(find(tree, n => typeof n.props?.children === 'string' && n.props.children.includes(code === 'demo_account_not_found' ? 'must register' : 'already decided')))
  }
})

test('a confirmed denial dispatches once and reports no revocation', async () => {
  const h = harness({ decision: async () => ({ id, status: 'denied' }) }); await h.start(); let tree = h.show()
  button(tree, 'Deny').props.onClick({ currentTarget: { focus() {} } }); tree = h.show(); button(tree, 'Confirm denial').props.onClick(); await tick()
  assert.equal(h.counts().sends, 1); assert.ok(find(h.render(), n => typeof n.props?.children === 'string' && n.props.children.includes('not revoked')))
})

test('workspace owner navigation follows is_owner rather than can_invoke', () => {
  const source = readFileSync(new URL('../src/pages/Workspace.tsx', import.meta.url), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  for (const [isOwner, canInvoke] of [[true, false], [false, true]]) {
    const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }), Fragment: Symbol('Fragment') }
    const exports = {}; vm.runInNewContext(code, { exports, require: name => {
      if (name === 'react/jsx-runtime') return jsx
      if (name === 'react') return { useState: v => [v, () => {}], useRef: v => ({ current: v }), useEffect: () => {} }
      if (name === 'react-router-dom') return { NavLink: 'navlink', Link: 'a', Outlet: 'outlet', useLocation: () => ({ pathname: '/workspace' }) }
      if (name === '../auth/useAuth') return { useAuth: () => ({ state: { status: 'authenticated', user: { id, email: 'owner@example.test', is_owner: isOwner, can_invoke: canInvoke } } }) }
      return {}
    } })
    assert.equal(!!find(exports.WorkspaceShell(), n => n.props?.to === '/workspace/owner'), isOwner)
  }
})

test('list and decision owner rejections hide applicant data and trigger revalidation', async () => {
  const denied = async () => { throw new ApiError({ status: 403, code: 'owner_required', message: '' }) }
  const list = harness({ list: denied }); await list.start()
  assert.equal(list.counts().revalidations, 1)
  const decision = harness({ decision: denied }); await decision.start(); let tree = decision.show()
  button(tree, 'Approve').props.onClick({ currentTarget: {} })
  tree = decision.show(); button(tree, 'Confirm approval').props.onClick(); await tick()
  assert.equal(decision.counts().revalidations, 1)
  for (const h of [list, decision]) {
    assert.ok(find(h.render(), n => n.props?.children === 'Owner access is required.'))
    assert.equal(find(h.render(), n => n.props?.children === 'Applicant'), undefined)
  }
})

test('dialog close restores focus for cancellation and falls back after success or uncertainty', async () => {
  for (const outcome of ['cancel', 'success', 'uncertain']) {
    const h = harness({ decision: async () => {
      if (outcome === 'uncertain') throw new TypeError('lost')
      return { id, status: 'approved' }
    } })
    await h.start()
    let focused = 0, tree = h.show()
    const trigger = { isConnected: true, disabled: false, focus() { focused++ } }
    button(tree, 'Approve').props.onClick({ currentTarget: trigger })
    tree = h.show()
    if (outcome === 'cancel') button(tree, 'Cancel').props.onClick()
    else {
      button(tree, 'Confirm approval').props.onClick()
      if (outcome === 'success') trigger.isConnected = false
      else trigger.disabled = true
      await tick()
    }
    assert.equal(h.modal.open, false)
    assert.equal(focused, outcome === 'cancel' ? 1 : 0)
    assert.equal(h.counts().fallbackFocus, outcome === 'cancel' ? 0 : 1)
  }
})

test('completion in another tab closes a stale confirmation and hides the decided row', async () => {
  let completed = false, notify
  const h = harness({ completed: () => completed, notify: callback => { notify = callback } })
  await h.start(); let tree = h.show()
  button(tree, 'Deny').props.onClick({ currentTarget: {} })
  tree = h.show(); const staleConfirm = button(tree, 'Confirm denial')
  completed = true; notify()
  staleConfirm.props.onClick()
  assert.equal(h.modal.open, false)
  assert.equal(h.counts().sends, 0)
  assert.equal(find(h.render(), n => n.props?.children === 'Applicant'), undefined)
})

test('both confirmation headings use the workspace wrapping style for maximum-length names', async () => {
  const name = 'W'.repeat(100)
  const h = harness({ list: async () => [{ ...item, name }] }); await h.start()
  for (const action of ['Approve', 'Deny']) {
    button(h.show(), action).props.onClick({ currentTarget: {} })
    const heading = find(h.render(), n => n.props?.id === 'owner-decision-title')
    assert.equal(heading.props.className, 'ws-instructions')
    assert.equal(heading.props.children.join(''), `${action} ${name}?`)
    h.modal.close()
  }
})
