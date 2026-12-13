<script setup lang="ts">
import { apiFetch, isGuest, knowledgeInput } from '../lib/auth';
import { blockedQuestion, publicExamples, sampleNotice } from '../lib/publicQuestions';
import RetrievalOptions from '../components/RetrievalOptions.vue';
import RetrievalDebugger from '../components/RetrievalDebugger.vue';
import EvidenceSummary from '../components/EvidenceSummary.vue';
import QueryActions from '../components/QueryActions.vue';
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from "vue";
import { useRoute } from "vue-router";
import {
  Search,
  Sparkles,
  FileText,
  ArrowUpRight,
  X,
  BookOpen,
  Workflow,
} from "@lucide/vue";
import { consumeEvents, getJson } from "../lib/api";
import { answerMethod, availableModes, indexNotice, runSummary } from "../lib/knowledgeDisplay";
import type { KnowledgeIndexStats, KnowledgeResult, KnowledgeStatus } from "../lib/knowledgeSession";
import { locateExcerpt, useSourceReader, type Source } from "../lib/knowledgeSource";
import MarkdownText from "../components/MarkdownText.vue";

defineOptions({ name: "KnowledgeView" });
const status = ref<KnowledgeStatus | null>(null);
const scanNotice = ref("");
const question = ref("");
const route = useRoute();
watch(() => route.path === '/knowledge' ? route.query.q : undefined, (value) => {
  if (typeof value === 'string' && value.trim()) question.value = value.trim().slice(0, 1000);
}, { immediate: true });
const busy = ref(false);
const traceId = ref<string>();
const cancelled = ref(false);
let stream: AbortController | undefined;
function rerun() {
  if (busy.value) return;
  question.value = submittedQuestion.value;
  void ask();
}
const error = ref("");
const result = ref<KnowledgeResult | null>(null);
const sources = ref<Source[]>([]);
const steps = ref<{ label: string; query?: string; sources?: Source[] }[]>([]);
const submittedQuestion = ref("");
const sourceDialog = ref<HTMLDialogElement | null>(null);
const { selectedSource, sourceDetail, sourceError, clearSource, selectSource } = useSourceReader();
const location = computed(() => selectedSource.value && sourceDetail.value
  ? locateExcerpt(sourceDetail.value, selectedSource.value, result.value?.citation_check?.offsets[selectedSource.value.citation_id])
  : null);
const examples = computed(() => isGuest.value
  ? publicExamples(status.value)
  : [
    { label: '工具调用与 Agent', question: '模型发出工具调用请求后，工具由谁真正执行？为什么只会 Tool Calling 还不算多步 Agent？' },
    { label: 'LangGraph 如何恢复状态', question: 'LangGraph 第二次调用会自动接着上次的状态吗？如果要求进程重启后继续，还需要什么？' },
  ]);
