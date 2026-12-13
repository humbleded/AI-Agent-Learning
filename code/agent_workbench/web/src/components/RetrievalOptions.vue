<script setup lang="ts">
import {isGuest, retrievalMode, useMemory} from '../lib/auth'
</script>
<template>
<div v-if="!isGuest" class="retrieval-options">
  <label>检索方式 <select v-model="retrievalMode"><option value="hybrid">混合检索</option><option value="bm25">关键词 BM25</option></select></label>
  <label><input v-model="useMemory" type="checkbox"> 使用我的长期记忆</label>
  <span v-if="useMemory" class="field-help">相关记忆只在本地调整已命中资料的顺序。记忆正文不会发送给模型。</span>
</div>
</template>
