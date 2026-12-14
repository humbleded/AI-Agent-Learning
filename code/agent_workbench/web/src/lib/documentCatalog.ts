import { ref } from "vue";
import { getJson } from "./api.ts";
import { apiFetch, isGuest } from "./auth.ts";

export interface CatalogDocument {
  source_id: string;
  title: string;
  relative_path: string;
  version: string;
  origin: string;
  file_type: string;
  size_bytes: number;
  file_bytes: number | null;
  chunk_count: number;
  can_delete: boolean;
}
interface Catalog {
  items: CatalogDocument[];
  document_count: number;
  chunk_count: number;
  chunk_limit: number;
  size_bytes: number;
}
interface UploadResult {
  items: { file_name: string; chunk_count: number }[];
  file_errors: { file_name: string; message: string; code: string; previous_retained: boolean }[];
}
export const syncLabels = {
  disabled: "未关联笔记目录",
  never: "尚未同步",
  running: "正在同步",
  complete: "同步完成",
  partial: "部分笔记同步失败，请检查后重试",
  limit_exceeded: "扫描达到上限，仅更新已确认的笔记",
  unavailable: "笔记目录暂不可用，已保留原索引",
  failed: "同步未完成，请重试",
};
interface SyncStatus {
  status: keyof typeof syncLabels;
  last_success_at: number | null;
  stats: { candidate_count?: number; read_failed_count?: number; index_failed_count?: number };
}

export function sizeLabel(bytes: number) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 ** 2) return (bytes / 1024).toFixed(1) + " KiB";
  return (bytes / 1024 ** 2).toFixed(1) + " MiB";
}

const docsPath = "/api/rag/documents";
const syncPath = "/api/knowledge/sync";

export function useDocumentCatalog() {
  const catalog = ref<Catalog>();
  const syncStatus = ref<SyncStatus>();
  const batch = ref<UploadResult>();
  const notice = ref("");
  const actionError = ref("");
  const refreshError = ref("");
  const busy = ref(false);
  let timer: ReturnType<typeof setTimeout> | undefined;
  let requestId = 0;
  let disposed = false;

  async function refresh(poll = false) {
    if (disposed || isGuest.value) return;
    clearTimeout(timer);
    const id = ++requestId;
    try {
      const status = await getJson<SyncStatus>(syncPath);
      if (disposed || id !== requestId) return;
      syncStatus.value = status;
      if (!poll || status.status !== "running") {
        const next = await getJson<Catalog>(docsPath);
        if (disposed || id !== requestId) return;
        catalog.value = next;
      }
      refreshError.value = "";
      if (status.status === "running") timer = setTimeout(() => refresh(true), 2000);
    } catch (error) {
      if (id === requestId) refreshError.value = (error as Error).message;
    }
  }

  async function apply(action: () => Promise<void>) {
    if (busy.value || isGuest.value || disposed) return;
    busy.value = true;
    actionError.value = notice.value = "";
    try {
      await action();
    } catch (error) {
      actionError.value = (error as Error).message;
    } finally {
      await refresh();
      busy.value = false;
    }
  }

  function uploadVersions(files: File[]) {
    const key = (name: string) => name.normalize("NFC").toLowerCase();
    const byName = new Map(catalog.value?.items
      .filter(doc => doc.origin === "file")
      .map(doc => [key(doc.relative_path), doc.version]));
    return files.map(file => byName.get(key(file.name)) ?? "");
  }

  async function upload(files: File[], versions = uploadVersions(files)) {
    if (!files.length) return;
    return apply(async () => {
      batch.value = undefined;
      if (files.length > 8 || files.reduce((sum, file) => sum + file.size, 0) > 8 * 1024 ** 2)
        throw new Error("每批最多 8 份文件，共 8 MiB。请分批上传。");
      const body = new FormData();
      files.forEach(file => body.append("files", file));
      versions.forEach(version => body.append("versions", version));
      const response = await apiFetch(docsPath, { method: "POST", body });
      const result = await response.json();
      if (!response.ok && !(response.status === 409 && result.file_errors))
        throw new Error(result.error?.message ?? result.detail?.message ?? result.detail ?? "上传失败，请刷新目录核对。");
      if (result.items.length + result.file_errors.length !== files.length)
        throw new Error("未能确认所有文件的处理结果，请刷新目录核对。");
      batch.value = result;
    });
  }

  function update(doc: CatalogDocument, action: "delete" | "reindex") {
    if (action === "delete" && !doc.can_delete) return;
    return apply(async () => {
      const url = docsPath + "/" + encodeURIComponent(doc.source_id) + (action === "delete" ? "" : "/reindex");
      await getJson(url + "?version=" + encodeURIComponent(doc.version), { method: action === "delete" ? "DELETE" : "POST" });
      notice.value = doc.title + (action === "delete" ? " 已从知识库删除。" : " 已重新索引。");
    });
  }

  function sync() {
    if (!syncStatus.value || ["disabled", "running"].includes(syncStatus.value.status)) return;
    return apply(async () => { await getJson(syncPath, { method: "POST" }); });
  }

  function dispose() {
    disposed = true;
    clearTimeout(timer);
  }

  return { catalog, batch, syncStatus, busy, notice, actionError, refreshError, refresh, uploadVersions, upload, update, sync, dispose };
}
