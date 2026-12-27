import { useEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { decideDemoRequest, listDemoRequests, type PendingDemoRequest } from '../api/demo'
import { ApiError, safeMessage } from '../api/errors'
import { demoDecisionCompleted, guardMutation, operationState, subscribeOperations, OperationGuardError } from '../auth/mutationGuard'
import { useAuth } from '../auth/useAuth'
import type { AuthenticatedRequest } from '../api/agents'

const scope = (id: string) => `owner:${id}`
const ownerDenied = (error: unknown) => error instanceof ApiError && error.problem.status === 403 && error.problem.code === 'owner_required'
const definitive = (error: unknown) => error instanceof ApiError && ((error.problem.status === 404 && error.problem.code === 'demo_request_not_found') || (error.problem.status === 409 && ['demo_request_already_decided', 'demo_account_not_found'].includes(error.problem.code ?? '')))
function message(error: unknown) {
  if (error instanceof OperationGuardError) return error.message
  if (error instanceof ApiError) {
    if (error.problem.code === 'demo_request_not_found') return 'This request is unavailable. Refresh the pending list.'
    if (error.problem.code === 'demo_request_already_decided') return 'This request was already decided. The earlier decision is not shown here.'
    if (error.problem.code === 'demo_account_not_found') return 'The applicant must register an account before approval.'
  }
  return safeMessage(error)
}

export default function Owner() {
  const { state, request, revalidateOwner } = useAuth()
  if (state.status !== 'authenticated' || !state.user.is_owner) return <><h1>Owner management</h1><p role="alert">Owner access is required.</p></>
  return <OwnerPanel key={state.user.id} identity={state.user.id} request={request} revalidateOwner={revalidateOwner} />
}

export function OwnerPanel({ identity, request, revalidateOwner }: { identity: string; request: AuthenticatedRequest; revalidateOwner: () => Promise<void> }) {
  const [page, setPage] = useState(0)
  const [revision, setRevision] = useState(0)
  const [result, setResult] = useState<{ page: number; items: PendingDemoRequest[] } | null>(null)
  const items = result?.page === page ? result.items : null
  const [error, setError] = useState<unknown>(null)
  const [loadError, setLoadError] = useState<unknown>(null)
  const [feedback, setFeedback] = useState('')
  const [denied, setDenied] = useState(false)
  const [selection, setSelection] = useState<{ item: PendingDemoRequest; decision: 'approve' | 'deny' } | null>(null)
  const [busy, setBusy] = useState(false)
  const [, updateProtection] = useState(0)
  const alive = useRef(true); const revoked = useRef(false)
  const lock = useRef(false); const dialog = useRef<HTMLDialogElement>(null); const trigger = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const openRequest = useRef<string | null>(null)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => subscribeOperations(() => {
    if (!lock.current && openRequest.current && demoDecisionCompleted(identity, openRequest.current)) {
      trigger.current = null
      dialog.current?.close()
    }
    updateProtection(n => n + 1)
  }), [identity])
  useEffect(() => {
    if (!identity || denied) return
    const controller = new AbortController()
    void Promise.resolve().then(() => { if (!controller.signal.aborted) { setResult(null); setLoadError(null) } }).then(() => {
      if (controller.signal.aborted || revoked.current) return null
      return listDemoRequests(request, 50, page, controller.signal)
    }).then(value => {
      if (value === null || controller.signal.aborted || revoked.current) return
      if (value.length === 0 && page > 0) { setPage(n => Math.max(0, n - 50)); return }
      setResult({ page, items: value })
    }).catch(cause => {
      if (controller.signal.aborted || revoked.current) return
      if (ownerDenied(cause)) {
        revoked.current = true; setResult(null); setSelection(null); setDenied(true)
        void revalidateOwner()
      }
      else setLoadError(cause)
    })
    return () => controller.abort()
  }, [identity, request, page, revision, denied, revalidateOwner])

  function open(item: PendingDemoRequest, decision: 'approve' | 'deny', button: HTMLButtonElement) {
    if (busy || revoked.current || demoDecisionCompleted(identity, item.id) || operationState(identity, scope(item.id)) !== 'ready') return
    trigger.current = button; openRequest.current = item.id
    flushSync(() => setSelection({ item, decision })); dialog.current?.showModal()
  }
  async function decide() {
    if (!selection || !dialog.current?.open || !identity || revoked.current || lock.current) return
    const { item, decision } = selection
    lock.current = true; setBusy(true); setError(null); setFeedback('')
    try {
      await guardMutation(identity, scope(item.id), decision === 'approve' ? 'demo_approve' : 'demo_deny', null, sent => {
        if (!alive.current || revoked.current) throw new OperationGuardError('The decision was not sent. Sign in again.')
        sent(); return decideDemoRequest(request, item.id, decision)
      })
      if (alive.current && !revoked.current) { trigger.current = null; setFeedback(decision === 'approve' ? 'Request approved. The backend grants 24 hours of demo access.' : 'Request denied. Existing demo access is not revoked.'); setRevision(n => n + 1) }
    } catch (cause) {
      if (alive.current && !revoked.current) {
        if (ownerDenied(cause)) {
          revoked.current = true; setResult(null); setSelection(null); setDenied(true); setFeedback('')
          void revalidateOwner()
        } else {
          setError(cause)
          if (definitive(cause)) { trigger.current = null; setRevision(n => n + 1) }
          else if (!(cause instanceof OperationGuardError)) {
            trigger.current = null
            setFeedback('The decision outcome is uncertain. Refreshing the list cannot establish which decision occurred; this request remains protected.')
          }
        }
      }
    } finally {
      lock.current = false
      if (alive.current) { setBusy(false); dialog.current?.close() }
    }
  }

  if (denied) return <><h1>Owner management</h1><p role="alert">Owner access is required.</p></>
  const pending = items?.filter(item => !demoDecisionCompleted(identity, item.id))
  return <><header className="ws-header"><div><p className="ws-label">OWNER / DEMO ACCESS</p><h1 ref={heading} tabIndex={-1}>Owner management</h1></div></header>
    {feedback && <p className="ws-notice" role="status">{feedback}</p>}
    {error != null && <div className="ws-feedback" role="alert"><p>{message(error)}</p>{error instanceof ApiError && error.problem.requestId && <p>Request ID: {error.problem.requestId}</p>}</div>}
    {loadError != null && <div className="ws-feedback" role="alert"><p>{message(loadError)}</p>{loadError instanceof ApiError && loadError.problem.requestId && <p>Request ID: {loadError.problem.requestId}</p>}</div>}
    <section className="ws-panel"><div className="ws-panel-head"><h2>Pending demo requests</h2><button disabled={busy} onClick={() => { setError(null); setRevision(n => n + 1) }}>Refresh</button></div>
      <p>When an earlier decision is uncertain, disappearance from this list does not establish its outcome. The affected request remains protected.</p>
      {pending === undefined ? loadError != null ? <p>Pending requests could not be loaded. Refresh to retry.</p> : <p role="status">Loading pending requests…</p> : pending.length === 0 ? <p>No pending requests.</p> : <ul className="ws-list">{pending.map(item => {
        const protection = operationState(identity, scope(item.id))
        return <li key={item.id}><h3 className="ws-instructions">{item.name}</h3><p className="ws-instructions">{item.email}</p><p className="ws-instructions">{item.reason}</p><p>Requested: {new Date(item.created_at).toLocaleString()}</p>
          {protection !== 'ready' && <p role="alert">{protection === 'blocked' ? 'A prior decision is unresolved. The pending list cannot establish its outcome.' : 'Decision protection is unavailable.'}</p>}
          <div className="ws-actions"><button aria-label={`Approve ${item.name}`} disabled={busy || protection !== 'ready'} onClick={e => open(item, 'approve', e.currentTarget)}>Approve</button><button aria-label={`Deny ${item.name}`} disabled={busy || protection !== 'ready'} onClick={e => open(item, 'deny', e.currentTarget)}>Deny</button></div></li>
      })}</ul>}
      <div className="ws-actions"><button disabled={busy || page === 0} onClick={() => setPage(n => Math.max(0, n - 50))}>Previous</button><span>Offset {page}</span><button disabled={busy || !items || items.length < 50 || page >= 10000} onClick={() => setPage(n => Math.min(10000, n + 50))}>Next</button></div>
    </section>
    <dialog ref={dialog} onClose={() => {
      openRequest.current = null
      setSelection(null)
      const button = trigger.current
      if (button?.isConnected && !button.disabled) button.focus()
      else heading.current?.focus()
    }} aria-labelledby="owner-decision-title" aria-describedby="owner-decision-description">
      <h2 id="owner-decision-title" className="ws-instructions">{selection?.decision === 'approve' ? 'Approve' : 'Deny'} {selection?.item.name}?</h2>
      <p className="ws-instructions">{selection?.item.email}</p><p id="owner-decision-description">{selection?.decision === 'approve' ? 'The applicant must have a registered account. Approval grants 24 hours of demo access from the backend approval time.' : 'Denial does not revoke existing demo access.'}</p>
      <div className="ws-actions"><button disabled={busy} onClick={() => dialog.current?.close()}>Cancel</button><button disabled={busy} onClick={() => void decide()}>Confirm {selection?.decision === 'approve' ? 'approval' : 'denial'}</button></div>
    </dialog>
  </>
}
