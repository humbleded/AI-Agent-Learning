<script setup lang="ts">
import { computed, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { retrievalMode, user, useMemory } from '../lib/auth'
import { debugRetrieval, rankingRows, rerankNotice, type RetrievalDebug } from '../lib/retrievalDebug'
import MemoryReceipt from './MemoryReceipt.vue'

const props = defineProps<{ question: string; available: boolean }>()
const result = ref<RetrievalDebug | null>(null)
const rows = computed(() => result.value ? rankingRows(result.value) : [])
const error = ref('')
const running = ref(false)
let pending: AbortController | undefined
function reset() {
  pending?.abort()
  result.value = null
  error.value = ''
  running.value = false
}
watch([user, retrievalMode, useMemory, () => props.question, () => props.available], reset, { flush: 'sync' })
onBeforeUnmount(reset)
onDeactivated(reset)
async function run() {
  if (running.value || !props.available || !props.question.trim()) return
  reset()
  pending = new AbortController()
  const { signal } = pending
  running.value = true
  try {
    const data = await debugRetrieval(props.question, signal)
    if (!signal.aborted) result.value = data
  } catch (cause) {
    if (!signal.aborted) error.value = (cause as Error).message
  } finally {
    if (!signal.aborted) running.value = false
  }
}
</script>

<template>
  <details class="panel debugger">
    <summary>检索调试</summary>
    <p class="field-help">在上方输入问题并选择检索方式。调试直接使用这个搜索词，沿用记忆选项，不生成回答。问答时模型可能另选搜索词。</p>
    <ElButton :loading="running" :disabled="!question.trim() || !available" @click="run">运行检索调试</ElButton>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="result">
      <p v-if="result.rerank_degraded" role="status">{{ rerankNotice(result.rerank_reason) }}</p>
      <MemoryReceipt :items="result.used_memories" />
      <p v-if="!rows.length" role="status">本次检索没有命中已授权片段。</p>
      <template v-else>
        <p v-if="result.mode === 'hybrid'" class="field-help">
          RRF 用关键词和向量两条路径的名次合并排序。按融合次序列出，数字为排名，下方为各阶段得分。横线表示未入选。
        </p>
        <p v-else class="field-help">本次只运行 BM25 关键词检索，未执行向量、融合和重排。</p>
        <div class="scroll">
          <table>
            <thead>
              <tr><th>片段</th><th>关键词</th>
                <template v-if="result.mode === 'hybrid'">
                  <th>向量</th><th>RRF · 重排前</th><th>{{ result.rerank_degraded ? '降级后' : '重排后' }}</th>
                </template>
                <th>最终</th></tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.passage.chunk_id">
                <td>
                  <details><summary>{{ row.passage.title }} · {{ row.passage.chunk_id.slice(0, 6) }}</summary>
                    <p v-if="row.keyword?.matched_terms?.length">命中词项 · {{ row.keyword.matched_terms.join('、') }}</p>
                    <p>{{ row.passage.excerpt }}</p>
                  </details>
                </td>
                <td>{{ row.keyword?.rank ?? '—' }}<small>{{ row.keyword?.score?.toFixed(4) }}</small></td>
                <template v-if="result.mode === 'hybrid'">
                  <td>{{ row.vector?.rank ?? '—' }}<small>{{ row.vector?.score?.toFixed(4) }}</small></td>
                  <td>{{ row.fusion?.rank ?? '—' }}<small>{{ row.fusion?.score?.toFixed(5) }}</small></td>
                  <td>{{ row.reranked?.rank ?? '—' }}</td>
                </template>
                <td><strong>{{ row.citation ?? '—' }}</strong></td>
              </tr>
            </tbody>
          </table>
        </div>
        <h3>最终模型上下文预览 · {{ result.sources.length }} 个片段</h3>
        <details v-for="card in result.sources" :key="card.chunk_id" class="context">
          <summary>[{{ card.citation_id }}] {{ card.title }}
            <strong v-if="result.title_leads.includes(card.chunk_id)"> · 标题精确匹配优先</strong>
          </summary>
          <p>{{ card.relative_path }}</p><p>{{ card.excerpt }}</p>
        </details>
      </template>
    </template>
  </details>
</template>

<style scoped>
.debugger { padding: 20px; min-width: 0; font-size: 14px; line-height: 1.7; }
summary { cursor: pointer; overflow-wrap: anywhere; }
.debugger > summary, h3 { font-size: 16px; font-weight: 600; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 13px; font-variant-numeric: tabular-nums; }
th, td { padding: 9px; border-bottom: 1px solid var(--el-border-color-lighter); text-align: center; white-space: nowrap; }
th:first-child, td:first-child { min-width: 140px; white-space: normal; text-align: left; }
small { display: block; color: var(--el-text-color-regular); }
strong { color: var(--el-color-primary); }
.context { margin: 8px 0; }
details p { white-space: pre-wrap; overflow-wrap: anywhere; }
[role=alert], [role=status] { color: var(--el-color-warning-dark-2, #955713); }
</style>
