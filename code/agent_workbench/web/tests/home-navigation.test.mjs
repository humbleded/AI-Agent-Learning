import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createServer } from 'vite'

test('home and sidebar render without a roadmap entry', async t => {
  const root = fileURLToPath(new URL('../', import.meta.url))
  const vite = await createServer({ root, server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  t.after(() => vite.close())
  const { default: Shell } = await vite.ssrLoadModule('/src/App.vue')
  const { default: Home } = await vite.ssrLoadModule('/src/views/HomeView.vue')
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: Home },
    { path: '/:pathMatch(.*)*', component: Home },
  ] })
  const app = createSSRApp(Shell).use(router)
  for (const name of ['ElTag', 'ElAlert', 'ElButton']) app.component(name, { template: '<span><slot /></span>' })
  await router.push('/')
  const html = await renderToString(app)
  assert.match(html, /工作台导航/)
  assert.match(html, /你的 Agent 项目在这里汇合/)
  assert.doesNotMatch(html, /href="\/roadmap"|能力清单|接下来的能力/)
})

test('the production router still maps /roadmap to its view', async () => {
  const config = await readFile(new URL('../src/router/index.ts', import.meta.url), 'utf8')
  assert.match(config, /path:\s*["']\/roadmap["'],\s*component:\s*\(\)\s*=>\s*import\(["']\.\.\/views\/RoadmapView\.vue["']\)/)
})
