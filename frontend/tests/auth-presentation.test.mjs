import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'

const jsx = { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) }
let visible = false
const exports = {}
const source = readFileSync(new URL('../src/components/public/FormField.tsx', import.meta.url), 'utf8')
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
vm.runInNewContext(code, { exports, require: (name) => {
  if (name === 'react/jsx-runtime') return jsx
  if (name === 'react') return { useState: () => [visible, (update) => { visible = update(visible) }] }
  if (name === 'lucide-react') return { Mail: 'mail-icon', LockKeyhole: 'lock-icon' }
  throw new Error(`Unexpected import: ${name}`)
} })

test('decorative field icons preserve labels and error associations', () => {
  const tree = exports.FormField({ label: 'Email', name: 'email', icon: 'email', error: 'Invalid email' })
  const [label, wrap, error] = tree.props.children
  const [icon, , input] = wrap.props.children
  assert.equal(label.props.htmlFor, 'email')
  assert.equal(icon.props['aria-hidden'], 'true')
  assert.equal(input.props.id, 'email')
  assert.equal(input.props['aria-describedby'], error.props.id)
})

test('password visibility button toggles type and accessible state', () => {
  visible = false
  let field = exports.PasswordField({ label: 'Password', name: 'password' })
  assert.equal(field.props.type, 'password')
  assert.equal(field.props.suffix.props['aria-label'], 'Show password')
  assert.equal(field.props.suffix.props.type, 'button')
  field.props.suffix.props.onClick()
  field = exports.PasswordField({ label: 'Password', name: 'password' })
  assert.equal(field.props.type, 'text')
  assert.equal(field.props.suffix.props['aria-pressed'], true)
  assert.equal(field.props.suffix.props['aria-label'], 'Hide password')
})
