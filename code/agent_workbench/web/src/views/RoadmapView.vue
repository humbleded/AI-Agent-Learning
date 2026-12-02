<script setup lang="ts">
import {
  LibraryBig,
  MessagesSquare,
  BrainCircuit,
  Plug,
  FlaskConical,
} from "@lucide/vue";
const items = [
  {
    icon: LibraryBig,
    name: "增量文档解析与入库",
    to: "/documents",
    tech: "Docling · PG",
    text: "解析 Markdown、文本与 PDF，按 7 项指纹跳过未变文档，并按租户入库。单个文件解析失败时保留旧索引，同批其他文件继续处理。",
  },
  {
    icon: MessagesSquare,
    name: "混合检索问答与引用核验",
    to: "/knowledge",
    tech: "BM25 + pgvector",
    text: "融合词面匹配与 pgvector HNSW 向量检索，再对结果重排。检索过程和证据片段实时展示，回答中的 [K1] 等引用可回查原文，依据不足时拒答。",
  },
  {
    icon: BrainCircuit,
    name: "长期记忆与多模态资料",
    to: "/library",
    tech: "Redis · 6 格式媒体",
    text: "四类个人记忆可跨会话使用，支持设置有效期（TTL），按租户和账号隔离。资料进入异步导入队列，6 种图片与音频格式支持安全上传、预览和可插拔解析。",
  },
  {
    icon: Plug,
    name: "持久化审批与只读 MCP",
    to: "/incidents",
    tech: "LangGraph · MCP",
    text: "PostgresSaver 保存工作流进度，interrupt() 暂停等待人工审批，恢复时避免重复执行。通过官方 MCP 接口调用只读工具，可对照单、双角色处理同一问题的结果。",
  },
  {
    icon: FlaskConical,
    name: "固定题集评测与运行观测",
    to: "/observability",
    tech: "Eval · Trace",
    text: "用固定题集对照检索命中、无依据拒答和长期记忆的效果。运行记录可追踪请求各环节的耗时与来源，公开面板展示运行汇总。",
  },
];
</script>
<template>
  <div class="page-intro">
    <div>
      <h1>能力清单与架构</h1>
      <p>五项核心能力均已上线运行。选择一张卡片，即可进入对应功能页。</p>
    </div>
  </div>
  <section class="roadmap-list">
    <RouterLink
      v-for="item in items"
      :key="item.to"
      :to="item.to"
      class="roadmap-item"
    >
      <component :is="item.icon" :size="25" aria-hidden="true" />
      <div>
        <h2>{{ item.name }}</h2>
        <p>{{ item.text }}</p>
      </div>
      <span class="roadmap-task">{{ item.tech }}</span>
      <ElTag type="success" effect="plain">已上线</ElTag>
    </RouterLink>
  </section>
  <div class="quiet-note">
    统一 Vue 3 前端 · FastAPI 后端 · PostgreSQL (pgvector) + Redis · 公开只读访问与多角色租户隔离
  </div>
</template>

<style scoped>
.roadmap-item:is(:hover, :focus-visible) h2 {
  color: var(--wb-accent);
  text-decoration: underline;
  text-underline-offset: 0.2em;
}
</style>
