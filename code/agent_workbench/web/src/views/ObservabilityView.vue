<script setup lang="ts">
import {ref,onMounted} from 'vue'
import {getJson} from '../lib/api'
import {isGuest} from '../lib/auth'
import ReadOnlyNotice from '../components/ReadOnlyNotice.vue'
interface Span {name:string;kind:string;elapsed_ms:number;tokens?:number;source_ids?:string[];code?:string}
interface Trace {id:string;endpoint:string;status:number;started_at:string;elapsed_ms:number;error:string|null;spans:Span[]}
interface Report {executed_at:string;summary:Record<string,string|number|null>}
interface Evaluation {available:boolean;report?:Report}
interface RequestSummary {count:number;errors:number;average_ms:number|null}
const traces=ref<Trace[]>([]), report=ref<Report|null>(null), error=ref(''), busy=ref(false)
const publicRequests=ref<RequestSummary|null>(null)
async function refresh() {
  busy.value=true;error.value=''
  try {
    if (isGuest.value) {
      const summary=await getJson<{evaluation:Evaluation;requests:RequestSummary}>('/api/observability/public-summary')
      report.value=summary.evaluation.report??null
      publicRequests.value=summary.requests
    } else {
      const [runs, evaluation]=await Promise.all([getJson<{items:Trace[]}>('/api/observability/traces'),
        getJson<Evaluation>('/api/observability/evaluation')])
      traces.value=runs.items;report.value=evaluation.report??null
    }
  } catch(e){error.value=(e as Error).message} finally {busy.value=false}
}
onMounted(refresh)
</script>
<template>
<div class="page-intro"><div><h1>评估与运行观测</h1><p>{{ isGuest ? '查看固定题集的评估结果和公开工作台近期请求的汇总。' : '查看固定题集的离线结果，按请求核对耗时、来源与错误。' }}</p></div>
<button @click="refresh" :disabled="busy">刷新</button></div>
<p v-if="error" role="alert">{{error}}</p>
<section class="panel control-panel"><h2>固定题集</h2>
<template v-if="report"><small>{{report.executed_at}}</small>
<dl><template v-for="(v,k) in report.summary" :key="k"><dt>{{k}}</dt><dd>{{v??'未报告'}}</dd></template></dl></template>
<p v-else>还没有评测结果。</p></section>
<template v-if="isGuest">
<section class="panel control-panel"><h2>公开工作台最近 100 次请求</h2>
  <dl v-if="publicRequests">
    <dt>已记录请求</dt><dd>{{publicRequests.count}}</dd>
    <dt>出错请求</dt><dd>{{publicRequests.errors}}</dd>
    <dt>平均耗时</dt><dd>{{publicRequests.average_ms === null ? '暂无数据' : publicRequests.average_ms + ' ms'}}</dd>
  </dl>
</section>
<ReadOnlyNotice detail="登录账号后可查看自己有权限的请求明细，包括耗时、来源和错误。" />
</template>
<section v-else class="panel control-panel"><h2>最近请求</h2><p v-if="!traces.length">还没有可查看的运行记录。</p>
<details v-for="t in traces" :key="t.id"><summary>{{t.endpoint}} · {{t.status}} · {{t.elapsed_ms}} ms</summary>
<small>{{t.started_at}} · {{t.id}}</small><p v-if="t.error">{{t.error}}</p>
<table v-if="t.spans.length"><thead><tr><th>操作</th><th>耗时</th><th>Token</th><th>命中来源 / 错误</th></tr></thead>
<tbody><tr v-for="(s,i) in t.spans" :key="i"><td>{{s.kind}} · {{s.name}}</td><td>{{s.elapsed_ms}} ms</td>
<td>{{s.tokens??'未报告'}}</td><td>{{s.source_ids?.join('、') || s.code || '—'}}</td></tr></tbody></table>
</details></section></template>
