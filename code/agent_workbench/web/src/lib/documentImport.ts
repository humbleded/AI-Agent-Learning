import { computed, ref } from "vue";
import { getJson, type DocumentInfo } from "./api.ts";
import { isGuest } from "./auth.ts";

interface FileError {
  file_name: string;
  code: string;
  message: string;
  previous_retained?: boolean;
}

interface SampleResult {
  documents: DocumentInfo[];
  file_errors: FileError[];
}

export function useDocumentImport() {
  const docs = ref<DocumentInfo[]>([]);
  const fileErrors = ref<FileError[]>([]);
  const message = ref("");
  const busy = ref(false);
  // A PDF can contribute several cards. File progress counts each source once.
  const succeeded = computed(() => new Set(docs.value.map(doc => doc.metadata.source)).size);
  const importState = computed(() => {
    if (busy.value) return "loading";
    if (message.value) return "unknown";
    if (fileErrors.value.length) return succeeded.value ? "partial" : "failed";
    return succeeded.value ? "success" : "idle";
  });
  const importStatus = computed(() => ({
    idle: "待导入",
    loading: "正在导入",
    success: `全部成功 · ${succeeded.value} 份文件`,
    partial: `部分成功 · ${succeeded.value} 份成功，${fileErrors.value.length} 份失败`,
    failed: `全部失败 · ${fileErrors.value.length} 份文件`,
    unknown: "结果待确认",
  })[importState.value]);

  async function importFiles(names?: string[]) {
    if (busy.value || isGuest.value || names?.length === 0) return;
    busy.value = true;
    message.value = "";
    if (!names) {
      docs.value = [];
      fileErrors.value = [];
    }
    try {
      const result = await getJson<SampleResult>("/api/rag/import", {
        method: "POST",
        ...(names && {
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ file_names: names }),
        }),
      });
      const returned = new Set([
        ...result.documents.map(doc => doc.metadata.source),
        ...result.file_errors.map(error => error.file_name),
      ]);
      if (!returned.size || (names && (returned.size !== names.length || names.some(name => !returned.has(name)))))
        throw new Error("没有收到完整的文件处理结果，请重试。");
      docs.value.push(...result.documents);
      fileErrors.value = [
        ...fileErrors.value.filter(error => !returned.has(error.file_name)),
        ...result.file_errors,
      ];
    } catch (cause) {
      // A lost response does not establish that the server rejected every file.
      message.value = (cause as Error).message || "未能确认导入结果，请重试。";
    } finally {
      busy.value = false;
    }
  }

  function retryFailed(name?: string) {
    return importFiles(fileErrors.value.map(error => error.file_name)
      .filter(file => !name || file === name));
  }

  return { docs, fileErrors, message, busy, importState, importStatus, importAll: () => importFiles(), retryFailed };
}

export interface ImportJob {
  id: string;
  title: string;
  updated_at: number;
  status: "queued" | "running" | "succeeded" | "failed";
  progress: number;
  attempts: number;
  max_attempts: number;
  next_retry_at: number | null;
  error: string | null;
  retryable: boolean;
}

export function importStatusLabel(job: ImportJob) {
  return ({
    queued: job.next_retry_at ? "等待自动重试" : "排队中",
    running: "正在导入",
    succeeded: "导入成功",
    failed: "导入失败",
  })[job.status];
}

export function useTextImport() {
  const job = ref<ImportJob | null>(null);
  const pollError = ref("");
  const active = computed(() => job.value?.status === "queued" || job.value?.status === "running");
  const jobStatus = computed(() => job.value && importStatusLabel(job.value));
  const history = ref<ImportJob[]>([]);
  const historyError = ref("");
  const loading = ref(false);
  const page = ref(0);
  const hasMore = ref(false);
  const retention = ref<number>();
  const pageSize = 20;
  let historyTimer: ReturnType<typeof setTimeout> | undefined;
  let revision = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let disposed = false;

  async function loadHistory(nextPage = page.value) {
    if (disposed || isGuest.value || nextPage < 0) return;
    clearTimeout(historyTimer);
    const version = ++revision;
    loading.value = true;
    historyError.value = "";
    try {
      const result = await getJson<{items: ImportJob[]; has_more: boolean; retention_days: number}>(
        `/api/imports?limit=${pageSize}&offset=${nextPage * pageSize}`,
      );
      if (disposed || version !== revision || isGuest.value) return;
      if (!result.items.length && nextPage) return await loadHistory(0);
      page.value = nextPage;
      history.value = result.items;
      hasMore.value = result.has_more;
      retention.value = result.retention_days;
      const pending = result.items.find(item => item.status === "running" || item.status === "queued");
      if (pending) historyTimer = setTimeout(() => loadHistory(), 3000);
    } catch (cause) {
      if (!disposed && version === revision) historyError.value = (cause as Error).message;
    } finally {
      if (version === revision) loading.value = false;
    }
  }

  async function refreshJob() {
    const id = job.value?.id;
    if (!id || disposed || isGuest.value) return;
    clearTimeout(timer);
    pollError.value = "";
    try {
      const next = await getJson<ImportJob>(`/api/imports/${encodeURIComponent(id)}`);
      if (disposed || id !== job.value?.id) return;
      job.value = next;
      if (active.value) {
        const wait = next.next_retry_at ? next.next_retry_at * 1000 - Date.now() : 0;
        timer = setTimeout(refreshJob, Math.max(1000, Math.min(wait, 10000)));
      }
    } catch (cause) {
      if (!disposed && id === job.value?.id) pollError.value = (cause as Error).message;
    }
  }

  async function enqueue(title: string, content: string) {
    if (disposed || isGuest.value || active.value) return;
    // The API derives its key from tenant, owner, title and text, including across page reloads.
    job.value = await getJson<ImportJob>("/api/imports", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, content }),
    });
    await refreshJob();
  }

  async function retryJob(item = job.value) {
    if (disposed || isGuest.value || !item?.retryable || item.status !== "failed" || active.value) return;
    job.value = item;
    try {
      job.value = await getJson<ImportJob>(`/api/imports/${encodeURIComponent(job.value.id)}/retry`, { method: "POST" });
    } finally {
      // The retry may have been accepted even if the response was lost.
      await refreshJob();
    }
  }

  function dispose() {
    disposed = true;
    revision++;
    clearTimeout(historyTimer);
    clearTimeout(timer);
  }

  return { job, jobStatus, active, pollError, refreshJob, enqueue, retryJob, dispose,
    history, historyError, loading, page, hasMore, retention, loadHistory };
}
