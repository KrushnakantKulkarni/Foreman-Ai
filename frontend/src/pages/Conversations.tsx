import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { listAgents } from '../api/agents'
import { isAgentId, normalizeId, type AgentResponse } from '../api/contracts'
import { ApiError, safeMessage } from '../api/errors'
import { coherentBatch, createThread, expiredProposal, expire, getApprovals, getMessages, getThread, invoke, listThreads, recover, resume, validEmailArguments, validProposal, type Approvals, type EmailDelivery, type EmailDeliveryMode, type EmailDeliveryOutcome, type Message, type Source, type Thread } from '../api/threads'
import { useAuth } from '../auth/useAuth'
import type { AuthState } from '../auth/types'
import { guardMutation, invokeRetryScope, operationState, OperationGuardError, readRetryUntil, recoveryState, subscribeOperations, subscribeRetry, writeRetryUntil, type OperationState } from '../auth/mutationGuard'
import './Conversations.css'

const pageSize = 50
class ReviewError extends Error {}
const invocationAllowed = (state: AuthState, now: number) => state.status === 'authenticated' && state.user.can_invoke && (state.user.is_owner || state.user.is_demo && state.user.demo_expires_at !== null && Date.parse(state.user.demo_expires_at) > now)
const messageFor = (e: unknown) => {
  if (e instanceof ReviewError || e instanceof OperationGuardError) return e.message
  if (!(e instanceof ApiError)) return safeMessage(e)
  const messages: Record<string, string> = {
    thread_not_found: 'This conversation is unavailable.', agent_not_found: 'This agent is unavailable.', thread_busy: 'Execution is in progress. Refresh to check its state.', history_unavailable: 'Conversation history is temporarily unavailable. Refresh to try again.',
    execution_run_mismatch: 'The execution changed. Refresh before continuing.', execution_not_recoverable: 'This execution cannot be recovered here.', checkpoint_inconsistent: 'Recovery cannot proceed because the saved execution state is inconsistent.', approval_not_resumable: 'This approval batch is no longer available. Refresh to review the current state.', thread_not_waiting: 'This conversation is no longer awaiting approval.', unsupported_history: 'The saved history is not supported for execution.', unsupported_agent_tools: 'The configured provider does not support this agent’s tools.',
    demo_required: 'Invocation permission is required. Request demo access to continue.', demo_expired: 'Your demo access has expired. Request demo access to continue.', idempotency_conflict: 'This operation key conflicts with a different request. Reconcile the conversation before continuing.', idempotency_in_progress: 'This operation is still in progress. Reconcile the conversation before continuing.', idempotency_failed: 'The operation failed. Reconcile the conversation before continuing.', idempotency_outcome_unknown: 'The operation outcome is unknown. Reconcile the conversation before continuing.', user_budget_exceeded: 'Your execution budget has been reached.', platform_budget_exceeded: 'The platform execution budget has been reached.', budget_reservation_uncertain: 'The budget reservation outcome is uncertain. Reconcile before continuing.', invoke_timeout: 'The invocation timed out; its outcome is uncertain.', execution_timeout: 'Execution timed out; its outcome is uncertain.', resume_timeout: 'The approval operation timed out; its outcome is uncertain.', llm_not_configured: 'The execution provider is not configured.',
    email_demo_required: 'Real email delivery requires active demo access. Request demo access to continue.', email_recipient_not_authorized: 'This recipient is not authorized for real email delivery. Real delivery requires your verified demo account address.', email_invalid_payload: 'This email proposal does not meet delivery limits (single recipient up to 255 characters, printable subject up to 200 characters, plain-text body up to 4,000 characters, all nonblank).', email_user_quota_exhausted: 'Your demo email allowance is exhausted (1 admitted real-send attempt per approved demo user).', email_daily_quota_exhausted: 'The daily email delivery limit has been reached (3 admitted real-send attempts per UTC day). Try again after midnight UTC.', email_delivery_disabled: 'Live email delivery is currently disabled. No real email was sent.', email_delivery_uncertain: 'Email delivery outcome is uncertain. Do not retry; refresh approval status and await operator reconciliation.',
  }
  return messages[e.problem.code ?? ''] ?? safeMessage(e)
}
const demoAccessCodes = new Set(['demo_required', 'demo_expired', 'email_demo_required'])
const modeLabel = (mode: EmailDeliveryMode) => mode === 'real' ? 'Real email' : 'Simulated email'
const outcomeMeta: Record<EmailDeliveryOutcome, { label: string; className: string; detail: string }> = {
  simulated: { label: 'Simulated', className: 'email-badge email-badge--simulated', detail: 'Simulated result recorded; no external email provider was contacted.' },
  provider_accepted: { label: 'Accepted by email provider', className: 'email-badge email-badge--accepted', detail: 'The email provider accepted the request for processing. This does not confirm inbox delivery.' },
  rejected: { label: 'Rejected', className: 'email-badge email-badge--rejected', detail: 'This email proposal was rejected; no email was sent.' },
  uncertain: { label: 'Outcome uncertain', className: 'email-badge email-badge--uncertain', detail: 'Email delivery may have occurred. Do not retry; refresh approval status and await operator reconciliation.' },
}
const uncertain = (e: unknown) => !(e instanceof ReviewError || e instanceof OperationGuardError) && (!(e instanceof ApiError) || e.problem.status >= 500 || e.problem.code === 'invalid_response' || ['idempotency_conflict', 'idempotency_in_progress', 'idempotency_failed', 'idempotency_outcome_unknown', 'budget_reservation_uncertain', 'email_delivery_uncertain'].includes(e.problem.code ?? ''))
function useOperationState(identity: string, scope: string, reader: (identity: string, scope: string) => OperationState = operationState): OperationState {
  const [status, setStatus] = useState<OperationState>('unavailable')
  useEffect(() => {
    if (!scope) return
    let active = true
    const update = () => { if (active) setStatus(reader(identity, scope)) }
    const unsubscribe = subscribeOperations(update)
    void Promise.resolve().then(update)
    return () => { active = false; unsubscribe() }
  }, [identity, scope, reader])
  return status
}
function ErrorNotice({ error }: { error: unknown }) {
  const needsDemo = error instanceof ApiError && demoAccessCodes.has(error.problem.code ?? '')
  return <div className="ws-feedback" role="alert"><p>{messageFor(error)}</p>{needsDemo && <p><Link to="/request-demo">Request demo access</Link></p>}{error instanceof ApiError && error.problem.requestId && <p>Request ID: {error.problem.requestId}</p>}</div>
}

