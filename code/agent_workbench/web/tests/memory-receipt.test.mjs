import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createServer } from 'vite'

test('knowledge and studio evidence only link to the selected memory and explain empty matches', async t => {
  const root = fileURLToPath(new URL('../', import.meta.url))
  const vite = await createServer({ root, server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  t.after(() => vite.close())
  const { default: view } = await vite.ssrLoadModule('/src/components/EvidenceSummary.vue')
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: view }],
  })
  await router.push('/knowledge')
  const render = items => renderToString(createSSRApp(view, { result: { used_memories: items } }).use(router))
  assert.doesNotMatch(await render(undefined), /长期记忆/)
  assert.match(await render([]), /本次没有使用长期记忆/)
  const id = 'a'.repeat(32)
  const html = await render([{ id, kind: 'semantic', reason: '仅本地加权', content: 'sensitive-body' }])
  assert.match(html, /本地排序参考了 1 条记忆/)
  assert.match(html, /知识 · aaaaaaaa/)
  assert.match(html, /仅本地加权/)
  assert.ok(html.includes('/library#memory-' + id))
  assert.doesNotMatch(html, /sensitive-body/)
})
