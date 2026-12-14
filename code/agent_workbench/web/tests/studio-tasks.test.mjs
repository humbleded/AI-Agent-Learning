import assert from 'node:assert/strict'
import test from 'node:test'
import { login, user } from '../src/lib/auth.ts'
import { useKnowledgeSession } from '../src/lib/knowledgeSession.ts'

const studio = useKnowledgeSession()
const taskPath = '/api/studio/tasks'
const guest = { username: 'visitor', tenant: 'public', role: 'guest' }
const alice = { username: 'alice', tenant: 'team', role: 'user' }
const bob = { username: 'bob', tenant: 'team', role: 'user' }
const card = { citation_id: 'K1', source_id: 'source-one', title: '端口说明', relative_path: 'ports.md', excerpt: '端口 8000' }
const stats = { candidate_count: 1, read_count: 1, read_failed_count: 0, empty_count: 0, indexed_file_count: 1, chunk_count: 1, skipped_count: 0 }
function frame(event, data) { return 'event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n' }
function success(input) {
  return new Response(frame('index', stats) + frame('retrieval', {query: input, search_count: 1, sources: [card]})
    + frame('final', {answer: input + ' [K1]', refused: false, search_count: 1, sources: [card]}))
}
function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}
function browser(t, handler) {
  const storage = new Map()
  t.mock.method(globalThis, 'fetch', handler)
  const globals = {
    sessionStorage: {getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k)},
    location: {origin: 'https://studio.test'},
  }
  for (const [key, value] of Object.entries(globals)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, key)
    Object.defineProperty(globalThis, key, {value, configurable: true})
    t.after(() => before ? Object.defineProperty(globalThis, key, before) : delete globalThis[key])
  }
  t.after(() => { user.value = null })
}
async function ask(question) {
  studio.question.value = question
  await studio.ask()
  return studio.activeTaskId.value
}

test('guest keeps two switchable tab-only tasks, with original citations and deletion', async t => {
  const paths = []
  browser(t, (path, init) => {
    paths.push(path)
    if (path === '/api/knowledge/stream') return success(JSON.parse(init.body).question)
    assert.equal(path, '/api/knowledge/source/source-one')
    return Response.json({title: card.title, relative_path: card.relative_path, content: '服务端口 8000'})
  })
  user.value = guest
  await studio.loadTasks()
  const first = await ask('第一条')
  studio.newSession()
  assert.equal(studio.activeTaskId.value, null)
  assert.equal(studio.question.value, '')
  assert.equal(studio.tasks.value.length, 1)
  const second = await ask('第二条')
  user.value = {...guest}  // A renewed guest token still belongs to this tab.
  assert.deepEqual(studio.tasks.value.map(t => t.id), [second, first])
  await studio.selectTask(first)
  assert.equal(studio.submittedQuestion.value, '第一条')
  assert.equal(studio.result.value.answer, '第一条 [K1]')
  assert.deepEqual(studio.indexStats.value, stats)
  assert.equal(studio.steps.value.length, 2)
  await studio.selectSource(studio.sources.value[0])
  assert.equal(studio.sourceDetail.value.content, '服务端口 8000')
  await studio.deleteTask(first)
  assert.equal(studio.activeTaskId.value, null)
  assert.deepEqual(studio.tasks.value.map(t => t.id), [second])
  assert.deepEqual(paths, ['/api/knowledge/stream', '/api/knowledge/stream', '/api/knowledge/source/source-one'])
})

