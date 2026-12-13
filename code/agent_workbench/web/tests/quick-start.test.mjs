import assert from 'node:assert/strict'
import { readdir, readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { after, before, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createServer } from 'vite'

const root = fileURLToPath(new URL('../', import.meta.url))
const navigation = [
  ['总览与问答', [['/', '工作台概览'], ['/knowledge', '知识库问答'], ['/studio', '三模式工作室']]],
  ['Agent 实践', [['/incidents', '故障诊断'], ['/documents', '工程文档'], ['/practice', '知识练习']]],
  ['资料与观测', [['/library', '资料与记忆'], ['/observability', '评估与运行观测']]],
  ['界面与模式', [['/gallery', '工作模式'], ['/themes', '配色设置']]],
]
const guestLabels = ['工单服务的默认端口', '网关拓扑图的监听端口与 P95 告警阈值', '语音通知的维护时间与备用端口']
const textContent = html => html.replace(/<[^>]+>/g, '').trim()
const links = html => [...html.matchAll(/<a\b[^>]*\bhref="([^"]+)"[^>]*>([\s\S]*?)<\/a>/g)]
let vite
let user

before(async () => {
  vite = await createServer({ root, server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  user = (await vite.ssrLoadModule('/src/lib/auth.ts')).user
})
after(() => vite?.close())

async function render(file, { path = '/', member = false, props = {}, shell = false } = {}) {
  user.value = member ? { username: 'sample', tenant: 'local', role: 'user' } : null
  const { default: view } = await vite.ssrLoadModule('/src/' + file + '.vue')
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: view }],
  })
  await router.push(path)
  const component = shell ? (await vite.ssrLoadModule('/src/App.vue')).default : view
  const app = createSSRApp(component, props).use(router)
  for (const name of ['ElTag', 'ElAlert', 'ElButton']) app.component(name, { template: '<span><slot /></span>' })
  if (file === 'views/IncidentView') {
    app.component('ElInput', { template: '<input>' })
    app.component('ElSelect', { template: '<select><slot /></select>' })
    app.component('ElOption', { template: '<option />' })
  }
  return renderToString(app)
}

test('the sidebar groups ten named destinations and both guide triggers start closed', async () => {
  const html = await render('views/HomeView', { shell: true })
  const nav = html.match(/<nav\b[^>]*aria-label="工作台导航"[^>]*>([\s\S]*?)<\/nav>/)?.[1]
  assert.ok(nav)
  const groups = [...nav.matchAll(/role="group"[^>]*>([\s\S]*?)<\/div>/g)]
  assert.deepEqual(groups.map(([, group]) => [
    textContent(group.match(/<h2\b[^>]*>([\s\S]*?)<\/h2>/)[1]),
    links(group).map(([, path, title]) => [path, textContent(title)]),
  ]), navigation)
  assert.equal(links(nav).length, 10)
  const triggers = [...html.matchAll(/<button\b([^>]*aria-haspopup="dialog"[^>]*)>([\s\S]*?)<\/button>/g)]
  assert.deepEqual(triggers.map(([, , title]) => textContent(title)), ['快速上手', '30 秒上手指南'])
  for (const [, attrs] of triggers) assert.match(attrs, /aria-expanded="false"/)
  assert.doesNotMatch(html, /role="dialog"|href="\/roadmap"|能力清单|接下来的能力/)
})

