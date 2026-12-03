<script setup lang="ts">
import { MessageSquare, Plus, Trash2 } from '@lucide/vue'
import { useKnowledgeSession } from '../lib/knowledgeSession'

const { tasks, activeTaskId, historyLoading, newSession, selectTask, deleteTask } = useKnowledgeSession()
</script>

<template>
  <section class="studio-history" aria-label="工作空间">
    <div class="history-heading">
      <h2>工作空间</h2>
      <button type="button" @click="newSession"><Plus :size="14" />新建任务</button>
    </div>
    <p v-if="historyLoading" role="status">正在读取历史任务…</p>
    <p v-else-if="!tasks.length">还没有任务。提问后可以从这里切回。</p>
    <ul v-if="tasks.length" aria-label="历史任务">
      <li v-for="task in tasks" :key="task.id" :class="{ selected: task.id === activeTaskId }">
        <button type="button" class="task-title" :aria-pressed="task.id === activeTaskId"
          :title="task.title" @click="selectTask(task.id)">
          <MessageSquare :size="14" /><span>{{ task.title }}</span>
        </button>
        <button type="button" class="task-delete" :aria-label="'删除任务 ' + task.title"
          :disabled="task.busy || historyLoading" @click="deleteTask(task.id)">
          <Trash2 :size="13" />
        </button>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.studio-history { padding: 15px; flex-shrink: 0; border-bottom: 1px solid var(--st-line); }
.studio-task-rail .studio-history { padding: 0; border: 0; }
.history-heading, .history-heading button, li, .task-title { display: flex; align-items: center; }
.history-heading { justify-content: space-between; gap: 6px; }
.history-heading h2 { font-size: 12px; margin: 0; }
.history-heading button { gap: 4px; padding: 5px; border: 1px solid currentColor; border-radius: 5px; }
button { background: transparent; color: inherit; font-size: 11px; }
p { font-size: 11px; line-height: 1.6; margin: 10px 0 0; }
ul { display: grid; gap: 3px; max-height: 28vh; overflow-y: auto; list-style: none; padding: 0; margin: 10px 0 0; }
.studio-task-rail ul { max-height: 60vh; }
li { min-width: 0; padding: 2px; border-radius: 5px; }
li:hover, li.selected { background: color-mix(in srgb, currentColor 12%, transparent); }
.task-title, .task-delete { border: 0; padding: 6px; }
.task-title { flex: 1; min-width: 0; gap: 6px; text-align: start; }
.task-title svg { flex-shrink: 0; }
.task-title span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.task-delete { display: grid; place-items: center; }
@media (max-width: 800px) {
  .studio-history { width: 100%; }
  .studio-history ul { max-height: 150px; }
}
</style>
