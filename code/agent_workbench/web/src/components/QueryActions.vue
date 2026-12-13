<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Activity, Copy, RotateCcw, Square } from '@lucide/vue'
import { isGuest } from '../lib/auth'
import type { Source } from '../lib/knowledgeSource'
import { formatCitations, traceLocation } from '../lib/queryActions'

const props = defineProps<{
  running: boolean
  cancelled?: boolean
  stopping?: boolean
  disabled?: boolean
  sources: Source[]
  traceId?: string
}>()
defineEmits<{ stop: []; rerun: [] }>()
const trace = computed(() => isGuest.value ? null : traceLocation(props.traceId))
const notice = ref('')
watch(() => [props.traceId, props.sources, props.running], () => { notice.value = '' })
async function copy() {
  const sources = props.sources
  try {
    await navigator.clipboard.writeText(formatCitations(sources))
    if (sources === props.sources) notice.value = `已复制 ${sources.length} 条引用`
  } catch {
    if (sources === props.sources) notice.value = '剪贴板不可用，请展开片段手动复制。'
  }
}
</script>
<template>
  <div class="query-actions" aria-label="本次查询操作">
    <button v-if="running" type="button" :disabled="stopping" @click="$emit('stop')">
      <Square :size="13" />{{ stopping ? '正在停止' : '停止查询' }}
    </button>
    <template v-else>
      <span v-if="cancelled" role="status">查询已停止</span>
      <button type="button" @click="$emit('rerun')" :disabled="disabled" title="使用当前检索设置重新提交上一次问题">
        <RotateCcw :size="14" />重新执行
      </button>
      <button v-if="sources.length" type="button" @click="copy"><Copy :size="14" />复制引用</button>
      <RouterLink v-if="trace" :to="trace"><Activity :size="15" />查看本次 Trace</RouterLink>
      <span v-if="notice" role="status">{{ notice }}</span>
    </template>
  </div>
</template>
<style scoped>
.query-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; font-size:12px; line-height:1.5; }
.query-actions :is(a,button) { display:inline-flex; align-items:center; gap:6px; background:transparent; color:inherit; cursor:pointer;
  font:inherit; padding:6px 10px; border:1px solid color-mix(in srgb, currentColor 24%, transparent); border-radius:8px; }
.query-actions :is(a,button):hover { background:color-mix(in srgb, currentColor 7%, transparent); }
.query-actions button:disabled { opacity:.55; cursor:default; }
</style>
