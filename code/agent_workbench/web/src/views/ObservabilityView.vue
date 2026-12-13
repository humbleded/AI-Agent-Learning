<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { getJson } from '../lib/api'
import { isGuest } from '../lib/auth'
import { traceLocation } from '../lib/queryActions'
import { ms, rate, outcomeLabel, timeline, type Trace, type Metrics } from '../lib/traceDisplay'
import { rerankNotice } from '../lib/retrievalDebug'
import ReadOnlyNotice from '../components/ReadOnlyNotice.vue'

interface Report { executed_at: string; summary: Record<string, string | number | null> }
interface Evaluation { available: boolean; report?: Report }
interface RequestSummary { count: number; errors: number; average_ms: number | null }
const traces = ref<Trace[]>([]), report = ref<Report | null>(null), error = ref(''), busy = ref(false)
const metrics = ref<Metrics | null>(null), publicRequests = ref<RequestSummary | null>(null)
const route = useRoute()
const selected = computed(() => !isGuest.value && typeof route.query.trace === 'string'
  ? traceLocation(route.query.trace)?.query.trace : undefined)
let version = 0
async function refresh() {
  const current = ++version
  busy.value = true
  error.value = ''
  const target = selected.value
  try {
    if (isGuest.value) {
      const summary = await getJson<{evaluation: Evaluation; requests: RequestSummary; metrics: Metrics}>(
        '/api/observability/public-summary?include_metrics=true')
      if (version !== current) return
      report.value = summary.evaluation.report ?? null
      publicRequests.value = summary.requests
      metrics.value = summary.metrics
    } else {
      const [runs, evaluation, stats] = await Promise.all([
        getJson<{items: Trace[]}>('/api/observability/traces'),
        getJson<Evaluation>('/api/observability/evaluation'),
        getJson<Metrics>('/api/observability/metrics'),
      ])
      if (version !== current) return
      traces.value = runs.items
      report.value = evaluation.report ?? null
      metrics.value = stats
      if (target) {
        const match = runs.items.find(t => t.id === target)
          ?? await getJson<Trace>('/api/observability/traces/' + target)
        if (version === current) traces.value = [match, ...runs.items.filter(t => t.id !== target)]
      }
    }
  } catch (cause) {
    if (version === current) error.value = (cause as Error).message
  } finally {
    if (version === current) busy.value = false
  }
}
watch([selected, isGuest], () => {
  traces.value = []
  report.value = publicRequests.value = metrics.value = null
  void refresh()
}, { immediate: true })
</script>

