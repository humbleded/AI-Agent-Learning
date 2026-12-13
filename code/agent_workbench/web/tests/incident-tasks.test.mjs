import assert from 'node:assert/strict'
import test from 'node:test'
import { user } from '../src/lib/auth.ts'
import { cancelIncident, incidentPath, listIncidents, pendingStart, readComparison, startIncidents } from '../src/lib/incidentTasks.ts'

const input = { preset_id: 'normal', mode: 'compare', provider: 'local' }
const member = { tenant: 'A', username: 'owner', role: 'user' }

function browser(t, handler) {
  const values = new Map()
  t.mock.method(globalThis, 'fetch', handler)
  const globals = {
    location: { origin: 'https://workbench.test' },
    sessionStorage: {
      getItem: key => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, value),
      removeItem: key => values.delete(key),
    },
  }
  for (const [key, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key)
    Object.defineProperty(globalThis, key, { value, configurable: true })
    t.after(() => previous ? Object.defineProperty(globalThis, key, previous) : delete globalThis[key])
  }
  user.value = member
  t.after(() => { user.value = null })
}

test('comparison retries both requests with their original distinct keys after a lost response', async t => {
  const keys = []
  browser(t, (path, init) => {
    assert.equal(path, incidentPath)
    assert.equal(init.method, 'POST')
    const key = init.headers.get('Idempotency-Key')
    assert.ok(key && key.endsWith('-' + JSON.parse(init.body).mode))
    keys.push(key)
    if (keys.length === 2) throw new Error('connection lost')
    return Response.json({ thread_id: key })
  })
  const receive = () => {}
  await assert.rejects(startIncidents(input, receive), /connection lost/)
  assert.equal(pendingStart(input), true)
  user.value = { ...member, username: 'another' }
  assert.equal(pendingStart(input), false)
  user.value = member
  await startIncidents(input, receive)
  assert.equal(pendingStart(input), false)
  assert.notEqual(keys[0], keys[1])
  assert.deepEqual(keys.slice(0, 2), keys.slice(2))
  await startIncidents(input, receive)
  assert.notEqual(keys[0], keys[4])
})

test('only members fetch scoped paginated tasks and start reviews', async t => {
  const requests = []
  browser(t, path => {
    requests.push(path)
    return Response.json({ items: [{ thread_id: 'saved' }], has_more: false })
  })
  assert.equal((await listIncidents('pending', 2)).items[0].thread_id, 'saved')
  user.value = { ...member, role: 'guest' }
  assert.deepEqual(await listIncidents('', 1), { items: [], has_more: false })
  await assert.rejects(startIncidents(input, () => {}), /登录/)
  assert.deepEqual(requests, [incidentPath + '?limit=5&offset=5&status=pending'])
})

test('one comparison id binds both arms and persists across interruption, with separate budgets', async t => {
  const requests = []
  browser(t, (path, init) => {
    const body = JSON.parse(init.body)
    requests.push(body)
    if (requests.length === 2) throw new Error('lost')
    return Response.json({ thread_id: body.mode, status: 'pending', evidence_hash: 'same' })
  })
  const options = { ...input, retry_budget: 2 }
  await assert.rejects(startIncidents(options, () => {}), /lost/)
  assert.equal(pendingStart(options), true)
  assert.equal(pendingStart(input), false)
  await startIncidents(options, () => {})
  assert.equal(new Set(requests.map(r => r.comparison_id)).size, 1)
  assert.match(requests[0].comparison_id, /^[a-f0-9]{32}$/)
  assert.ok(requests.every(r => r.retry_budget === 2))
  assert.deepEqual(requests.map(r => r.mode), ['single', 'multi', 'single', 'multi'])
})

test('cancelled or missing evidence never launches the second arm', async t => {
  const responses = [{ status: 'cancelled' }, { status: 'stopped', evidence_hash: null }]
  browser(t, () => Response.json(responses.shift()))
  for (const status of ['cancelled', 'stopped']) {
    const results = []
    await startIncidents(input, run => results.push(run.status))
    assert.deepEqual(results, [status])
    assert.equal(pendingStart(input), false)
  }
})

test('comparison reports and cancellation use scoped endpoints and block guest requests', async t => {
  const requests = []
  browser(t, (path, init) => {
    requests.push([path, init.method ?? 'GET'])
    return Response.json({ status: 'cancelled' })
  })
  await cancelIncident('run')
  await readComparison('pair')
  user.value = { ...member, role: 'guest' }
  assert.throws(() => cancelIncident('run'), /登录/)
  assert.throws(() => readComparison('pair'), /登录/)
  assert.deepEqual(requests, [[incidentPath + '/run/cancel', 'POST'], [incidentPath + '/comparisons/pair', 'GET']])
})
