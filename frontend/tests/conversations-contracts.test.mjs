import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createThread, listThreads, getThread, getMessages, getApprovals, invoke, resume, expire, recover, coherentBatch, validProposal, expiredProposal, isInvocation } from '../src/api/threads.ts'
import { returnPath } from '../src/auth/returnPath.ts'
const id = '12345678-1234-1234-1234-123456789abc', run = '12345678-1234-1234-1234-123456789abd', approval = '12345678-1234-1234-1234-123456789abe'
const thread = { id, agent_id: id, status: 'waiting_approval', run_id: run, execution_outcome: null, execution_error_code: null, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' }
const row = { id: approval, tool_name: 'send_email', arguments: { to: 'a', subject: 'b', body: 'c' }, status: 'pending', expired: false, expires_at: '2099-01-01T00:00:00Z', decided_at: null, execution_started_at: null, executed_at: null, delivery_mode: 'simulated', delivery_outcome: null }
const realRow = { ...row, arguments: { to: 'verified@example.com', subject: 'Hello team', body: 'Line 1\nLine 2\tOK' }, delivery_mode: 'real' }
const batch = { thread_id: id, run_id: run, status: 'waiting_approval', actionable: true, approvals: [row] }
const calls = []
const request = async (path, options, spec) => { calls.push([path, options, spec]); return undefined }

test('nine conversation routes use expected methods, statuses and idempotency headers', async () => {
  calls.length = 0
  await listThreads(request); await createThread(request, id); await getThread(request, id); await getMessages(request, id); await getApprovals(request, id)
  await invoke(request, id, 'hello', 'key-1'); await resume(request, id, run, [approval], true, 'key-2'); await expire(request, id, run, [approval], 'key-3'); await recover(request, id, run)
  assert.deepEqual(calls.map(([p, o, s]) => [p, o.method ?? 'GET', s.expectedStatus]), [
    ['/threads?limit=50&offset=0', 'GET', 200], ['/threads', 'POST', 201], [`/threads/${id}`, 'GET', 200], [`/threads/${id}/messages?limit=50&offset=0`, 'GET', 200], [`/threads/${id}/approvals`, 'GET', 200], [`/threads/${id}/invoke`, 'POST', 200], [`/threads/${id}/resume`, 'POST', 200], [`/threads/${id}/approvals/expire`, 'POST', 200], [`/threads/${id}/recover`, 'POST', 200],
  ])
  assert.deepEqual(calls.slice(5, 8).map(c => c[1].headers['Idempotency-Key']), ['key-1', 'key-2', 'key-3'])
  assert.deepEqual(JSON.parse(calls[6][1].body), { run_id: run, approval_ids: [approval], decision: true })
  assert.equal(calls[8][1].headers, undefined)
})

test('contract validators reject malformed responses and invalid inputs', async () => {
  calls.length = 0
  await getThread(request, id); await getApprovals(request, id); await invoke(request, id, 'hello', 'key'); await resume(request, id, run, [approval], true, 'key-r')
  assert.equal(calls[0][2].validate(thread), true)
  assert.equal(calls[0][2].validate({ ...thread, id: run }), false)
  assert.equal(calls[1][2].validate(batch), true)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [realRow] }), true)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [{ ...row, tool_name: 'search_knowledge_base', arguments: {}, delivery_mode: null, delivery_outcome: null }] }), true)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [{ ...row, delivery_mode: null }] }), false)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [{ ...row, tool_name: 'search_knowledge_base', delivery_mode: 'simulated' }] }), false)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [{ ...realRow, delivery_outcome: 'simulated' }] }), false)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [{ ...row, delivery_outcome: 'provider_accepted' }] }), false)
  assert.equal(calls[1][2].validate({ ...batch, approvals: [{ ...row, expires_at: 'invalid' }] }), false)
  assert.equal(calls[2][2].validate({ thread_id: id, run_id: run, status: 'waiting_approval', approval_ids: [approval] }), true)
  assert.equal(calls[3][2].validate({ thread_id: id, run_id: run, status: 'idle', approval_decision: true, email_deliveries: [{ approval_id: approval, delivery_mode: 'real', delivery_outcome: 'provider_accepted' }] }), true)
  assert.equal(calls[3][2].validate({ thread_id: id, run_id: run, status: 'idle', approval_decision: true, email_deliveries: [{ approval_id: approval, delivery_mode: 'simulated', delivery_outcome: 'provider_accepted' }] }), false)
  assert.equal(calls[3][2].validate({ thread_id: id, run_id: run, status: 'idle', approval_decision: true, email_deliveries: [{ approval_id: id, delivery_mode: 'real', delivery_outcome: 'provider_accepted' }] }), false)
  assert.equal(calls[3][2].validate({ thread_id: id, run_id: run, status: 'idle', approval_decision: true, email_deliveries: [{ approval_id: approval, delivery_mode: 'real', delivery_outcome: 'provider_accepted' }, { approval_id: approval, delivery_mode: 'real', delivery_outcome: 'provider_accepted' }] }), false)
  assert.equal(isInvocation({ thread_id: id, run_id: run, status: 'idle', assistant_response: null, sources: [{ reference: '[S1]', chunk_id: id, upload_id: null, filename: 'safe', page_number: 1, chunk_index: 0 }] }), true)
  assert.equal(isInvocation({ thread_id: id, run_id: run, status: 'idle', assistant_response: null, sources: [{ reference: '<html>' }] }), false)
  for (const fn of [() => getThread(request, '../bad'), () => listThreads(request, 101, 0), () => getMessages(request, id, 50, 10001), () => invoke(request, id, '  ', 'key'), () => resume(request, id, run, [approval, approval], true, 'key'), () => expire(request, id, run, [approval], 'bad key')]) assert.throws(fn)
})

