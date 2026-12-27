import { isAgentId, normalizeId } from './contracts'
import type { AuthenticatedRequest } from './agents'

export type DocumentMetadata = { id: string; filename: string; content_type: string; size_bytes: number; chunk_count: number; status: string; created_at: string; updated_at: string }
const types: Record<string, string> = { pdf: 'application/pdf', txt: 'text/plain', md: 'text/markdown', markdown: 'text/markdown' }
export function fileProblem(file: Pick<File, 'name' | 'size'>): string | null {
  const name = file.name
  if (!name || Array.from(name).length > 255 || name === '.' || name === '..' || name !== name.trim() || name.endsWith('.') || /[\\/:<>"|?*\p{C}]/u.test(name) || /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(name)) return 'Choose a valid filename without paths, reserved names or control characters.'
  if (!canonicalType(name)) return 'Choose a PDF, TXT, MD or MARKDOWN file.'
  if (!Number.isInteger(file.size) || file.size <= 0 || file.size > 5 * 1024 * 1024) return 'Choose a nonempty file of at most 5 MiB.'
  return null
}
export function canonicalType(name: string): string | undefined {
  const match = /\.([^.]+)$/.exec(name)
  return match && match.index > 0 && Object.hasOwn(types, match[1].toLowerCase()) ? types[match[1].toLowerCase()] : undefined
}
const record = (x: unknown): x is Record<string, unknown> => !!x && typeof x === 'object' && !Array.isArray(x)
const date = (x: unknown) => typeof x === 'string' && Number.isFinite(Date.parse(x))
export function isDocument(x: unknown): x is DocumentMetadata {
  return record(x) && isAgentId(x.id) && typeof x.filename === 'string' && typeof x.content_type === 'string' && Number.isSafeInteger(x.size_bytes) && Number(x.size_bytes) >= 0 && Number.isSafeInteger(x.chunk_count) && Number(x.chunk_count) >= 0 && typeof x.status === 'string' && date(x.created_at) && date(x.updated_at)
}
export function supportsEmbedding(doc: DocumentMetadata): boolean {
  return fileProblem({ name: doc.filename, size: doc.size_bytes }) === null && doc.content_type === canonicalType(doc.filename) && doc.chunk_count >= 1 && doc.chunk_count <= 1000
}
const path = (id: string) => { if (!isAgentId(id)) throw new Error('Invalid document identifier'); return `/documents/${encodeURIComponent(normalizeId(id))}` }
export function listDocuments(request: AuthenticatedRequest, limit = 20, offset = 0, signal?: AbortSignal) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 50 || !Number.isSafeInteger(offset) || offset < 0) throw new Error('Invalid pagination')
  return request<DocumentMetadata[]>(`/documents?limit=${limit}&offset=${offset}`, { signal }, { expectedStatus: 200, validate: (v): v is DocumentMetadata[] => Array.isArray(v) && v.every(isDocument) })
}
export function getDocument(request: AuthenticatedRequest, id: string, signal?: AbortSignal) {
  return request<DocumentMetadata>(path(id), { signal }, { expectedStatus: 200, validate: (v): v is DocumentMetadata => isDocument(v) && normalizeId(v.id) === normalizeId(id) })
}
export function uploadDocument(request: AuthenticatedRequest, file: File) {
  if (fileProblem(file)) throw new Error('Invalid file')
  const body = new FormData(); body.append('file', file)
  return request<DocumentMetadata>('/documents', { method: 'POST', body }, { expectedStatus: 201, validate: (v): v is DocumentMetadata => isDocument(v) && supportsEmbedding(v) && v.filename === file.name && v.size_bytes === file.size && v.content_type === canonicalType(file.name) && v.status === 'parsed' })
}
export function embedDocument(request: AuthenticatedRequest, id: string) {
  return request<DocumentMetadata>(`${path(id)}/embed`, { method: 'POST' }, { expectedStatus: 200, validate: (v): v is DocumentMetadata => isDocument(v) && supportsEmbedding(v) && normalizeId(v.id) === normalizeId(id) && v.status === 'ready' })
}
export function deleteDocument(request: AuthenticatedRequest, id: string) {
  return request<void>(path(id), { method: 'DELETE' }, { expectedStatus: 204 })
}
