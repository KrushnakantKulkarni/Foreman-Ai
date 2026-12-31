import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'

const source = readFileSync(new URL('../src/components/landing/DemoRequestForm.tsx', import.meta.url), 'utf8')
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
function find(node, predicate) {
  if (!node || typeof node !== 'object') return
  if (Array.isArray(node)) { for (const child of node) { const found = find(child, predicate); if (found) return found } return }
  return predicate(node) ? node : find(node.props?.children, predicate)
}
const response = (status = 202, text = '{"status":"accepted"}', retry) => ({ status, text: async () => text, headers: { get: () => retry } })
function harness(fetcher = async () => response()) {
  const slots = [], cleanups = [], calls = []
  let cursor = 0, updates = 0
  const react = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = initial; return [slots[i], value => { updates++; slots[i] = typeof value === 'function' ? value(slots[i]) : value }] },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
    useEffect(fn) { const i = cursor++; if (!(i in slots)) { slots[i] = true; cleanups.push(fn()) } },
  }
  const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) }
  const exports = {}
  vm.runInNewContext(code, { exports, AbortController, setTimeout, clearTimeout,
    fetch: (...args) => { calls.push(args); return fetcher(...args) },
    require(name) { if (name === 'react') return react; if (name === 'react/jsx-runtime') return jsx; throw new Error(`Forbidden dependency: ${name}`) },
  })
  const render = () => { cursor = 0; return exports.default() }
  const field = key => find(render(), node => node.props?.name === key)
  function fill(values = { name: ' Applicant ', email: ' person@example.com ', reason: ' Evaluate ' }) {
    for (const [key, value] of Object.entries(values)) field(key).props.onChange({ target: { value } })
  }
  render()
  return { render, field, fill, calls, submit: () => render().props.onSubmit({ preventDefault() {} }),
    unmount: () => cleanups.forEach(fn => fn?.()), updates: () => updates,
    alert: () => find(render(), n => n.props?.role === 'alert')?.props.children,
    status: () => find(render(), n => n.props?.role === 'status')?.props.children }
}

test('labels, required semantics, honeypot and accessible status', () => {
  const h = harness()
  for (const [key, label] of [['name', 'Name'], ['email', 'Email address'], ['reason', 'Reason for requesting a demo']]) {
    const field = h.field(key)
    assert.equal(field.props.required, true)
    assert.ok(find(h.render(), n => n.type === 'label' && n.props.htmlFor === field.props.id && n.props.children === label))
  }
  assert.equal(h.field('website').props.tabIndex, -1)
  assert.equal(h.field('website').props.autoComplete, 'off')
  assert.ok(find(h.render(), n => n.props?.hidden && n.props['aria-hidden'] === 'true'))
  assert.equal(find(h.render(), n => n.props?.role === 'status').props['aria-live'], 'polite')
})

for (const values of [{ name: '', email: 'bad', reason: '' }, { name: 'x'.repeat(101) },
  { email: 'x'.repeat(256) + '@example.com' }, { reason: 'x'.repeat(1001) }]) test(`validation ${Object.keys(values).join(',')}`, async () => {
  const h = harness(); h.fill(); h.fill(values); await h.submit()
  assert.equal(h.calls.length, 0)
  assert.match(h.alert(), /highlighted/)
  const key = Object.keys(values)[0]
  assert.equal(h.field(key).props['aria-invalid'], true)
  assert.ok(h.field(key).props['aria-describedby'])
})

test('Unicode boundaries, endpoint, payload, omitted credentials and clearing', async () => {
  const h = harness(); h.fill({ name: '😀'.repeat(100), email: ' 用户@例子.公司 ', reason: '文'.repeat(1000) })
  await h.submit()
  const [url, options] = h.calls[0]
  assert.equal(url, '/api/demo-request'); assert.equal(options.method, 'POST'); assert.equal(options.credentials, 'omit')
  assert.deepEqual(Object.keys(options.headers), ['Content-Type'])
  assert.equal(options.headers['Content-Type'], 'application/json')
  assert.deepEqual(JSON.parse(options.body), { name: '😀'.repeat(100), email: '用户@例子.公司', reason: '文'.repeat(1000), website: '' })
  assert.match(h.status(), /received for review/)
  for (const key of ['name', 'email', 'reason', 'website']) assert.equal(h.field(key).props.value, '')
  assert.equal(h.calls.length, 1)
})

test('immediate lock prevents rapid duplicate submissions and reports progress', async () => {
  let release
  const h = harness(() => new Promise(resolve => { release = resolve })); h.fill()
  const first = h.submit(); await h.submit()
  assert.equal(h.calls.length, 1)
  assert.equal(h.render().props['aria-busy'], true)
  assert.equal(find(h.render(), n => n.type === 'button').props.disabled, true)
  assert.match(h.status(), /Submitting/)
  release(response()); await first
  assert.equal(h.render().props['aria-busy'], false)
})

for (const [status, text, retry, expected] of [
  [200, '{"status":"accepted"}', null, /could not confirm/],
  [201, '{}', null, /could not confirm/],
  [202, '{', null, /could not confirm/],
  [202, '{"status":"denied"}', null, /could not confirm/],
  [202, '{"status":"accepted","extra":true}', null, /could not confirm/],
  [202, '{"status":"denied","status":"accepted"}', null, /could not confirm/],
  [422, 'PRIVATE', null, /check your details/],
  [400, 'PRIVATE', null, /check your details/],
  [413, 'PRIVATE', null, /too large/],
  [429, 'PRIVATE', '42', /42 seconds/],
  [429, 'PRIVATE', 'garbage', /try again later/],
  [429, 'PRIVATE', '86401', /try again later/],
  [503, 'PRIVATE', null, /temporarily unavailable/],
]) test(`response ${status} ${text} ${retry}`, async () => {
  const h = harness(async () => response(status, text, retry)); h.fill(); await h.submit()
  assert.match(h.alert(), expected)
  assert.ok(!h.alert().includes('PRIVATE')); assert.equal(h.status(), '')
  assert.equal(h.field('name').props.value, ' Applicant ')
  assert.equal(h.field('email').props.value, ' person@example.com ')
  assert.equal(h.field('reason').props.value, ' Evaluate ')
  assert.equal(h.calls.length, 1)
})

test('network uncertainty retains input and permits only intentional retry', async () => {
  const h = harness(async () => { throw new Error('PRIVATE') }); h.fill(); await h.submit()
  assert.match(h.alert(), /could not confirm/); assert.equal(h.calls.length, 1)
  assert.equal(h.field('name').props.value, ' Applicant ')
  await h.submit(); assert.equal(h.calls.length, 2)
})

test('populated honeypot is preserved for relay rejection', async () => {
  const h = harness(async () => response(422)); h.fill(); h.fill({ website: 'bot' }); await h.submit()
  assert.equal(JSON.parse(h.calls[0][1].body).website, 'bot')
  assert.equal(h.field('website').props.value, 'bot')
})

test('unmount aborts request and suppresses stale updates', async () => {
  let release
  const h = harness(() => new Promise(resolve => { release = resolve })); h.fill()
  const pending = h.submit(); h.unmount(); const updates = h.updates()
  assert.equal(h.calls[0][1].signal.aborted, true)
  release(response()); await pending
  assert.equal(h.updates(), updates)
})

test('public source has no storage, authenticated imports or additional endpoint', () => {
  assert.doesNotMatch(source, /localStorage|sessionStorage|console\.|AuthProvider|from ['"].*api\//)
  assert.deepEqual([...source.matchAll(/fetch\(['"]([^'"]+)/g)].map(match => match[1]), ['/api/demo-request'])
})
