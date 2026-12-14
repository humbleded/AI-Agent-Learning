import assert from 'node:assert/strict'
import test from 'node:test'
import { user } from '../src/lib/auth.ts'
import { sizeLabel, useDocumentCatalog } from '../src/lib/documentCatalog.ts'

const docs = '/api/rag/documents'
const sync = '/api/knowledge/sync'
const row = { title: 'Doc', source_id: 'abc', version: 'rev1', can_delete: true }
const state = { status: 'complete', last_success_at: 123, stats: {} }

function fixture(t, fetch) {
  t.mock.method(globalThis, 'fetch', fetch)
  for (const [name, value] of Object.entries({
    location: { origin: 'https://workbench.test' },
    sessionStorage: { getItem: () => null },
  })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { value, configurable: true })
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name])
  }
  const view = useDocumentCatalog()
  user.value = { username: 'u', tenant: 'test', role: 'user' }
  t.after(() => { view.dispose(); user.value = null })
  return view
}

test('file uploads preserve multipart fields, individual failures and refreshed tenant catalog', async t => {
  const view = fixture(t, async (path, options) => {
    if (path === sync) return Response.json(state)
    assert.equal(path, docs)
    if (!options.method) return Response.json({ items: [row] })
    assert.equal(options.method, 'POST')
    assert.deepEqual(options.body.getAll('files').map(f => f.name), ['a.md', 'b.pdf'])
    assert.deepEqual(options.body.getAll('versions'), ['', ''])
    assert.equal(options.headers.has('content-type'), false)
    return Response.json({ items: [{ file_name: 'a.md', chunk_count: 1 }],
      file_errors: [{ file_name: 'b.pdf', previous_retained: true, code: 'PARSE_FAILED' }] })
  })
  await view.upload([new File(['note'], 'a.md'), new File(['bad'], 'b.pdf')])
  assert.equal(view.actionError.value, '')
  assert.equal(view.batch.value.file_errors[0].previous_retained, true)
  assert.equal(view.catalog.value.items[0].source_id, row.source_id)
  assert.equal(sizeLabel(1024), '1.0 KiB')
  assert.equal(sizeLabel(1024 ** 2), '1.0 MiB')
  await view.upload(Array(9).fill(new File(['note'], 'a.md')))
  assert.match(view.actionError.value, /最多 8 份/)
})

test('uploads keep the version at file selection across a catalog refresh and show conflicts without retrying', async t => {
  const sent = []
  let version = 'a'.repeat(64)
  const view = fixture(t, async (path, options) => {
    if (path === sync) return Response.json(state)
    assert.equal(path, docs)
    if (!options.method) return Response.json({ items: [
      { ...row, origin: 'file', relative_path: 'Café.md', version },
      { ...row, origin: 'vault', relative_path: 'other.md', version },
    ] })
    sent.push(options.body.getAll('versions'))
    return Response.json({ items: [], file_errors: [
      { file_name: 'CAFÉ.md', code: 'DOCUMENT_CHANGED', previous_retained: false, message: '文档已更新' },
    ] }, { status: 409 })
  })
  await view.refresh()
  const files = [new File(['edit'], 'CAFE\u0301.md')]
  const versions = view.uploadVersions(files)
  assert.deepEqual(view.uploadVersions([...files, new File(['new'], 'other.md')]), [version, ''])
  version = 'b'.repeat(64)
  await view.refresh()
  await view.upload(files, versions)
  assert.deepEqual(sent, [['a'.repeat(64)]])
  assert.equal(view.batch.value.file_errors[0].code, 'DOCUMENT_CHANGED')
  assert.equal(view.catalog.value.items[0].version, version)
  assert.deepEqual(view.uploadVersions(files), [version])
})

test('reindex and delete pass the displayed version, stale writes force a fresh read', async t => {
  const actions = []
  let version = 'rev1'
  const view = fixture(t, async (path, options) => {
    if (path === sync) return Response.json(state)
    if (path === docs) return Response.json({ items: [{ ...row, version }] })
    actions.push([path, options.method])
    if (options.method === 'DELETE') {
      version = 'rev2'
      return Response.json({ detail: '文档已更新' }, { status: 409 })
    }
    return Response.json({ reindexed: true })
  })
  await view.update(row, 'reindex')
  assert.match(view.notice.value, /已重新索引/)
  await view.update(row, 'delete')
  assert.match(view.actionError.value, /文档已更新/)
  assert.equal(view.catalog.value.items[0].version, 'rev2')
  assert.deepEqual(actions, [[docs + '/abc/reindex?version=rev1', 'POST'], [docs + '/abc?version=rev1', 'DELETE']])
})

test('a running synchronization is restored and guest controls never issue a request', async t => {
  const requests = []
  const view = fixture(t, async (path, options) => {
    requests.push([path, options.method])
    return Response.json(path === sync ? { ...state, status: 'running' } : { items: [] })
  })
  await view.refresh()
  assert.equal(view.syncStatus.value.last_success_at, 123)
  assert.equal(view.syncStatus.value.status, 'running')
  await view.sync()
  user.value = { username: 'visitor', tenant: 'public', role: 'guest' }
  await view.refresh()
  await view.update(row, 'delete')
  await view.update(row, 'reindex')
  await view.upload([new File(['note'], 'a.md')])
  assert.deepEqual(requests, [[sync, undefined], [docs, undefined]])
})
