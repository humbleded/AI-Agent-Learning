<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { apiFetch } from '../lib/auth'

export interface LibraryMedia {
  id: string
  name: string
  mime: string
  provider: string
  description: string
  url: string
}

const props = defineProps<{ item: LibraryMedia; canAsk: boolean }>()
const questions: Record<string, string> = {
  'ops-gateway-topology.png': '网关监听哪个端口？P95 延迟的告警阈值是多少？',
  'checkout-slo-card.jpg': '结算服务的可用性目标是多少？回滚窗口有多长？',
  'maintenance-notice.wav': '语音通知里说的维护时间和备用端口是什么？',
}
const question = computed(() => `《${props.item.name}》${questions[props.item.name] ?? '记录了哪些关键信息？'}`)
const previewUrl = ref('')
const previewError = ref('')
const controller = new AbortController()

function releasePreview() {
  if (previewUrl.value) URL.revokeObjectURL(previewUrl.value)
  previewUrl.value = ''
}

function previewFailed() {
  releasePreview()
  previewError.value = '暂时无法预览这个文件。'
}

async function loadPreview() {
  previewError.value = ''
  try {
    const response = await apiFetch(props.item.url, { signal: controller.signal })
    if (!response.ok) throw new Error('preview')
    const blob = await response.blob()
    if (!controller.signal.aborted) previewUrl.value = URL.createObjectURL(blob)
  } catch {
    if (!controller.signal.aborted) previewFailed()
  }
}

onMounted(loadPreview)
onBeforeUnmount(() => {
  controller.abort()
  releasePreview()
})
</script>

<template>
  <article class="media-card">
    <h3>{{ item.name }}</h3>
    <small>{{ item.mime }} · 解析引擎 {{ item.provider }}</small>
    <div class="media-preview">
      <template v-if="previewUrl">
        <img v-if="item.mime.startsWith('image/')" :src="previewUrl" :alt="item.name" @error="previewFailed">
        <audio v-else controls preload="auto" :src="previewUrl" :aria-label="item.name" @error="previewFailed" />
      </template>
      <div v-else-if="previewError" role="status">
        <span>{{ previewError }}</span>
        <button type="button" @click="loadPreview">重试预览</button>
      </div>
      <span v-else role="status">正在读取预览…</span>
    </div>
    <p class="media-description">{{ item.description }}</p>
    <RouterLink v-if="canAsk" class="verify-link" :to="{ path: '/knowledge', query: { q: question } }">去知识库提问验证</RouterLink>
    <p v-else class="field-help">暂未确认该样本的可检索正文，可先查看原件与解析结果。</p>
  </article>
</template>

<style scoped>
.media-card h3 { margin: 0 0 .3rem; font-size: 1rem; }
.media-preview { margin: 1rem 0; }
.media-preview img { display: block; width: auto; height: auto; border-radius: .5rem; }
.media-preview audio { width: 100%; }
.media-description { white-space: pre-wrap; line-height: 1.65; }
.verify-link {
  display: inline-block;
  padding: .5rem .8rem;
  border-radius: .4rem;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  font-weight: 600;
}
</style>
