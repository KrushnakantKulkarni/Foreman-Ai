import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { deleteDocument, embedDocument, fileProblem, getDocument, listDocuments, uploadDocument, supportsEmbedding, type DocumentMetadata } from '../api/documents'
import { isAgentId, normalizeId } from '../api/contracts'
import { ApiError, safeMessage } from '../api/errors'
import { guardDocumentMutation, documentMutationState, OperationGuardError, subscribeOperations, documentRetryScope, readDocumentRetryUntil, writeRetryUntil, subscribeRetry, type OperationState } from '../auth/mutationGuard'
import { useAuth } from '../auth/useAuth'
import { getSessionEpoch } from '../auth/session'
import type { AuthState } from '../auth/types'
import './Knowledge.css'

const allowed = (state: AuthState) => state.status === 'authenticated' && state.user.can_invoke && (state.user.is_owner || state.user.is_demo && state.user.demo_expires_at !== null && Date.parse(state.user.demo_expires_at) > Date.now())
const meanings: Record<string, string> = {
  document_not_found: 'This document is unavailable.', invalid_filename: 'The filename is invalid.', unsupported_file_format: 'This file format is not supported.', unsupported_media_type: 'The upload format is not supported.', invalid_multipart: 'The upload could not be read.', multipart_headers_too_large: 'The upload headers are too large.', file_too_large: 'The file exceeds 5 MiB.', request_too_large: 'The upload is too large.', empty_document: 'The document has no usable text.', invalid_document: 'The backend could not parse this document.', extraction_limit_exceeded: 'The document exceeds the text extraction limit.', too_many_chunks: 'The document exceeds the chunk limit.', upload_timeout: 'The upload timed out; its outcome may be unknown.', document_quota_exceeded: 'The 20-document quota has been reached.', upload_capacity_exceeded: 'Upload capacity is currently full.', embedding_conflict: 'The document or another embedding is being processed, or its state changed.', embedding_capacity_exceeded: 'Embedding capacity is currently full.', embedding_provider_unavailable: 'The embedding provider is unavailable.', embedding_state_unavailable: 'The embedding outcome could not be confirmed.', embedding_timeout: 'Embedding timed out; its outcome may be unknown.', embedding_cleanup_unconfirmed: 'Embedding cleanup could not be confirmed.', demo_required: 'Owner or active demo access is required. Request access from your account.', demo_expired: 'Demo access has expired. Request access from your account.', rate_limit_exceeded: 'The embedding rate limit was reached. Wait before trying again.', user_budget_exceeded: 'Your budget does not permit this operation.', platform_budget_exceeded: 'The platform budget does not permit this operation.', budget_reservation_uncertain: 'The budget reservation outcome is uncertain.', upload_cleanup_failed: 'Upload cleanup could not be confirmed.', resource_cleanup_unconfirmed: 'Resource cleanup could not be confirmed.', parser_cleanup_failed: 'Document parser cleanup could not be confirmed.', parser_timeout: 'Document parsing timed out.'
}
function Notice({ error }: { error: unknown }) {
  const text = error instanceof OperationGuardError ? error.message : error instanceof ApiError ? meanings[error.problem.code ?? ''] ?? safeMessage(error) : safeMessage(error)
  return <div className="ws-feedback" role="alert"><p>{text}</p>{error instanceof ApiError && error.problem.requestId && <p>Request ID: {error.problem.requestId}</p>}</div>
}
function useProtection(identity: string, operation: Parameters<typeof documentMutationState>[1], documentId?: string) {
  const [status, setStatus] = useState<OperationState>('unavailable')
  useEffect(() => {
    let active = true; const update = () => { if (active) setStatus(documentMutationState(identity, operation, documentId)) }
    const unsubscribe = subscribeOperations(update); void Promise.resolve().then(update)
    return () => { active = false; unsubscribe() }
  }, [identity, operation, documentId])
  return status
}
function ProtectionNotice({ status }: { status: OperationState }) {
  if (status === 'ready') return null
  return <div className="ws-feedback" role="alert">{status === 'blocked' ? 'This document action conflicts with an unresolved operation. Refresh to review current state. Matching filenames or a ready, failed or missing document cannot establish the earlier outcome.' : 'Document operation protection is unavailable. Mutations are disabled.'}</div>
}
function useDemoExpiry(state: AuthState) {
  const [revision, setRevision] = useState(0)
  const expiry = state.status === 'authenticated' && !state.user.is_owner && state.user.is_demo ? state.user.demo_expires_at : null
  useEffect(() => {
    if (!expiry) return
    const remaining = Date.parse(expiry) - Date.now()
    if (!Number.isFinite(remaining) || remaining <= 0) return
    const timer = window.setTimeout(() => setRevision(n => n + 1), Math.min(remaining, 2147483647))
    return () => window.clearTimeout(timer)
  }, [expiry, revision])
}
function stateDescription(status: string) {
  if (status === 'parsed') return 'Parsed and chunked. Generate embeddings before retrieval.'
  if (status === 'processing') return 'Embedding generation is in progress.'
  if (status === 'ready') return 'Backend reports ready; retrieval depends on provider and ownership eligibility.'
  if (status === 'failed') return 'Embedding generation failed. Retry only when the prior operation is resolved.'
  return 'Unknown state. Actions are disabled.'
}
function DocumentInfo({ doc }: { doc: DocumentMetadata }) {
  return <><p className="knowledge-name"><strong>{doc.filename}</strong></p><p>Status: {doc.status} — {stateDescription(doc.status)}</p><dl className="knowledge-metadata"><dt>Content type</dt><dd>{doc.content_type}</dd><dt>Size</dt><dd>{doc.size_bytes} bytes</dd><dt>Chunks</dt><dd>{doc.chunk_count}</dd><dt>Created</dt><dd>{new Date(doc.created_at).toLocaleString()}</dd><dt>Updated</dt><dd>{new Date(doc.updated_at).toLocaleString()}</dd></dl></>
}

