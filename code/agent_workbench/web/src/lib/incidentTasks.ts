import { getJson } from './api.ts'
import { isGuest, user } from './auth.ts'

export const incidentPath = '/api/incidents/runs'
export const pageSize = 5
export type TaskStatus = 'running' | 'pending' | 'completed' | 'failed' | 'cancelled'
export type Mode = 'single' | 'multi'
export type Task = {
  thread_id: string
  mode: Mode
  preset_id: string
  provider: string
  status: TaskStatus
  graph_status: string
  updated_at: string
}
export type TaskPage = { items: Task[], has_more: boolean }
type Start = { preset_id: string, mode: Mode | 'compare', provider: string, retry_budget?: number }
export type ComparisonArm = {
  run_id: string
  evidence_hash: string | null
  evidence_snapshot_id: string
  facts_matched: number | null
  facts_total: number | null
  key_fact_coverage: number | null
  elapsed_ms: number
  tool_calls: number
  model_calls: number
  tokens: number | null
  handoffs: number
}
export type Comparison = {
  comparison_id: string
  provider: string
  evidence_hash: string | null
  evidence_snapshot_id: string
  single: ComparisonArm | null
  multi: ComparisonArm | null
  shared: { tool_calls: number, elapsed_ms: number } | null
}

export function readComparison(id: string) {
  if (isGuest.value) throw new Error('请登录后查看对照。')
  return getJson<Comparison>(incidentPath + '/comparisons/' + encodeURIComponent(id))
}

export function cancelIncident<T>(id: string) {
  if (isGuest.value) throw new Error('请登录后取消诊断。')
  return getJson<T>(incidentPath + '/' + encodeURIComponent(id) + '/cancel', { method: 'POST' })
}

export async function listIncidents(status: TaskStatus | '', page: number): Promise<TaskPage> {
  if (isGuest.value) return { items: [], has_more: false }
  const params = new URLSearchParams({ limit: String(pageSize), offset: String(pageSize * (page - 1)) })
  if (status) params.set('status', status)
  return getJson<TaskPage>(incidentPath + '?' + params)
}

// An interrupted response leaves a retry key in this tab. For comparisons, a retry
// also reuses the first task if only the second response was lost.
function storageKey(input: Start) {
  return 'incident-start:' + JSON.stringify([
    user.value?.tenant, user.value?.username, input.preset_id, input.mode, input.provider,
    ...(input.mode === 'compare' || (input.retry_budget ?? 1) !== 1 ? [input.retry_budget ?? 1] : []),
  ])
}

export function pendingStart(input: Start) {
  return !isGuest.value && typeof sessionStorage !== 'undefined' && !!sessionStorage.getItem(storageKey(input))
}

export async function startIncidents<T extends { status?: string, evidence_hash?: string | null }>(
  input: Start, receive: (run: T) => void,
) {
  if (isGuest.value) throw new Error('请登录后启动诊断。')
  const key = storageKey(input)
  const attempt = sessionStorage.getItem(key) || Array.from(
    crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')
  ).join('')
  sessionStorage.setItem(key, attempt)
  const modes: Mode[] = input.mode === 'compare' ? ['single', 'multi'] : [input.mode]
  const comparison = input.mode === 'compare' ? { comparison_id: attempt } : {}
  for (const mode of modes) {
    if (isGuest.value || key !== storageKey(input)) throw new Error('账号已切换，请重新启动。')
    const run = await getJson<T>(incidentPath, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': attempt + '-' + mode },
      body: JSON.stringify({ ...input, ...comparison, mode }),
    })
    if (isGuest.value || key !== storageKey(input)) throw new Error('账号已切换，请重新查看。')
    receive(run)
    if (run.status === 'running' || run.status === 'reviewing') return
    if (run.status === 'cancelled' || (input.preset_id === 'normal' && run.evidence_hash === null)) break
  }
  sessionStorage.removeItem(key)
}
