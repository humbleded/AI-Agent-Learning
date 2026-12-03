<script setup lang="ts">
import { computed, onMounted, ref, watchPostEffect } from "vue";
import { ArrowRight, X } from "@lucide/vue";

const props = defineProps<{ open: boolean; isGuest: boolean }>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement | null>(null);
const mounted = ref(false);

// Render an open guide on the server. Let the browser manage modal focus after mount.
onMounted(() => { mounted.value = true; });
watchPostEffect(() => {
  if (mounted.value && dialog.value && !dialog.value.open) dialog.value.showModal();
});

function dismiss() {
  dialog.value?.close();
  emit("close");
}

const stops = computed(() => [
  {
    title: "带原文出处的知识问答",
    detail: props.isGuest ? "选一道公开问题，打开引用核对原文。" : "在工作室提问，沿回答中的引用回到原文。",
    to: props.isGuest ? "/knowledge" : "/studio",
  },
  {
    title: "验证图片与音频解析",
    detail: props.isGuest ? "对照网关拓扑图和语音通知，核对解析结果。" : "查看样本，或上传自己的图片和音频核对解析结果。",
    to: "/library",
  },
  {
    title: "离线评测与运行观测",
    detail: props.isGuest ? "看固定题集的评测结果与公开请求平均耗时。" : "看固定题集的评测结果，展开请求查看各步耗时。",
    to: "/observability",
  },
  {
    title: "切换三种工作室视角",
    detail: "用指挥台提问、对照原文，或在画布上看执行步骤。",
    to: "/gallery",
  },
]);
</script>

<template>
  <dialog
    v-if="open"
    id="quick-start-guide"
    ref="dialog"
    :open="!mounted || undefined"
    class="quick-guide-overlay"
    role="dialog"
    aria-modal="true"
    aria-labelledby="quick-start-guide-title"
    @cancel.prevent="dismiss"
    @click.self="dismiss"
  >
    <div class="quick-guide-panel">
      <header class="guide-header">
        <h2 id="quick-start-guide-title">快速上手</h2>
        <button type="button" class="guide-close" aria-label="关闭快速上手" @click="dismiss">
          <X :size="20" aria-hidden="true" />
        </button>
      </header>
      <div class="guide-body">
        <section>
          <h3>1 分钟推荐体验路线</h3>
          <ol class="guide-stops">
            <li v-for="(stop, index) in stops" :key="stop.to">
              <RouterLink :to="stop.to" class="guide-stop" @click="dismiss">
                <span class="guide-number" aria-hidden="true">{{ index + 1 }}</span>
                <span><strong>{{ stop.title }}</strong><small>{{ stop.detail }}</small></span>
                <ArrowRight :size="16" aria-hidden="true" />
              </RouterLink>
            </li>
          </ol>
        </section>
        <section>
          <h3>公开访客与登录账号</h3>
          <dl class="guide-access">
            <div><dt>免登录可直接体验</dt><dd>问公开资料、查看图片和音频样本、阅读评测与请求汇总。</dd></div>
            <div><dt>登录后解锁</dt><dd>导入资料、管理个人长期记忆、运行诊断与审批、生成练习、查看自己的请求明细。</dd></div>
          </dl>
          <p class="guide-quota">公开问答共用服务端的 24 小时配额。达到上限时，可以稍后再试，或登录个人账号继续。</p>
        </section>
        <section>
          <h3>易混模块一句话速查</h3>
          <dl class="guide-lookup">
            <div><dt>知识库问答 / 三模式工作室</dt><dd>直接提问并查出处用知识库问答，想用三种布局查看同一次查询就进工作室。</dd></div>
            <div><dt>工程文档 / 资料与记忆</dt><dd>工程文档展示文件怎样解析、入库，资料与记忆用于核对图片和音频、导入文本和管理个人记忆。</dd></div>
            <div><dt>故障诊断 / 知识练习 / 评估与运行观测</dt><dd>排查告警去故障诊断，出题与订正去知识练习，核对固定题集结果和请求耗时去评估与运行观测。</dd></div>
          </dl>
        </section>
      </div>
    </div>
  </dialog>
</template>