const unavailable = computed(() => isGuest.value && blockedQuestion(status.value, question.value));
async function refreshStatus() {
  try {
    status.value = await getJson<KnowledgeStatus>("/api/knowledge/status");
    scanNotice.value = indexNotice(status.value);
    error.value = "";
  } catch (e) {
    status.value = null;
    scanNotice.value = "";
    error.value = (e as Error).message;
  }
}
onActivated(() => { if (!busy.value) void refreshStatus(); });
async function ask() {
  if (busy.value || !question.value.trim() || unavailable.value) return;
  closeSource();
  stream = new AbortController();
  const {signal} = stream;
  cancelled.value = false;
  traceId.value = undefined;
  busy.value = true;
  error.value = "";
  result.value = null;
  sources.value = [];
  steps.value = [];
  submittedQuestion.value = question.value.trim();
  let terminal = false;
  try {
    if (isGuest.value) {
      await refreshStatus();
      signal.throwIfAborted();
      if (unavailable.value) return;
    }
    const response = await apiFetch("/api/knowledge/stream", {
      method: "POST", signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(knowledgeInput(submittedQuestion.value)),
    });
    traceId.value = response.headers.get("x-trace-id") ?? undefined;
    await consumeEvents(response, (event, data) => {
      if (terminal || signal.aborted) return;
      if (event === "index") scanNotice.value = indexNotice(data as KnowledgeIndexStats);
      if (event === "step") {
        const update = data as { label: string };
        steps.value.push({ label: update.label });
      }
      if (event === "retrieval") {
        const update = data as {
          query: string;
          search_count: number;
          sources: Source[];
        };
        steps.value.push({
          label: `第 ${update.search_count} 次检索 · 找到 ${update.sources.length} 个片段`,
          query: update.query,
          sources: update.sources,
        });
        for (const source of update.sources) {
          const found = sources.value.findIndex(
            (s) => s.citation_id === source.citation_id,
          );
          if (found < 0) sources.value.push(source);
          else sources.value[found] = source;
        }
      }
      if (event === "final") {
        result.value = data as KnowledgeResult;
        sources.value = result.value.sources;
        const selected = selectedSource.value;
        if (selected && !sources.value.some(source =>
          source.citation_id === selected.citation_id && source.source_id === selected.source_id))
          closeSource();
        terminal = true;
      }
      if (event === "error") {
        error.value = (data as { message: string }).message;
        terminal = true;
      }
    });
    if (!terminal)
      throw new Error(
        "连接已结束，但没有收到最终答案。已找到的片段仍可查看，请稍后重试。",
      );
  } catch (e) {
    if (signal.aborted) cancelled.value = true;
    else error.value = (e as Error).message;
  } finally {
    stream = undefined;
    busy.value = false;
  }
}
function openSource(source: Source) {
  if (!sourceDialog.value?.open) sourceDialog.value?.showModal();
  return selectSource(source);
}
function closeSource() {
  clearSource();
  sourceDialog.value?.close();
}
function onDialogClosed() {
  // Native close is queued. A newer selection may already have reopened the dialog.
  if (!sourceDialog.value?.open) clearSource();
}
onDeactivated(closeSource);
onBeforeUnmount(() => { stream?.abort(); closeSource(); });
</script>

