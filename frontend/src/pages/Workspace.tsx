import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, NavLink, Outlet, useNavigate, useParams, useLocation } from 'react-router-dom'
import { createAgent, deleteAgent, getAgent, listAgents, updateAgent } from '../api/agents'
import type { AgentResponse, AgentUpdate } from '../api/contracts'
import { ApiError, safeMessage } from '../api/errors'
import { useAuth } from '../auth/useAuth'
import './Workspace.css'

const candidates = ['search_knowledge_base', 'send_email']
const toolDescription = (tool: string) => tool === 'search_knowledge_base' ? 'Retrieval' : tool === 'send_email' ? 'Sensitive: human approval required; email execution is simulated.' : 'Existing unsupported configuration'
const validationRejected = (error: unknown) => error instanceof ApiError && error.problem.status === 422
const conflictRejected = (error: unknown) => error instanceof ApiError && error.problem.status === 409 && (error.problem.code === 'agent_busy' || error.problem.code === 'agent_has_threads')
const agentCount = (count: number) => `${count} ${count === 1 ? 'agent' : 'agents'}`
const agentValidationFields = (error: unknown): Record<string, string> => {
  if (!validationRejected(error) || !(error instanceof ApiError) || !Array.isArray(error.problem.errors)) return {}
  const result: Record<string, string> = {}
  for (const entry of error.problem.errors) {
    if (!entry || typeof entry !== 'object' || !Array.isArray(entry.loc) || entry.loc[0] !== 'body') continue
    const field = entry.loc[1]
    if (field === 'name' || field === 'instructions') result[field] = 'Check this field and try again.'
    if (field === 'allowed_tools') result.allowed_tools = 'Check the selected tools and try again.'
  }
  return result
}
const unavailable = (error: unknown) => error instanceof ApiError && error.problem.status === 404
const errorText = (error: unknown) => {
  if (unavailable(error)) return 'This agent is unavailable.'
  if (conflictRejected(error) && error instanceof ApiError) {
    if (error.problem.code === 'agent_busy') return 'Configuration cannot be saved while an execution is running or awaiting approval. Your unsaved changes are preserved.'
    return 'Agents with associated conversations cannot be deleted. The agent and its conversation history are preserved.'
  }
  return safeMessage(error)
}

export function WorkspaceShell() {
  const { state } = useAuth()
  const [open, setOpen] = useState(false)
  const button = useRef<HTMLButtonElement>(null)
  const close = useRef<HTMLButtonElement>(null)
  const location = useLocation()
  useEffect(() => { if (open) close.current?.focus() }, [open])
  useEffect(() => { if (!open) return; const handle = (event: KeyboardEvent) => { if (event.key === 'Escape') { setOpen(false); button.current?.focus() } }; window.addEventListener('keydown', handle); return () => window.removeEventListener('keydown', handle) }, [open])
  if (state.status !== 'authenticated') return null
  return <div className="workspace"><button ref={button} className="ws-menu" onClick={() => setOpen(true)} aria-expanded={open} aria-controls="workspace-nav">Menu</button>{open && <button className="ws-backdrop" aria-label="Close navigation" onClick={() => { setOpen(false); button.current?.focus() }} />}
    <aside id="workspace-nav" className={`ws-sidebar ${open ? 'is-open' : ''}`}><div className="ws-brand">FOREMAN <span>/ AI</span></div><button ref={close} className="ws-close" onClick={() => { setOpen(false); button.current?.focus() }}>Close menu</button><p className="ws-label">WORKSPACE / CONTROL</p><nav aria-label="Workspace navigation" onClick={() => setOpen(false)}><NavLink end to="/workspace">Dashboard</NavLink><NavLink end to="/workspace/agents">Agents</NavLink><NavLink to="/workspace/conversations">Conversations</NavLink><NavLink to="/workspace/knowledge-base">Knowledge Base</NavLink>{state.user.is_owner && <NavLink to="/workspace/owner">Owner management</NavLink>}<NavLink to="/workspace/agents/new">Create agent</NavLink><NavLink to="/account">Account</NavLink></nav><div className="ws-identity"><span>AUTHENTICATED AS</span><strong>{state.user.email}</strong><Link to="/account">Account &amp; logout</Link></div></aside>
    <main className="ws-main" key={`${state.user.id}:${location.pathname}`}><Outlet /></main></div>
}

