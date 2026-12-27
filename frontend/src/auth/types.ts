import type { CurrentUser } from '../api/contracts'

export type AuthState = { status: 'initializing' } | { status: 'anonymous' } | { status: 'unavailable' } | { status: 'authenticated'; user: CurrentUser }
