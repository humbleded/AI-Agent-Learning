<script setup lang="ts">
import type { KnowledgeResult } from '../lib/knowledgeSession'
import { rerankNotice } from '../lib/retrievalDebug'
import MemoryReceipt from './MemoryReceipt.vue'
defineProps<{ result: KnowledgeResult }>()
</script>

<template>
  <p v-if="result.rerank_degraded" class="caution">{{ rerankNotice(result.rerank_reason) }}</p>
  <MemoryReceipt :items="result.used_memories" />
  <div v-if="result.citation_check?.claim_count" class="evidence">
    <strong>引用覆盖率 {{ Math.round((result.citation_check.coverage ?? 0) * 100) }}%</strong>
    · {{ result.citation_check.claim_count }} 条陈述中，{{ result.citation_check.unsupported_count }} 条缺少充分支撑
    <p>按原文定位、数值和关键词核对，仍需结合上下文判断。</p>
    <p v-for="warning in result.citation_check.warnings" :key="warning" class="caution">{{ warning }}</p>
  </div>
</template>

<style scoped>
.evidence, .caution { margin: 12px 0; font-size: 13px; line-height: 1.65; }
.evidence p { margin: 4px 0; }
.caution { color: var(--el-color-warning-dark-2, #955713); }
</style>
