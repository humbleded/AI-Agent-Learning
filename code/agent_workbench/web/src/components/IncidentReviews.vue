<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from "vue";
import { ElInput } from "element-plus";
import { getJson } from "../lib/api";
import { cancelIncident, incidentPath as prefix, pendingStart, readComparison, startIncidents, type Comparison, type Mode } from "../lib/incidentTasks";
import IncidentTaskCenter from "./IncidentTaskCenter.vue";
import IncidentComparison from "./IncidentComparison.vue";

type Decision = "approve" | "edit" | "reject";
type Event = { kind: string; role?: string; name?: string; outcome?: string; elapsed_ms?: number; tokens?: number | null; source?: string; error_code?: string; call_id?: string; started_at?: string };
type Run = {
  thread_id: string; mode: Mode; status: string; proposal: string | null; stop_reason: string | null;
  comparison_id: string | null; evidence_hash: string | null; failure_kind: string | null;
  retries_used: number; retry_budget: number; model_calls: number;
  evidence: Record<string, unknown> | null; trace: Event[];
  metrics: { elapsed_ms: number; tokens: number | null; tool_calls: number; handoffs: number };
};
type Snapshot = Run & { time: string; checkpoint_id: string; next: string[] };
const names: Record<string, string> = {
  single: "单角色诊断", multi: "采集与评审双角色", pending: "等待审批", completed: "已通过",
  rejected: "已拒绝", stopped: "已停止", reviewing: "评审中", running: "诊断中",
  collector: "证据采集", reviewer: "变更评审", diagnostician: "诊断员", human: "人工审批",
  service_logs: "读取服务事件", config_snapshot: "读取配置", health_status: "读取健康快照",
  approve: "通过", edit: "修改后通过", reject: "拒绝", evidence_insufficient: "缺少诊断证据",
  max_steps_reached: "已达到步骤上限", tool_failure: "只读工具执行失败", diagnostics_busy: "诊断工具正在服务其他请求",
  model_unconfigured: "在线模型尚未配置", model_failure: "在线模型请求失败", model_usage_missing: "模型未返回用量",
  model_input_limit: "超过单次模型输入上限", model_incomplete: "模型回答不完整",
  tool_denied: "工具策略拒绝访问", tool_arguments_invalid: "工具参数无效", tool_result_invalid: "工具返回内容校验失败",
  tool_unavailable: "只读快照不可用", tool_transport_error: "工具连接失败", tool_protocol_error: "工具协议异常",
  tool_timeout: "工具请求超时", tool_discovery_failed: "工具集不完整", session: "工具连接", discovery: "工具发现",
  execution_interrupted: "任务中断，未重复调用模型或工具", execution_failed: "任务执行异常",
  business_stop: "业务停止", permanent_failure: "永久失败", recoverable: "临时异常，重试预算已用完",
  model_timeout: "模型响应超时", model_transport_error: "模型连接失败", model_temporarily_unavailable: "模型暂时不可用",
  cancelled: "已取消", user_cancelled: "用户已取消运行",
  collect: "收集证据", review: "评审建议", approval: "人工审批", failed: "已失败", ok: "成功",
};
const label = (key?: string | null) => key ? names[key] ?? key : "";
const preset = ref("normal");
const mode = ref<Mode | "compare">("single");
const provider = ref("local");
const retryBudget = ref(1);
const comparison = ref<Comparison | null>(null);
const cancelling = ref(false);
const runs = ref<Run[]>([]);
const active = ref<Run | null>(null);
const history = ref<Snapshot[]>([]);
const replacement = ref("");
const resumeId = ref("");
const busy = ref(false);
const error = ref("");
const refresh = ref(0);
const record = ref<HTMLElement | null>(null);
const input = computed(() => ({ preset_id: preset.value, mode: mode.value, provider: provider.value, retry_budget: retryBudget.value }));
const retry = computed(() => !busy.value && pendingStart(input.value));

