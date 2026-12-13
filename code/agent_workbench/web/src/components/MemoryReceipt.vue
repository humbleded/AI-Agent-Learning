<script setup lang="ts">
import type { KnowledgeResult } from '../lib/knowledgeSession'

defineProps<{ items?: KnowledgeResult['used_memories'] }>()
const types = { preference: '偏好', semantic: '知识', episodic: '经历', procedural: '操作步骤' }
</script>

<template>
  <section v-if="items" class="memory-receipt" aria-label="本次使用的长期记忆">
    <template v-if="items.length">
      <strong>本地排序参考了 {{ items.length }} 条记忆</strong>
      <p v-for="item in items" :key="item.id">
        <RouterLink :to="{ path: '/library', hash: '#memory-' + item.id }" class="account-link">
          {{ types[item.kind] }} · {{ item.id.slice(0, 8) }}
        </RouterLink>
        {{ item.reason }}
      </p>
    </template>
    <p v-else>本次没有使用长期记忆。</p>
  </section>
</template>

<style scoped>
.memory-receipt { margin: .75rem 0; font-size: 13px; line-height: 1.65; overflow-wrap: anywhere; }
.memory-receipt p { margin: .2rem 0; }
.memory-receipt a { margin-right: .4rem; }
</style>