function Feedback({ error, retry }: { error: unknown; retry?: () => void }) {
  return <div className="ws-feedback" role="alert"><p>{errorText(error)}</p>{error instanceof ApiError && error.problem.requestId && <p>Request ID: {error.problem.requestId}</p>}{retry && <button onClick={retry}>Try again</button>}</div>
}
function useAgent(id: string | undefined) {
  const { request } = useAuth()
  const [data, setData] = useState<AgentResponse | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    if (!id) return
    const controller = new AbortController()
    Promise.resolve().then(() => getAgent(request, id, controller.signal)).then(value => { if (!controller.signal.aborted) setData(value) }).catch(cause => { if (!controller.signal.aborted) setError(cause) })
    return () => controller.abort()
  }, [id, request, revision])
  return { data, setData, error, retry: () => { setError(null); setData(null); setRevision(n => n + 1) } }
}
function Header({ eyebrow, title, children }: { eyebrow: string; title: string; children?: React.ReactNode }) { return <header className="ws-header"><div><p className="ws-label">{eyebrow}</p><h1>{title}</h1></div>{children}</header> }
export function WorkspaceNotFound() { return <><Header eyebrow="WORKSPACE" title="Page not found" /><Link to="/workspace">Return to dashboard</Link></> }

export function AgentList({ dashboard = false }: { dashboard?: boolean }) {
  const { request, state } = useAuth()
  const [agents, setAgents] = useState<AgentResponse[] | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [revision, setRevision] = useState(0)
  const [query, setQuery] = useState('')
  const [tool, setTool] = useState('')
  const location = useLocation()
  useEffect(() => { const controller = new AbortController(); listAgents(request, controller.signal).then(value => { if (!controller.signal.aborted) setAgents(value) }).catch(cause => { if (!controller.signal.aborted) setError(cause) }); return () => controller.abort() }, [request, revision])
  const filtered = agents?.filter(agent => agent.name.toLocaleLowerCase().includes(query.toLocaleLowerCase()) && (!tool || agent.allowed_tools.includes(tool)))
  const tools = Array.from(new Set(agents?.flatMap(agent => agent.allowed_tools) ?? [])).sort()
  return <><Header eyebrow={dashboard ? '01 / OVERVIEW' : '02 / AGENT REGISTRY'} title={dashboard ? 'Workspace' : 'Agents'}><Link className="ws-primary" to="/workspace/agents/new">Create agent</Link></Header>
    {location.state?.message && <p role="status" className="ws-notice">{location.state.message}</p>}
    {dashboard && state.status === 'authenticated' && <div className="ws-permission"><strong>Invocation permission: {state.user.can_invoke ? 'Permitted' : 'Not currently permitted'}</strong><p>Agent configuration remains available. Permissions are determined by the backend.</p></div>}
    {error ? <Feedback error={error} retry={() => { setError(null); setAgents(null); setRevision(n => n + 1) }} /> : !agents ? <p role="status">Loading agents…</p> : <section className="ws-panel"><div className="ws-panel-head"><div><p className="ws-label">CONFIGURATION / OWNED</p><h2>{dashboard ? 'Your agents' : 'Agent registry'}</h2></div><span>{dashboard ? agentCount(agents.length) : `${filtered?.length} of ${agentCount(agents.length)}`}</span></div>
      {!dashboard && <div className="ws-filters"><label>Search loaded agents<input value={query} onChange={event => setQuery(event.target.value)} /></label><label>Filter by tool<select value={tool} onChange={event => setTool(event.target.value)}><option value="">All tools</option>{tools.map(name => <option key={name} value={name}>{name}</option>)}</select></label><button onClick={() => { setQuery(''); setTool('') }}>Clear filters</button></div>}
      {agents.length === 0 ? <p className="ws-empty">No agents yet. Create one to get started.</p> : filtered?.length === 0 ? <p className="ws-empty">No agents match these filters.</p> : <ul className="ws-list">{filtered?.map(agent => <li key={agent.id}><Link to={`/workspace/agents/${agent.id}`}><strong>{agent.name}</strong><span>Updated {new Date(agent.updated_at).toLocaleDateString()}</span></Link></li>)}</ul>}</section>}
  </>
}