function jsonBody(data: unknown) {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
}
function select(run: Run) {
  if (comparison.value?.comparison_id !== run.comparison_id) comparison.value = null;
  active.value = run;
  history.value = [];
  replacement.value = run.proposal ?? "";
  resumeId.value = run.thread_id;
  if (location.pathname !== "/incidents") return;
  const url = new URL(location.href);
  url.searchParams.set("thread", run.thread_id);
  window.history.replaceState(window.history.state, "", url);
}
async function reloadHistory() {
  const run = active.value;
  if (!run) return;
  const result = await getJson<{ snapshots: Snapshot[] }>(prefix + "/" + run.thread_id + "/history");
  const pair = run.comparison_id && await readComparison(run.comparison_id);
  if (active.value !== run) return;
  history.value = result.snapshots;
  comparison.value = pair || null;
}
async function cancel(id: string) {
  if (cancelling.value) return;
  cancelling.value = true;
  error.value = "";
  try {
    const result = await cancelIncident<Run>(id);
    if (!busy.value || active.value?.thread_id === id) {
      runs.value = [result];
      select(result);
      await reloadHistory();
    }
  } catch (e) { error.value = (e as Error).message; }
  finally { cancelling.value = false; refresh.value++; }
}
async function guarded(action: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try { await action(); } catch (e) { error.value = (e as Error).message; }
  finally { busy.value = false; }
}
function run() {
  return guarded(async () => {
    runs.value = []; active.value = null; history.value = []; comparison.value = null;
    // The directory is available while the synchronous launch request is still in flight.
    const update = setTimeout(() => { refresh.value++; }, 450);
    try {
      await startIncidents<Run>(input.value, result => {
        runs.value.push(result);
        select(result);
      });
    } finally {
      clearTimeout(update);
      refresh.value++;
      await reloadHistory();
    }
  });
}
function openThread(id: string) {
  return guarded(async () => {
    const result = await getJson<Run>(prefix + "/" + encodeURIComponent(id.trim()));
    select(result);
    runs.value = runs.value.some(r => r.thread_id === id)
      ? runs.value.map(r => r.thread_id === id ? result : r) : [result];
    await reloadHistory();
    await nextTick();
    record.value?.focus();
  });
}
function submit(decision: Decision) {
  const id = active.value?.thread_id;
  if (!id) return;
  return guarded(async () => {
    const payload = { decision, idempotency_key: id + "-" + decision, ...(decision === "edit" ? { text: replacement.value } : {}) };
    const result = await getJson<Run>(prefix + "/" + id + "/resume", jsonBody(payload))
      .finally(() => { refresh.value++; });
    runs.value = runs.value.map(r => r.thread_id === id ? result : r);
    select(result); await reloadHistory();
  });
}
onMounted(() => {
  const thread = new URL(location.href).searchParams.get("thread");
  if (thread) void openThread(thread);
});
</script>

