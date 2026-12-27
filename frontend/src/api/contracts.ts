export type RegisterRequest = { email: string; password: string }
export type LoginRequest = RegisterRequest
export type TokenResponse = { access_token: string; token_type: 'bearer'; expires_in: number }
export type RegisterResponse = { id: string; email: string }
export type CurrentUser = {
  id: string
  email: string
  is_owner: boolean
  is_demo: boolean
  demo_expires_at: string | null
  can_invoke: boolean
}
export type DemoRequest = { name: string; email: string; reason: string }
export type DemoAccepted = { status: 'accepted' }
export type AgentResponse = {
  id: string
  name: string
  instructions: string
  allowed_tools: string[]
  created_at: string
  updated_at: string
}
export type AgentCreate = Pick<AgentResponse, 'name' | 'instructions' | 'allowed_tools'>
export type AgentUpdate = Partial<AgentCreate>
export function isAgentId(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)
}

export function normalizeId(value: string): string {
  return value.trim().toLowerCase()
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

export function isAgentResponse(value: unknown): value is AgentResponse {
  return isRecord(value) &&
    isAgentId(value.id) && isNonEmptyString(value.name) &&
    isNonEmptyString(value.instructions) && Array.isArray(value.allowed_tools) &&
    value.allowed_tools.every((tool: unknown) => typeof tool === 'string') &&
    isNonEmptyString(value.created_at) && Number.isFinite(Date.parse(value.created_at)) &&
    isNonEmptyString(value.updated_at) && Number.isFinite(Date.parse(value.updated_at))
}

function isEmailString(value: unknown): value is string {
  return isNonEmptyString(value) && value.includes('@') && value.length <= 255
}

export function isTokenResponse(value: unknown): value is TokenResponse {
  if (!isRecord(value)) return false
  return (
    typeof value.access_token === 'string' &&
    value.access_token.length > 0 &&
    !/\s/.test(value.access_token) &&
    value.token_type === 'bearer' &&
    typeof value.expires_in === 'number' &&
    Number.isFinite(value.expires_in) &&
    value.expires_in > 0
  )
}

export function isRegisterResponse(value: unknown): value is RegisterResponse {
  if (!isRecord(value)) return false
  return isNonEmptyString(value.id) && isEmailString(value.email)
}

export function isCurrentUser(value: unknown): value is CurrentUser {
  if (!isRecord(value)) return false
  const validExpiry =
    value.demo_expires_at === null ||
    (isNonEmptyString(value.demo_expires_at) && Number.isFinite(Date.parse(value.demo_expires_at)))
  return (
    isNonEmptyString(value.id) &&
    isEmailString(value.email) &&
    typeof value.is_owner === 'boolean' &&
    typeof value.is_demo === 'boolean' &&
    typeof value.can_invoke === 'boolean' &&
    validExpiry
  )
}

export function isDemoAccepted(value: unknown): value is DemoAccepted {
  return isRecord(value) && value.status === 'accepted'
}