export function KnowledgeList() {
  const { state, request, reloadUser } = useAuth(); const navigate = useNavigate(); const location = useLocation()
  const identity = state.status === 'authenticated' ? state.user.id : ''; const protection = useProtection(identity, 'document_upload')
  useDemoExpiry(state)
  const [items, setItems] = useState<DocumentMetadata[] | null>(null); const [error, setError] = useState<unknown>(null); const [loadError, setLoadError] = useState<unknown>(null); const [file, setFile] = useState<File | null>(null); const [fileError, setFileError] = useState('')
  const [offset, setOffset] = useState(0); const [revision, setRevision] = useState(0); const [busy, setBusy] = useState(false); const [denied, setDenied] = useState(false)
  const lock = useRef(false); const alive = useRef(true); const auth = useRef(state)
  useEffect(() => { auth.current = state }, [state])
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => {
    const c = new AbortController()
    void Promise.resolve().then(() => { if (!c.signal.aborted) { setItems(null); setLoadError(null) } }).then(() => listDocuments(request, 20, offset, c.signal)).then(value => { if (!c.signal.aborted) setItems(value) }).catch(cause => { if (!c.signal.aborted) setLoadError(cause) })
    return () => c.abort()
  }, [request, offset, revision])
  async function upload(event: FormEvent) {
    event.preventDefault(); if (lock.current || !file || protection !== 'ready' || denied || !allowed(auth.current)) return
    const issue = fileProblem(file); setFileError(issue ?? ''); if (issue) return
    lock.current = true; setBusy(true); setError(null)
    try {
      const result = await guardDocumentMutation(identity, 'document_upload', undefined, sent => { if (!allowed(auth.current) || !alive.current) throw new OperationGuardError('Upload was not sent. Refresh your access.'); sent(); return uploadDocument(request, file) })
      if (alive.current) { setFile(null); navigate(`/workspace/knowledge-base/${result.id}`, { state: { message: 'Document uploaded and parsed. Generate embeddings separately.', uploadIdentity: identity, uploadEpoch: getSessionEpoch() } }) }
    } catch (cause) { if (alive.current) { setError(cause); setRevision(n => n + 1); if (cause instanceof ApiError && ['demo_required', 'demo_expired'].includes(cause.problem.code ?? '')) { setDenied(true); void reloadUser() } } }
    finally { lock.current = false; if (alive.current) setBusy(false) }
  }
  return <><header className="ws-header"><div><p className="ws-label">04 / KNOWLEDGE</p><h1>Knowledge Base</h1></div></header><ProtectionNotice status={protection} />{location.state?.message && <p role="status" className="ws-notice">{location.state.message}</p>}
    <section className="ws-panel"><h2>Upload a document</h2><p>PDF, TXT, MD or MARKDOWN; one file, up to 5 MiB. The backend permits up to 20 documents per user. Upload alone does not enable retrieval.</p>{(!allowed(state) || denied) && <p>Owner or active demo access is required for document changes. <Link to="/account">Account and access</Link></p>}<form className="ws-form" onSubmit={upload}><label htmlFor="knowledge-file">Choose a file</label><input id="knowledge-file" type="file" accept=".pdf,.txt,.md,.markdown" onChange={event => { const next = event.target.files?.[0] ?? null; setFile(next); setFileError(next ? fileProblem(next) ?? '' : '') }} aria-invalid={!!fileError} aria-describedby={fileError ? 'file-error' : undefined} />{fileError && <p id="file-error" role="alert">{fileError}</p>}<div><button className="ws-primary" disabled={!file || !!fileError || busy || protection !== 'ready' || denied || !allowed(state)}>{busy ? 'Uploading…' : 'Upload document'}</button></div></form></section>
    {error != null && <Notice error={error} />}{loadError != null && <Notice error={loadError} />}<section className="ws-panel"><div className="ws-panel-head"><h2>Documents</h2><button disabled={busy} onClick={() => setRevision(n => n + 1)}>Refresh list</button></div>{items === null ? loadError ? <p>Documents could not be loaded. Refresh to retry.</p> : <p role="status">Loading documents…</p> : items.length === 0 ? <p>No documents on this page.</p> : <ul className="ws-list">{items.map(doc => <li key={doc.id}><Link to={`/workspace/knowledge-base/${doc.id}`}><strong className="knowledge-name">{doc.filename}</strong><span>{doc.status}</span></Link></li>)}</ul>}<div className="ws-actions"><button disabled={offset === 0 || busy} onClick={() => setOffset(n => Math.max(0, n - 20))}>Previous</button><span>Offset {offset}</span><button disabled={!items || items.length < 20 || busy} onClick={() => setOffset(n => n + 20)}>Next</button></div></section></>
}

