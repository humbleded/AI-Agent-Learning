import { ref } from "vue";
import { getJson } from "./api.ts";

export interface Source {
  citation_id: string;
  source_id: string;
  title: string;
  relative_path: string;
  excerpt: string;
}

export interface SourceDetail {
  source_id?: string;
  title: string;
  relative_path: string;
  content: string;
}

export function locateExcerpt(detail: SourceDetail, source: Source, offset?: number) {
  if (!source.excerpt || (detail.source_id && detail.source_id !== source.source_id)) return null;
  const index = detail.content.indexOf(source.excerpt);
  if (index === -1) return null;
  // SQL string positions count Unicode code points. JS indexes UTF-16 code units.
  let start = 0, line = 1;
  for (const character of detail.content.slice(0, index)) {
    start++;
    if (character === "\n") line++;
  }
  if (offset !== undefined && offset !== start) return null;
  return { line, excerpt: source.excerpt };
}

// Each view owns a reader so closing the dialog cannot clear a studio selection.
export function useSourceReader() {
  const selectedSource = ref<Source | null>(null);
  const sourceDetail = ref<SourceDetail | null>(null);
  const sourceLoading = ref(false);
  const sourceError = ref("");
  let sourceRequestId = 0;
  let pending: AbortController | undefined;

  function clearSource() {
    sourceRequestId++;
    pending?.abort();
    pending = undefined;
    selectedSource.value = null;
    sourceDetail.value = null;
    sourceLoading.value = false;
    sourceError.value = "";
  }

  async function selectSource(source: Source) {
    if (selectedSource.value?.source_id === source.source_id &&
        (sourceLoading.value || sourceDetail.value)) {
      selectedSource.value = source;
      return;
    }
    clearSource();
    const requestId = sourceRequestId;
    pending = new AbortController();
    selectedSource.value = source;
    sourceLoading.value = true;
    try {
      const detail = await getJson<SourceDetail>(
        `/api/knowledge/source/${encodeURIComponent(source.source_id)}`,
        { signal: pending.signal },
      );
      if (requestId !== sourceRequestId) return;
      if (detail.source_id && detail.source_id !== source.source_id)
        throw new Error("原文与所选引用不一致，请重新检索。");
      sourceDetail.value = detail;
    } catch (cause) {
      if (requestId === sourceRequestId)
        sourceError.value = cause instanceof Error && cause.message
          ? cause.message : "暂时无法读取这份原文，请重试。";
    } finally {
      if (requestId === sourceRequestId) {
        pending = undefined;
        sourceLoading.value = false;
      }
    }
  }

  return { selectedSource, sourceDetail, sourceLoading, sourceError, clearSource, selectSource };
}
