<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import {
  Boxes,
  LayoutDashboard,
  LibraryBig,
  Activity,
  ArrowUpRight,
  Palette,
  Search,
  PanelsTopLeft,
  ListChecks,
} from "@lucide/vue";
import { isGuest, sessionError, user, signOut } from './lib/auth';
import { getJson, type Health } from "./lib/api";
import { useQuickGuide } from "./lib/quickGuide";
import QuickStartDrawer from "./components/QuickStartDrawer.vue";
const route = useRoute();
const { isOpen, openGuide, closeGuide } = useQuickGuide();
const health = ref<Health | null>(null);
const failure = ref("");
const refreshing = ref(false);
const navGroups = [
  { title: "总览与问答", items: [
    { path: "/", title: "工作台概览", icon: LayoutDashboard },
    { path: "/knowledge", title: "知识库问答", icon: Search },
    { path: "/studio", title: "三模式工作室", icon: PanelsTopLeft },
  ] },
  { title: "Agent 实践", items: [
    { path: "/incidents", title: "故障诊断", icon: Activity },
    { path: "/documents", title: "工程文档", icon: LibraryBig },
    { path: "/practice", title: "知识练习", icon: ListChecks },
  ] },
  { title: "资料与观测", items: [
    { path: "/library", title: "资料与记忆", icon: LibraryBig },
    { path: "/observability", title: "评估与运行观测", icon: Activity },
  ] },
  { title: "界面与模式", items: [
    { path: "/gallery", title: "工作模式", icon: PanelsTopLeft },
    { path: "/themes", title: "配色设置", icon: Palette },
  ] },
];
const sections = navGroups.flatMap(group => group.items);
const title = computed(
  () => sections.find((s) => s.path === route.path)?.title ?? "工作台",
);
async function refresh() {
  refreshing.value = true;
  try {
    health.value = await getJson<Health>("/api/health");
    failure.value = "";
  } catch {
    health.value = null;
    failure.value = "暂时无法连接工作台服务，请稍后刷新连接。";
  } finally {
    refreshing.value = false;
  }
}
onMounted(refresh);
function retrySession() {
  window.location.reload();
}
</script>
<template>
  <RouterView v-if="route.path === '/login'" />
  <main v-else-if="sessionError" class="login-page">
    <section class="panel control-panel">
      <h1>暂时无法进入工作台</h1>
      <p role="status">{{ sessionError }}</p>
      <button @click="retrySession">重新连接</button>
      <RouterLink to="/login">登录账号</RouterLink>
    </section>
  </main>
  <RouterView v-else-if="route.path === '/studio'" />
  <div v-else class="workbench">
    <aside class="sidebar">
      <RouterLink to="/" class="brand"
        ><span class="brand-icon"><Boxes :size="23" /></span
        ><span
          >三玖 · Agent<span class="brand-sub">学习工作台</span></span
        ></RouterLink
      >
      <div class="workspace-label">{{ isGuest ? '公开项目空间' : '我的项目空间' }}</div>
      <nav aria-label="工作台导航">
        <div v-for="group in navGroups" :key="group.title" class="nav-group" role="group" :aria-label="group.title">
          <h2 class="nav-group-title">{{ group.title }}</h2>
          <RouterLink
            v-for="item in group.items"
            :key="item.path"
            :to="item.path"
            class="nav-link"
            :class="{ active: route.path === item.path }"
          >
            <component :is="item.icon" :size="19" aria-hidden="true" />
            <span>{{ item.title }}</span>
            <span v-if="route.path === item.path" class="nav-dot"></span>
          </RouterLink>
        </div>
      </nav>
      <div class="sidebar-note">
        <span class="eyebrow">全链路 Agent 工程栈</span>
        <p>RAG · 审批 · MCP · 观测<br />Vue 3 · FastAPI · PG · Redis</p>
        <span>LangChain + LangGraph</span>
      </div>
      <div class="profile">
        <div class="avatar">玖</div>
        <div v-if="isGuest"><strong>公开访客</strong><span>只读模式</span></div>
        <div v-else><strong>{{user?.username}}</strong><span>{{user?.tenant}} · {{user?.role}}</span></div>
      </div>
    </aside>
    <div class="main-shell">
      <header class="topbar">
        <div class="breadcrumb">
          项目空间 <span>/</span> <strong>{{ title }}</strong>
        </div>
        <div class="topbar-actions">
          <span class="connection" :class="{ online: health?.status === 'ok' }"
            ><i></i
            >{{ health?.status === "ok" ? "后端已连接" : "等待后端连接" }}</span
          ><RouterLink v-if="isGuest" to="/login" class="account-link">登录</RouterLink>
          <template v-else><span>{{user?.username}}</span><ElButton text @click="signOut">退出</ElButton></template>
          <ElButton text :loading="refreshing" @click="refresh"
            >刷新连接</ElButton
          >
          <button type="button" class="topbar-guide" aria-haspopup="dialog" :aria-expanded="isOpen" @click="openGuide">快速上手</button>
          <a
            href="/docs"
            target="_blank"
            rel="noopener noreferrer"
            class="api-link"
            >API 文档 <ArrowUpRight :size="14"
          /></a>
        </div>
      </header>
      <main>
        <ElAlert
          v-if="failure"
          :title="failure"
          type="warning"
          :closable="false"
          class="connection-alert"
        /><RouterView v-slot="{ Component }"
          ><KeepAlive include="IncidentView,KnowledgeView"
            ><component :is="Component" /></KeepAlive
        ></RouterView>
      </main>
      <footer>
        同一个界面，连接每一次真实进步。<span
          >Vue · FastAPI · LangChain · LangGraph</span
        >
      </footer>
    </div>
  </div>
  <QuickStartDrawer :open="isOpen" :is-guest="isGuest" @close="closeGuide" />
</template>
