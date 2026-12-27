import { createContext } from 'react'
import type { CurrentUser, RegisterRequest } from '../api/contracts'
import type { AuthState } from './types'

export type AuthContextValue = { state: AuthState; register: (body: RegisterRequest, signal?: AbortSignal) => Promise<{ id: string; email: string }>; signIn: (email: string, password: string) => Promise<void>; signOut: () => Promise<boolean>; reloadUser: () => Promise<void> }
export const AuthContext = createContext<AuthContextValue | null>(null)
export type { CurrentUser }
