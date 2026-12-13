import type { KnowledgeIndexStats, KnowledgeResult, KnowledgeStatus } from "./knowledgeSession.ts";

function modeLabel(mode: string) {
  if (mode === "bm25") return "BM25 关键词检索";
  if (mode === "hybrid") return "混合检索（关键词 + 向量）";
  return mode;
}

export function availableModes(status: KnowledgeStatus | null) {
  return status?.modes?.map(modeLabel).join(" / ") || "检索方式待确认";
}

export function answerMethod(provider?: string | null) {
  if (provider === "local:extractive") return "原文摘录";
  return provider ? `${provider} 生成回答` : "回答方式待确认";
}

export function indexNotice(stats: Pick<KnowledgeIndexStats, "scan_status" | "capacity_error"> | null) {
  const notices = [];
  if (stats?.scan_status === "unavailable")
    notices.push("暂时无法读取笔记目录，已保留原索引。");
  if (stats?.scan_status === "partial")
    notices.push("部分笔记未能读取，已保留这些笔记的原索引。");
  if (stats?.scan_status === "limit_exceeded")
    notices.push("笔记扫描达到上限，本次只检索已确认范围内的资料。");
  if (stats?.capacity_error === "TENANT_CHUNK_LIMIT_EXCEEDED")
    notices.push("资料片段总数达到上限，超额内容未写入，原有资料仍可查询。");
  return notices.join(" ");
}

// The selected preference and the provider configuration can both change mid-request.
// Describe a completed run solely from its final event.
export function runSummary(result: KnowledgeResult) {
  const parts = [];
  if (result.search_count === 0) {
    parts.push("未执行检索");
  } else {
    if (result.mode) parts.push(modeLabel(result.mode));
    if (result.answer_provider) parts.push(answerMethod(result.answer_provider));
    parts.push(`${result.search_count} 次实际检索`);
  }
  if (typeof result.model_calls === "number")
    parts.push(`回答阶段 ${result.model_calls} 次模型调用`);
  return parts.join(" · ");
}