test('signed-in tasks reload with answer, steps and citations and a second user starts clean', async t => {
  const store = new Map()
  const calls = []
  browser(t, (path, init) => {
    const body = init.body ? JSON.parse(init.body) : null
    if (path === '/api/auth/login')
      return Response.json({access_token: body.username, user: body.username === alice.username ? alice : bob})
    const owner = init.headers.get('Authorization').replace('Bearer ', '')
    const records = store.get(owner) ?? new Map()
    store.set(owner, records)
    const method = init.method ?? 'GET'
    calls.push([owner, method, path])
    if (path === '/api/knowledge/stream') return success(body.question)
    if (path === taskPath && method === 'POST') {
      const row = {id: 'abc' + records.size, updated_at: records.size + 1, ...body}
      records.set(row.id, row)
      return Response.json(row, {status: 201})
    }
    if (path === taskPath) return Response.json({items: Array.from(records.values(), ({id, title, status, updated_at}) => ({id, title, status, updated_at})).reverse()})
    const id = path.split('/').pop()
    assert.ok(records.has(id))
    if (method === 'PUT') Object.assign(records.get(id), body)
    if (method === 'DELETE') { records.delete(id); return new Response(null, {status: 204}) }
    return Response.json(records.get(id))
  })
  user.value = guest
  await login({username: 'alice', password: 'test-only'})
  await studio.loadTasks()
  const first = await ask('账号问题一')
  studio.newSession()
  const second = await ask('账号问题二')
  assert.equal(store.get('alice').get(second).status, 'completed')
  await login({username: 'bob', password: 'test-only'})
  assert.equal(studio.tasks.value.length, 0)
  assert.equal(studio.activeTaskId.value, null)
  assert.equal(studio.question.value, '')
  assert.equal(studio.result.value, null)
  await studio.loadTasks()
  assert.equal(studio.tasks.value.length, 0)
  await login({username: 'alice', password: 'test-only'})
  await studio.loadTasks()
  assert.deepEqual(studio.tasks.value.map(t => t.id), [second, first])
  assert.equal(studio.tasks.value[0].data, undefined)
  await studio.selectTask(first)
  assert.equal(studio.result.value.answer, '账号问题一 [K1]')
  assert.deepEqual(studio.sources.value, [card])
  assert.equal(studio.steps.value.length, 2)
  await studio.deleteTask(first)
  assert.deepEqual([...store.get('alice').keys()], [second])
  assert.deepEqual(calls.filter(([owner]) => owner === 'bob'), [['bob', 'GET', taskPath]])
})

test('an invalid final drops earlier model search terms but keeps the submitted question and valid sources', async t => {
  const valid = {...card, citation_id: 'K2', source_id: 'other', excerpt: '有效片段'}
  browser(t, path => {
    if (path === taskPath) return Response.json({items: [], server_stream: true})
    assert.equal(path, taskPath + '/stream')
    return new Response(frame('retrieval', {query: '原提问', search_count: 1, sources: [card]})
      + frame('retrieval', {query: card.excerpt, search_count: 2, sources: [valid]})
      + frame('final', {refused: true, reason_code: 'INVALID_CITATIONS', answer: '请重新查询', search_count: 2, sources: [valid]}),
    {headers: {'x-task-id': 'paused'}})
  })
  user.value = alice
  await studio.loadTasks()
  await ask('原提问')
  assert.equal(studio.submittedQuestion.value, '原提问')
  assert.deepEqual(studio.sources.value, [valid])
  assert.equal(studio.steps.value.length, 2)
  assert.ok(studio.steps.value.every(step => !step.query))
  assert.doesNotMatch(JSON.stringify(studio.activeTask.value.data), /8000/)
})

test('reopening the studio rechecks an unchanged task before displaying its cached answer', async t => {
  const row = {id: 't1', status: 'completed', title: '端口', updated_at: 123}
  const detail = {...row, question: row.title, steps: [], sources: [card],
    result: {answer: card.excerpt, refused: false, sources: [card], search_count: 1}}
  let reads = 0
  browser(t, path => {
    if (path === taskPath) return Response.json({items: [row], server_stream: true})
    if (path === '/api/knowledge/source/source-one') return Response.json({...card, content: card.excerpt})
    assert.equal(path, taskPath + '/t1')
    if (++reads === 1) return Response.json(detail)
    if (reads === 2) throw new Error('离线')
    return Response.json({...detail, sources: [], result: {answer: '资料已变化', reason_code: 'INVALID_CITATIONS', refused: true, sources: []}})
  })
  user.value = alice
  await studio.loadTasks()
  await studio.selectTask(row.id)
  await studio.selectSource(card)
  assert.equal(studio.sourceDetail.value.content, card.excerpt)
  assert.equal(studio.result.value.answer, card.excerpt)
  studio.question.value = '未提交的草稿'
  const reloading = studio.loadTasks()
  assert.equal(studio.result.value, null)
  assert.equal(studio.sourceDetail.value, null)
  await reloading
  assert.ok(studio.historyError.value)
  assert.equal(studio.result.value, null)
  await studio.loadTasks()
  assert.equal(studio.result.value.reason_code, 'INVALID_CITATIONS')
  assert.deepEqual(studio.sources.value, [])
  assert.equal(studio.question.value, '未提交的草稿')
  assert.equal(reads, 3)
})

