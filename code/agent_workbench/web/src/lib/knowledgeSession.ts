import { apiFetch, isGuest, knowledgeInput, user } from './auth.ts';
import { computed, reactive, ref, watch } from "vue";
import { consumeEvents, getJson } from "./api.ts";
import { useSourceReader, type Source } from "./knowledgeSource.ts";
export type { Source, SourceDetail } from "./knowledgeSource.ts";

export interface KnowledgeStep {
  node: string;
  label: string;
  query?: string;
}

export interface KnowledgeStatus {
  available: boolean;
  public_samples?: string[];
  sync_status?: "never" | "running" | "failed" | "complete" | "partial" | "unavailable" | "limit_exceeded";
  last_success_at?: number | null;
  scan_status?: "complete" | "partial" | "unavailable" | "limit_exceeded";
  modes?: string[];
  answer_provider?: string | null;
  candidate_count?: number;
  file_count: number;
  stored_document_count: number;
  scopes?: string[];
  skipped_count?: number;
  limits?: {
    max_searches?: number;
    results_per_search?: number;
    max_question_chars?: number;
    max_file_bytes?: number;
  };
}

export interface KnowledgeIndexStats {
  sync_status?: KnowledgeStatus["sync_status"];
  last_success_at?: number | null;
  index_failed_count?: number;
  scan_status?: KnowledgeStatus["scan_status"];
  capacity_error?: "TENANT_CHUNK_LIMIT_EXCEEDED";
  candidate_count: number;
  read_count: number;
  read_failed_count: number;
  empty_count: number;
  indexed_file_count: number;
  chunk_count: number;
  skipped_count: number;
}

export interface KnowledgeResult {
  used_memories?: {id: string; kind: 'preference' | 'semantic' | 'episodic' | 'procedural'; reason: string}[];
  answer: string;
  sources: Source[];
  refused: boolean;
  search_count: number;
  mode?: string | null;
  answer_provider?: string | null;
  model_calls?: number | null;
  reason_code?: "NO_READABLE_DOCUMENTS" | "INSUFFICIENT_EVIDENCE" | "INVALID_CITATIONS" | null;
  next_step?: string;
  rerank_degraded?: boolean;
  rerank_reason?: string | null;
  citation_check?: {
    claim_count: number;
    unsupported_count: number;
    coverage: number | null;
    warnings: string[];
    offsets: Record<string, number>;
  };
}

type TaskStatus = "running" | "completed" | "error" | "cancelled";
interface TaskSummary {
  id: string;
  title: string;
  status: TaskStatus;
  updated_at: number;
}

interface TaskData {
  trace_id?: string;
  question: string;
  result: KnowledgeResult | null;
  sources: Source[];
  steps: KnowledgeStep[];
  index_stats: KnowledgeIndexStats | null;
  error: string | null;
  error_next_step: string | null;
}

interface Task extends TaskSummary {
  controller?: AbortController;
  managed?: boolean;
  stopping?: boolean;
  data?: TaskData;
  busy?: boolean;
  saveError?: string;
}

const tasks = ref<Task[]>([]);
const activeTaskId = ref<string | null>(null);
const activeTask = computed(() => tasks.value.find(task => task.id === activeTaskId.value));
const current = computed(() => activeTask.value?.data);
const question = ref("");
const running = computed(() => !!activeTask.value?.busy);
const historyLoading = ref(false);
const detailLoading = ref(false);
const historyError = ref("");
const status = ref<KnowledgeStatus | null>(null);
const statusError = ref("");
const { selectedSource, sourceDetail, sourceLoading, sourceError, clearSource, selectSource } = useSourceReader();
const tasksUrl = "/api/studio/tasks";
let statusRequestId = 0;
let selectionVersion = 0;
let historyRevision = 0;
let sequence = 0;
let session = new AbortController();
let serverStream = false;

export const studioIdentity = computed(() => {
  const identity = user.value;
  return identity ? JSON.stringify([identity.tenant, identity.username, identity.role]) : "";
});

function messageFor(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message ? cause.message : fallback;
}

function newSession() {
  selectionVersion++;
  activeTaskId.value = null;
  question.value = "";
  detailLoading.value = false;
  clearSource();
}

