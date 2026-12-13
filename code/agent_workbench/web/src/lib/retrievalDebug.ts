import { getJson } from './api.ts'
import { isGuest, knowledgeInput } from './auth.ts'
import type { Source } from './knowledgeSource.ts'
import type { KnowledgeResult } from './knowledgeSession.ts'

type Passage = Omit<Source, 'citation_id'> & { chunk_id: string }
type Hit = Passage & { rank: number; score: number | null; matched_terms?: string[] }

export interface RetrievalDebug {
  used_memories?: KnowledgeResult['used_memories']
  mode: 'hybrid' | 'bm25'
  keyword: Hit[]
  vector: Hit[]
  fusion: Hit[]
  reranked: Hit[]
  title_leads: string[]
  sources: (Passage & Source)[]
  rerank_degraded: boolean
  rerank_reason: string | null
}

export function rankingRows(run: RetrievalDebug) {
  const stages = ['keyword', 'vector', 'fusion', 'reranked'] as const
  type Row = { passage: Passage; citation?: string } & Partial<Record<typeof stages[number], Hit>>
  // Anchor comparisons to the original RRF position. Include title-only and trimmed candidates.
  const rows = new Map<string, Row>()
  for (const passage of [...run.fusion, ...run.keyword, ...run.vector, ...run.sources]) {
    if (!rows.has(passage.chunk_id)) rows.set(passage.chunk_id, { passage })
  }
  for (const stage of stages) {
    for (const hit of run[stage]) {
      const row = rows.get(hit.chunk_id)
      if (row) row[stage] = hit
    }
  }
  for (const hit of run.sources) {
    const row = rows.get(hit.chunk_id)
    if (row) row.citation = hit.citation_id
  }
  return Array.from(rows.values())
}

export function rerankNotice(reason?: string | null) {
  const issue = reason === 'reranker_timeout' ? '重排超时'
    : reason === 'reranker_unavailable' ? '重排服务暂不可用' : '重排响应未通过校验'
  return issue + '，本次按已授权的 RRF 融合顺序继续检索。'
}

export function debugRetrieval(question: string, signal?: AbortSignal) {
  const text = question.trim()
  if (isGuest.value || !text) return Promise.resolve(null)
  return getJson<RetrievalDebug>('/api/knowledge/debug', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(knowledgeInput(text)),
  })
}