<template>
  <div class="page-intro"><div>
    <h1>评估与运行观测</h1>
    <p>{{ isGuest ? '公开工作台' : '当前账号可见范围' }}最近 100 次请求 · 实际记录 {{ metrics?.count ?? '—' }} 次</p>
  </div><button @click="refresh" :disabled="busy">刷新</button></div>
  <p v-if="error" role="alert">{{ error }}{{ selected ? ' 若任务刚结束，请稍后刷新。' : '' }}</p>
  <div v-if="metrics" class="stats">
    <div class="panel"><span>请求耗时 P95</span><strong>{{ ms(metrics.p95_ms) }}</strong></div>
    <div class="panel"><span>错误率</span><strong>{{ rate(metrics.error_rate) }}</strong></div>
    <div class="panel"><span>首字延迟 P95 · {{ metrics.first_token_count }} 次</span><strong>{{ ms(metrics.first_token_p95_ms) }}</strong></div>
    <div class="panel"><span>降级率 · {{ metrics.degradation_count }} 次有记录</span><strong>{{ rate(metrics.degradation_rate) }}</strong></div>
  </div>
  <p class="help">P95 表示至少 95% 的样本耗时不超过该值。首字按服务端首次给出回答正文计时，当前整段返回。错误含 HTTP 错误和业务失败，正常拒答与证据不足单独统计。</p>
  <div v-if="metrics" class="counts">
    <span v-for="(count, outcome) in metrics.outcomes" :key="outcome">{{ outcomeLabel(outcome) }} {{ count }}</span>
  </div>
  <template v-if="isGuest">
    <section class="panel control-panel"><h2>公开工作台最近 100 次请求</h2>
      <dl v-if="publicRequests">
        <dt>已记录请求</dt><dd>{{ publicRequests.count }}</dd>
        <dt>出错请求</dt><dd>{{ publicRequests.errors }}</dd>
        <dt>平均耗时</dt><dd>{{ ms(publicRequests.average_ms) }}</dd>
      </dl>
    </section>
    <ReadOnlyNotice detail="登录账号后可查看自己有权限的请求明细，包括耗时、来源和错误。" />
  </template>
  <section v-else class="panel control-panel runs">
    <h2>最近请求</h2><p v-if="!traces.length && !busy">还没有可查看的运行记录。</p>
    <details v-for="t in traces" :key="t.id" :open="selected === t.id" :class="{ target: selected === t.id }">
      <summary>
        <b v-if="selected === t.id">本次请求 · </b>{{ t.endpoint }} · HTTP {{ t.status }} · {{ outcomeLabel(t.business_outcome) }}
        <span v-if="t.degraded"> · 已降级</span> · {{ ms(t.elapsed_ms) }}
      </summary>
      <p>{{ t.started_at }} · Trace {{ t.id }} · {{ t.business_outcome ?? '未知' }}</p>
      <p v-if="t.task_id">工作室任务 {{ t.task_id }}</p><p v-if="t.run_id">诊断运行 {{ t.run_id }}</p>
      <p v-if="t.first_token_ms != null">首字延迟 {{ ms(t.first_token_ms) }}</p>
      <p v-if="t.error" class="error">{{ t.error }}</p>
      <div v-if="t.spans.length" class="table-wrap">
        <table>
          <thead><tr><th>阶段</th><th>执行时间线</th><th>状态</th><th>耗时</th><th>Token</th><th>命中来源</th><th>错误码</th></tr></thead>
          <tbody>
            <tr v-for="(s,i) in timeline(t)" :key="i" :class="s.status">
              <td>{{ s.kind }} · {{ s.name }}</td>
              <td>
                <template v-if="s.bar">
                  <div class="track"><i :style="s.bar"></i></div><small>+{{ ms(s.start_ms) }}</small>
                </template><span v-else>无起点记录</span>
              </td>
              <td>{{ outcomeLabel(s.status) }}</td><td>{{ ms(s.elapsed_ms) }}</td><td>{{ s.tokens ?? '未报告' }}</td>
              <td>
                {{ s.source_ids?.join('、') || '—' }}
                <div v-if="s.citation_coverage != null">引用覆盖率 {{ rate(s.citation_coverage) }} · {{ s.claim_count }} 条陈述中 {{ s.unsupported_count }} 条支撑不足</div>
              </td>
              <td>{{ s.code || '—' }}<div v-if="s.name === 'rag.rerank_fallback'">{{ rerankNotice(s.code) }}</div></td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else>本次请求没有记录阶段明细。</p>
    </details>
  </section>
  <section class="panel control-panel"><h2>固定题集</h2>
    <template v-if="report"><small>{{ report.executed_at }}</small>
      <dl><template v-for="(v,k) in report.summary" :key="k"><dt>{{ k }}</dt><dd>{{ v ?? '未报告' }}</dd></template></dl>
    </template><p v-else>还没有评测结果。</p>
  </section>
</template>

<style scoped>
.stats { display:grid; grid-template-columns: repeat(auto-fit, minmax(min(180px,100%),1fr)); gap:12px; }
.stats div { padding:18px; display:grid; gap:10px; font-size:13px; }
.stats strong { font-size:22px; font-variant-numeric:tabular-nums; }
.help, details p { font-size:12px; line-height:1.8; opacity:.82; }
.counts { display:flex; flex-wrap:wrap; gap:10px; margin-bottom:18px; font-size:12px; }
.counts span { padding:5px 10px; background:color-mix(in srgb,currentColor 6%,transparent); border-radius:6px; }
.runs, .runs details, .table-wrap { min-width:0; max-width:100%; overflow-wrap:anywhere; }
details { padding:12px 0; border-top:1px solid color-mix(in srgb,currentColor 14%,transparent); }
summary { cursor:pointer; font-size:14px; line-height:1.7; }
.target { border-inline-start:3px solid var(--wb-accent,#368877); padding-inline-start:12px; }
.table-wrap { overflow-x:auto; }
table { width:100%; min-width:800px; table-layout:fixed; font-size:12px; text-align:left; border-collapse:collapse; }
th, td { padding:10px 6px; line-height:1.55; border-bottom:1px solid color-mix(in srgb,currentColor 10%,transparent); }
th:first-child,th:nth-child(2),th:nth-child(6),th:last-child { width:18%; }
.track { position:relative; background:color-mix(in srgb,currentColor 8%,transparent); height:7px; border-radius:5px; }
.track i { display:block; position:absolute; min-width:2px; height:100%; border-radius:5px; background:var(--wb-accent,#368877); }
.error .track i { background:#c04944; }
.degraded .track i { background:#cc8826; }
</style>