// The store outlives the route. Clear it synchronously even when the studio is unmounted.
watch(studioIdentity, () => {
  session.abort();
  serverStream = false;
  session = new AbortController();
  statusRequestId++;
  status.value = null;
  statusError.value = "";
  historyLoading.value = false;
  historyError.value = "";
  tasks.value = [];
  newSession();
}, { flush: "sync" });

async function refreshStatus() {
  const requestId = ++statusRequestId;
  statusError.value = "";
  try {
    const nextStatus = await getJson<KnowledgeStatus>("/api/knowledge/status", {signal: session.signal});
    if (requestId === statusRequestId) status.value = nextStatus;
  } catch (cause) {
    if (requestId !== statusRequestId) return;
    status.value = null;
    statusError.value = messageFor(cause, "暂时无法读取知识库状态，请重试。");
  }
}

async function loadTasks() {
  if (isGuest.value || historyLoading.value) return;
  const {signal} = session;
  // Source changes do not advance the studio task timestamp. Hide the last
  // response while revalidating it, including when the refresh fails.
  const previous = activeTask.value;
  if (previous && !previous.busy && !previous.saveError) {
    selectionVersion++;
    detailLoading.value = false;
    clearSource();
    previous.data = undefined;
  }
  historyLoading.value = true;
  historyError.value = "";
  try {
    let items: TaskSummary[];
    let revision: number;
    // A write can finish while returning to the studio and reloading its list.
    do {
      revision = historyRevision;
      const history = await getJson<{items: TaskSummary[]; server_stream?: boolean}>(tasksUrl, {signal});
      if (signal.aborted) return;
      items = history.items;
      serverStream = history.server_stream === true;
    } while (revision !== historyRevision);
    const incoming = new Map(items.map(task => [task.id, task]));
    const keep = tasks.value.filter(task => task.busy || task.saveError || incoming.has(task.id));
    for (const task of keep) {
      const summary = incoming.get(task.id);
      if (summary && !task.busy && !task.saveError && summary.updated_at > task.updated_at) {
        Object.assign(task, summary);
        task.data = undefined;
      }
      incoming.delete(task.id);
    }
    tasks.value = [...keep, ...incoming.values()].sort((a, b) => b.updated_at - a.updated_at);
    if (activeTaskId.value && !activeTask.value) newSession();
    else if (activeTask.value && !activeTask.value.data && !detailLoading.value)
      await selectTask(activeTask.value.id, activeTask.value.id === previous?.id);
  } catch (cause) {
    if (!signal.aborted) historyError.value = messageFor(cause, "历史任务暂时无法读取，请重试。");
  } finally {
    if (!signal.aborted) historyLoading.value = false;
  }
}

async function selectTask(id: string, preserveDraft = false) {
  const task = tasks.value.find(item => item.id === id);
  if (!task) return;
  const version = ++selectionVersion;
  const {signal} = session;
  clearSource();
  activeTaskId.value = id;
  if (!preserveDraft) question.value = task.data?.question ?? "";
  historyError.value = "";
  detailLoading.value = false;
  if (isGuest.value || task.busy || task.saveError) return;
  task.data = undefined;
  detailLoading.value = true;
  try {
    const detail = await getJson<TaskSummary & TaskData>(tasksUrl + "/" + encodeURIComponent(id), {signal});
    if (version !== selectionVersion || signal.aborted) return;
    task.title = detail.title;
    task.status = detail.status;
    task.updated_at = detail.updated_at;
    task.data = detail;
    task.managed = !!detail.trace_id;
    if (!preserveDraft) question.value = detail.question;
  } catch (cause) {
    if (version === selectionVersion && !signal.aborted)
      historyError.value = messageFor(cause, "任务详情暂时无法读取，请重试。");
  } finally {
    if (version === selectionVersion) detailLoading.value = false;
  }
}

function writeOptions(method: string, task: Task, signal: AbortSignal): RequestInit {
  const data = task.data!;
  return {
    method, signal, headers: {"Content-Type": "application/json"},
    body: JSON.stringify({
      title: task.title, status: task.status, question: data.question, result: data.result,
      sources: data.sources, steps: data.steps, index_stats: data.index_stats,
      error: data.error, error_next_step: data.error_next_step,
    }),
  };
}