test('a detached guest stream finishes on its own task and never fills a fresh draft', async t => {
  const wait = deferred()
  browser(t, () => wait.promise)
  user.value = guest
  const asking = ask('进行中的任务')
  const id = studio.activeTaskId.value
  studio.newSession()
  wait.resolve(success('进行中的任务'))
  await asking
  assert.equal(studio.submittedQuestion.value, '')
  assert.equal(studio.result.value, null)
  await studio.selectTask(id)
  assert.equal(studio.result.value.answer, '进行中的任务 [K1]')
})

test('an old member stream cannot finish or save under a different tenant identity', async t => {
  const wait = deferred(), started = deferred(), methods = []
  browser(t, (path, init) => {
    if (path === taskPath) {
      methods.push(init.method)
      return Response.json({id: 'task-1', updated_at: 1})
    }
    assert.equal(path, '/api/knowledge/stream')
    started.resolve()
    return wait.promise
  })
  user.value = alice
  const asking = ask('旧账号资料')
  await started.promise
  user.value = {...alice, tenant: 'other-team'}
  assert.equal(studio.tasks.value.length, 0)
  wait.resolve(success('旧账号资料'))
  await asking
  assert.deepEqual(methods, ['POST'])
  assert.equal(studio.result.value, null)
  assert.equal(studio.error.value, '')
})

test('an old account list response is discarded even if transport resolves after logout', async t => {
  const wait = deferred()
  browser(t, () => wait.promise)
  user.value = alice
  const loading = studio.loadTasks()
  user.value = guest
  wait.resolve(Response.json({items: [{id: 'old', title: '旧任务', status: 'completed', updated_at: 1}]}))
  await loading
  assert.equal(studio.tasks.value.length, 0)
  assert.equal(studio.historyLoading.value, false)
})

test('a stream error saves the received trace, citations and next step', async t => {
  let saved
  browser(t, (path, init) => {
    if (path === taskPath) return Response.json({id: 'task-x', updated_at: 1})
    if (path.endsWith('/task-x')) {
      saved = JSON.parse(init.body)
      return Response.json({id: 'task-x', updated_at: 2})
    }
    return new Response(frame('retrieval', {query: '端口', search_count: 1, sources: [card]})
      + frame('error', {message: '查询中断', next_step: '检查连接'}))
  })
  user.value = alice
  await ask('端口')
  assert.equal(saved.status, 'error')
  assert.equal(saved.error, '查询中断')
  assert.equal(saved.error_next_step, '检查连接')
  assert.equal(saved.steps.length, 1)
  assert.deepEqual(saved.sources, [card])
})

test('a list response started during deletion cannot resurrect the removed task', async t => {
  const deleting = deferred(), reloading = deferred()
  const row = {id: 'task-x', title: '历史问题', updated_at: 1, status: 'completed'}
  let reads = 0
  browser(t, (_path, init) => {
    if (init.method === 'DELETE') return deleting.promise
    reads++
    if (reads === 2) return reloading.promise
    return Response.json({items: reads === 1 ? [row] : []})
  })
  user.value = alice
  await studio.loadTasks()
  const removal = studio.deleteTask(row.id)
  const reload = studio.loadTasks()
  deleting.resolve(new Response(null, {status: 204}))
  await removal
  reloading.resolve(Response.json({items: [row]}))
  await reload
  assert.equal(reads, 3)
  assert.deepEqual(studio.tasks.value, [])
})
