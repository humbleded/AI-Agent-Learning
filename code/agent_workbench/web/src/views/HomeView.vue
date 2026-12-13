<script setup lang="ts">
import { ref, onMounted } from "vue";
import {
  ArrowRight,
  LibraryBig,
  Activity,
  Braces,
  Workflow,
  Monitor,
  Search,
  PanelsTopLeft,
  Images,
  ChartNoAxesCombined,
} from "@lucide/vue";
import { getJson, type Health } from "../lib/api";
import { isGuest } from "../lib/auth";
import { availableModes, answerMethod } from "../lib/knowledgeDisplay";
import type { KnowledgeStatus } from "../lib/knowledgeSession";
import { useQuickGuide } from "../lib/quickGuide";
import GuestReplays from "../components/GuestReplays.vue";
import { publicExamples, sampleNotice } from "../lib/publicQuestions";
const { isOpen, openGuide } = useQuickGuide();
const health = ref<Health | null>(null);
const knowledge = ref<KnowledgeStatus | null>(null);
onMounted(async () => {
  try {
    health.value = await getJson<Health>("/api/health");
  } catch {
    /* The shell displays connectivity. */
  }
});
onMounted(async () => {
  try {
    knowledge.value = await getJson("/api/knowledge/status");
  } catch {
    /* Connection remains explicit on the knowledge page. */
  }
});
</script>
<template>
  <div class="page-intro">
    <div>
      <span class="eyebrow">BUILD · RUN · UNDERSTAND</span>
      <h1>让学到的能力，真正运行起来。</h1>
      <p>你的 Agent 项目在这里汇合。从输入资料，到看到每一步处理和最终结果。</p>
    </div>
    <span class="subtle-pill">{{ isGuest ? '公开只读工作台' : '学习工作台' }}</span>
  </div>
  <section class="hero-panel">
    <div class="hero-copy">
      <span class="hero-tag"
        ><i></i>
        {{
          knowledge?.available ? (isGuest ? "公开资料已连接" : "你的知识库，已经连接") : "知识库连接待确认"
        }}</span
      >
      <h2>把积累的知识，<br />变成此刻的答案。</h2>
      <p>
        {{ isGuest ? "从公开样本开始提问，查看检索过程，并回到原文核对依据。" : "从自己的资料开始提问，查看检索过程，并回到原文核对依据。" }}
      </p>
      <div class="hero-actions">
        <RouterLink :to="isGuest ? '/knowledge' : '/studio'" class="primary-link">
          {{ isGuest ? "公开知识问答" : "问问我的知识库" }} <ArrowRight :size="17" />
        </RouterLink>
        <button type="button" class="hero-guide" aria-haspopup="dialog" :aria-expanded="isOpen" @click="openGuide">
          30 秒上手指南
        </button>
      </div>
    </div>
    <div class="hero-flow">
      <div class="flow-label">你能看见的完整链路</div>
      <div class="flow-tile">
        <Monitor /><span
          ><strong>提出你的问题</strong
          ><small>{{ isGuest ? "查找公开样本" : "查找已授权资料" }}</small></span
        ><span class="flow-index">01</span>
      </div>
      <div class="flow-connector"></div>
      <div class="flow-tile">
        <Workflow /><span
          ><strong>检索相关片段</strong
          ><small>{{ availableModes(knowledge) }}</small></span
        ><span class="flow-index">02</span>
      </div>
      <div class="flow-connector"></div>
      <div class="flow-tile">
        <Braces /><span
          ><strong>查看回答，核对原文</strong
          ><small>{{ answerMethod(knowledge?.answer_provider) }}</small></span
        ><span class="flow-index">03</span>
      </div>
    </div>
  </section>
  <section v-if="isGuest" class="panel control-panel public-questions">
    <h2>从公开样本提问</h2>
    <p class="field-help">点击示例只填入问题，提交后才使用访客共享的 24 小时 10 次问答额度。</p>
    <div class="knowledge-examples">
      <template v-for="item in publicExamples(knowledge)" :key="item.file">
        <button v-if="item.disabled" disabled>{{ item.label }}</button>
        <RouterLink v-else :to="{ path: '/knowledge', query: { q: item.question } }">
          {{ item.label }} <ArrowRight :size="14" />
        </RouterLink>
      </template>
    </div>
    <p v-if="sampleNotice(knowledge)" class="field-help" role="status">{{ sampleNotice(knowledge) }}</p>
  </section>
  <GuestReplays v-if="isGuest" />
  <div class="section-heading">
    <h2>{{ isGuest ? '工作台项目' : '我的项目' }}</h2>
    <span>一个入口，持续接入新的能力</span>
  </div>
  <div class="project-grid">
    <RouterLink :to="isGuest ? '/knowledge' : '/studio'" class="project-card">
      <div class="project-card-top">
        <span class="project-icon teal"><Search :size="25" /></span
        ><ElTag effect="plain">{{
          knowledge?.available
            ? (isGuest ? `${knowledge.stored_document_count} 份公开资料` : `${knowledge.stored_document_count} 份已入库资料`)
            : "连接状态待确认"
        }}</ElTag>
      </div>
      <h3>{{ isGuest ? '公开知识库' : '我的知识库' }}</h3>
      <p>查找相关资料，查看实际搜索词、答案和原文出处。</p>
      <div class="project-bottom">
        <span>{{ availableModes(knowledge) }} · {{ answerMethod(knowledge?.answer_provider) }}</span><ArrowRight :size="19" />
      </div>
    </RouterLink>
    <RouterLink to="/documents" class="project-card"
      ><div class="project-card-top">
        <span class="project-icon amber"><LibraryBig :size="25" /></span
        ><ElTag type="warning" effect="plain">{{
          health?.modules.find((m) => m.id === "rag")?.status === "ready_to_run"
            ? "可以运行"
            : "服务待连接"
        }}</ElTag>
      </div>
      <h3>工程文档助手</h3>
      <p>工程管线使用 Docling 增量解析 Markdown 与 PDF，单文件异常隔离并写入索引。云端导入使用轻量解析器。</p>
      <div class="project-bottom">
        <span>Docling · 增量解析入库</span><ArrowRight :size="19" /></div></RouterLink
    ><RouterLink to="/incidents" class="project-card"
      ><div class="project-card-top">
        <span class="project-icon teal"><Activity :size="25" /></span
        ><ElTag type="success" effect="plain">{{
          health?.modules.find((m) => m.id === "incidents")?.status ===
          "available"
            ? "核心已接入"
            : "等待后端"
        }}</ElTag>
      </div>
      <h3>故障诊断与变更评审</h3>
      <p>把告警与日志交给工作流，查看诊断步骤、停止原因和结论。</p>
      <div class="project-bottom">
        <span>LangGraph 持久化审批 · MCP</span><ArrowRight :size="19" /></div
    ></RouterLink>
    <RouterLink to="/gallery" class="project-card">
      <div class="project-card-top">
        <span class="project-icon amber"><PanelsTopLeft :size="25" /></span
        ><ElTag type="info" effect="plain">3 种工作方式</ElTag>
      </div>
      <h3>三种工作模式</h3>
      <p>任务指挥台、知识研究工作室、可视流程画布全部已启用，按当前需要随时切换。</p>
      <div class="project-bottom">
        <span>全部已启用 · 共享当前查询</span><ArrowRight :size="19" />
      </div>
    </RouterLink>
    <RouterLink to="/library" class="project-card">
      <div class="project-card-top">
        <span class="project-icon teal"><Images :size="25" /></span>
        <ElTag effect="plain">{{ isGuest ? '公开样本' : '个人资料' }}</ElTag>
      </div>
      <h3>资料与记忆</h3>
      <p>{{ isGuest ? '查看网关拓扑图、播放运维语音，对照原件核对解析结果。登录后可管理个人长期记忆。' : '上传图片或音频，核对解析结果，并管理问答时可以使用的个人长期记忆。' }}</p>
      <div class="project-bottom">
        <span>{{ isGuest ? '查看图片与音频样本' : '打开资料与长期记忆' }}</span><ArrowRight :size="19" />
      </div>
    </RouterLink>
    <RouterLink to="/observability" class="project-card">
      <div class="project-card-top">
        <span class="project-icon amber"><ChartNoAxesCombined :size="25" /></span>
        <ElTag type="info" effect="plain">固定题集</ElTag>
      </div>
      <h3>评估与运行观测</h3>
      <p>{{ isGuest ? '查看固定题集的离线评测结果和公开请求的平均耗时。登录后可查看有权限的请求追踪明细。' : '查看固定题集的离线评测结果，展开单次请求，核对各步骤耗时、命中来源和错误。' }}</p>
      <div class="project-bottom">
        <span>{{ isGuest ? '查看公开请求统计' : '查看请求追踪明细' }}</span><ArrowRight :size="19" />
      </div>
    </RouterLink>
  </div>
</template>

<style>
.public-questions { margin-top: 1.25rem; }
.public-questions a { display: inline-flex; align-items: center; gap: .5rem; background: var(--el-color-primary-light-9); color: var(--el-color-primary-dark-2); padding: .55rem .8rem; border-radius: .5rem; font-size: .86rem; }
.public-questions button:disabled { cursor: not-allowed; }
.public-questions p:last-child { margin: .75rem 0 0; }
</style>