async function saveResult(task: Task, signal: AbortSignal) {
  if (signal.aborted) return;
  task.busy = true;
  try {
    const saved = await getJson<TaskSummary>(tasksUrl + "/" + task.id, writeOptions("PUT", task, signal));
    if (signal.aborted) return;
    historyRevision++;
    task.updated_at = saved.updated_at;
    task.saveError = "";
    tasks.value.sort((a, b) => b.updated_at - a.updated_at);
  } catch (cause) {
    if (!signal.aborted)
      task.saveError = "任务结果尚未保存。" + messageFor(cause, "请检查连接后重试。");
  } finally {
    task.busy = false;
  }
}

async function ask() {
  const input = question.value.trim();
  if (!input || !user.value || running.value || detailLoading.value || historyLoading.value) return;
  const {signal} = session;
  const member = !isGuest.value;
  // Older API versions advertise no producer. Only those versions require snapshot PUTs.
  const managed = member && serverStream;
  const controller = new AbortController();
  const streamSignal = AbortSignal.any([signal, controller.signal]);
  const options = knowledgeInput(input);
  const task = reactive<Task>({
    id: "local-" + ++sequence, title: Array.from(input).slice(0, 80).join(""),
    status: "running", updated_at: Date.now(), busy: true, controller, managed,
    data: {question: input, result: null, sources: [], steps: [], index_stats: null, error: null, error_next_step: null},
  });
  const data = task.data!;
  newSession();
  tasks.value.unshift(task);
  activeTaskId.value = task.id;
  question.value = input;
  historyError.value = "";

  if (member && !managed) {
    try {
      const saved = await getJson<TaskSummary>(tasksUrl, writeOptions("POST", task, signal));
      if (signal.aborted) return;
      historyRevision++;
      tasks.value = tasks.value.filter(item => item === task || item.id !== saved.id);
      if (activeTaskId.value === task.id) activeTaskId.value = saved.id;
      task.id = saved.id;
      task.updated_at = saved.updated_at;
      // The server retains the most recent 100 per owner.
      if (tasks.value.length > 100) await loadTasks();
    } catch (cause) {
      if (signal.aborted) return;
      if (activeTaskId.value === task.id) {
        newSession();
        question.value = input;
      }
      tasks.value = tasks.value.filter(item => item !== task);
      historyError.value = "未能创建任务。" + messageFor(cause, "请检查连接后重新提交。");
      return;
    }
  }
  if (signal.aborted) return;

  let terminal = false;
  let saving: Promise<void> | undefined;
  function finish(state: TaskStatus) {
    terminal = true;
    task.status = state;
    if (member && !managed) saving = saveResult(task, signal);
    else task.busy = false;
    task.controller = undefined;
  }
  try {
    const response = await apiFetch(managed ? tasksUrl + "/stream" : "/api/knowledge/stream", {
      method: "POST", signal: streamSignal, headers: {"Content-Type": "application/json"}, body: JSON.stringify(options),
    });
    streamSignal.throwIfAborted();
    data.trace_id = response.headers.get("x-trace-id") ?? undefined;
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      data.error_next_step = body.error?.next_step ?? "检查页面提示和后端连接后，再提交问题。";
      throw new Error(body.error?.message || (typeof body.detail === "string" && body.detail) || "无法启动本次知识库查询。");
    }
    if (managed) {
      const id = response.headers.get("x-task-id");
      if (!id) throw new Error("未收到任务编号，请刷新任务列表。");
      historyRevision++;
      tasks.value = tasks.value.filter(item => item === task || item.id !== id);
      if (activeTaskId.value === task.id) activeTaskId.value = id;
      task.id = id;
      if (task.stopping) await cancelManaged(task);
    }
    await consumeEvents(response, (event, value) => {
      if (terminal || streamSignal.aborted) return;
      if (event === "task" && managed) {
        task.updated_at = (value as TaskSummary).updated_at;
      } else if (event === "cancelled") {
        finish("cancelled");
      } else if (event === "step") {
        data.steps.push(value as KnowledgeStep);
      } else if (event === "index") {
        const stats = value as KnowledgeIndexStats;
        data.index_stats = stats;
        data.steps.push({node: "index", label: `本次可检索 ${stats.indexed_file_count} 份已入库资料、${stats.chunk_count} 个片段。`});
      } else if (event === "retrieval") {
        const update = value as {query: string; search_count: number; sources: Source[]};
        data.steps.push({node: "search", label: `第 ${update.search_count} 次检索 · 找到 ${update.sources.length} 个片段`, query: update.query});
        for (const source of update.sources) {
          const index = data.sources.findIndex(item => item.citation_id === source.citation_id);
          if (index < 0) data.sources.push(source);
          else data.sources[index] = source;
        }
      } else if (event === "final") {
        data.result = value as KnowledgeResult;
        data.sources = data.result.sources;
        if (data.result.reason_code === "INVALID_CITATIONS") {
          // A follow-up query can itself contain an excerpt from a withdrawn document.
          for (const step of data.steps) delete step.query;
        }
        if (task.id === activeTaskId.value && selectedSource.value) {
          const selected = selectedSource.value;
          const final = data.sources.find(item => item.source_id === selected.source_id && item.citation_id === selected.citation_id);
          if (final) selectedSource.value = final;
          else clearSource();
        }
        finish("completed");
      } else if (event === "error") {
        const failure = value as {message?: string; next_step?: string};
        data.error = failure.message || "本次查询未能完成，请重试。";
        data.error_next_step = failure.next_step || "检查页面提示和后端连接后，再提交问题。";
        finish("error");
      }
    });
    if (!terminal) throw new Error("连接已结束，但没有收到最终答案。已找到的片段仍可查看，请稍后重试。");
  } catch (cause) {
    if (!terminal && !signal.aborted) {
      if (streamSignal.aborted) {
        if (member && !managed) data.error = "已停止查询。";
        finish(member && !managed ? "error" : "cancelled");
      } else if (managed && !task.id.startsWith("local-")) {
        task.busy = false;
        task.controller = undefined;
        historyError.value = "查询连接中断，任务仍由服务端处理。请刷新任务列表查看进度。";
      } else {
        data.error = messageFor(cause, "知识库查询连接失败，请稍后重试。");
        data.error_next_step ||= "先查看已收到的片段，确认后端连接恢复后重新提交。";
        finish("error");
      }
    }
  }
  await saving;
}

