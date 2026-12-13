export interface Span {
  name: string
  kind: string
  elapsed_ms: number
  start_ms?: number
  status?: string
  tokens?: number
  source_ids?: string[]
  code?: string
  citation_coverage?: number | null
  claim_count?: number
  unsupported_count?: number
}
export interface Trace {
  id: string
  endpoint: string
  status: number
  started_at: string
  elapsed_ms: number
  error: string | null
  business_outcome?: string
  run_id?: string
  task_id?: string
  degraded?: boolean
  first_token_ms?: number
  spans: Span[]
}
export interface Metrics {
  count: number
  p95_ms: number | null
  error_rate: number | null
  first_token_count: number
  first_token_p95_ms: number | null
  degradation_count: number
  degradation_rate: number | null
  outcomes: Record<string, number>
}
const labels: Record<string, string> = {
  completed: '已完成', refused: '拒答', pending: '待审批', cancelled: '已取消', failed: '失败',
  error: '出错', 'stopped:evidence_insufficient': '证据不足', 'stopped:tool_failure': '工具失败',
  'stopped:model_failure': '模型失败', quota_exceeded: '额度用尽', disconnected: '连接中断',
  degraded: '降级', ok: '成功', unknown: '未知',
}
export function outcomeLabel(value = 'unknown') { return labels[value] ?? value }
export function ms(value?: number | null) { return value == null ? '暂无数据' : value + ' ms' }
export function rate(value?: number | null) { return value == null ? '暂无数据' : (value * 100).toFixed(1) + '%' }
export function timeline(trace: Trace) {
  return [...trace.spans].sort((a, b) => (a.start_ms ?? Infinity) - (b.start_ms ?? Infinity)).map(span => {
    const scale = Math.max(trace.elapsed_ms, 0.01)
    const left = Math.min(100, 100 * (span.start_ms ?? 0) / scale)
    const width = Math.min(100 - left, 100 * span.elapsed_ms / scale)
    return { ...span, status: span.status ?? (span.name === 'rag.rerank_fallback' ? 'degraded' : span.code ? 'error' : 'unknown'),
      bar: span.start_ms == null ? null : { left: left + '%', width: width + '%' } }
  })
}
