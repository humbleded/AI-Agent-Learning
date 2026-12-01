<script setup lang="ts">
import {isGuest, retrievalMode, useMemory} from '../lib/auth'
</script>
<template>
<div v-if="!isGuest" class="retrieval-options">
  <label>检索方式 <select v-model="retrievalMode"><option value="hybrid">混合检索</option><option value="bm25">关键词 BM25</option></select></label>
  <label><input v-model="useMemory" type="checkbox"> 使用我的长期记忆</label>
</div>
</template>