async function cancelManaged(task: Task) {
  const {signal} = session;
  try {
    const saved = await getJson<TaskSummary & TaskData>(tasksUrl + "/" + encodeURIComponent(task.id) + "/cancel",
      {method: "POST", signal});
    if (signal.aborted) return;
    historyRevision++;
    task.controller?.abort();
    task.busy = false;
    task.status = saved.status;
    task.updated_at = saved.updated_at;
    task.data = saved;
  } catch (cause) {
    if (!signal.aborted) historyError.value = messageFor(cause, "停止失败，请刷新任务状态。");
  } finally {
    task.stopping = false;
  }
}

async function stop() {
  const task = activeTask.value;
  if (!task || task.status !== "running" || task.stopping) return;
  if (!task.managed) {
    task.controller?.abort();
    return;
  }
  task.stopping = true;
  if (!task.id.startsWith("local-")) await cancelManaged(task);
}

async function retrySave() {
  const task = activeTask.value;
  if (!isGuest.value && task?.saveError && !task.busy) await saveResult(task, session.signal);
}

async function deleteTask(id: string) {
  const task = tasks.value.find(item => item.id === id);
  if (!task || task.busy || historyLoading.value) return;
  const {signal} = session;
  task.busy = true;
  try {
    if (!isGuest.value) {
      const response = await apiFetch(tasksUrl + "/" + encodeURIComponent(id), {method: "DELETE", signal});
      if (!response.ok && response.status !== 404) throw new Error("删除失败，请检查连接后重试。");
    }
    if (signal.aborted) return;
    historyRevision++;
    if (activeTaskId.value === id) newSession();
    tasks.value = tasks.value.filter(item => item.id !== id);
  } catch (cause) {
    if (!signal.aborted) historyError.value = messageFor(cause, "删除失败，请重试。");
  } finally {
    task.busy = false;
  }
}

export function useKnowledgeSession() {
  return {
    tasks, activeTaskId, activeTask, historyLoading, historyError, detailLoading,
    question, submittedQuestion: computed(() => current.value?.question ?? ""), running,
    error: computed(() => current.value?.error ?? ""), errorNextStep: computed(() => current.value?.error_next_step ?? ""),
    result: computed(() => current.value?.result ?? null), indexStats: computed(() => current.value?.index_stats ?? null),
    sources: computed(() => current.value?.sources ?? []), steps: computed(() => current.value?.steps ?? []),
    selectedSource, sourceDetail, sourceLoading, sourceError, status, statusError,
    refreshStatus, loadTasks, selectTask, deleteTask, retrySave, ask, stop, selectSource, newSession,
  };
}
