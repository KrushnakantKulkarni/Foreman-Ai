export type ApiProblem = { status: number; code?: string; requestId?: string; errors?: unknown; retryAfter?: number; message: string }

export class InvalidAgentIdentifierError extends Error {
  constructor() { super('Invalid agent identifier'); this.name = 'InvalidAgentIdentifierError' }
}

export class InvalidConversationIdentifierError extends Error {
  constructor() { super('Invalid conversation identifier'); this.name = 'InvalidConversationIdentifierError' }
}

export class ApiError extends Error {
  readonly problem: ApiProblem
  constructor(problem: ApiProblem) { super(problem.message); this.problem = problem; this.name = 'ApiError' }
}

export function safeMessage(error: unknown): string {
  if (error instanceof InvalidAgentIdentifierError) return 'Invalid agent identifier. Check the address and try again.'
  if (error instanceof InvalidConversationIdentifierError) return 'Invalid conversation identifier. Check the address and try again.'
  if (error instanceof Error && error.name === 'StaleAuthOperationError') {
    return 'This authentication request was superseded. Try again if needed.'
  }
  if (!(error instanceof ApiError)) return 'The service could not be reached. Check your connection and try again.'
  const { code, status } = error.problem
  if (code === 'invalid_response') return 'The service returned an unexpected response. Try again later.'
  if (code === 'invalid_credentials') return 'The email or password is incorrect.'
  if (code === 'account_locked') return 'Too many unsuccessful attempts. Wait before trying again.'
  if (code === 'email_already_exists') return 'An account already uses this email. Try logging in.'
  if (code === 'csrf_failed') return 'Your secure session could not be verified. Sign in again.'
  if (status === 429) return 'Too many requests. Wait before trying again.'
  if (status === 422) return 'Check the highlighted fields and try again.'
  if (status >= 500) return 'The service is temporarily unavailable. Try again later.'
  return 'The request could not be completed. Try again.'
}

export function validationFields(error: unknown, fields: readonly string[]): Record<string, string> {
  if (!(error instanceof ApiError) || error.problem.status !== 422 || !Array.isArray(error.problem.errors)) return {}
  const result: Record<string, string> = {}
  for (const entry of error.problem.errors) {
    if (!entry || typeof entry !== 'object') continue
    const item = entry as { loc?: unknown; msg?: unknown }
    const name = Array.isArray(item.loc) ? item.loc.at(-1) : undefined
    if (typeof name === 'string' && fields.includes(name) && typeof item.msg === 'string') result[name] = item.msg
  }
  return result
}
