<script setup lang="ts">
import { computed } from 'vue'
import type { Comparison } from '../lib/incidentTasks'

const props = defineProps<{ data: Comparison, busy: boolean, selected?: string }>()
defineEmits<{ open: [id: string] }>()
const modes = ['single', 'multi'] as const
const verified = computed(() => !!props.data.evidence_hash && modes.every(mode => {
  const arm = props.data[mode]
  return arm?.evidence_hash === props.data.evidence_hash &&
    arm?.evidence_snapshot_id === props.data.evidence_snapshot_id
}))
</script>

<template>
  <section aria-label="同快照对照" class="pair">
    <h3>同快照对照 · {{ data.provider === 'local' ? '离线规则' : '在线模型' }}</h3>
    <p class="field-help">{{ verified ? '两次输入的快照编号和指纹一致。' : '暂未取得两份可核对的输入，无法判断可比性。' }}</p>
    <details>
      <summary>对照编号与输入证据指纹</summary>
      <p>对照编号 <code>{{ data.comparison_id }}</code></p>
      <p>快照编号 <code>{{ data.evidence_snapshot_id }}</code></p>
      <p>SHA-256 <code>{{ data.evidence_hash ?? '无可用证据' }}</code></p>
    </details>
    <p v-if="data.shared">共享取证 · 工具调用 {{ data.shared.tool_calls }} 次 · {{ data.shared.elapsed_ms }} ms</p>
    <div class="arms">
      <article v-for="mode in modes" :key="mode" :class="{ active: data[mode]?.run_id === selected }">
        <h4>{{ mode === 'single' ? '单角色' : '双角色' }}</h4>
        <template v-if="data[mode]">
          <code>{{ data[mode].run_id }}</code>
          <dl>
            <dt>关键事实覆盖率</dt>
            <dd v-if="data[mode].key_fact_coverage !== null">
              {{ (data[mode].key_fact_coverage * 100).toFixed(1) }}% ({{ data[mode].facts_matched }}/{{ data[mode].facts_total }})
            </dd>
            <dd v-else>未知</dd>
            <dt>分析耗时</dt><dd>{{ data[mode].elapsed_ms }} ms</dd>
            <dt>额外工具调用</dt><dd>{{ data[mode].tool_calls }} 次</dd>
            <dt>模型调用</dt><dd>{{ data[mode].model_calls }} 次</dd>
            <dt>模型 Token</dt><dd>{{ data[mode].tokens ?? '未知' }}</dd>
            <dt>角色交接</dt><dd>{{ data[mode].handoffs }} 次</dd>
          </dl>
          <ElButton link type="primary" :disabled="busy" @click="$emit('open', data[mode].run_id)">查看诊断记录</ElButton>
        </template>
        <p v-else>尚无分析结果</p>
      </article>
    </div>
    <p class="field-help">分析耗时不含共享取证和人工等待。覆盖率按原始建议中事件次数、健康状态、超时和连接池数值的字面匹配计算，未生成建议时为未知。</p>
  </section>
</template>

<style scoped>
.pair { margin-block: 1rem; font-size: .9rem; overflow-wrap: anywhere }
.arms { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr)); gap: .65rem }
article { padding: .8rem; border: 1px solid var(--el-border-color); border-radius: 8px }
.active { border-color: var(--el-color-primary) }
h4 { margin: 0 0 .5rem }
dl { display: grid; grid-template-columns: auto 1fr; gap: .45rem }
dd { text-align: right; margin: 0; font-variant-numeric: tabular-nums }
summary { cursor: pointer }
code { font-size: .8rem }
</style>
