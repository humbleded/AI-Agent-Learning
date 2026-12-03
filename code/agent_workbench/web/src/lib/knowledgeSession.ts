import { apiFetch, isGuest, knowledgeInput, user } from './auth.ts';
import { computed, reactive, ref, watch } from "vue";
import { consumeEvents, getJson } from "./api.ts";

export interface Source {
  citation_id: string;
  source_id: string;
  title: string;
  relative_path: string;
  excerpt: string;
}

export interface KnowledgeStep {
  node: string;
  label: string;
  query?: string;
}

export interface KnowledgeStatus {
  available: boolean;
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
  candidate_count: number;
  read_count: number;
  read_failed_count: number;
  empty_count: number;
  indexed_file_count: number;
  chunk_count: number;
  skipped_count: number;
}

export interface KnowledgeResult {
  answer: string;
  sources: Source[];
  refused: boolean;
  search_count: number;
  reason_code?: "NO_READABLE_DOCUMENTS" | "INSUFFICIENT_EVIDENCE" | "INVALID_CITATIONS" | null;
  next_step?: string;
}

export interface SourceDetail {
  source_id?: string;
  title: string;
  relative_path: string;
  content: string;
}

type TaskStatus = "running" | "completed" | "error";
interface TaskSummary {
  id: string;
  title: string;
  status: TaskStatus;
  updated_at: number;
}

interface TaskData {
  question: string;
  result: KnowledgeResult | null;
  sources: Source[];
  steps: KnowledgeStep[];
  index_stats: KnowledgeIndexStats | null;
  error: string | null;
  error_next_step: string | null;
}

interface Task extends TaskSummary {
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
const selectedSource = ref<Source | null>(null);
const sourceDetail = ref<SourceDetail | null>(null);
const sourceLoading = ref(false);
const sourceError = ref("");
const tasksUrl = "/api/studio/tasks";
let sourceRequestId = 0;
let statusRequestId = 0;
let selectionVersion = 0;
let historyRevision = 0;
let sequence = 0;
let session = new AbortController();

export const studioIdentity = computed(() => {
  const identity = user.value;
  return identity ? JSON.stringify([identity.tenant, identity.username, identity.role]) : "";
});

function messageFor(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message ? cause.message : fallback;
}

function clearSource() {
  sourceRequestId++;
  selectedSource.value = null;
  sourceDetail.value = null;
  sourceLoading.value = false;
  sourceError.value = "";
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
  historyLoading.value = true;
  historyError.value = "";
  try {
    let items: TaskSummary[];
    let revision: number;
    // A write can finish while returning to the studio and reloading its list.
    do {
      revision = historyRevision;
      ({items} = await getJson<{items: TaskSummary[]}>(tasksUrl, {signal}));
      if (signal.aborted) return;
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
    else if (activeTask.value && !activeTask.value.data) await selectTask(activeTask.value.id);
  } catch (cause) {
    if (!signal.aborted) historyError.value = messageFor(cause, "历史任务暂时无法读取，请重试。");
  } finally {
    if (!signal.aborted) historyLoading.value = false;
  }
}

async function selectTask(id: string) {
  const task = tasks.value.find(item => item.id === id);
  if (!task) return;
  const version = ++selectionVersion;
  const {signal} = session;
  clearSource();
  activeTaskId.value = id;
  question.value = task.data?.question ?? "";
  historyError.value = "";
  detailLoading.value = false;
  if (isGuest.value || task.busy || task.saveError) return;
  detailLoading.value = true;
  try {
    const detail = await getJson<TaskSummary & TaskData>(tasksUrl + "/" + encodeURIComponent(id), {signal});
    if (version !== selectionVersion || signal.aborted) return;
    task.title = detail.title;
    task.status = detail.status;
    task.updated_at = detail.updated_at;
    task.data = detail;
    question.value = detail.question;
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
  const options = knowledgeInput(input);
  const task = reactive<Task>({
    id: "local-" + ++sequence, title: Array.from(input).slice(0, 80).join(""),
    status: "running", updated_at: Date.now(), busy: true,
    data: {question: input, result: null, sources: [], steps: [], index_stats: null, error: null, error_next_step: null},
  });
  const data = task.data!;
  newSession();
  tasks.value.unshift(task);
  activeTaskId.value = task.id;
  question.value = input;
  historyError.value = "";

  if (member) {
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
    if (member) saving = saveResult(task, signal);
    else task.busy = false;
  }
  try {
    const response = await apiFetch("/api/knowledge/stream", {
      method: "POST", signal, headers: {"Content-Type": "application/json"}, body: JSON.stringify(options),
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      data.error_next_step = body.error?.next_step ?? "检查页面提示和后端连接后，再提交问题。";
      throw new Error(body.error?.message || "无法启动本次知识库查询。");
    }
    await consumeEvents(response, (event, value) => {
      if (terminal || signal.aborted) return;
      if (event === "step") {
        data.steps.push(value as KnowledgeStep);
      } else if (event === "index") {
        const stats = value as KnowledgeIndexStats;
        data.index_stats = stats;
        data.steps.push({node: "index", label: `读取成功 ${stats.read_count} 份，读取失败 ${stats.read_failed_count} 份；本次 ${stats.indexed_file_count} 份资料、${stats.chunk_count} 个片段进入检索。`});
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
      data.error = messageFor(cause, "知识库查询连接失败，请稍后重试。");
      data.error_next_step ||= "先查看已收到的片段，确认后端连接恢复后重新提交。";
      finish("error");
    }
  }
  await saving;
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

async function selectSource(source: Source) {
  if (
    selectedSource.value?.source_id === source.source_id &&
    (sourceLoading.value || sourceDetail.value)
  ) {
    selectedSource.value = source;
    return;
  }

  const requestId = ++sourceRequestId;
  selectedSource.value = source;
  sourceDetail.value = null;
  sourceError.value = "";
  sourceLoading.value = true;
  try {
    const detail = await getJson<SourceDetail>(
      `/api/knowledge/source/${encodeURIComponent(source.source_id)}`,
      {signal: session.signal},
    );
    if (requestId === sourceRequestId) sourceDetail.value = detail;
  } catch (cause) {
    if (requestId === sourceRequestId)
      sourceError.value = messageFor(cause, "暂时无法读取这份原文，请重试。");
  } finally {
    if (requestId === sourceRequestId) sourceLoading.value = false;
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
    refreshStatus, loadTasks, selectTask, deleteTask, retrySave, ask, selectSource, newSession,
  };
}
