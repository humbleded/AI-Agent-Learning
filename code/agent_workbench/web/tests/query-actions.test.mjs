import assert from 'node:assert/strict'
import test from 'node:test'
import { user } from '../src/lib/auth.ts'
import { useKnowledgeSession } from '../src/lib/knowledgeSession.ts'
import { formatCitations, traceLocation } from '../src/lib/queryActions.ts'
import { timeline, rate, ms } from '../src/lib/traceDisplay.ts'

const tasks = '/api/studio/tasks'
const traceId = 'f'.repeat(32)
const source = { citation_id:'K1', title:'端口', relative_path:'ports.md', source_id:'source', excerpt:'监听 8000' }
const answer = { answer:'8000 [K1]', sources:[source], refused:false, search_count:1 }
const session = useKnowledgeSession()
function mock(t, handler, guest = false) {
  const globals = { sessionStorage:{ getItem: () => null }, location:{origin:'https://test.example'} }
  for (const [key,value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis,key)
    Object.defineProperty(globalThis,key,{value, configurable:true})
    t.after(() => previous ? Object.defineProperty(globalThis,key,previous) : delete globalThis[key])
  }
  user.value = { username:'reader', tenant:'team', role: guest ? 'guest' : 'user' }
  t.mock.method(globalThis, 'fetch', (path, init) => path === tasks && !init.method
    ? Response.json({items:[],server_stream:true}) : handler(path, init))
  t.after(() => { user.value = null })
}

test('one signed stream owns each run, never PUTs a final and selects the matching Trace', async t => {
  let requests = 0
  mock(t, (path, init) => {
    assert.equal(path, tasks + '/stream')
    assert.equal(init.method, 'POST')
    assert.equal(JSON.parse(init.body).question, '端口')
    requests++
    return new Response('event: final\ndata: ' + JSON.stringify(answer) + '\n\n',
      { headers: { 'x-task-id': 'task' + requests, 'x-trace-id':traceId } })
  })
  await session.loadTasks()
  session.question.value = '端口'
  await session.ask()
  assert.equal(session.activeTaskId.value, 'task1')
  assert.equal(session.activeTask.value.data.trace_id, traceId)
  assert.deepEqual(traceLocation(traceId), {path:'/observability',query:{trace:traceId}})
  assert.equal(traceLocation('../bad'), null)
  assert.equal(formatCitations(session.result.value.sources), '[K1] 端口 · ports.md\n监听 8000')
  await session.ask()
  assert.equal(requests, 2)
  assert.equal(session.activeTaskId.value, 'task2')
  assert.equal(session.tasks.value.length, 2)
})

test('stop before headers waits for server ID, cancels the right task and ignores a late answer', async t => {
  const headers = Promise.withResolvers()
  const methods = []
  mock(t, (path, init) => {
    methods.push([path, init.method])
    if (path.endsWith('/stream')) return headers.promise
    return Response.json({id:'managed',status:'cancelled',question:'test',trace_id:traceId, updated_at:2})
  })
  await session.loadTasks()
  session.question.value = 'test'
  const run = session.ask()
  await session.stop()
  headers.resolve(new Response('event: final\ndata: ' + JSON.stringify(answer) + '\n\n',
    {headers:{'x-task-id':'managed','x-trace-id':traceId}}))
  await run
  assert.equal(session.activeTask.value.status, 'cancelled')
  assert.equal(session.running.value,false)
  assert.equal(session.result.value,null)
  assert.deepEqual(methods, [[tasks+'/stream','POST'],[tasks+'/managed/cancel','POST']])
})

test('subscriber loss does not mark a server task failed or overwrite its eventual answer', async t => {
  mock(t, path => {
    if (path.endsWith('/stream')) return new Response('',{headers:{'x-task-id':'recover'}})
    assert.equal(path,tasks+'/recover')
    return Response.json({id:'recover',updated_at:2,title:'恢复',status:'completed',result:answer,
      trace_id:traceId,question:'端口',steps:[],sources:[source]})
  })
  await session.loadTasks()
  session.question.value = '端口'
  await session.ask()
  assert.equal(session.activeTask.value.status,'running')
  assert.match(session.historyError.value,/服务端/)
  await session.selectTask('recover')
  assert.equal(session.result.value.answer, answer.answer)
})

test('guest stop aborts only the current request and cannot create a studio record', async t => {
  const paths = []
  mock(t, (path, init) => {
    paths.push(path)
    return new Promise((resolve,reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason)))
  }, true)
  session.question.value = 'test'
  const run = session.ask()
  await session.stop()
  await run
  assert.equal(session.activeTask.value.status,'cancelled')
  assert.deepEqual(paths, ['/api/knowledge/stream'])
})

test('timeline orders nested operations by start, keeps code and sources, and shows missing metrics as unknown', () => {
  const fallback = {name:'rag.rerank_fallback',code:'timeout',source_ids:['a'],start_ms:10,elapsed_ms:20}
  const stages = timeline({ elapsed_ms:100,spans:[
    fallback,{name:'outer',start_ms:0,elapsed_ms:80,status:'ok'}, {name:'old',elapsed_ms:5},
  ]})
  assert.equal(stages[0].name,'outer')
  assert.equal(stages[1].status,'degraded')
  assert.deepEqual(stages[1].bar,{left:'10%',width:'20%'})
  assert.equal(stages[1].code,'timeout')
  assert.deepEqual(stages[1].source_ids,['a'])
  assert.equal(stages[2].bar,null)
  assert.equal(rate(null),'暂无数据')
  assert.equal(rate(0),'0.0%')
  assert.equal(ms(null),'暂无数据')
})
