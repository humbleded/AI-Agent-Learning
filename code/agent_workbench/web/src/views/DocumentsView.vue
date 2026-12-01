<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ArrowRight, FileText, LibraryBig } from "@lucide/vue";
import { getJson, type DocumentInfo } from "../lib/api";
import { isGuest } from "../lib/auth";
import ReadOnlyNotice from "../components/ReadOnlyNotice.vue";
const sample = ref<{
  file_name: string;
  content: string;
  metadata: Record<string, unknown>;
  fictional: boolean;
} | null>(null);
const docs = ref<DocumentInfo[]>([]);
const fileErrors = ref<{file_name:string;message:string}[]>([]);
const importState = ref<"idle" | "loading" | "success" | "failed">("idle");
const busy = computed(() => importState.value === "loading");
const importStatus = computed(() => ({
  idle: "待导入",
  loading: "正在导入",
  success: `导入成功 · ${docs.value.length} 张资料卡片`,
  failed: "导入失败",
})[importState.value]);
const message = ref("");
const sampleError = ref("");
onMounted(async () => {
  try {
    sample.value = await getJson("/api/rag/sample");
  } catch (e) {
    sampleError.value = (e as Error).message;
  }
});
async function importFile() {
  if (busy.value || isGuest.value) return;
  importState.value = "loading";
  message.value = "";
  docs.value = [];
  fileErrors.value = [];
  try {
    const result = await getJson<{documents:DocumentInfo[];file_errors:{file_name:string;message:string}[]}>("/api/rag/import",{method:"POST"});
    docs.value=result.documents;
    fileErrors.value=result.file_errors;
    if (!docs.value.length) throw new Error("工作流没有返回资料，请检查导入结果后重试。");
    importState.value = "success";
  } catch (e) {
    message.value = (e as Error).message;
    importState.value = "failed";
  }
}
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
        @click="importFile"
        >{{ busy ? "正在导入" : "通过工作流导入" }} <ArrowRight :size="16"
      /></ElButton>
    </section>
    <section v-if="!isGuest" class="panel">
      <div class="panel-heading">
        <h2>工作流返回的资料</h2>
        <span class="counter">{{ importStatus }}</span>
      </div>
      <ElAlert
        v-if="message"
        :title="message"
        type="warning"
        :closable="false"
        show-icon
      />
      <p v-for="f in fileErrors" :key="f.file_name" role="alert">{{f.file_name}} · {{f.message}}</p>
      <div v-if="!docs.length" class="empty-state">
        <LibraryBig :size="38" />
        <h3>{{ importState === "loading" ? "工作流正在读取资料" : importState === "failed" ? "本次没有导入成功" : "等待真实导入结果" }}</h3>
        <p>{{ importState === "loading" ? "收到真实结果后，这里会展示正文与来源。" : importState === "failed" ? "请根据上方错误检查文件或工作流，再点击导入重试。" : "点击“通过工作流导入”，运行当前的文档读取流程。" }}</p>
      </div>
      <article v-for="(doc, index) in docs" :key="index" class="document-card">
        <ElTag size="small">Document {{ index + 1 }}</ElTag>
        <pre>{{ doc.page_content }}</pre>
        <div class="metadata">
          <strong>来源、版本与位置</strong>
          <pre>{{ JSON.stringify(doc.metadata, null, 2) }}</pre>
        </div>
      </article>
    </section>
  </div>
</template>
