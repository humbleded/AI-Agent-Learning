import assert from 'node:assert/strict'
import test from 'node:test'
import { user } from '../src/lib/auth.ts'
import { useDocumentImport, useTextImport } from '../src/lib/documentImport.ts'
import { answerMethod, availableModes, indexNotice, runSummary } from '../src/lib/knowledgeDisplay.ts'
import { useSourceReader } from '../src/lib/knowledgeSource.ts'
import { blockedQuestion, publicExamples, publicQuestions, sampleNotice } from '../src/lib/publicQuestions.ts'

test('public examples require their individual indexed sources, including direct library links', () => {
  const empty = { available: true, public_samples: [] }
  const partial = { available: true, public_samples: ['quickstart.md'] }
  for (const status of [null, empty, { available: false, public_samples: ['quickstart.md'] }]) {
    assert.ok(publicExamples(status).every(item => item.disabled))
    assert.ok(blockedQuestion(status, '任意提问'))
    assert.ok(sampleNotice(status))
  }
  assert.deepEqual(publicExamples(partial).map(item => item.disabled), [false, true, true])
  assert.equal(blockedQuestion(partial, publicQuestions[0].question), false)
  assert.equal(blockedQuestion(partial, '《工单服务：快速开始》里默认端口是多少？'), false)
  assert.equal(blockedQuestion(partial, publicQuestions[1].question), true)
  assert.equal(blockedQuestion(partial, '《checkout-slo-card.jpg》回滚窗口是多少？'), true)
  assert.match(sampleNotice(partial), /语音通知/)
  const full = { available: true, public_samples: publicQuestions.map(item => item.file) }
  assert.equal(sampleNotice(full), '')
  assert.ok(publicExamples(full).every(item => !item.disabled && !blockedQuestion(full, item.question)))
})

test('import history restores an earlier failure, retries it, and ignores stale or guest requests', async t => {
  const failed = { id: 'older', status: 'failed', title: '说明', retryable: true, error: '导入超时' }
  const stale = Promise.withResolvers()
  const paths = []
  mockApi(t, (path, init) => {
    paths.push([path, init.method ?? 'GET'])
    if (paths.length === 1) return stale.promise
    if (path.endsWith('/retry')) return Response.json({ ...failed, status: 'queued' })
    if (path.endsWith('/older')) return Response.json({ ...failed, status: 'succeeded' })
    return Response.json({ items: [failed], has_more: true, retention_days: 7 })
  })
  const queue = useTextImport()
  t.after(queue.dispose)
  const old = queue.loadHistory(0)
  await queue.loadHistory(1)
  stale.resolve(Response.json({ items: [], has_more: false }))
  await old
  assert.equal(queue.page.value, 1)
  assert.equal(queue.history.value[0].error, '导入超时')
  assert.equal(queue.retention.value, 7)
  await queue.retryJob(queue.history.value[0])
  assert.equal(queue.jobStatus.value, '导入成功')
  assert.deepEqual(paths.slice(-2), [['/api/imports/older/retry','POST'],['/api/imports/older','GET']])
  user.value = { role: 'guest', username: 'visitor', tenant: 'public' }
  await queue.loadHistory()
  await queue.retryJob(failed)
  assert.equal(paths.length, 4)
})

function mockApi(t, fetch) {
  t.mock.method(globalThis, 'fetch', fetch)
  user.value = { username: 'user', tenant: 'demo', role: 'user' }
  t.after(() => { user.value = null })
  for (const [key, value] of Object.entries({
    location: { origin: 'https://workbench.test' },
    sessionStorage: { getItem: () => null },
  })) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key)
    Object.defineProperty(globalThis, key, { value, configurable: true })
    t.after(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key])
  }
}