<style scoped>
.quick-guide-overlay {
  --wb-guide-muted: var(--wb-muted, #485e54);
  inset: 0;
  width: 100%;
  height: 100%;
  max-width: none;
  max-height: none;
  margin: 0;
  padding: 0;
  border: 0;
  overflow: hidden;
  background: transparent;
  color: var(--wb-text, #263c3a);
}
:global([data-theme="original"] .quick-guide-overlay) {
  --wb-guide-muted: #485e54;
}
.quick-guide-overlay[open] { display: flex; justify-content: flex-end; }
.quick-guide-overlay::backdrop { background: var(--wb-guide-scrim, rgb(10 21 24 / 58%)); }
:global(html:has(.quick-guide-overlay[open])) { overflow: hidden; }
.quick-guide-panel {
  display: flex;
  flex-direction: column;
  width: min(calc(100% - 1rem), 34rem);
  height: 100%;
  background: var(--wb-surface-raised, #fff);
  border-inline-start: 1px solid var(--wb-border, #c7d3cb);
  box-shadow: var(--wb-shadow, -8px 0 32px rgb(20 46 37 / 16%));
}
.guide-header, .guide-body {
  padding-inline: max(clamp(1rem, 4vw, 1.75rem), env(safe-area-inset-left))
    max(clamp(1rem, 4vw, 1.75rem), env(safe-area-inset-right));
}
.guide-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .75rem;
  padding-block: max(.875rem, env(safe-area-inset-top)) .875rem;
  border-bottom: 1px solid var(--wb-border, #c7d3cb);
}
.guide-header h2 { margin: 0; font-size: 1.375rem; }
.guide-close {
  display: grid;
  place-items: center;
  width: 2.75rem;
  height: 2.75rem;
  border: 1px solid var(--wb-border, #c7d3cb);
  border-radius: var(--wb-radius, 10px);
  background: var(--wb-surface-soft, #eef3ed);
  color: var(--wb-text, #263c3a);
  cursor: pointer;
}
.guide-close svg { margin: 0; }
.guide-body {
  min-height: 0;
  overflow: auto;
  overscroll-behavior: contain;
  padding-block: 1.25rem max(1.5rem, env(safe-area-inset-bottom));
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.guide-body section + section { margin-top: 1.5rem; }
.guide-body h3 { font-size: 1rem; margin: 0 0 .75rem; }
.guide-body :is(ol, dl, dd, p) { margin: 0; }
.guide-stops, .guide-access, .guide-lookup { display: grid; gap: .5rem; }
.guide-stops { padding: 0; list-style: none; }
.guide-stop {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: .75rem;
  padding: .75rem;
  border: 1px solid var(--wb-border, #c7d3cb);
  border-radius: var(--wb-radius, 10px);
  color: var(--wb-text, #263c3a);
  background: var(--wb-surface-soft, #eef3ed);
}
.guide-stop:hover, .guide-close:hover { border-color: var(--wb-accent, #126252); }
.guide-stop:focus-visible, .guide-close:focus-visible {
  outline: 2px solid var(--wb-accent, #126252);
  outline-offset: 2px;
}
.guide-number, .guide-stop > svg { color: var(--wb-accent, #126252); }
.guide-number {
  display: grid;
  place-items: center;
  width: 1.75rem;
  height: 1.75rem;
  background: var(--wb-surface-raised, #fff);
  border-radius: 50%;
  font-size: .8125rem;
  font-weight: 700;
}
.guide-stop strong, .guide-body dt { font-size: .875rem; font-weight: 650; }
.guide-stop small, .guide-body dd, .guide-body .guide-quota {
  display: block;
  margin-top: .1875rem;
  color: var(--wb-guide-muted);
  font-size: .8125rem;
}
.guide-access { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.guide-access > div { padding-inline-start: .75rem; border-inline-start: 2px solid var(--wb-accent, #126252); }
.guide-body .guide-quota { margin-top: .75rem; }
.guide-lookup > div + div { padding-top: .5rem; border-top: 1px solid var(--wb-border, #c7d3cb); }
@media (max-width: 420px) {
  .guide-access { grid-template-columns: 1fr; gap: .75rem; }
}
@media (prefers-reduced-motion: no-preference) {
  .quick-guide-overlay[open] .quick-guide-panel { animation: guide-slide-in 180ms ease-out; }
  @keyframes guide-slide-in { from { transform: translateX(100%); } to { transform: translateX(0); } }
}
</style>
