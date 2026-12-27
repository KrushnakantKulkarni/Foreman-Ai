import { Navigate, Outlet, useLocation } from 'react-router-dom'
import { useAuth } from './useAuth'
import { returnPath } from './returnPath'

export default function ProtectedRoute() {
  const { state } = useAuth()
  const location = useLocation()
  if (state.status === 'initializing') return <main className="public-loading" role="status">Restoring secure session…</main>
  if (state.status === 'unavailable') return <main className="public-loading" role="alert">The account service is temporarily unavailable. <a href="/login">Go to login</a></main>
  if (state.status === 'anonymous') return <Navigate to="/login" replace state={{ from: returnPath(location.pathname) }} />
  return <Outlet />
}