<template>
  <div class="page-intro">
    <div>
      <span class="eyebrow">YOUR KNOWLEDGE · CONNECTED</span>
      <h1>{{ isGuest ? '公开知识问答' : '让你的积累，随问随到。' }}</h1>
      <p>{{ isGuest ? '从公开工程样本中查找答案，点击引用编号即可核对原文。' : '从你写过的笔记中找到答案，让每个结论都能回到原文。' }}</p>
    </div>
    <span class="subtle-pill"><BookOpen :size="15" /> {{ isGuest ? '公开资料' : '已授权资料' }}</span>
  </div>
  <div class="knowledge-status panel">
    <div>
      <span class="tiny-dot"></span
      ><strong>{{
        status?.available ? "知识库已连接" : "等待可检索资料"
      }}</strong
      ><span v-if="status">{{ status.stored_document_count }} 份已入库资料</span>
    </div>
    <ElButton text @click="refreshStatus" :disabled="busy">刷新范围</ElButton>
    <p v-if="isGuest">公开只读模式。访客共享 24 小时问答额度。</p>
    <p v-else>问答只检索已入库资料。<RouterLink to="/documents"><u>管理文档{{ status?.scopes?.length ? '与同步笔记' : '' }}</u></RouterLink></p>
    <p v-if="status">可用检索方式 · {{ availableModes(status) }}</p>
    <p v-if="scanNotice" role="status">{{ scanNotice }}</p>
  </div>
  <div class="knowledge-layout">
    <div class="knowledge-main">
      <section class="panel knowledge-query">
        <div class="panel-heading">
          <h2><Sparkles :size="19" /> {{ isGuest ? '向公开资料提问' : '问问自己的知识库' }}</h2>
          <ElTag size="small" effect="plain">{{ answerMethod(status?.answer_provider) }}</ElTag>
        </div>
        <label class="field-label" for="knowledge-question"
          >你想从资料里找到什么？</label
        >
        <RetrievalOptions />
        <textarea
          id="knowledge-question"
          v-model="question"
          :disabled="busy"
          maxlength="1000"
          rows="4"
          :placeholder="isGuest ? '选择下方可用示例，或就已入库的公开资料提问' : '例如：Tool Calling 和多步 Agent 有什么区别？'"
        />
        <div class="knowledge-examples">
          <button
            v-for="example in examples"
            :key="example.label"
            :disabled="busy || ('disabled' in example && example.disabled)"
            @click="question = example.question"
          >
            {{ example.label }}
            <ArrowUpRight :size="13" />
          </button>
        </div>
        <p v-if="isGuest && sampleNotice(status)" class="field-help" role="status">{{ sampleNotice(status) }}</p>
        <p class="field-help knowledge-disclosure">
          <template v-if="status?.answer_provider === 'local:extractive'">回答直接摘自命中的原文。</template>
          <template v-else-if="status?.answer_provider">问题和命中的少量片段将发送给 {{ status.answer_provider }} 生成回答。</template>
          <template v-if="!isGuest">使用混合检索时，搜索词和相关片段可能发给已配置的向量与排序服务。</template>
        </p>
        <div class="knowledge-submit">
          <span v-if="isGuest" class="caption">仅查询公开资料</span>
          <span v-else-if="status?.limits?.max_searches && status.limits.results_per_search" class="caption">
            最多 {{ status.limits.max_searches }} 次检索 · 每次最多 {{ status.limits.results_per_search }} 个片段
          </span>
          <ElButton
            type="primary"
            size="large"
            :loading="busy"
            :disabled="!question.trim() || !status?.available || unavailable"
            @click="ask"
            ><Search v-if="!busy" :size="17" />{{
              busy ? "正在查询" : "检索并回答"
            }}</ElButton
          >
        </div>
      </section>
      <QueryActions v-if="submittedQuestion" :running="busy" :cancelled="cancelled"
        :disabled="!status?.available || (isGuest && blockedQuestion(status, submittedQuestion))"
        :trace-id="traceId" :sources="result?.sources ?? []" @stop="stream?.abort()" @rerun="rerun" />
      <RetrievalDebugger v-if="!isGuest" :question="question" :available="!!status?.available" />
      <ElAlert
        v-if="error"
        :title="error"
        type="error"
        :closable="false"
        show-icon
      />
      <section v-if="result" class="panel knowledge-answer" aria-live="polite">
        <span class="eyebrow">{{
          result.refused ? "需要更多资料" : isGuest ? "基于公开原文" : "基于已授权资料"
        }}</span>
        <h2>{{ submittedQuestion }}</h2>
        <p class="run-summary">{{ runSummary(result) }}</p>
        <EvidenceSummary :result="result" />
        <MarkdownText :content="result.answer" />
        <div v-if="result.sources.length" class="knowledge-examples" aria-label="回答引用">
          <button v-for="source in result.sources" :key="source.citation_id"
            :title="`查看原文：${source.title}`" @click="openSource(source)">[{{ source.citation_id }}]</button>
        </div>
        <p v-if="result.sources.length" class="caption">点击引用编号查看完整原文。</p>
      </section>
      <section v-if="sources.length" class="knowledge-sources">
        <div class="section-heading">
          <h2>找到的原文片段</h2>
          <span>{{ sources.length }} 个片段</span>
        </div>
        <article
          v-for="source in sources"
          :key="source.citation_id"
          class="panel knowledge-source"
        >
          <div class="knowledge-source-heading">
            <span class="citation-pill">{{ source.citation_id }}</span>
            <h3>{{ source.title }}</h3>
            <button
              @click="openSource(source)"
              :aria-label="`查看原文：${source.title}`"
            >
              <FileText :size="15" /> 查看原文
            </button>
          </div>
          <p class="knowledge-path">{{ source.relative_path }}</p>
          <details>
            <summary>展开命中的内容</summary>
            <pre>{{ source.excerpt }}</pre>
          </details>
        </article>
      </section>
      <section
        v-if="!busy && !result && !sources.length"
        class="panel empty-state knowledge-empty"
      >
        <BookOpen :size="36" />
        <h3>{{ isGuest ? '从一个公开样本问题开始' : '你写过的笔记，现在可以为你回答。' }}</h3>
        <p>试试上方的示例。这里会显示真实答案和资料出处。</p>
      </section>
    </div>
    <aside class="panel knowledge-process">
      <div class="panel-heading">
        <h2><Workflow :size="18" /> 看见检索过程</h2>
      </div>
      <p class="field-help">这里显示本次查询实际使用的搜索词和命中片段数。</p>
      <ol v-if="steps.length">
        <li v-for="(step, index) in steps" :key="index">
          <span>{{ index + 1 }}</span>
          <div>
            <strong>{{ step.label }}</strong>
            <p v-if="step.query">{{ step.query }}</p>
            <details v-if="step.sources?.length && result && !isGuest">
              <summary>{{ result.model_calls ? '本轮送入回答模型的片段' : '本轮原文摘录依据' }}</summary>
              <p v-for="source in step.sources" :key="source.citation_id">[{{ source.citation_id }}] {{ source.excerpt }}</p>
            </details>
          </div>
        </li>
      </ol>
      <div v-else class="knowledge-process-empty">
        <Search :size="26" />
        <p>提交问题后<br />在这里跟随每一步。</p>
      </div>
      <p v-if="busy" class="waiting-message">等待下一条真实执行结果…</p>
    </aside>
  </div>
  <dialog
    ref="sourceDialog"
    class="knowledge-dialog"
    aria-labelledby="source-title"
    @click.self="closeSource"
    @cancel.prevent="closeSource"
    @close="onDialogClosed"
  >
    <header>
      <div>
        <span class="eyebrow">READ ORIGINAL</span>
        <h2 id="source-title">{{ sourceDetail?.title ?? selectedSource?.title ?? "查看原文" }}</h2>
      </div>
      <button @click="closeSource" aria-label="关闭原文">
        <X :size="21" />
      </button>
    </header>
    <p class="knowledge-path">{{ sourceDetail?.relative_path }}</p>
    <div v-if="sourceDetail && location" class="located">
      <strong>已定位至第 {{ location.line }} 行</strong>
      <p><mark>{{ location.excerpt }}</mark></p>
    </div>
    <p v-else-if="sourceDetail" role="alert">当前原文与引用位置不一致，请重新检索核对。</p>
    <ElAlert
      v-if="sourceError"
      :title="sourceError"
      type="error"
      :closable="false"
    />
    <MarkdownText :content="sourceDetail?.content ?? (sourceError ? '' : '正在读取原文…')" />
  </dialog>
