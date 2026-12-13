import assert from 'node:assert/strict'
import test from 'node:test'
import { user, retrievalMode, useMemory } from '../src/lib/auth.ts'
import { debugRetrieval, rankingRows, rerankNotice } from '../src/lib/retrievalDebug.ts'
import { locateExcerpt } from '../src/lib/knowledgeSource.ts'

test('rank comparisons keep repeated chunks and title-only leads distinct', () => {
  const hit = (chunk_id, rank) => ({ chunk_id, rank, source_id: 'same' })
  const rows = rankingRows({
    keyword: [hit('a', 1), hit('b', 2)], vector: [hit('b', 1), hit('c', 2)],
    fusion: [hit('b', 1), hit('a', 2)], reranked: [hit('a', 1), hit('b', 2)],
    sources: [{ chunk_id: 'title', citation_id: 'K1' }, { chunk_id: 'a', citation_id: 'K2' }],
  })
  assert.deepEqual(rows.map(row => row.passage.chunk_id), ['b', 'a', 'c', 'title'])
  assert.equal(rows[1].fusion.rank, 2)
  assert.equal(rows[1].reranked.rank, 1)
  assert.equal(rows[1].citation, 'K2')
  assert.equal(rows[2].fusion, undefined)
  assert.equal(rows[3].citation, 'K1')
  assert.match(rerankNotice('reranker_timeout'), /超时.*融合/)
  assert.match(rerankNotice('reranker_unavailable'), /暂不可用/)
  assert.match(rerankNotice('unexpected'), /未通过校验/)
})

test('verified citation lookup handles non-BMP characters, stale data and changed sources', () => {
  const detail = { source_id: 'a', content: '😀手册\n监听端口 8000' }
  const source = { source_id: 'a', excerpt: '监听端口 8000' }
  assert.deepEqual(locateExcerpt(detail, source, 4), { line: 2, excerpt: source.excerpt })
  assert.equal(locateExcerpt(detail, source, 5), null)
  assert.equal(locateExcerpt(detail, { ...source, source_id: 'b' }), null)
  assert.equal(locateExcerpt({ ...detail, content: 'changed' }, source), null)
})

test('debug is member-only, trims text and follows knowledge options', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', (url, init) => {
    calls.push([url, init.method, JSON.parse(init.body)])
    return Response.json({ sources: [] })
  })
  for (const [name, value] of Object.entries({
    sessionStorage: { getItem: () => null }, location: { origin: 'https://test.invalid' },
  })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { value, configurable: true })
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name])
  }
  user.value = { role: 'guest', tenant: 'public', username: 'guest' }
  t.after(() => { user.value = null; retrievalMode.value = 'hybrid'; useMemory.value = false })
  assert.equal(await debugRetrieval('q'), null)
  user.value = { role: 'user', tenant: 'tenant', username: 'owner' }
  assert.equal(await debugRetrieval('  '), null)
  retrievalMode.value = 'bm25'
  useMemory.value = true
  await debugRetrieval(' q ')
  assert.deepEqual(calls, [['/api/knowledge/debug', 'POST', { question: 'q', mode: 'bm25', use_memory: true }]])
})