test('status reports available modes while each answer reports the actual retrieval and model calls', () => {
  assert.equal(availableModes({ modes: ['bm25'] }), 'BM25 关键词检索')
  assert.match(availableModes({ modes: ['bm25', 'hybrid'] }), /混合检索/)
  assert.equal(answerMethod('local:extractive'), '原文摘录')
  assert.equal(runSummary({ mode: 'bm25', answer_provider: 'local:extractive', model_calls: 0, search_count: 1 }),
    'BM25 关键词检索 · 原文摘录 · 1 次实际检索 · 回答阶段 0 次模型调用')
  const model = runSummary({ mode: 'hybrid', answer_provider: 'example-model', model_calls: 3, search_count: 2 })
  assert.match(model, /混合检索.*example-model.*2 次实际检索.*3 次模型调用/)
  assert.doesNotMatch(runSummary({ search_count: 1, tokens: 0 }), /模型调用|关键词|向量/)
  assert.doesNotMatch(availableModes(null), /BM25|混合检索/)
  assert.equal(runSummary({ mode: 'hybrid', answer_provider: 'none', model_calls: 0, search_count: 0 }),
    '未执行检索 · 回答阶段 0 次模型调用')
})

test('scan warnings distinguish an unavailable mount, incomplete results and a refused write', () => {
  assert.equal(indexNotice({ scan_status: 'complete' }), '')
  assert.match(indexNotice({ scan_status: 'unavailable' }), /无法读取笔记目录/)
  assert.match(indexNotice({ scan_status: 'partial' }), /部分笔记/)
  assert.match(indexNotice({ scan_status: 'limit_exceeded' }), /扫描达到上限/)
  assert.match(indexNotice({ scan_status: 'complete', capacity_error: 'TENANT_CHUNK_LIMIT_EXCEEDED' }), /超额内容未写入/)
})

function source(id) {
  return { source_id: id, title: id, relative_path: id + '.md', citation_id: 'K1', excerpt: id, content: id }
}

test('an older source response cannot replace a newer reference, even if the transport ignores abort', async t => {
  const pending = Promise.withResolvers()
  mockApi(t, path => path.endsWith('/a') ? pending.promise : Response.json(source('b')))
  const reader = useSourceReader()
  const old = reader.selectSource(source('a'))
  await reader.selectSource(source('b'))
  pending.resolve(Response.json(source('a')))
  await old
  assert.equal(reader.sourceDetail.value.content, 'b')
  assert.equal(reader.sourceError.value, '')
})

test('an obsolete error cannot stop the current loader and a closed dialog ignores its late reply', async t => {
  const a = Promise.withResolvers(), b = Promise.withResolvers()
  mockApi(t, path => path.endsWith('/a') ? a.promise : b.promise)
  const reader = useSourceReader()
  const old = reader.selectSource(source('a'))
  const latest = reader.selectSource(source('b'))
  a.reject(new Error('stale failure'))
  await old
  assert.equal(reader.sourceLoading.value, true)
  assert.equal(reader.sourceError.value, '')
  reader.clearSource()
  b.resolve(Response.json(source('b')))
  await latest
  assert.equal(reader.selectedSource.value, null)
  assert.equal(reader.sourceDetail.value, null)
  assert.equal(reader.sourceLoading.value, false)
})

test('reopening a closed reference cannot be interrupted by an older failure for the same source', async t => {
  const pending = Promise.withResolvers()
  let requests = 0
  mockApi(t, () => ++requests === 1 ? pending.promise : Response.json(source('a')))
  const reader = useSourceReader()
  const old = reader.selectSource(source('a'))
  reader.clearSource()
  await reader.selectSource(source('a'))
  pending.reject(new Error('late error'))
  await old
  assert.equal(reader.sourceDetail.value.content, 'a')
  assert.equal(reader.sourceError.value, '')
  assert.equal(requests, 2)
})

const card = (source, chunk_index = 0) => ({ page_content: source, metadata: { source, chunk_index } })
const failure = (file_name, previous_retained = false) => ({
  file_name, code: 'PARSE_FAILED', message: '文件无法读取或解析。', previous_retained,
})
const batch = (documents, file_errors = []) => Response.json({ documents, file_errors })

