<script setup lang="ts">
import { onMounted, ref } from "vue";
import { ArrowRight, FileText, LibraryBig } from "@lucide/vue";
import { getJson } from "../lib/api";
import { isGuest } from "../lib/auth";
import { useDocumentImport } from "../lib/documentImport";
import ReadOnlyNotice from "../components/ReadOnlyNotice.vue";
import DocumentCatalog from "../components/DocumentCatalog.vue";
const sample = ref<{
  file_name: string;
  content: string;
  metadata: Record<string, unknown>;
  fictional: boolean;
} | null>(null);
const { docs, fileErrors, message, busy, importState, importStatus, importAll, retryFailed } = useDocumentImport();
const sampleError = ref("");
onMounted(async () => {
  try {
    sample.value = await getJson("/api/rag/sample");
  } catch (e) {
    sampleError.value = (e as Error).message;
  }
});
</script>
<template>
  <div class="page-intro">
    <div>
      <span class="eyebrow">ENGINEERING DOCUMENTS</span>
      <h1>从文件，走向有依据的回答。</h1>
      <p>解析 Markdown、文本与 PDF，按当前租户保存目录卡、片段和向量。</p>
    </div>
    <span class="subtle-pill" role="status">{{ isGuest ? '公开样本' : importStatus }}</span>
  </div>
  <div class="learning-callout">
    <LibraryBig :size="22" />
    <div>
      <strong>查看当前工作流实际读到了什么。</strong>
      <p>
        成功保存的片段会进入知识问答。解析失败的文件会单独列出，同批其他文件可以继续导入。
      </p>
    </div>
  </div>
  <ReadOnlyNotice v-if="isGuest" detail="可以阅读内置工程文档。登录账号后可导入资料，并查看导入结果。" />
  <DocumentCatalog v-else :importing-samples="busy" />
  <div class="document-flow">
    <span>样本文件</span><ArrowRight :size="16" /><span>提取原文</span
    ><ArrowRight :size="16" /><span>切片与索引</span
    ><ArrowRight :size="16" /><span>资料卡片</span>
  </div>
  <div class="document-grid">
    <section class="panel">
      <div class="panel-heading">
        <h2><FileText :size="18" /> {{ sample?.file_name ?? "教学资料" }}</h2>
        <ElTag size="small" type="info">解析预览</ElTag>
      </div>
      <p class="field-help">
        预览内置样本的 Markdown 原文。
      </p>
      <ElAlert v-if="sampleError" :title="sampleError" type="warning" :closable="false" show-icon />
      <pre class="document-source">{{
        sample?.content ?? (sampleError ? "样本预览暂不可用。" : "正在解析样本…")
      }}</pre>
      <ElButton v-if="!isGuest"
        type="primary"
        size="large"
        :loading="busy"
        :disabled="busy"
        @click="importAll"
        >{{ busy ? "正在导入" : "通过工作流导入" }} <ArrowRight :size="16"
      /></ElButton>
    </section>
    <section v-if="!isGuest" class="panel">
      <div class="panel-heading">
        <h2>导入结果</h2>
        <ElTag :type="importState === 'success' ? 'success' : importState === 'failed' ? 'danger' : importState === 'partial' ? 'warning' : 'info'">
          {{ importStatus }}
        </ElTag>
      </div>
      <ElAlert
        v-if="message"
        :title="message"
        type="warning"
        :closable="false"
        show-icon
      />
      <p v-if="message && fileErrors.length" class="field-help">重试结果待确认，下面保留上次收到的文件结果。</p>
      <section v-if="fileErrors.length" class="import-errors" aria-label="导入失败的文件">
        <article v-for="file in fileErrors" :key="file.file_name">
          <div>
            <strong>{{ file.file_name }}</strong>
            <p>{{ file.message }}（{{ file.code }}）</p>
            <p v-if="file.previous_retained">已保留旧版，仍可检索原有内容。</p>
            <p v-else-if="file.previous_retained === false">未入库，没有可保留的旧版。</p>
          </div>
          <ElButton :disabled="busy" :aria-label="`重试 ${file.file_name}`" @click="retryFailed(file.file_name)">重试</ElButton>
        </article>
        <ElButton v-if="fileErrors.length > 1" type="primary" plain :disabled="busy" @click="retryFailed()">重试全部失败文件</ElButton>
      </section>
      <div v-if="!docs.length && !fileErrors.length" class="empty-state">
        <LibraryBig :size="38" />
        <h3>{{ busy ? "工作流正在读取资料" : message ? "暂时无法确认保存结果" : "等待导入" }}</h3>
        <ElButton v-if="message" @click="importAll">重试导入</ElButton>
        <p v-else>{{ busy ? "完成后，这里会展示正文与来源。" : "点击“通过工作流导入”，读取样本文件。" }}</p>
      </div>
      <article v-for="(doc, index) in docs" :key="index" class="document-card">
        <ElTag size="small">{{ doc.metadata.source }} · 片段 {{ Number(doc.metadata.chunk_index) + 1 }}</ElTag>
        <pre>{{ doc.page_content }}</pre>
        <div class="metadata">
          <strong>来源、版本与位置</strong>
          <pre>{{ JSON.stringify(doc.metadata, null, 2) }}</pre>
        </div>
      </article>
    </section>
  </div>
</template>
<style scoped>
.import-errors {
  display: grid;
  gap: 12px;
  margin: 16px 0;
}
.import-errors article {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px;
  border: 1px solid var(--el-color-warning-light-5);
  border-radius: 8px;
  font-size: 13px;
  overflow-wrap: anywhere;
}
.import-errors p {
  margin: 6px 0 0;
  line-height: 1.6;
}
</style>