export function KnowledgeDetail() {
  const { documentId = '' } = useParams(); const id = isAgentId(documentId) ? normalizeId(documentId) : ''
  const { state, request, reloadUser } = useAuth(); const navigate = useNavigate(); const location = useLocation(); const identity = state.status === 'authenticated' ? state.user.id : ''
  const [sessionEpoch] = useState(() => getSessionEpoch())
  const embedProtection = useProtection(identity, 'document_embed', id); const deleteProtection = useProtection(identity, 'document_delete', id); const scope = documentRetryScope(identity)
  useDemoExpiry(state)
  const [doc, setDoc] = useState<DocumentMetadata | null>(null); const [error, setError] = useState<unknown>(null); const [loadError, setLoadError] = useState<unknown>(null); const [loading, setLoading] = useState(true); const [busy, setBusy] = useState(false); const [denied, setDenied] = useState(false)
  const [retryUntil, setRetryUntil] = useState(0); const [now, setNow] = useState(() => Date.now()); const [revision, setRevision] = useState(0)
  const lock = useRef(false); const alive = useRef(true); const auth = useRef(state); const dialog = useRef<HTMLDialogElement>(null); const trigger = useRef<HTMLButtonElement>(null)
  useEffect(() => { auth.current = state }, [state])
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => { const update = () => { try { setRetryUntil(readDocumentRetryUntil(scope)) } catch { setRetryUntil(Number.POSITIVE_INFINITY) } }; const unsubscribe = subscribeRetry(update); void Promise.resolve().then(update); const timer = window.setInterval(() => setNow(Date.now()), 1000); return () => { unsubscribe(); window.clearInterval(timer) } }, [scope])
  const refresh = useCallback((signal?: AbortSignal) => {
    if (!id) return Promise.reject(new Error('Invalid document identifier'))
    return getDocument(request, id, signal)
  }, [id, request])
  useEffect(() => {
    const c = new AbortController()
    void Promise.resolve().then(() => { if (!c.signal.aborted) { setLoading(true); setLoadError(null) } }).then(() => refresh(c.signal)).then(value => { if (!c.signal.aborted) setDoc(value) }).catch(cause => { if (!c.signal.aborted) { if (cause instanceof ApiError && cause.problem.status === 404) setDoc(null); setLoadError(cause) } }).finally(() => { if (!c.signal.aborted) setLoading(false) })
    return () => c.abort()
  }, [refresh, revision])
  async function mutate(kind: 'document_embed' | 'document_delete') {
    if (!doc || lock.current || busy || loading || (kind === 'document_embed' ? embedProtection : deleteProtection) !== 'ready' || denied || !allowed(auth.current) || (kind === 'document_embed' && (Date.now() < retryUntil || !supportsEmbedding(doc) || !['parsed', 'failed'].includes(doc.status))) || (kind === 'document_delete' && !['parsed', 'failed', 'ready'].includes(doc.status))) return
    lock.current = true; setBusy(true); setError(null)
    try {
      await guardDocumentMutation(identity, kind, doc.id, async sent => {
        const latest = await getDocument(request, doc.id)
        if (!alive.current || !allowed(auth.current) || (kind === 'document_embed' && (!supportsEmbedding(latest) || !['parsed', 'failed'].includes(latest.status) || Date.now() < readDocumentRetryUntil(scope))) || (kind === 'document_delete' && !['parsed', 'failed', 'ready'].includes(latest.status))) throw new OperationGuardError('The document state or access changed. Refresh before continuing.')
        try { sent(); if (kind === 'document_embed') await embedDocument(request, doc.id); else await deleteDocument(request, doc.id) }
        catch (cause) {
          if (kind === 'document_embed' && cause instanceof ApiError && cause.problem.status === 429 && cause.problem.retryAfter) {
            const until = writeRetryUntil(scope, cause.problem.retryAfter)
            if (readDocumentRetryUntil(scope) < until) throw new Error('Could not persist rate limit', { cause })
            if (alive.current) setRetryUntil(until)
          }
          throw cause
        }
      })
      if (alive.current && kind === 'document_delete') { dialog.current?.close(); navigate('/workspace/knowledge-base', { replace: true, state: { message: 'Document deleted.' } }); return }
      if (alive.current) setRevision(n => n + 1)
    } catch (cause) { if (alive.current) { setError(cause); setRevision(n => n + 1); if (cause instanceof ApiError && ['demo_required', 'demo_expired'].includes(cause.problem.code ?? '')) { setDenied(true); void reloadUser() } } }
    finally { lock.current = false; if (alive.current) setBusy(false) }
  }
  const canChange = allowed(state) && !denied && !busy && !loading
  if (!id) return <><h1>Document unavailable</h1><p>Invalid document identifier.</p><Link to="/workspace/knowledge-base">Knowledge Base</Link></>
  return <><header className="ws-header"><div><p className="ws-label">KNOWLEDGE / DOCUMENT</p><h1>Document</h1><Link to="/workspace/knowledge-base">All documents</Link></div><button disabled={busy || loading} onClick={() => setRevision(n => n + 1)}>Refresh state</button></header>{location.state?.uploadIdentity === identity && location.state?.uploadEpoch === sessionEpoch && <p role="status" className="ws-notice">Document uploaded and parsed. Generate embeddings separately.</p>}<ProtectionNotice status={embedProtection} />{deleteProtection !== embedProtection && <ProtectionNotice status={deleteProtection} />}{error != null && <Notice error={error} />}{loadError != null && <Notice error={loadError} />}{loading && !doc ? <p role="status">Loading document…</p> : !doc ? <p>Document unavailable.</p> : <section className="ws-panel"><DocumentInfo doc={doc} />{(!allowed(state) || denied) && <p>Owner or active demo access is required for document changes. <Link to="/account">Account and access</Link></p>}{['parsed', 'failed'].includes(doc.status) && !supportsEmbedding(doc) && <p>Embedding is unavailable for this document metadata. Deletion remains available when authorized.</p>}<div className="ws-actions">{['parsed', 'failed'].includes(doc.status) && <button className="ws-primary" disabled={!canChange || embedProtection !== 'ready' || !supportsEmbedding(doc) || now < retryUntil} onClick={() => void mutate('document_embed')}>{doc.status === 'failed' ? 'Retry embedding' : 'Generate embeddings'}</button>}<button ref={trigger} disabled={!canChange || deleteProtection !== 'ready' || !['parsed', 'failed', 'ready'].includes(doc.status)} onClick={() => dialog.current?.showModal()}>Delete document</button></div>{now < retryUntil && <p role="status">{Number.isFinite(retryUntil) ? `Wait ${Math.ceil((retryUntil - now) / 1000)} seconds before requesting embeddings.` : 'Embedding coordination is unavailable.'}</p>}<dialog ref={dialog} onClose={() => trigger.current?.focus()} aria-labelledby="document-delete-title" aria-describedby="document-delete-description"><h2 id="document-delete-title">Delete {doc.filename}?</h2><p id="document-delete-description">This removes the document and its associated knowledge chunks and embeddings.</p><div className="ws-actions"><button disabled={busy} onClick={() => dialog.current?.close()}>Cancel</button><button className="ws-danger" disabled={!canChange || deleteProtection !== 'ready'} onClick={() => void mutate('document_delete')}>Confirm deletion</button></div></dialog></section>}</>
}