export function ConversationList() {
  const { request, state } = useAuth(); const navigate = useNavigate()
  const userId = state.status === 'authenticated' ? state.user.id : ''
  const marker = useOperationState(userId, 'creation')
  const [threads, setThreads] = useState<Thread[] | null>(null); const [threadsScope, setThreadsScope] = useState<string | null>(null); const [agents, setAgents] = useState<AgentResponse[]>([])
  const [agent, setAgent] = useState(''); const [offset, setOffset] = useState(0); const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false); const [loading, setLoading] = useState(true); const [version, setVersion] = useState(0)
  const lock = useRef(false); const alive = useRef(true)
  const scopeKey = `${userId}:${offset}`
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => {
    const c = new AbortController()
    Promise.resolve().then(() => { if (!c.signal.aborted) { setLoading(true); setError(null) } })
    Promise.all([listThreads(request, pageSize, offset, c.signal), listAgents(request, c.signal)])
      .then(([t, a]) => { if (!c.signal.aborted) { setThreads(t); setThreadsScope(scopeKey); setAgents(a); setLoading(false) } })
      .catch(e => { if (!c.signal.aborted) { setError(e); setLoading(false) } })
    return () => c.abort()
  }, [request, offset, version, scopeKey])
  async function create(e: FormEvent) {
    e.preventDefault(); if (lock.current || !agent || marker !== 'ready') return
    lock.current = true; setBusy(true); setError(null)
    try { const t = await guardMutation(userId, 'creation', 'create', null, sent => { sent(); return createThread(request, agent) }); if (alive.current) navigate(`/workspace/conversations/${t.id}`) }
    catch (cause) { if (alive.current) setError(cause) }
    finally { lock.current = false; if (alive.current) setBusy(false) }
  }
  const currentThreads = threadsScope === scopeKey ? threads : null
  const retry = () => setVersion(v => v + 1)
  return <><header className="ws-header"><div><p className="ws-label">03 / EXECUTION</p><h1>Conversations</h1></div></header>
    <section className="ws-panel"><h2>New conversation</h2><form className="ws-form" onSubmit={create}><label htmlFor="conversation-agent">Agent</label><select id="conversation-agent" value={agent} onChange={e => setAgent(e.target.value)}><option value="">Select an agent</option>{agents.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}</select><div><button className="ws-primary" disabled={!agent || busy || marker !== 'ready'}>Create conversation</button></div></form>{marker === 'blocked' && <p role="status">A previous creation is unresolved. Refresh the list to review it; the list cannot confirm which request created a conversation. Further creation is blocked.</p>}{marker === 'unavailable' && <p role="status">Operation protection is unavailable. Conversation creation is disabled.</p>}</section>
    {error != null && <ErrorNotice error={error} />}<section className="ws-panel"><div className="ws-panel-head"><h2>Conversation history</h2><button onClick={retry} disabled={busy || loading}>Refresh list</button></div>{loading && currentThreads === null ? <p role="status">Loading conversations…</p> : error != null && currentThreads === null ? <div role="alert"><p>Conversations could not be loaded.</p><button onClick={retry} disabled={busy || loading}>Try again</button></div> : currentThreads === null ? <p role="status">Loading conversations…</p> : currentThreads.length === 0 ? <p>No conversations on this page.</p> : <><ul className="ws-list">{currentThreads.map(t => <li key={t.id}><Link to={`/workspace/conversations/${t.id}`}><strong>{agents.find(a => a.id === t.agent_id)?.name ?? 'Agent'} / {t.id}</strong><span>{t.status} · {new Date(t.created_at).toLocaleString()}</span></Link></li>)}</ul>{error != null && <button onClick={retry} disabled={busy || loading}>Try again</button>}</>}<div className="ws-actions"><button disabled={offset === 0 || busy || loading} onClick={() => setOffset(n => Math.max(0, n - pageSize))}>Previous</button><span>Offset {offset}</span><button disabled={!currentThreads || currentThreads.length < pageSize || offset + pageSize > 10000 || busy || loading} onClick={() => setOffset(n => n + pageSize)}>Next</button></div></section></>
}