test('batch import counts files, reports previous versions and retries only selected failures', async t => {
  const replies = [
    batch([card('handover.pdf'), card('handover.pdf', 1)], [failure('quickstart.md', true), failure('config.txt')]),
    batch([card('config.txt')]),
    batch([card('quickstart.md')]),
  ]
  const requests = []
  mockApi(t, (path, init) => {
    requests.push([path, init.method, init.body && JSON.parse(init.body)])
    return replies.shift()
  })
  const state = useDocumentImport()
  await state.importAll()
  assert.equal(state.importStatus.value, '部分成功 · 1 份成功，2 份失败')
  assert.deepEqual(state.fileErrors.value.map(file => file.previous_retained), [true, false])
  await state.retryFailed('config.txt')
  assert.equal(state.importStatus.value, '部分成功 · 2 份成功，1 份失败')
  await state.retryFailed()
  assert.equal(state.importStatus.value, '全部成功 · 3 份文件')
  assert.equal(state.docs.value.length, 4)
  assert.deepEqual(requests, [
    ['/api/rag/import', 'POST', undefined],
    ['/api/rag/import', 'POST', { file_names: ['config.txt'] }],
    ['/api/rag/import', 'POST', { file_names: ['quickstart.md'] }],
  ])
})

test('total failure, partial success and an unconfirmed retry are distinct outcomes', async t => {
  const replies = [
    batch([], [failure('quickstart.md'), failure('handover.pdf', true)]),
    batch([card('quickstart.md')], [failure('handover.pdf', true)]),
    Response.json({ error: { message: '暂时不可用' } }, { status: 503 }),
    batch([]),
    batch([card('handover.pdf')]),
  ]
  mockApi(t, () => replies.shift())
  const state = useDocumentImport()
  await state.importAll()
  assert.equal(state.importStatus.value, '全部失败 · 2 份文件')
  await state.retryFailed()
  assert.equal(state.importState.value, 'partial')
  await state.retryFailed()
  assert.equal(state.importState.value, 'unknown')
  assert.equal(state.message.value, '暂时不可用')
  assert.equal(state.fileErrors.value[0].previous_retained, true)
  await state.retryFailed()
  assert.equal(state.importState.value, 'unknown')
  assert.equal(state.docs.value.length, 1)
  await state.retryFailed()
  assert.equal(state.importState.value, 'success')
  assert.equal(state.docs.value.length, 2)
})

test('a guest cannot submit batch files or background imports', async t => {
  let requests = 0
  mockApi(t, () => { requests++ })
  user.value = { username: 'guest', tenant: 'public', role: 'guest' }
  const state = useDocumentImport(), queue = useTextImport()
  await state.importAll()
  await queue.enqueue('title', 'body')
  assert.equal(requests, 0)
  assert.equal(state.importState.value, 'idle')
})

test('background imports expose backoff, refresh after a poll failure, then retry the original job', async t => {
  const queued = { id: 'job-1', status: 'queued', attempts: 0, max_attempts: 3, retryable: false }
  const responses = [
    queued,
    { ...queued, attempts: 1, next_retry_at: Math.floor(Date.now() / 1000) + 30 },
    { ...queued, status: 'failed', attempts: 3, retryable: true, error: '索引写入失败' },
    queued,
    { ...queued, status: 'succeeded', progress: 100, attempts: 1 },
  ]
  const paths = []
  mockApi(t, (path, init) => {
    paths.push([path, init.method ?? 'GET'])
    if (paths.length === 3) return Response.json({ detail: '任务状态暂不可用' }, { status: 503 })
    return Response.json(responses.shift())
  })
  const queue = useTextImport()
  t.after(queue.dispose)
  await queue.enqueue('title', 'body')
  assert.equal(queue.jobStatus.value, '等待自动重试')
  await queue.retryJob()
  assert.equal(paths.length, 2)
  await queue.refreshJob()
  assert.equal(queue.pollError.value, '任务状态暂不可用')
  await queue.refreshJob()
  assert.equal(queue.jobStatus.value, '导入失败')
  assert.equal(queue.job.value.error, '索引写入失败')
  await queue.retryJob()
  assert.deepEqual(paths.at(-2), ['/api/imports/job-1/retry', 'POST'])
  assert.equal(queue.jobStatus.value, '导入成功')
  assert.equal(queue.active.value, false)
  await queue.retryJob()
  assert.equal(paths.length, 6)
})