test('approval coherence and expiry fail closed', () => {
  assert.equal(coherentBatch(thread, batch), true)
  assert.equal(coherentBatch(thread, { ...batch, run_id: id }), false)
  assert.equal(coherentBatch(thread, { ...batch, approvals: [row, row] }), false)
  assert.equal(coherentBatch(thread, { ...batch, approvals: [{ ...row, status: 'approved' }] }), false)
  assert.equal(coherentBatch(thread, { ...batch, approvals: [{ ...row, delivery_outcome: 'simulated' }] }), false)
  assert.equal(validProposal(row), true)
  assert.equal(validProposal(realRow), true)
  assert.equal(validProposal({ ...realRow, arguments: { ...realRow.arguments, to: 'a@example.com, b@example.com' } }), false)
  assert.equal(validProposal({ ...realRow, arguments: { ...realRow.arguments, to: `${'a'.repeat(250)}@x.com` } }), false)
  assert.equal(validProposal({ ...realRow, arguments: { ...realRow.arguments, subject: 's'.repeat(201) } }), false)
  assert.equal(validProposal({ ...realRow, arguments: { ...realRow.arguments, subject: 'bad\nsubject' } }), false)
  assert.equal(validProposal({ ...realRow, arguments: { ...realRow.arguments, body: 'b'.repeat(4001) } }), false)
  assert.equal(validProposal({ ...realRow, arguments: { ...realRow.arguments, body: '   ' } }), false)
  assert.equal(validProposal({ ...row, arguments: { to: 'a' } }), false)
  assert.equal(validProposal({ ...row, delivery_mode: null }), false)
  assert.equal(validProposal({ ...row, tool_name: 'other' }), false)
  assert.equal(expiredProposal({ ...row, expired: true }), true)
  assert.equal(expiredProposal({ ...row, expires_at: '2000-01-01T00:00:00Z' }), true)
  assert.equal(returnPath(`/workspace/conversations/${id}`), `/workspace/conversations/${id}`)
  assert.equal(returnPath('/workspace/conversations/../account'), '/workspace')
})