export function AgentDetail() {
  const { id } = useParams(); const { request } = useAuth(); const navigate = useNavigate()
  const location = useLocation()
  const { data, error, retry } = useAgent(id)
  const [deleteError, setDeleteError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false); const lock = useRef(false)
  const dialog = useRef<HTMLDialogElement>(null); const trigger = useRef<HTMLButtonElement>(null)
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const [reconcile, setReconcile] = useState(false)
  async function remove() {
    if (!data || lock.current) return
    lock.current = true; setBusy(true); setDeleteError(null)
    try { await deleteAgent(request, data.id); if (alive.current) navigate('/workspace/agents', { replace: true, state: { message: 'Agent deleted.' } }) }
    catch (cause) { if (alive.current) { setDeleteError(cause); setReconcile(!validationRejected(cause) && !conflictRejected(cause)) } }
    finally { lock.current = false; if (alive.current) setBusy(false) }
  }
  async function check() {
    if (!data || lock.current) return
    lock.current = true; setBusy(true)
    try { await getAgent(request, data.id); setReconcile(false); setDeleteError(null) }
    catch (cause) { if (unavailable(cause)) { dialog.current?.close(); retry() } else setDeleteError(cause) }
    finally { lock.current = false; setBusy(false) }
  }
  if (error) return <><Header eyebrow="AGENT / DETAIL" title="Agent unavailable" /><Feedback error={error} retry={retry} /></>
  if (!data) return <><Header eyebrow="AGENT / DETAIL" title="Agent" /><p role="status">Loading agent…</p></>
  return <><Header eyebrow="AGENT / DETAIL" title={data.name}><div className="ws-actions"><Link className="ws-primary" to={`/workspace/agents/${data.id}/edit`}>Edit</Link><button ref={trigger} onClick={() => dialog.current?.showModal()}>Delete</button></div></Header>{location.state?.message && <p role="status" className="ws-notice">{location.state.message}</p>}
    <section className="ws-panel"><h2>Instructions</h2><p className="ws-instructions">{data.instructions}</p></section><section className="ws-panel"><h2>Tool configuration</h2><p>Availability depends on the configured provider. The backend validates selections.</p>{data.allowed_tools.length ? <ul>{data.allowed_tools.map(tool => <li key={tool}><strong>{tool}</strong> — {toolDescription(tool)}</li>)}</ul> : <p>No tools configured.</p>}</section><section className="ws-panel"><h2>Record</h2><p>Created: {new Date(data.created_at).toLocaleString()}</p><p>Updated: {new Date(data.updated_at).toLocaleString()}</p></section>
    <dialog ref={dialog} onClose={() => trigger.current?.focus()} aria-labelledby="delete-title" aria-describedby="delete-description"><h2 id="delete-title">Delete {data.name}?</h2><p id="delete-description">Agents with associated conversation threads cannot be deleted. The backend protects conversation history.</p>{deleteError != null && <Feedback error={deleteError} />}{reconcile && <p>Deletion could not be confirmed. Check the agent before attempting deletion again.</p>}<div className="ws-actions"><button onClick={() => dialog.current?.close()} disabled={busy}>Cancel</button>{reconcile ? <button onClick={() => void check()} disabled={busy}>Check agent</button> : <button className="ws-danger" onClick={() => void remove()} disabled={busy}>{busy ? 'Deleting…' : 'Confirm deletion'}</button>}</div></dialog></>
}

export function AgentForm() {
  const { id } = useParams()
  const loaded = useAgent(id)
  if (id && loaded.error) return <><Header eyebrow="AGENT / EDIT" title="Agent unavailable" /><Feedback error={loaded.error} retry={loaded.retry} /></>
  if (id && !loaded.data) return <><Header eyebrow="AGENT / EDIT" title="Edit agent" /><p role="status">Loading agent…</p></>
  return <AgentEditor initial={loaded.data} />
}

