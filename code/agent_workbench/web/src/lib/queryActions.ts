import type { Source } from './knowledgeSource.ts'

export function formatCitations(sources: Source[]) {
  return sources.map(source =>
    `[${source.citation_id}] ${source.title} · ${source.relative_path}\n${source.excerpt}`
  ).join('\n\n')
}

export function traceLocation(traceId?: string) {
  return traceId && /^[0-9a-f]{32}$/.test(traceId)
    ? { path: '/observability', query: { trace: traceId } }
    : null
}
