<script setup lang="ts">
import { onMounted, ref } from "vue";
import { getJson } from "../lib/api";

type Mode = "single" | "multi";
type Decision = "approve" | "edit" | "reject";
type Event = { kind: string; role?: string; name?: string; outcome?: string; elapsed_ms?: number; tokens?: number | null; source?: string };
type Run = {
  thread_id: string; mode: Mode; status: string; proposal: string | null; stop_reason: string | null;
  evidence: Record<string, unknown> | null; trace: Event[];
  metrics: { elapsed_ms: number; tokens: number | null; tool_calls: number; handoffs: number };
};
type Snapshot = Run & { time: string; checkpoint_id: string; next: string[] };
const prefix = "/api/incidents/runs";
const names: Record<string, string> = {
  single: "单角色诊断", multi: "采集与评审双角色", pending: "等待审批", completed: "已通过",
  rejected: "已拒绝", stopped: "已停止", reviewing: "评审中", running: "诊断中",
  collector: "证据采集", reviewer: "变更评审", diagnostician: "诊断员", human: "人工审批",
  service_logs: "读取服务事件", config_snapshot: "读取配置", health_status: "读取健康快照",
  approve: "通过", edit: "修改后通过", reject: "拒绝", evidence_insufficient: "缺少诊断证据",
  max_steps_reached: "已达到步骤上限", tool_failure: "只读工具执行失败", diagnostics_busy: "诊断工具正在服务其他请求",
  model_unconfigured: "在线模型尚未配置", model_failure: "在线模型请求失败", model_usage_missing: "模型未返回用量",
  model_input_limit: "超过单次模型输入上限", model_incomplete: "模型回答不完整",
};
const label = (key?: string | null) => key ? names[key] ?? key : "";
const preset = ref("normal");
const mode = ref<Mode | "compare">("single");
const provider = ref("local");
const runs = ref<Run[]>([]);
const active = ref<Run | null>(null);
const history = ref<Snapshot[]>([]);
const replacement = ref("");
const resumeId = ref("");
const busy = ref(false);
const error = ref("");

function jsonBody(data: unknown) {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
}
function select(run: Run) {
  active.value = run;
  replacement.value = run.proposal ?? "";
  resumeId.value = run.thread_id;
  const url = new URL(location.href);
  url.searchParams.set("thread", run.thread_id);
  window.history.replaceState(window.history.state, "", url);
}
async function reloadHistory() {
  if (active.value) {
    history.value = (await getJson<{ snapshots: Snapshot[] }>(prefix + "/" + active.value.thread_id + "/history")).snapshots;
  }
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
    runs.value = []; active.value = null; history.value = [];
    const modes = mode.value === "compare" ? ["single", "multi"] : [mode.value];
    for (const currentMode of modes) {
      const result = await getJson<Run>(prefix, jsonBody({ preset_id: preset.value, mode: currentMode, provider: provider.value }));
      runs.value.push(result);
      select(result);
    }
    await reloadHistory();
  });
}
function openThread(id: string) {
  return guarded(async () => {
    const result = await getJson<Run>(prefix + "/" + encodeURIComponent(id.trim()));
    select(result);
    if (!runs.value.some(r => r.thread_id === id)) runs.value = [result];
    await reloadHistory();
  });
}
function submit(decision: Decision) {
  const id = active.value?.thread_id;
  if (!id) return;
  return guarded(async () => {
    const payload = { decision, idempotency_key: id + "-" + decision, ...(decision === "edit" ? { text: replacement.value } : {}) };
    const result = await getJson<Run>(prefix + "/" + id + "/resume", jsonBody(payload));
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
  <div class="execution-grid">
    <section class="panel input-panel">
      <h2>启动变更评审</h2>
      <p class="field-help">诊断生成变更建议后，会在人工审批前暂停并保存进度。刷新后可凭会话编号恢复，再选择通过、修改后通过或拒绝。</p>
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
      <ElButton type="primary" :loading="busy" @click="run">启动诊断</ElButton>
      <label class="field-label" for="resume-thread">凭会话编号恢复</label>
      <ElInput id="resume-thread" v-model="resumeId" placeholder="诊断会话编号" />
      <ElButton :disabled="busy || !resumeId.trim()" @click="openThread(resumeId)">读取进度</ElButton>
    </section>
    <section class="panel timeline-panel">
      <h2>诊断记录</h2>
      <ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon />
      <p v-if="!runs.length">{{ busy ? "正在读取诊断记录…" : "选择场景启动诊断，或输入已有会话编号。" }}</p>
      <table v-if="runs.length" class="comparison">
        <caption>各角色执行耗时包含只读工具和模型等待时间</caption>
        <thead><tr><th>协作方式</th><th>耗时</th><th>模型 Token</th><th>工具 / 交接</th></tr></thead>
        <tbody><tr v-for="r in runs" :key="r.thread_id">
          <td><ElButton link :disabled="busy" @click="openThread(r.thread_id)">{{ label(r.mode) }}</ElButton></td>
          <td>{{ r.metrics.elapsed_ms }} ms</td><td>{{ r.metrics.tokens ?? "未报告" }}</td>
          <td>{{ r.metrics.tool_calls }} / {{ r.metrics.handoffs }}</td>
        </tr></tbody>
      </table>
      <article v-if="active">
        <h3>{{ label(active.mode) }} · {{ label(active.status) }}</h3>
        <p v-if="active.stop_reason">{{ label(active.stop_reason) }}</p>
        <p v-if="active.proposal">{{ active.proposal }}</p>
        <details v-if="active.evidence"><summary>查看采集到的原始快照</summary><pre>{{ JSON.stringify(active.evidence, null, 2) }}</pre></details>
        <ol class="trace-list"><li v-for="(event, i) in active.trace" :key="i">
          {{ label(event.name ?? event.role) }} · {{ label(event.outcome) }}
          <span v-if="event.elapsed_ms !== undefined">{{ event.elapsed_ms }} ms</span>
          <small v-if="event.source">{{ event.source === "bundled_demo" ? "内置演示数据" : "运维导入快照" }}</small>
        </li></ol>
        <section v-if="active.status === 'pending'" class="review-box">
          <h3>人工审批</h3><p>审批结果会写回本次诊断记录，服务配置由运维人员另行变更。</p>
          <label class="field-label" for="approval-text">修改建议</label>
          <ElInput id="approval-text" v-model="replacement" type="textarea" :rows="3" :maxlength="1000" />
          <div class="actions">
            <ElButton type="primary" :disabled="busy" @click="submit('approve')">通过原建议</ElButton>
            <ElButton :disabled="busy || !replacement.trim()" @click="submit('edit')">修改后通过</ElButton>
            <ElButton type="danger" plain :disabled="busy" @click="submit('reject')">拒绝</ElButton>
          </div>
        </section>
        <details v-if="history.length"><summary>回放 {{ history.length }} 个已保存的状态</summary>
          <div v-for="s in history" :key="s.checkpoint_id" class="snapshot">
            <strong>{{ label(s.status) }}</strong> · {{ new Date(s.time).toLocaleTimeString() }}
            <span v-if="s.next.length"> → {{ s.next.join(" / ") }}</span>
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