function AgentEditor({ initial }: { initial: AgentResponse | null }) {
  const id = initial?.id; const { request } = useAuth(); const navigate = useNavigate()
  const [name, setName] = useState(initial?.name ?? ''); const [instructions, setInstructions] = useState(initial?.instructions ?? ''); const [tools, setTools] = useState<string[]>(initial?.allowed_tools ?? [])
  const [errors, setErrors] = useState<Record<string, string>>({}); const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false); const lock = useRef(false); const [saved, setSaved] = useState(false)
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const dirty = id ? !!initial && (name !== initial.name || instructions !== initial.instructions || JSON.stringify(tools) !== JSON.stringify(initial.allowed_tools)) : !!(name || instructions || tools.length)
  useEffect(() => { if (!dirty || saved) return; const warn = (e: BeforeUnloadEvent) => { e.preventDefault() }; window.addEventListener('beforeunload', warn); return () => window.removeEventListener('beforeunload', warn) }, [dirty, saved])
  useEffect(() => {
    if (!dirty || saved) return
    const warn = (event: MouseEvent) => {
      const link = event.target instanceof Element ? event.target.closest('a[href]') : null
      if (link && !window.confirm('Discard unsaved changes?')) { event.preventDefault(); event.stopPropagation() }
    }
    document.addEventListener('click', warn, true)
    return () => document.removeEventListener('click', warn, true)
  }, [dirty, saved])
  async function submit(event: FormEvent) {
    event.preventDefault(); if (lock.current) return
    const invalid: Record<string, string> = {}; const trimmed = name.trim()
    if (!trimmed || Array.from(trimmed).length > 255 || name.includes('\0')) invalid.name = 'Enter a nonblank name of at most 255 characters, without NUL characters.'
    if (!instructions.trim() || Array.from(instructions).length > 10000 || instructions.includes('\0')) invalid.instructions = 'Enter nonblank instructions of at most 10000 characters, without NUL characters.'
    setErrors(invalid); if (Object.keys(invalid).length) return
    const body = { name: trimmed, instructions, allowed_tools: tools }; const changes: AgentUpdate = {}
    if (initial) { if (body.name !== initial.name) changes.name = body.name; if (instructions !== initial.instructions) changes.instructions = instructions; if (JSON.stringify(tools) !== JSON.stringify(initial.allowed_tools)) changes.allowed_tools = tools }
    if (initial && !Object.keys(changes).length) { setSaved(true); navigate(`/workspace/agents/${initial.id}`); return }
    lock.current = true; setBusy(true); setError(null)
    try { const result = initial ? await updateAgent(request, initial.id, changes) : await createAgent(request, body); if (alive.current) { setSaved(true); navigate(`/workspace/agents/${result.id}`, { replace: true, state: { message: initial ? 'Agent updated.' : 'Agent created.' } }) } }
    catch (cause) { if (alive.current) { setError(cause); setErrors(agentValidationFields(cause)) } } finally { lock.current = false; if (alive.current) setBusy(false) }
  }
  return <><Header eyebrow={id ? 'AGENT / EDIT' : 'AGENT / CREATE'} title={id ? 'Edit agent' : 'Create agent'} /><form className="ws-panel ws-form" onSubmit={submit} noValidate>
    {error != null && <>{validationRejected(error) ? <div className="ws-feedback" role="alert">Check your entries and try again. Tool availability depends on backend provider configuration.</div> : <><Feedback error={error} />{!conflictRejected(error) && <p>Changes may have been applied. Check the agent list or detail before submitting again.</p>}</>}</>}
    <label htmlFor="agent-name">Name</label><input id="agent-name" value={name} onChange={e => setName(e.target.value)} aria-invalid={!!errors.name} aria-describedby={errors.name ? 'name-error' : undefined} />{errors.name && <p id="name-error" role="alert">{errors.name}</p>}
    <label htmlFor="agent-instructions">Instructions</label><textarea id="agent-instructions" rows={9} value={instructions} onChange={e => setInstructions(e.target.value)} aria-invalid={!!errors.instructions} aria-describedby={errors.instructions ? 'instructions-error' : undefined} />{errors.instructions && <p id="instructions-error" role="alert">{errors.instructions}</p>}
    <fieldset aria-describedby={errors.allowed_tools ? "tools-error" : undefined} aria-invalid={!!errors.allowed_tools}><legend>Tool configuration</legend><p>Tool availability depends on backend provider configuration; the backend validates selections. Email execution is simulated and requires human approval.</p>{errors.allowed_tools && <p id="tools-error" role="alert">{errors.allowed_tools}</p>}{Array.from(new Set([...candidates, ...tools])).map(tool => <label className="ws-check" key={tool}><input type="checkbox" checked={tools.includes(tool)} onChange={e => setTools(e.target.checked ? [...tools, tool] : tools.filter(value => value !== tool))} /><span><strong>{tool}</strong><br />{toolDescription(tool)}</span></label>)}</fieldset>
    {id && <p>Concurrent changes are not protected by a revision check.</p>}<div className="ws-actions"><button className="ws-primary" disabled={busy}>{busy ? 'Saving…' : 'Save agent'}</button><Link to={id ? `/workspace/agents/${id}` : '/workspace/agents'}>Cancel</Link></div></form></>
}
