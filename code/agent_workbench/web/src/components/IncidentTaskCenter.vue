<script setup lang="ts">
import { onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue'
import { ListChecks } from '@lucide/vue'
import { listIncidents, type TaskPage, type TaskStatus } from '../lib/incidentTasks'

const props = defineProps<{ busy: boolean, selected?: string, refresh: number }>()
const emit = defineEmits<{ open: [id: string], cancel: [id: string] }>()
const filters: Record<TaskStatus | '', string> = {
  '': '全部', pending: '待审批', running: '运行中', completed: '已完成', failed: '已失败', cancelled: '已取消',
}
const presets: Record<string, string> = {
  normal: '支付请求超时', no_signals: '无告警和日志', step_limit: '诊断步数为零',
}
const status = ref<TaskStatus | ''>('')
const page = ref(1)
const result = ref<TaskPage>({ items: [], has_more: false })
const loading = ref(false)
const error = ref('')
let revision = 0
let visible = true
let timer: ReturnType<typeof setTimeout> | undefined

async function load(target = page.value) {
  if (!visible) return
  const operation = ++revision
  clearTimeout(timer)
  loading.value = true
  error.value = ''
  try {
    const data = await listIncidents(status.value, target)
    if (operation !== revision) return
    if (!data.items.length && target > 1) return void load(1)
    page.value = target
    result.value = data
    if (data.items.some(item => item.status === 'running')) {
      timer = setTimeout(() => void load(), 5000)
    }
  } catch (e) {
    if (operation === revision) error.value = (e as Error).message
  } finally {
    if (operation === revision) loading.value = false
  }
}
function filterBy(next: TaskStatus | '') {
  if (status.value === next) return
  status.value = next
  result.value = { items: [], has_more: false }
  void load(1)
}
function stop() {
  visible = false
  revision++
  clearTimeout(timer)
}
watch(() => props.refresh, () => void load(1))
onMounted(() => void load())
onActivated(() => {
  if (!visible) {
    visible = true
    void load()
  }
})
onDeactivated(stop)
onUnmounted(stop)
</script>

<template>
  <section class="panel task-center" aria-label="Agent 任务中心">
    <header class="panel-heading">
      <h2><ListChecks :size="18" /> Agent 任务中心</h2>
      <ElButton size="small" :loading="loading" @click="load()">刷新任务</ElButton>
    </header>
    <div class="filters" role="group" aria-label="按任务状态筛选">
      <button v-for="(title, key) in filters" :key="key" type="button"
        :aria-pressed="status === key" @click="filterBy(key)">{{ title }}</button>
    </div>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <p v-else-if="!result.items.length" class="field-help" role="status">
      {{ loading ? '正在读取任务…' : status ? '该状态下暂无任务。' : '暂无诊断任务。启动后会自动保存在当前账号下。' }}
    </p>
    <ul v-else :aria-busy="loading">
      <li v-for="task in result.items" :key="task.thread_id" :class="{ selected: selected === task.thread_id }">
        <ElTag :type="task.status === 'pending' ? 'warning' : task.status === 'failed' ? 'danger' : task.status === 'completed' ? 'success' : 'info'">
          {{ task.graph_status === 'rejected' ? '已拒绝' : filters[task.status] }}
        </ElTag>
        <strong>{{ presets[task.preset_id] }} · {{ task.mode === 'multi' ? '双角色' : '单角色' }}</strong>
        <span>{{ task.provider === 'local' ? '本地规则' : '在线模型' }} · {{ task.thread_id.slice(0, 8) }}</span>
        <time :datetime="task.updated_at">{{ new Date(task.updated_at).toLocaleString('zh-CN', { hour12: false }) }}</time>
        <div>
          <ElButton link type="primary" :disabled="busy" @click="emit('open', task.thread_id)">
            {{ task.status === 'pending' ? '查看并审批' : '查看记录' }}
          </ElButton>
          <ElButton v-if="task.status === 'running'" link type="danger" @click="emit('cancel', task.thread_id)">取消运行</ElButton>
        </div>
      </li>
    </ul>
    <nav v-if="!error && (page > 1 || result.has_more)" aria-label="任务翻页">
      <ElButton size="small" :disabled="loading || page === 1" @click="load(page - 1)">上一页</ElButton>
      <span>第 {{ page }} 页</span>
      <ElButton size="small" :disabled="loading || !result.has_more" @click="load(page + 1)">下一页</ElButton>
    </nav>
  </section>
</template>

<style scoped>
.task-center { margin-bottom: 20px }
.panel-heading { margin-bottom: 12px }
.filters, nav { display: flex; gap: 8px; align-items: center; flex-wrap: wrap }
.filters button { color: inherit; padding: 6px 12px; border: 1px solid var(--el-border-color); border-radius: 20px; background: transparent; cursor: pointer }
.filters button[aria-pressed=true] { background: var(--el-color-primary); border-color: var(--el-color-primary); color: white }
ul { margin: 12px 0 0; padding: 0; list-style: none }
li { display: grid; grid-template-columns: 5em 1.3fr 1fr 1.1fr auto; align-items: center; gap: 12px; padding: 10px 6px; font-size: 13px; border-top: 1px solid var(--el-border-color) }
.selected { box-shadow: inset 3px 0 var(--el-color-primary) }
nav { justify-content: flex-end; margin-top: 10px; font-size: 12px }
@media (max-width: 1050px) { li { grid-template-columns: auto 1fr auto } time { grid-column: 1 / 3 } }
@media (max-width: 650px) {
  li { grid-template-columns: 1fr auto; gap: 6px }
  strong { grid-column: 1; grid-row: 1 }
  time { grid-column: 1; grid-row: 3 }
  li div { grid-column: 2; grid-row: 2 / 4; display: grid; justify-items: end }
  li div :deep(button) { margin: 0 }
}
</style>