function ExecutionSnapshot({ thread, loading }: { thread: Thread; loading: boolean }) {
  const { status, run_id, execution_outcome, execution_error_code } = thread
  return <section className="ws-panel execution-snapshot" aria-labelledby="execution-snapshot-title">
    <h2 id="execution-snapshot-title">Execution state</h2>
    {loading && <p role="status">Refreshing execution state. Showing the last reported values.</p>}
    <dl className="execution-schematic">
      <div className={status === 'waiting_approval' ? 'execution-gate' : undefined}>
        <dt>{status === 'waiting_approval' ? 'Human authorization' : 'Thread status'}</dt>
        <dd>{status === 'waiting_approval' ? 'Waiting for approval' : status}</dd>
      </div>
      <div><dt>Run</dt><dd>{run_id ?? 'No run ID available'}</dd></div>
      <div><dt>Reported outcome</dt><dd>{execution_outcome ?? 'No outcome reported'}</dd></div>
    </dl>
    <p className="execution-record">Conversation: {thread.id}</p>
    {execution_error_code && <p className="execution-record">Execution error: {execution_error_code}</p>}
  </section>
}

export function ConversationDetail() {
  const { threadId: rawThreadId = '' } = useParams(); const { request, state } = useAuth()
  const validThreadId = isAgentId(rawThreadId)
  const threadId = validThreadId ? normalizeId(rawThreadId) : ''
  const userId = state.status === 'authenticated' ? state.user.id : ''
  const retryScope = invokeRetryScope(userId)
  const marker = useOperationState(userId, threadId)
  const recoverMarker = useOperationState(userId, threadId, recoveryState)
  const [thread, setThread] = useState<Thread | null>(null); const [messages, setMessages] = useState<Message[] | null>(null); const [approvals, setApprovals] = useState<Approvals | null>(null)
  const [offset, setOffset] = useState(0); const [draft, setDraft] = useState(''); const [mutationError, setMutationError] = useState<unknown>(null); const [historyError, setHistoryError] = useState<unknown>(null)
  const [refreshError, setRefreshError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false); const [loading, setLoading] = useState(validThreadId); const [unresolved, setUnresolved] = useState(false); const [reconciled, setReconciled] = useState(false)
  const [sources, setSources] = useState<{ run: string; items: Source[] } | null>(null); const [latestResponse, setLatestResponse] = useState<{ run: string; content: string } | null>(null); const [latestEmailDeliveries, setLatestEmailDeliveries] = useState<{ run: string; items: EmailDelivery[] } | null>(null)
  const [now, setNow] = useState(() => Date.now()); const [retryAt, setRetryAt] = useState(() => readRetryUntil(retryScope))
  const lock = useRef(false); const serial = useRef(0); const alive = useRef(true); const identity = useRef(state); const abortRef = useRef<AbortController | null>(null)
  useEffect(() => { identity.current = state }, [state])
  useEffect(() => {
    alive.current = true
    const sequence = serial
    return () => { alive.current = false; sequence.current++; abortRef.current?.abort() }
  }, [])
  useEffect(() => {
    const syncRetry = () => {
      const next = readRetryUntil(retryScope)
      setRetryAt(next)
      if (next > Date.now()) setNow(Date.now())
    }
    void Promise.resolve().then(syncRetry)
    return subscribeRetry(syncRetry)
  }, [retryScope])
  useEffect(() => {
    if (retryAt <= now) return
    const timer = window.setTimeout(() => { setNow(Date.now()) }, 1000)
    return () => window.clearTimeout(timer)
  }, [retryAt, now])
  const refresh = useCallback(async () => {
    if (!validThreadId) { setLoading(false); return }
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const seq = ++serial.current; setLoading(true); setReconciled(false)
    const current = () => alive.current && serial.current === seq && !controller.signal.aborted
    try {
      const first = await getThread(request, threadId, controller.signal)
      if (!current()) return
      const [history, batch] = await Promise.allSettled([getMessages(request, threadId, pageSize, offset, controller.signal), getApprovals(request, threadId, controller.signal)])
      if (!current()) return
      const last = await getThread(request, threadId, controller.signal)
      if (!current()) return
      setRefreshError(null)
      if (first.run_id !== last.run_id || first.status !== last.status) { setThread(last); setMessages(null); setApprovals(null); setHistoryError(new ReviewError('Execution changed while loading. Refresh to see current history.')); setSources(null); setLatestResponse(null); setLatestEmailDeliveries(null); return }
      setThread(last); setSources(old => old?.run === last.run_id ? old : null)
      setLatestResponse(old => old && last.run_id && normalizeId(old.run) === normalizeId(last.run_id) ? old : null)
      setLatestEmailDeliveries(old => old && last.run_id && normalizeId(old.run) === normalizeId(last.run_id) ? old : null)
      if (history.status === 'fulfilled') { setMessages(history.value); setHistoryError(null) } else { setMessages(null); setHistoryError(history.reason) }
      if (batch.status === 'fulfilled' && batch.value.run_id === last.run_id && batch.value.status === last.status) setApprovals(batch.value); else setApprovals(null)
      setReconciled(history.status === 'fulfilled' && batch.status === 'fulfilled' && batch.value.run_id === last.run_id && batch.value.status === last.status)
    } catch (e) { if (current()) { setThread(null); setMessages(null); setApprovals(null); setRefreshError(e) } }
    finally { if (current()) setLoading(false) }
  }, [request, threadId, offset, validThreadId])
  useEffect(() => {
    if (!validThreadId) return
    const sequence = serial; let canceled = false; void Promise.resolve().then(() => { if (!canceled) return refresh() }); return () => { canceled = true; sequence.current++; abortRef.current?.abort() }
  }, [refresh, validThreadId])
  if (!validThreadId) {
    return <><header className="ws-header"><div><p className="ws-label">EXECUTION / CONVERSATION</p><h1>Conversation</h1><Link to="/workspace/conversations">All conversations</Link></div></header>
      <div className="ws-feedback" role="alert"><p>Invalid conversation identifier. Check the address and try again.</p></div></>
  }
  const canInvoke = invocationAllowed(state, now)
  const coherent = thread !== null && coherentBatch(thread, approvals)
  const valid = coherent && approvals.approvals.every(validProposal)
  const allExpired = coherent && approvals.approvals.every(a => a.expired === true)
  const unexpired = coherent && approvals.approvals.every(a => !expiredProposal(a, now))
  const effectiveRetryAt = Math.max(retryAt, readRetryUntil(retryScope))
  const rateLimited = now < effectiveRetryAt
  const locked = busy || loading || unresolved || marker !== 'ready' || rateLimited
  const recoverLocked = busy || loading || marker === 'unavailable' || recoverMarker !== 'ready'
  function noteFailure(e: unknown) {
    setMutationError(e)
    if (uncertain(e)) { setUnresolved(true); setReconciled(false) }
    if (e instanceof ApiError && e.problem.status === 429 && e.problem.retryAfter) {
      const next = writeRetryUntil(retryScope, e.problem.retryAfter)
      setRetryAt(next)
      setNow(Date.now())
    }
  }
  async function runMutation(operation: 'invoke' | 'approve' | 'reject' | 'expire' | 'recover', runId: string | null, action: (sent: () => void) => Promise<void>) {
    if (lock.current || (operation === 'recover' ? recoverMarker !== 'ready' || marker === 'unavailable' : marker !== 'ready')) return
    lock.current = true; setBusy(true); setMutationError(null); setSources(null)
    try { await guardMutation(userId, threadId, operation, runId, action) } catch (e) { if (alive.current) noteFailure(e) }
    finally { if (alive.current) { await refresh(); setBusy(false) } lock.current = false }
  }
  async function send(e: FormEvent) {
    e.preventDefault()
    const currentRetryAt = Math.max(retryAt, readRetryUntil(retryScope))
    if (!thread || locked || Date.now() < currentRetryAt || !canInvoke || thread.status !== 'idle' || !draft.trim() || Array.from(draft).length > 20000) return
    const text = draft
    await runMutation('invoke', thread.run_id, async sent => {
      sent()
      const result = await invoke(request, thread.id, text, crypto.randomUUID())
      if (!alive.current) return
      setDraft('')
      if (result.status === 'idle') {
        if (result.sources) setSources({ run: result.run_id, items: result.sources })
        if (typeof result.assistant_response === 'string' && result.assistant_response.length > 0) setLatestResponse({ run: result.run_id, content: result.assistant_response })
      }
    })
  }
  async function decide(kind: 'approve' | 'reject' | 'expire') {
    if (!thread || !approvals || !coherent || locked || (kind === 'approve' && (!canInvoke || !valid || !unexpired || !approvals.actionable)) || (kind === 'expire' && !allExpired)) return
    await runMutation(kind, thread.run_id, async sent => {
      const [latestThread, latest] = await Promise.all([getThread(request, thread.id), getApprovals(request, thread.id)])
      if (!alive.current) return
      if (JSON.stringify(latest) !== JSON.stringify(approvals) || latestThread.run_id !== thread.run_id || latestThread.status !== thread.status || !coherentBatch(latestThread, latest)) throw new ReviewError('The proposal changed. Review it again before deciding.')
      const currentTime = Date.now()
      if (kind === 'approve' && (!latest.actionable || !latest.approvals.every(a => validProposal(a) && !expiredProposal(a, currentTime)) || !invocationAllowed(identity.current, currentTime))) throw new ReviewError('Approval is no longer available.')
      if (kind === 'expire' && !latest.approvals.every(a => a.expired === true)) throw new ReviewError('The batch is not fully expired.')
      const hasRealEmail = latest.approvals.some(a => a.tool_name === 'send_email' && a.delivery_mode === 'real')
      if (!window.confirm(kind === 'approve' ? (hasRealEmail ? 'Approve this real email proposal batch? Approval will attempt delivery to the single verified recipient. Provider acceptance does not confirm inbox delivery.' : 'Approve this complete simulated proposal batch?') : kind === 'reject' ? 'Reject this complete proposal batch?' : 'Resolve this fully expired proposal batch?')) return
      if (kind === 'approve' && (!latest.approvals.every(a => !expiredProposal(a)) || !invocationAllowed(identity.current, Date.now()))) throw new ReviewError('Approval is no longer available.')
      const ids = latest.approvals.map(a => a.id); const run = latest.run_id!
      sent()
      if (kind === 'expire') await expire(request, thread.id, run, ids, crypto.randomUUID())
      else {
        const result = await resume(request, thread.id, run, ids, kind === 'approve', crypto.randomUUID())
        if (alive.current && result?.email_deliveries?.length) setLatestEmailDeliveries({ run: result.run_id, items: result.email_deliveries })
      }
    })
  }
  async function doRecover() {
    if (!thread || recoverLocked || thread.status !== 'blocked' || !thread.run_id || thread.execution_error_code === 'interrupted_execution') return
    if (!window.confirm('Recover this blocked execution? Earlier side effects may still have occurred.')) return
    await runMutation('recover', thread.run_id, async sent => { sent(); await recover(request, thread.id, thread.run_id!) })
  }
  const latestInHistory = !!latestResponse && messages !== null && (messages.length < pageSize ? messages.some(m => m.role === 'assistant' && m.content === latestResponse.content) : messages.at(-1)?.role === 'assistant' && messages.at(-1)?.content === latestResponse.content)
  return <><header className="ws-header"><div><p className="ws-label">EXECUTION / CONVERSATION</p><h1>Execution Room</h1><Link to="/workspace/conversations">All conversations</Link></div><button onClick={() => void refresh()} disabled={busy || loading}>Refresh state</button></header>
    {mutationError != null && <ErrorNotice error={mutationError} />}{refreshError != null && <ErrorNotice error={refreshError} />}{marker === 'blocked' && <div className="ws-feedback" role="alert">An operation for this conversation is unresolved. Refresh the thread, approval details and history to review its state. An idle state does not confirm the operation outcome, so further mutations remain blocked.</div>}{marker === 'unavailable' && <div className="ws-feedback" role="alert">Operation protection is unavailable. Mutations are disabled.</div>}{unresolved && <div className="ws-feedback" role="alert"><p>The operation outcome is uncertain. An idle state alone does not prove it did not execute. Review the authoritative state and history before another action. The same operation cannot be resubmitted here while its outcome remains uncertain.</p><button disabled={!reconciled || busy} onClick={() => setUnresolved(false)}>I reviewed the refreshed state</button></div>}
    {loading && !thread ? <p role="status">Loading conversation…</p> : !thread ? <p>Conversation unavailable.</p> : <div className="conversation-layout"><ExecutionSnapshot thread={thread} loading={loading} />
      {thread.status === 'waiting_approval' && <section className="conversation-authorization" aria-labelledby="conversation-authorization-title"><h2 id="conversation-authorization-title">Human authorization required</h2>{!approvals ? <p>{loading ? "Refreshing approval details…" : "Approval details are unavailable. Refresh to review."}</p> : <>{!coherent && <p>Approval details are incomplete or inconsistent. Refresh to review.</p>}{approvals.approvals.map(a => {
        const isEmail = a.tool_name === 'send_email' && a.delivery_mode !== null
        const real = a.delivery_mode === 'real'
        const hasValidEmail = isEmail && validProposal(a)
        const cardClass = isEmail ? `conversation-proposal conversation-proposal--${a.delivery_mode}` : 'conversation-proposal'
        return <article className={cardClass} key={a.id}><h3>{a.tool_name}</h3>{isEmail && <div className="email-badges"><span className={`email-badge email-badge--${a.delivery_mode}`}>{modeLabel(a.delivery_mode!)}</span></div>}<p>Status: {a.status}</p><p>Expires: {new Date(a.expires_at).toLocaleString()}{expiredProposal(a, now) ? ' (expired)' : ''}</p>{hasValidEmail ? <><p className="email-delivery-note">{real ? 'Real email proposal: approval will attempt delivery to the single verified recipient through the email provider. Provider acceptance does not confirm inbox delivery.' : 'Simulated email proposal: no external email provider will be contacted.'}</p><dl><dt>Delivery mode</dt><dd>{modeLabel(a.delivery_mode!)}</dd><dt>To</dt><dd>{a.arguments.to}</dd><dt>Subject</dt><dd>{a.arguments.subject}</dd><dt>Body</dt><dd>{a.arguments.body}</dd></dl></> : <p>Proposal details are unsupported or incomplete; approval is disabled.</p>}{a.decided_at && <p>Decided: {new Date(a.decided_at).toLocaleString()}</p>}{a.execution_started_at && <p>Execution started: {new Date(a.execution_started_at).toLocaleString()}</p>}{a.executed_at && <p>Execution recorded: {new Date(a.executed_at).toLocaleString()}</p>}</article>
      })}<div className="ws-actions"><button className="ws-primary" disabled={locked || !canInvoke || !valid || !unexpired || !approvals.actionable} onClick={() => void decide('approve')}>Approve batch</button><button disabled={locked || !coherent} onClick={() => void decide('reject')}>Reject batch</button><button disabled={locked || !coherent || !allExpired} onClick={() => void decide('expire')}>Resolve expired batch</button></div></>}</section>}
      <section className="ws-panel conversation-history"><div className="ws-panel-head"><h2>Messages</h2></div>{historyError != null ? <ErrorNotice error={historyError} /> : messages === null ? <p role="status">Loading history…</p> : messages.length ? <ol className="conversation-messages">{messages.map((m, i) => <li key={i}><strong>{m.role === 'user' ? 'You' : 'Assistant'}</strong><p>{m.content}</p></li>)}</ol> : <p>No messages on this page.</p>}
      {latestResponse && thread.run_id && normalizeId(latestResponse.run) === normalizeId(thread.run_id) && !latestInHistory && <section className="conversation-latest-response" aria-label="Latest assistant response"><h3>Latest response</h3><p>{latestResponse.content}</p></section>}
      <div className="ws-actions"><button disabled={offset === 0 || loading || busy} onClick={() => setOffset(n => Math.max(0, n - pageSize))}>Previous messages</button><span>Offset {offset}</span><button disabled={!messages || messages.length < pageSize || offset + pageSize > 10000 || loading || busy} onClick={() => setOffset(n => n + pageSize)}>Next messages</button></div>
      <form className="ws-form conversation-composer" onSubmit={send}><label htmlFor="conversation-message">Message</label><textarea id="conversation-message" value={draft} onChange={e => setDraft(e.target.value)} rows={4} maxLength={40000} /><p>Up to 20,000 characters. Responses are not streamed.</p><div><button className="ws-primary" disabled={locked || !canInvoke || thread.status !== 'idle' || !draft.trim() || Array.from(draft).length > 20000}>{busy ? 'Working…' : 'Send message'}</button></div></form>{!canInvoke && <p>Invocation permission is required to send messages or approve proposals. <Link to="/request-demo">Request demo access</Link> · <Link to="/account">Account and access</Link></p>}{rateLimited && <p role="status">Rate limit: wait {Math.ceil((effectiveRetryAt - now) / 1000)} seconds before trying again.</p>}</section>
      <aside className="ws-panel conversation-evidence"><h2>Execution evidence</h2>{thread.status === 'running' && <p>Execution is in progress. Refresh to check its state.</p>}{thread.status === 'blocked' && <><p>Execution is blocked. Recovery does not establish whether earlier side effects occurred.</p>{thread.execution_error_code === 'interrupted_execution' ? <p>This interruption requires operator maintenance.</p> : thread.run_id && <button disabled={recoverLocked} onClick={() => void doRecover()}>Recover execution</button>}</>}
      {loading && thread.status !== 'waiting_approval' && <p role="status">Refreshing execution evidence…</p>}
      {!loading && thread.status !== 'waiting_approval' && !approvals && <p role="status">Saved email outcomes are unavailable. Refresh to review.</p>}
      {!loading && thread.status !== 'waiting_approval' && (() => {
        const persisted = approvals?.approvals.filter(a => a.tool_name === 'send_email' && a.delivery_mode !== null && a.delivery_outcome !== null) ?? []
        const immediate = !persisted.length && latestEmailDeliveries && thread.run_id && normalizeId(latestEmailDeliveries.run) === normalizeId(thread.run_id) ? latestEmailDeliveries.items : []
        if (!persisted.length && !immediate.length) return approvals ? <p>No email delivery outcomes reported.</p> : null
        return <section className="conversation-deliveries"><h3>Email delivery results</h3>{persisted.length > 0 ? persisted.map(a => {
          const outcome = outcomeMeta[a.delivery_outcome!]
          const hasArgs = a.delivery_mode !== null && validEmailArguments(a.delivery_mode, a.arguments)
          return <article className={`conversation-proposal conversation-proposal--${a.delivery_mode}`} key={a.id}><h4>{a.tool_name}</h4><div className="email-badges"><span className={`email-badge email-badge--${a.delivery_mode}`}>{modeLabel(a.delivery_mode!)}</span><span className={outcome.className}>{outcome.label}</span></div><p className="email-delivery-note">{outcome.detail}</p><dl><dt>Delivery mode</dt><dd>{modeLabel(a.delivery_mode!)}</dd><dt>Delivery outcome</dt><dd>{outcome.label}</dd>{hasArgs && <><dt>To</dt><dd>{a.arguments.to}</dd><dt>Subject</dt><dd>{a.arguments.subject}</dd><dt>Body</dt><dd>{a.arguments.body}</dd></>}</dl>{a.decided_at && <p>Decided: {new Date(a.decided_at).toLocaleString()}</p>}{a.executed_at && <p>Execution recorded: {new Date(a.executed_at).toLocaleString()}</p>}</article>
        }) : immediate.map(d => {
          const outcome = outcomeMeta[d.delivery_outcome]
          return <article className={`conversation-proposal conversation-proposal--${d.delivery_mode}`} key={d.approval_id}><h4>send_email</h4><div className="email-badges"><span className={`email-badge email-badge--${d.delivery_mode}`}>{modeLabel(d.delivery_mode)}</span><span className={outcome.className}>{outcome.label}</span></div><p className="email-delivery-note">{outcome.detail}</p><dl><dt>Delivery mode</dt><dd>{modeLabel(d.delivery_mode)}</dd><dt>Delivery outcome</dt><dd>{outcome.label}</dd></dl></article>
        })}</section>
      })()}
      {sources && sources.run === thread.run_id && sources.items.length > 0 && <section className="conversation-sources"><h3>Sources for this run</h3><ul>{sources.items.map(s => <li key={s.reference}>{s.reference} {s.filename} · {s.page_number !== null ? `Page ${s.page_number} · ` : ''}Chunk {s.chunk_index}</li>)}</ul></section>}</aside></div>}</>
}