for (const member of [false, true]) {
  const role = member ? 'member' : 'guest'
  const first = member ? '/studio' : '/knowledge'

  test(role + ' sees six home cards with the appropriate knowledge and library entries', async () => {
    const html = await render('views/HomeView', { member })
    const cards = links(html).filter(([anchor]) => /^<a\b[^>]*class="[^"]*\bproject-card\b[^"]*"/.test(anchor))
    assert.deepEqual(cards.map(([, path]) => path), [first, '/documents', '/incidents', '/gallery', '/library', '/observability'])
    assert.match(cards[4][2], /<h3>资料与记忆<\/h3>/)
    assert.match(cards[4][2], member ? /上传图片或音频/ : /查看网关拓扑图/)
    assert.match(cards[5][2], /<h3>评估与运行观测<\/h3>/)
    assert.match(cards[5][2], /固定题集[\s\S]*耗时/)
  })

  test(role + ' guide renders an accessible native dialog with four destinations and three sections', async () => {
    const props = { open: true, isGuest: !member }
    const html = await render('components/QuickStartDrawer', { member, props })
    const dialog = html.match(/<dialog\b[^>]*>/)?.[0]
    assert.ok(dialog)
    assert.match(dialog, /\bopen\b/)
    assert.match(dialog, /role="dialog"/)
    assert.match(dialog, /aria-modal="true"/)
    const labelId = dialog.match(/aria-labelledby="([^"]+)"/)?.[1]
    const title = html.match(/<h2\b[^>]*\bid="([^"]+)"[^>]*>([^<]+)<\/h2>/)
    assert.ok(title && labelId)
    assert.equal(title[1], labelId)
    assert.equal(title[2], '快速上手')
    assert.match(html, /aria-label="关闭快速上手"/)
    assert.deepEqual(links(html).map(([, path]) => path), [first, '/library', '/observability', '/gallery'])
    assert.deepEqual([...html.matchAll(/<h3\b[^>]*>([^<]+)<\/h3>/g)].map(([, label]) => label),
      ['1 分钟推荐体验路线', '公开访客与登录账号', '易混模块一句话速查'])
    for (const label of ['免登录可直接体验', '登录后解锁', '24 小时', '稍后再试', '知识库问答 / 三模式工作室',
      '工程文档 / 资料与记忆', '故障诊断 / 知识练习 / 评估与运行观测']) assert.ok(html.includes(label), label)
    const closed = await render('components/QuickStartDrawer', { member, props: { ...props, open: false } })
    assert.doesNotMatch(closed, /<dialog\b|快速上手/)
  })

  test(role + ' sees the correct sample questions on both knowledge entry points', async () => {
    const views = [
      ['KnowledgeView', '/knowledge', 'knowledge-examples', ['工具调用与 Agent', 'LangGraph 如何恢复状态']],
      ['StudioPrototype', '/studio', 'studio-example-questions', ['工具有结果，流程没继续', '工具失败，该重试还是停止', '进程重启，如何恢复任务']],
    ]
    for (const [view, path, name, privateLabels] of views) {
      const html = await render('views/' + view, { member, path })
      const region = html.match(new RegExp('<div[^>]*class="' + name + '"[^>]*>([\\s\\S]*?)</div>'))
      assert.ok(region, path)
      const buttons = [...region[1].matchAll(/<button\b[^>]*>([\s\S]*?)<\/button>/g)]
      assert.deepEqual(buttons.map(([, button]) => textContent(button)), member ? privateLabels : guestLabels)
    }
  })

  test(role + ' sees memory instructions and the review help follows account access', async () => {
    const library = await render('views/LibraryView', { member, path: '/library' })
    assert.match(library, /<h2>长期记忆<\/h2>\s*<p class="field-help">[^<]*按账号隔离[^<]*知识库问答[^<]*三模式工作室[^<]*使用我的长期记忆/)
    const incidents = await render('views/IncidentView', { member, path: '/incidents' })
    const help = /<h2[^>]*>启动变更评审<\/h2>\s*<p[^>]*class="field-help"[^>]*>[^<]*人工审批前暂停[^<]*保存进度[^<]*会话编号恢复[^<]*通过、修改后通过或拒绝/
    if (member) assert.match(incidents, help)
    else assert.doesNotMatch(incidents, /启动变更评审|凭会话编号恢复/)
  })
}

test('guest home offers three read-only replays and disables samples until inventory arrives', async () => {
  const home = await render('views/HomeView')
  for (const label of ['历史案例回放', '知识库溯源与拒答', '支付服务诊断与人工审批', '文档部分导入失败与恢复', '不占用共享额度'])
    assert.ok(home.includes(label), label)
  assert.equal([...home.matchAll(/<button[^>]*disabled[^>]*>([^<]+)<\/button>/g)]
    .filter(([, label]) => guestLabels.includes(label)).length, 3)
  assert.doesNotMatch(home, /thread_id|审批通过|拒绝审批|\/api\//)
  assert.doesNotMatch(await render('views/HomeView', { member: true }), /历史案例回放/)
  assert.doesNotMatch(await render('views/LibraryView'), /导入任务历史/)
  assert.match(await render('views/LibraryView', { member: true }), /导入任务历史/)
})

test('public prompts retain the wording and file references of the verified samples', async () => {
  const { publicQuestions } = await vite.ssrLoadModule('/src/lib/publicQuestions.ts')
  assert.deepEqual(publicQuestions.map(item => item.question), [
    '工单服务的默认端口是多少？',
    '《ops-gateway-topology.png》网关监听哪个端口？P95 延迟的告警阈值是多少？',
    '《maintenance-notice.wav》语音通知里说的维护时间和备用端口是什么？',
  ])
})

test('public assets and source files contain no forbidden audience labels', async () => {
  // Include HTML, declarations and (when supplied) the actual clean build. Allow for spacing in UI labels.
  const forbidden = /面[\s\u200B]*试[\s\u200B]*官|interview[\s\u200B]*er/i
  for (const file of ['index.html', 'env.d.ts']) {
    assert.doesNotMatch(await readFile(join(root, file), 'utf8'), forbidden, file)
  }
  const folders = [join(root, 'src'), join(root, 'public')]
  if (process.env.WORKBENCH_TEST_WEB_DIST) folders.push(process.env.WORKBENCH_TEST_WEB_DIST)
  for (const base of folders) {
    const entries = await readdir(base, { recursive: true, withFileTypes: true })
    for (const entry of entries) {
      if (!entry.isFile()) continue
      const path = join(entry.parentPath, entry.name)
      assert.doesNotMatch(await readFile(path, 'utf8'), forbidden, path)
    }
  }
})
