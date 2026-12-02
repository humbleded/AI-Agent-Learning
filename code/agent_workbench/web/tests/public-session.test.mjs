import assert from 'node:assert/strict'
import test from 'node:test'

const guest = { username: 'sample', tenant: 'public', role: 'guest' }
const member = { username: 'sample-member', tenant: 'sample-team', role: 'user' }
const json = (value, status = 200) => Response.json(value, { status })
const session = (access_token, user = guest) => json({ access_token, user })
let instance = 0

async function browser(t, handler, storedToken) {
  const storage = new Map(storedToken ? [['workbench-v2-access', storedToken]] : [])
  let reloads = 0
  const globals = {
    fetch: handler,
    location: { origin: 'https://workbench.test', reload: () => { reloads++ } },
    sessionStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
  }
  for (const [key, value] of Object.entries(globals)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key)
    Object.defineProperty(globalThis, key, { value, configurable: true })
    t.after(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key])
  }
  const auth = await import('../src/lib/auth.ts?test=' + ++instance)
  return { auth, storage, reloads: () => reloads }
}

test('first visit opens one public session, including concurrent navigations', async t => {
  let issues = 0
  const { auth } = await browser(t, (path, init) => {
    assert.equal(path, '/api/auth/guest')
    assert.equal(init.method, 'POST')
    assert.equal(init.headers.has('Authorization'), false)
    issues++
    return session('sample-one')
  })
  await Promise.all([auth.ensureSession(), auth.ensureSession()])
  await auth.ensureSession()
  assert.equal(auth.user.value.role, 'guest')
  assert.equal(issues, 1)
})

test('public library reads send the guest session for lists and binary previews', async t => {
  const content = '/api/media/' + 'a'.repeat(32) + '/content'
  const { auth } = await browser(t, (path, init) => {
    if (path === '/api/auth/guest') return session('sample-library')
    assert.equal(init.headers.get('Authorization'), 'Bearer sample-library')
    assert.equal(init.method ?? 'GET', 'GET')
    if (path === content) return new Response(Uint8Array.of(1, 2, 3))
    if (path === '/api/media') return json({ items: [{ url: content }] })
    assert.equal(path, '/api/memory')
    return json({ items: [] })
  })
  await auth.ensureSession()
  const [media, memory] = await Promise.all([
    auth.apiFetch('/api/media').then(r => r.json()),
    auth.apiFetch('/api/memory').then(r => r.json()),
  ])
  assert.deepEqual(memory.items, [])
  const blob = await (await auth.apiFetch(media.items[0].url)).blob()
  assert.deepEqual(new Uint8Array(await blob.arrayBuffer()), Uint8Array.of(1, 2, 3))
})

test('reload validates an existing member session and retains it', async t => {
  const { auth } = await browser(t, (path, init) => {
    assert.equal(path, '/api/auth/me')
    assert.equal(init.headers.get('Authorization'), 'Bearer sample-member-token')
    return json({ user: member })
  }, 'sample-member-token')
  await auth.ensureSession()
  assert.equal(auth.user.value.role, 'user')
  assert.equal(auth.isGuest.value, false)
})

test('reload with an invalid saved token enters the public workspace', async t => {
  const paths = []
  const { auth } = await browser(t, path => {
    paths.push(path)
    return path === '/api/auth/me' ? json({}, 401) : session('sample-new')
  }, 'sample-old')
  await auth.ensureSession()
  assert.deepEqual(paths, ['/api/auth/me', '/api/auth/guest'])
  assert.equal(auth.user.value.role, 'guest')
})

test('concurrent unauthorized guest reads share one renewal and replay once each', async t => {
  let issues = 0, reads = 0
  const { auth } = await browser(t, (path, init) => {
    if (path === '/api/auth/guest') return session('sample-' + ++issues)
    reads++
    return json({}, init.headers.get('Authorization') === 'Bearer sample-1' ? 401 : 200)
  })
  await auth.ensureSession()
  const statuses = await Promise.all([auth.apiFetch('/api/knowledge/status'), auth.apiFetch('/api/knowledge/status')])
  assert.deepEqual(statuses.map(r => r.status), [200, 200])
  assert.equal(issues, 2)
  assert.equal(reads, 4)
})

test('a rejected renewed token cannot cause a renewal loop', async t => {
  let issues = 0, reads = 0
  const { auth } = await browser(t, path => {
    if (path === '/api/auth/guest') return session('sample-' + ++issues)
    reads++
    return json({}, 401)
  })
  await auth.ensureSession()
  assert.equal((await auth.apiFetch('/api/knowledge/status')).status, 401)
  assert.equal(issues, 2)
  assert.equal(reads, 2)
  assert.ok(auth.sessionError.value)
})

test('permission, resource and quota responses are returned without retry or reissuance', async t => {
  const statuses = [403, 404, 429]
  let issues = 0
  const { auth } = await browser(t, path => {
    if (path === '/api/auth/guest') return session('sample-' + ++issues)
    return json({}, statuses.shift())
  })
  await auth.ensureSession()
  for (const status of [403, 404, 429])
    assert.equal((await auth.apiFetch('/api/knowledge/stream', { method: 'POST' })).status, status)
  assert.equal(issues, 1)
})

test('an expired active member session clears cached views without replaying a member write', async t => {
  const paths = []
  const { auth, reloads, storage } = await browser(t, path => {
    paths.push(path)
    return path === '/api/auth/me' ? json({ user: member }) : json({}, 401)
  }, 'sample-member-token')
  await auth.ensureSession()
  await auth.apiFetch('/api/memory', { method: 'POST' })
  assert.deepEqual(paths, ['/api/auth/me', '/api/memory'])
  assert.equal(storage.size, 0)
  assert.equal(reloads(), 1)
})

test('member sign-in replaces a guest session only after successful authentication', async t => {
  let attempts = 0, issued = 0
  const { auth } = await browser(t, (path, init) => {
    if (path === '/api/auth/guest') return session('sample-' + ++issued)
    assert.equal(path, '/api/auth/login')
    assert.equal(init.headers.has('Authorization'), false)
    return ++attempts === 1 ? json({}, 401) : session('sample-member-token', member)
  })
  await auth.ensureSession()
  const credentials = { username: member.username, password: 'test-input' }
  await assert.rejects(auth.login(credentials))
  assert.equal(auth.user.value.role, 'guest')
  await auth.login(credentials)
  assert.equal(auth.user.value.role, 'user')
  assert.equal(issued, 1)
})

test('a service outage during session validation retains the saved identity for retry', async t => {
  const { auth, storage } = await browser(t, path => {
    assert.equal(path, '/api/auth/me')
    return json({}, 503)
  }, 'sample-member-token')
  await auth.ensureSession()
  assert.ok(auth.sessionError.value)
  assert.equal(auth.isGuest.value, true)
  assert.equal(storage.get('workbench-v2-access'), 'sample-member-token')
})
