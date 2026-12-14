<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Files, RefreshCw, Upload } from "@lucide/vue";
import { sizeLabel, syncLabels, useDocumentCatalog, type CatalogDocument } from "../lib/documentCatalog";

const props = defineProps<{ importingSamples: boolean }>();
const { catalog, batch, syncStatus, busy, notice, actionError, refreshError, refresh, uploadVersions, upload, update, sync, dispose } = useDocumentCatalog();
const selected = ref<File[]>([]);
let versions: string[] = [];
const picker = ref<HTMLInputElement>();
const keyword = ref("");
const page = ref(1);
const perPage = 8;
const origins: Record<string, string> = {
  file: "上传文件", import: "导入文档", upload: "导入文本", sample: "内置样本", vault: "同步笔记", media: "媒体说明", public: "公开样本",
};
const filtered = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  return (catalog.value?.items ?? []).filter(row =>
    [row.title, row.relative_path, row.file_type, origins[row.origin]].join(" ").toLowerCase().includes(query));
});
const pages = computed(() => Math.max(1, Math.ceil(filtered.value.length / perPage)));
const rows = computed(() => filtered.value.slice((page.value - 1) * perPage, page.value * perPage));
watch(keyword, () => { page.value = 1; });
watch(pages, value => { page.value = Math.min(page.value, value); });
watch(() => props.importingSamples, importing => { if (!importing) void refresh(); });
onMounted(() => refresh());
onBeforeUnmount(dispose);

function selectFiles() {
  selected.value = Array.from(picker.value?.files ?? []);
  // A sync or manual refresh after selection must not authorize a newer replacement.
  versions = uploadVersions(selected.value);
}

async function submit() {
  await upload(selected.value, versions);
  if (batch.value && picker.value) {
    picker.value.value = "";
    selected.value = [];
  }
}

function remove(row: CatalogDocument) {
  const extra = row.origin === "vault" ? "原笔记会保留，下次同步可能重新导入。" : "";
  if (window.confirm("从当前租户的知识库删除《" + row.title + "》及其全部片段？" + extra))
    void update(row, "delete");
}
</script>

