import { request } from './client'
import { isDemoAccepted, type DemoAccepted, type DemoRequest } from './contracts'

export const submitDemoRequest = (body: DemoRequest, signal?: AbortSignal) =>
  request<DemoAccepted>(
    '/demo-requests',
    { method: 'POST', body: JSON.stringify(body), signal },
    undefined,
    { expectedStatus: 202, validate: isDemoAccepted },
  )
