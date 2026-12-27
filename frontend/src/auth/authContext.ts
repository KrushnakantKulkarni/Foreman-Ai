import { createContext } from 'react'
import type { CurrentUser, RegisterRequest } from '../api/contracts'
import type { AuthState } from './types'
import type { AuthenticatedRequest } from '../api/agents'

export type AuthContextValue = { state: AuthState; request: AuthenticatedRequest; register: (body: RegisterRequest, signal?: AbortSignal) => Promise<{ id: string; email: string }>; signIn: (email: string, password: string) => Promise<void>; signOut: () => Promise<boolean>; reloadUser: () => Promise<void>; revalidateOwner: () => Promise<void> }
export const AuthContext = createContext<AuthContextValue | null>(null)
export type { CurrentUser }
