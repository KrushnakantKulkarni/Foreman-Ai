import { test } from 'node:test'
import assert from 'node:assert/strict'
import { isAgentResponse } from '../src/api/contracts.ts'
import { listAgents, getAgent, createAgent, updateAgent, deleteAgent } from '../src/api/agents.ts'
import { safeMessage } from '../src/api/errors.ts'
import { returnPath } from '../src/auth/returnPath.ts'

const value = { id: '12345678-1234-1234-1234-123456789abc', name: 'Agent', instructions: 'Instructions', allowed_tools: [], created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }

test('agent response validation rejects malformed fields', () => {
  assert.equal(isAgentResponse(value), true)
  assert.equal(isAgentResponse({ ...value, allowed_tools: [1] }), false)
  assert.equal(isAgentResponse({ ...value, updated_at: 'invalid' }), false)
  assert.equal(isAgentResponse({ ...value, id: '../account' }), false)
  assert.equal(isAgentResponse({ ...value, id: 'not-a-uuid' }), false)
})

test('agent routes specify methods, status codes and safe identifiers', async () => {
  const calls = []
  const request = async (...args) => { calls.push(args) }
  await listAgents(request)
  await getAgent(request, value.id)
  await createAgent(request, { name: value.name, instructions: value.instructions, allowed_tools: [] })
  await updateAgent(request, value.id, { name: 'Updated' })
  await deleteAgent(request, value.id)
  assert.deepEqual(calls.map(([path, options, spec]) => [path, options.method ?? 'GET', spec.expectedStatus]), [
    ['/agents', 'GET', 200], [`/agents/${value.id}`, 'GET', 200], ['/agents', 'POST', 201],
    [`/agents/${value.id}`, 'PATCH', 200], [`/agents/${value.id}`, 'DELETE', 204],
  ])
  for (const call of [() => getAgent(request, '../auth/me'), () => updateAgent(request, 'bad', {}), () => deleteAgent(request, 'bad')]) {
    assert.throws(call, error => { assert.match(safeMessage(error), /Invalid agent identifier/); return true })
  }
  assert.equal(calls.length, 5)
})

test('return paths only allow recognized protected destinations', () => {
  assert.equal(returnPath(`/workspace/agents/${value.id}/edit`), `/workspace/agents/${value.id}/edit`)
  assert.equal(returnPath('/account'), '/account')
  for (const bad of ['//evil.example', 'https://evil.example', '/workspace/../account', '/workspace/agents/../edit', '/workspace?next=//evil.example']) {
    assert.equal(returnPath(bad), '/workspace')
  }
})