</template>

<style scoped>
.subtle-pill {
  display: inline-flex;
  gap: 8px;
  align-items: center;
}
.knowledge-status {
  padding: 18px 24px;
  margin-bottom: 24px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.knowledge-status > div {
  display: flex;
  gap: 12px;
  align-items: center;
  flex: 1;
  flex-wrap: wrap;
}
.knowledge-status > div > span:last-child {
  font-size: 12px;
  opacity: 0.65;
}
.knowledge-status > p {
  flex-basis: 100%;
  margin: 0;
  font-size: 12px;
  opacity: 0.7;
  line-height: 1.7;
}
.knowledge-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 285px;
  gap: 24px;
  align-items: start;
}
.knowledge-main {
  min-width: 0;
  display: grid;
  gap: 22px;
}
.knowledge-query textarea {
  width: 100%;
  border: 1px solid var(--el-border-color, #dce6e2);
  background: var(--el-fill-color-blank, #fff);
  color: var(--el-text-color-primary, #263c3a);
  border-radius: 12px;
  padding: 17px;
  resize: vertical;
  min-height: 110px;
  font: inherit;
  line-height: 1.7;
  outline: none;
}
.knowledge-query textarea:focus {
  border-color: var(--el-color-primary);
  box-shadow: 0 0 0 3px var(--el-color-primary-light-9);
}
.knowledge-examples {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 12px 0 17px;
}
.knowledge-examples button {
  background: transparent;
  color: inherit;
  border: 1px solid var(--el-border-color, #dce6e2);
  border-radius: 20px;
  padding: 7px 10px;
  cursor: pointer;
  font: inherit;
  font-size: 11px;
  display: flex;
  align-items: center;
  gap: 5px;
}
.knowledge-examples button:hover {
  border-color: var(--el-color-primary);
}
.knowledge-disclosure {
  line-height: 1.8;
}
.knowledge-submit {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
}
.knowledge-answer h2 {
  font-size: 20px;
  line-height: 1.5;
  margin: 13px 0 20px;
}
.run-summary {
  font-size: 13px;
  line-height: 1.8;
  margin: 0 0 16px;
  color: var(--el-text-color-regular, #495d55);
}
.knowledge-answer-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 14px;
  line-height: 1.95;
}
.knowledge-answer .caption {
  margin-top: 22px;
  margin-bottom: 0;
}
.knowledge-source {
  padding: 20px;
  margin-bottom: 12px;
}
.knowledge-source-heading {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.knowledge-source-heading h3 {
  font-size: 14px;
  flex: 1;
  margin: 0;
  min-width: 100px;
}
.knowledge-source-heading button {
  border: 0;
  background: transparent;
  color: var(--el-color-primary);
  font: inherit;
  font-size: 12px;
  display: flex;
  align-items: center;
  cursor: pointer;
  padding: 5px;
}
.citation-pill {
  padding: 5px 8px;
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
  font-size: 11px;
  border-radius: 6px;
  font-weight: 700;
}
.knowledge-path {
  font-size: 11px;
  opacity: 0.65;
  margin: 12px 0;
  word-break: break-all;
  line-height: 1.8;
}
.knowledge-source summary {
  font-size: 12px;
  cursor: pointer;
  opacity: 0.8;
}
.knowledge-source pre {
  margin-bottom: 0;
  max-height: 350px;
  overflow: auto;
}
.knowledge-process {
  padding: 23px;
  position: sticky;
  top: 24px;
}
.knowledge-process ol {
  list-style: none;
  padding: 0;
  margin: 25px 0 0;
}
.knowledge-process li {
  display: flex;
  gap: 12px;
  padding-bottom: 22px;
  font-size: 12px;
  line-height: 1.65;
}
.knowledge-process li > span {
  width: 23px;
  height: 23px;
  border: 1px solid var(--el-border-color, #dce6e2);
  border-radius: 50%;
  display: grid;
  place-items: center;
  flex-shrink: 0;
  font-size: 10px;
}
.knowledge-process li p {
  margin: 5px 0 0;
  opacity: 0.65;
  overflow-wrap: anywhere;
}
.knowledge-process summary { cursor: pointer; color: var(--el-color-primary); margin-top: 6px; }
.knowledge-process details[open] { max-height: 320px; overflow-y: auto; }
.knowledge-process-empty {
  display: grid;
  justify-items: center;
  opacity: 0.55;
  padding: 42px 0;
  text-align: center;
  line-height: 1.8;
  font-size: 12px;
}
.knowledge-process-empty p {
  margin-top: 15px;
}
.knowledge-empty {
  padding: 48px 20px;
}
.knowledge-dialog {
  width: min(850px, 92vw);
  max-height: 85vh;
  border: 1px solid var(--el-border-color, #dce6e2);
  border-radius: 18px;
  padding: 26px;
  color: var(--el-text-color-primary, #263c3a);
  background: var(--el-bg-color, #fff);
  box-shadow: 0 25px 100px #0005;
}
.knowledge-dialog::backdrop {
  background: #080e22aa;
  backdrop-filter: blur(8px);
}
.knowledge-dialog header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
}
.knowledge-dialog h2 {
  font-size: 21px;
  margin: 10px 0;
}
.knowledge-dialog header button {
  background: transparent;
  border: 0;
  color: inherit;
  padding: 8px;
  cursor: pointer;
}
.knowledge-dialog pre {
  font-size: 13px;
  line-height: 1.9;
}
.located { font-size: 13px; line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
.located mark { background: var(--el-color-primary-light-9); color: inherit; }
@media (max-width: 1200px) {
  .knowledge-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .knowledge-process {
    position: static;
  }
}
@media (max-width: 600px) {
  .knowledge-status {
    padding: 16px;
  }
  .knowledge-submit > .caption {
    font-size: 10px;
  }
  .knowledge-dialog {
    padding: 18px;
  }
}
</style>
