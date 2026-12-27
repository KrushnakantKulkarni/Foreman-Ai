import { BrowserRouter, Route, Routes } from 'react-router-dom'
import './App.css'
import { AuthProvider } from './auth/AuthProvider'
import ProtectedRoute from './auth/ProtectedRoute'
import AccountPage from './pages/AccountPage'
import LandingPage from './pages/LandingPage'
import LoginPage from './pages/LoginPage'
import NotFoundPage from './pages/NotFoundPage'
import RegisterPage from './pages/RegisterPage'
import RequestDemoPage from './pages/RequestDemoPage'
import Owner from './pages/Owner'
import { KnowledgeList, KnowledgeDetail } from './pages/Knowledge'
import { ConversationList, ConversationDetail } from './pages/Conversations'
import { WorkspaceShell, AgentList, AgentDetail, AgentForm, WorkspaceNotFound } from './pages/Workspace'

function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <Routes>
          <Route path="/" element={<LandingPage />} />
          <Route path="/login" element={<LoginPage />} />
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/request-demo" element={<RequestDemoPage />} />
          <Route element={<ProtectedRoute />}>
            <Route path="/account" element={<AccountPage />} />
            <Route path="/workspace" element={<WorkspaceShell />}>
              <Route index element={<AgentList dashboard />} />
              <Route path="agents" element={<AgentList />} />
              <Route path="owner" element={<Owner />} />
              <Route path="knowledge-base" element={<KnowledgeList />} />
              <Route path="knowledge-base/:documentId" element={<KnowledgeDetail />} />
              <Route path="conversations" element={<ConversationList />} />
              <Route path="conversations/:threadId" element={<ConversationDetail />} />
              <Route path="agents/new" element={<AgentForm />} />
              <Route path="agents/:id" element={<AgentDetail />} />
              <Route path="agents/:id/edit" element={<AgentForm />} />
              <Route path="*" element={<WorkspaceNotFound />} />
            </Route>
          </Route>
          <Route path="*" element={<NotFoundPage />} />
        </Routes>
      </AuthProvider>
    </BrowserRouter>
  )
}

export default App
