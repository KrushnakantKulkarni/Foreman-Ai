export function returnPath(value: unknown): string {
  if (typeof value !== 'string') return '/workspace'
  if (value === '/workspace/owner') return value
  if (value === '/workspace/knowledge-base' || /^\/workspace\/knowledge-base\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)) return value
  if (value === '/workspace/conversations' || /^\/workspace\/conversations\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)) return value
  if (value === '/account' || value === '/workspace' || value === '/workspace/agents' || value === '/workspace/agents/new') return value
  if (/^\/workspace\/agents\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(\/edit)?$/i.test(value)) return value
  return '/workspace'
}