<template>
  <section class="panel catalog" aria-label="文档管理中心">
    <div class="panel-heading">
      <h2><Files :size="18" />文档管理中心</h2>
      <ElButton text :disabled="busy" @click="refresh()"><RefreshCw :size="15" />刷新目录</ElButton>
    </div>
    <div class="actions">
      <form @submit.prevent="submit">
        <label for="doc-picker">上传到当前租户</label>
        <p>MD、TXT 请用 UTF-8 编码。PDF 最多 200 页，需含可复制文本。单份文件最多 4 MiB，提取正文最多 1 MiB，每批最多 8 份、共 8 MiB。</p>
        <input ref="picker" id="doc-picker" type="file" multiple accept=".md,.txt,.pdf" :disabled="busy"
               @change="selectFiles" />
        <ElButton type="primary" native-type="submit" :disabled="busy || !selected.length">
          <Upload :size="15" />{{ selected.length ? '上传 ' + selected.length + ' 份文件' : '上传文件' }}
        </ElButton>
        <p>同名上传会更新选取文件时的版本。若版本已变化，请核对目录后重新选择文件。仅保存提取的正文和索引，生成向量时可能将正文发送给已配置的服务。</p>
      </form>
      <div v-if="syncStatus && syncStatus.status !== 'disabled'" class="sync">
        <strong>笔记目录同步</strong>
        <p role="status">{{ syncLabels[syncStatus.status] }}</p>
        <p>最近成功同步 · {{ syncStatus.last_success_at ? new Date(syncStatus.last_success_at * 1000).toLocaleString() : '暂无记录' }}</p>
        <p v-if="syncStatus.stats.candidate_count != null">
          上次扫描 {{ syncStatus.stats.candidate_count }} 份候选笔记，读取失败 {{ syncStatus.stats.read_failed_count ?? 0 }} 份，索引失败 {{ syncStatus.stats.index_failed_count ?? 0 }} 份。
        </p>
        <ElButton :loading="syncStatus.status === 'running'" :disabled="busy || syncStatus.status === 'running'" @click="sync">
          {{ syncStatus.status === 'running' ? '同步中' : '同步笔记' }}
        </ElButton>
        <p>问答只检索已有索引。修改笔记后请重新同步。</p>
      </div>
    </div>
    <ElAlert v-if="refreshError" :title="'目录或同步状态可能过期。' + refreshError" type="warning" :closable="false" />
    <ElAlert v-if="actionError" :title="actionError" type="error" :closable="false" />
    <p v-if="busy || notice" role="status">{{ busy ? '正在处理，请稍候…' : notice }}</p>
    <div v-if="batch" class="outcome" role="status">
      <strong>上次上传 · 成功 {{ batch.items.length }} 份，失败 {{ batch.file_errors.length }} 份</strong>
      <p v-for="item in batch.items" :key="item.file_name">{{ item.file_name }} · 已保存 {{ item.chunk_count }} 个片段</p>
      <p v-for="(item, i) in batch.file_errors" :key="i" class="failure">
        {{ item.file_name }} · {{ item.message }}{{ item.previous_retained ? ' 已保留旧版。' : '' }}
      </p>
    </div>
    <template v-if="catalog">
      <div class="summary">
        <strong>{{ catalog.document_count }} 份可见资料 · 正文 {{ sizeLabel(catalog.size_bytes) }} · {{ catalog.chunk_count }} 个片段</strong>
        <input v-model="keyword" type="search" aria-label="筛选文档" placeholder="按标题、类型或来源筛选" />
      </div>
      <div class="scroll" v-if="rows.length">
        <table>
          <thead><tr><th>文档与来源</th><th>类型与版本</th><th>片段</th><th>正文占用</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="doc in rows" :key="doc.source_id">
              <td><strong>{{ doc.title }}</strong><small>{{ origins[doc.origin] ?? doc.origin }} · {{ doc.relative_path }}</small></td>
              <td>{{ doc.file_type.toUpperCase() }}<small :title="doc.version">{{ doc.version.slice(0, 10) }}</small></td>
              <td>{{ doc.chunk_count }}</td>
              <td>{{ sizeLabel(doc.size_bytes) }}<small v-if="doc.file_bytes != null">上传 {{ sizeLabel(doc.file_bytes) }}</small></td>
              <td>
                <ElButton text size="small" :disabled="busy" :aria-label="'重新索引 ' + doc.title" @click="update(doc, 'reindex')">重新索引</ElButton>
                <ElButton v-if="doc.can_delete" text type="danger" size="small" :disabled="busy" :aria-label="'删除 ' + doc.title" @click="remove(doc)">删除</ElButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else>{{ keyword ? '没有匹配的资料。' : '目录为空。上传文件或导入下方样本后即可提问。' }}</p>
      <div v-if="pages > 1" class="pager">
        <ElButton size="small" :disabled="page === 1" @click="page--">上一页</ElButton>
        <span>{{ page }} / {{ pages }}</span>
        <ElButton size="small" :disabled="page === pages" @click="page++">下一页</ElButton>
      </div>
      <p>容量按 UTF-8 正文统计，不含向量和数据库开销。租户最多保存 {{ catalog.chunk_limit }} 个片段，含暂不可见的快照。重新索引会用已保存的正文重建片段与向量。</p>
    </template>
  </section>
</template>

<style scoped>
.catalog { margin: 20px 0; min-width: 0; font-size: 14px; overflow-wrap: anywhere; }
.actions, .summary, .pager { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; }
.actions { align-items: stretch; margin-bottom: 14px; }
.actions > *, .outcome { flex: 1 1 300px; min-width: 0; padding: 16px; background: var(--wb-surface-soft); border-radius: 10px; }
label { display: block; font-weight: 600; }
p, small { color: var(--wb-muted); font-size: 13px; line-height: 1.65; margin: 8px 0 0; }
small { display: block; margin: 2px 0 0; font-size: 12px; }
.failure { color: var(--wb-danger, #a93838); }
input[type="file"] { display: block; width: 100%; margin: 14px 0; }
.sync .el-button { margin-top: 14px; }
.summary { margin: 18px 0 8px; justify-content: space-between; }
.summary input { max-width: 100%; padding: 8px; border: 1px solid var(--wb-border); border-radius: 6px; background: var(--wb-input); color: var(--wb-text); }
.scroll { max-width: 100%; overflow-x: auto; }
table { min-width: 620px; width: 100%; border-collapse: collapse; text-align: left; font-size: 13px; }
th, td { padding: 10px 6px; border-bottom: 1px solid var(--wb-border); }
th { color: var(--wb-muted); font-weight: 500; }
td:first-child { max-width: 240px; }
td:last-child { white-space: nowrap; }
.pager { justify-content: end; margin: 14px 0; }
</style>