<template>
  <IncidentTaskCenter :busy="busy || cancelling" :selected="active?.thread_id" :refresh="refresh" @open="openThread" @cancel="cancel" />
  <div class="execution-grid">
    <section class="panel input-panel">
      <h2>启动变更评审</h2>
      <p class="field-help">诊断会在人工审批前暂停并保存进度。重新登录后，可从任务中心选择待审批记录，旧任务也可凭会话编号恢复。你可以通过、修改后通过或拒绝建议。</p>
      <label class="field-label" for="review-preset">诊断场景</label>
      <select id="review-preset" v-model="preset" :disabled="busy">
        <option value="normal">支付请求超时</option><option value="no_signals">无告警和日志</option><option value="step_limit">诊断步数为零</option>
      </select>
      <label class="field-label" for="review-mode">协作方式</label>
      <select id="review-mode" v-model="mode" :disabled="busy">
        <option value="single">单角色诊断</option><option value="multi">采集与评审双角色</option><option value="compare">两种方式同题对照</option>
      </select>
      <label class="field-label" for="review-provider">结论生成方式</label>
      <select id="review-provider" v-model="provider" :disabled="busy">
        <option value="local">本地规则（零模型用量）</option><option value="online">在线模型（需要服务端配置）</option>
      </select>
      <label class="field-label" for="review-retries">临时异常重试预算</label>
      <select id="review-retries" v-model.number="retryBudget" :disabled="busy">
        <option :value="0">不重试</option><option :value="1">最多重试 1 次</option><option :value="2">最多重试 2 次</option>
      </select>
      <p class="field-help">每次诊断的各节点共用预算。在线重试可能额外计费。运行中可在上方任务中心取消，已发出的请求可能仍会完成。</p>
      <ElButton type="primary" :disabled="cancelling" :loading="busy" @click="run">{{ retry ? "重试上次启动" : "启动诊断" }}</ElButton>
      <p v-if="retry" class="field-help">上次请求没有收到完整响应。重试会找回同一次诊断。</p>
      <details><summary>按旧会话编号查找</summary>
      <label class="field-label" for="resume-thread">凭会话编号恢复</label>
      <ElInput id="resume-thread" v-model="resumeId" placeholder="诊断会话编号" />
      <ElButton :disabled="busy || !resumeId.trim()" @click="openThread(resumeId)">读取进度</ElButton>
      </details>
    </section>
    <section ref="record" class="panel timeline-panel" tabindex="-1">
      <h2>诊断记录</h2>
      <ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon />
      <p v-if="!runs.length">{{ busy ? "正在读取诊断记录…" : "选择已有任务查看检查点，或启动一次诊断。" }}</p>
      <IncidentComparison v-if="comparison" :data="comparison" :busy="busy || cancelling" :selected="active?.thread_id" @open="openThread" />
      <table v-else-if="runs.length" class="comparison">
        <caption>各角色执行耗时包含只读工具和模型等待时间</caption>
        <thead><tr><th>协作方式</th><th>耗时</th><th>模型 Token</th><th>工具 / 交接</th></tr></thead>
        <tbody><tr v-for="r in runs" :key="r.thread_id">
          <td><ElButton link :disabled="busy" @click="openThread(r.thread_id)">{{ label(r.mode) }}</ElButton></td>
          <td>{{ r.metrics.elapsed_ms }} ms</td><td>{{ r.metrics.tokens ?? "未报告" }}</td>
          <td>{{ r.metrics.tool_calls }} / {{ r.metrics.handoffs }}</td>
        </tr></tbody>
      </table>
      <article v-if="active">
        <h3>{{ label(active.mode) }} · {{ label(active.status) }} · {{ active.thread_id.slice(0, 8) }}</h3>
        <ElButton v-if="['running','reviewing'].includes(active.status)" :disabled="busy" @click="openThread(active.thread_id)">更新进度</ElButton>
        <ElButton v-if="['running','reviewing','pending'].includes(active.status)" :disabled="busy" :loading="cancelling" type="danger" plain @click="cancel(active.thread_id)">取消运行</ElButton>
        <p v-if="active.stop_reason">{{ active.failure_kind ? label(active.failure_kind) + ' · ' : '' }}{{ label(active.stop_reason) }}</p>
        <p class="field-help">已重试 {{ active.retries_used }} / {{ active.retry_budget }} 次 · 模型调用 {{ active.model_calls }} 次</p>
        <p v-if="active.proposal">{{ active.proposal }}</p>
        <details v-if="active.evidence"><summary>查看采集到的原始快照</summary><pre>{{ JSON.stringify(active.evidence, null, 2) }}</pre></details>
        <ol class="trace-list"><li v-for="(event, i) in active.trace" :key="i">
          <strong v-if="event.kind === 'retry'">重试 · </strong>
          {{ label(event.name ?? event.role) }} · {{ label(event.error_code ?? event.outcome) }}
          <span v-if="event.elapsed_ms !== undefined">{{ event.elapsed_ms }} ms</span>
          <small v-if="event.source">{{ event.source === "bundled_demo" ? "内置演示数据" : "运维导入快照" }}</small>
          <small v-if="event.call_id" :title="event.call_id">只读调用 {{ event.call_id.slice(0, 8) }}</small>
        </li></ol>
        <section v-if="active.status === 'pending' && !cancelling" class="review-box">
          <h3>人工审批</h3><p>审批结果会写回本次诊断记录，服务配置由运维人员另行变更。</p>
          <label class="field-label" for="approval-text">修改建议</label>
          <ElInput id="approval-text" v-model="replacement" type="textarea" :rows="3" :maxlength="1000" />
          <div class="actions">
            <ElButton type="primary" :disabled="busy" @click="submit('approve')">通过原建议</ElButton>
            <ElButton :disabled="busy || !replacement.trim()" @click="submit('edit')">修改后通过</ElButton>
            <ElButton type="danger" plain :disabled="busy" @click="submit('reject')">拒绝</ElButton>
          </div>
        </section>
        <details v-if="history.length"><summary>回放 {{ history.length }} 个检查点</summary>
          <div v-for="s in history" :key="s.checkpoint_id" class="snapshot">
            <strong>{{ label(s.status) }}</strong> · {{ new Date(s.time).toLocaleString("zh-CN") }}
            <span v-if="s.next.length"> → {{ s.next.map(label).join(" / ") }}</span>
            <p v-if="s.stop_reason">{{ label(s.stop_reason) }}</p>
            <p v-if="s.proposal">{{ s.proposal }}</p>
          </div>
        </details>
      </article>
    </section>
  </div>
</template>

<style scoped>
select { display:block; width:100%; color:inherit; background:var(--el-bg-color); border:1px solid var(--el-border-color); border-radius:6px; padding:.6rem; margin-bottom:.8rem }
.comparison { width:100%; border-collapse:collapse; margin:1rem 0; font-size:.9rem }
caption { text-align:left; margin-bottom:.5rem }
th, td { text-align:left; padding:.4rem; border-bottom:1px solid var(--el-border-color) }
.trace-list { padding-left:1.4rem; line-height:1.8 }
.trace-list span, .trace-list small { margin-left:.5rem }
.review-box, .snapshot { border-left:2px solid var(--el-color-primary); padding:.5rem 1rem; margin:.8rem 0 }
.actions { display:flex; flex-wrap:wrap; gap:.4rem; margin:.6rem 0 }
summary { cursor:pointer; padding:.5rem 0 }
pre { white-space:pre-wrap; overflow-wrap:anywhere }
</style>
