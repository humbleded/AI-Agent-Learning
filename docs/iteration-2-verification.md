# AI 工作台迭代二本地验收记录

2026-12-13 · `feat/workbench-v2-full` · 本地工作区，未提交、未切换分支、未部署。

## 测试与构建

| 检查 | 结果 |
| --- | --- |
| 仓库根目录 pytest | 295 通过，0 失败，0 跳过，152.59 秒。包含工作台 API 282 项、发布范围判断 1 项、诊断图 12 项。1 条已有的 langchain-community 弃用警告。 |
| 前端 `node --test tests/*.test.mjs` | 50 通过，0 失败，0 跳过。 |
| 前端 `npm run type-check` 与 `npm run build` | 均成功。Vite 最终构建用时 8.20 秒，输出到全新目录。未清空或覆盖原有 dist。 |
| 构建资源核对 | 48 个 assets 文件，未发现同名的多版哈希资源。入口 HTML 引用的 5 项资源均存在。 |
| 禁用文案 | 扫描 web 的 src、public、index.html、env.d.ts 和最终完整产物，共 98 个文件，0 命中。 |
| 代码差异 | `git diff --check` 通过。未修改课程进度、学习插件、简历或云端配置。 |

### 重要复测

| 工作包 | 实际观察 |
| --- | --- |
| RAG-03 / 04 | Chrome 实际选择 MD、TXT、PDF 和空 TXT，3 份成功，空文件独立失败。重建索引后触发同步返回 202，刷新后 4 份可见，检索命中上传内容，删除后剩 3 份。测试禁止问答调用目录扫描和正文读取，并验证移走来源后无法通过热缓存访问。 |
| RAG-05 / 06 / 08 | 运行调试面板，逐段核对关键词、向量、RRF、重排和最终上下文。原文精确位置、错误数字、缺少支撑、超时回退、关闭回退、临时 HTTP 故障、认证失败及 Trace 都有回归。模拟故障用例中，2 条待核对陈述只有 1 条得到支撑时，覆盖率为 0.5。 |
| AG-01 / 02 / 04 | 诊断接口专项 26 项通过，含真实 MCP 子进程和独立 Python 进程读取检查点。Chrome 中去掉会话参数后找回待审批记录，修改并批准后检查点从 3 个变为 4 个。并发同键启动仅执行一次。工具参数、结果、来源、错误分类与脱敏审计均有测试。 |
| FE-02 / 05 / 06 | 本地复现工单端口 8000、无证据拒答、支付诊断后人工确认，以及损坏 PDF 副本后仅重试该文件。Chrome 逐步回放三组案例，访客建会话之后直到实际提问前没有写请求。仅有工单样本的环境中另两项示例禁用。刷新后从历史重试失败文本并再次刷新确认成功。 |
| BE-04 | 自由练习 30 项、共享状态 3 项通过。并发同答案只批改一次，异答案 409，其他账号或租户 404，过期 422。新进程能取回原反馈，超时批改者不能覆盖后来的结果。删除资料后缓存反馈无法泄露旧原文。 |
| 权限与限额 | 签名校验、访客自动建会话及续签、写入或审批 403、私有资源跨租户 404、换访客令牌仍共用 24 小时 10 次额度均有回归。 |
| 移动端 | 本地 Chrome 在 390 像素宽度检查首页、文档、任务中心和检索调试，页面横向溢出均为 0 像素。 |

### 实例与验证边界

- PostgreSQL 16.2 和 pgvector 0.6.2 在独立临时目录运行。升级至 Alembic `0003_document_management` 后，实测旧版扩展拒绝 `hnsw.iterative_scan`。增加版本判断后，混合检索调试返回 200，5 个阶段各 1 个目标片段。同步、上传、重建、跨租户 404、引用、删除、诊断启动去重、待审批筛选与审批后 4 个检查点均通过。临时数据库已关停。未实测 pgvector 0.8 及以上的迭代扫描。
- 练习共享状态使用 redis-py 7.4.1 连接本地 fakeredis 2.32.1 TCP 服务，通过 Lua 执行原子更新。原生 Redis 8 的两种本机发行包均遇到系统访问拒绝，其他 Windows 原生版本遇到 DLL 重定位错误。未验证真实 Redis 的持久化、服务重启或故障切换。未配置 Redis 的内存路径也单独做了回归。
- 访客回放采用已实际运行的公开教学样本，页面仅包含脱敏文字。公开多媒体只在识别服务、正文和索引都存在时启用。未调用付费模型、在线视觉或语音识别，未测生产时延和召回率。原文位置、数值与词面重合不能替代人工语义核验。
- 文档页首次冷启动超过测试脚本的 10 秒等待，预加载知识模块后通过。另一次复测有一次 Windows 连接重置回调，浏览器请求获 200 或 202，未定位根因。未据此给出性能结论。
- 诊断目录按 JWT 的租户和账号隔离。旧客户端省略启动键时仍按独立请求处理。仅保留单向摘要的老任务首次要通过原链接或编号找回。练习状态有效期 30 分钟，浏览器离开或刷新练习页仍清空页面记录。
- 仅保存上传文档的提取正文和索引。每批最多 8 份、总计 8 MiB，单份 4 MiB，正文 1 MiB，PDF 最多 200 页。问答不自动同步。配置目录后需要主动同步笔记。删除笔记索引不改磁盘文件，再次同步可重新收录。
- 仓内复盘已更新。桌面独立副本超出本次可写范围，未同步。修改前 01、03 的仓库与桌面副本哈希已不同，02 相同。

## 复核入口

本次临时环境使用本仓库 `.venv/runtime/Scripts/python.exe` 和 `.venv/iter1/extras`。在已有测试依赖的独立环境中，从仓库根目录运行以下命令。共享状态的独立进程用例需将 `WORKBENCH_TEST_REDIS_URL` 指向**专用测试实例**，省略时该组按内存适配器运行。

```powershell
python -m pytest -q --tb=short
Push-Location code/agent_workbench/web
try {
  node --test tests/*.test.mjs
  npm.cmd run type-check
  $output = Join-Path (Resolve-Path ../../../.venv) ("web-verify-" + [guid]::NewGuid().ToString("N"))
  npm.cmd run build -- --outDir $output
} finally {
  Pop-Location
}
```

本次本机证据位于忽略目录 `.venv/iter2/`。后端明细见 `full.xml` 和 `full-final.log`，前端见 `front.log` 与 `build.log`，最终产物位于 `dist-fa969f52/`。这些本地文件不参与产品打包。

## 本轮逐文件清单

共 61 个文件，含本记录。新增 21 个，修改原有文件 14 个，另在迭代一已有改动上增量修改 26 个。范围以本次开始时的工作区为准，排除迭代一已有且未再改动的文件和临时验证产物。

| 仓库相对路径 | 本轮操作 |
| --- | --- |
| `code/agent_workbench/README.md` | 增量修改 |
| `code/agent_workbench/api/incident_index.py` | 新增 |
| `code/agent_workbench/api/incident_runs.py` | 修改 |
| `code/agent_workbench/api/incident_tools.py` | 新增 |
| `code/agent_workbench/api/main.py` | 增量修改 |
| `code/agent_workbench/api/migrations/versions/0003_document_management.py` | 新增 |
| `code/agent_workbench/api/platform_auth.py` | 增量修改 |
| `code/agent_workbench/api/platform_cache.py` | 增量修改 |
| `code/agent_workbench/api/platform_jobs.py` | 增量修改 |
| `code/agent_workbench/api/platform_storage.py` | 增量修改 |
| `code/agent_workbench/api/practice.py` | 增量修改 |
| `code/agent_workbench/api/rag_documents.py` | 新增 |
| `code/agent_workbench/api/rag_evidence.py` | 新增 |
| `code/agent_workbench/api/rag_lexical.py` | 新增 |
| `code/agent_workbench/api/rag_providers.py` | 修改 |
| `code/agent_workbench/api/rag_sources.py` | 增量修改 |
| `code/agent_workbench/api/rag_v2.py` | 增量修改 |
| `code/agent_workbench/api/seed_public_samples.py` | 修改 |
| `code/agent_workbench/api/studio_tasks.py` | 增量修改 |
| `code/agent_workbench/api/telemetry.py` | 修改 |
| `code/agent_workbench/api/tests/test_document_management.py` | 新增 |
| `code/agent_workbench/api/tests/test_import_reliability.py` | 增量修改 |
| `code/agent_workbench/api/tests/test_incident_runs.py` | 修改 |
| `code/agent_workbench/api/tests/test_platform_v2.py` | 修改 |
| `code/agent_workbench/api/tests/test_practice.py` | 增量修改 |
| `code/agent_workbench/api/tests/test_practice_shared.py` | 新增 |
| `code/agent_workbench/api/tests/test_rag_v2.py` | 增量修改 |
| `code/agent_workbench/api/tests/test_retrieval_debug.py` | 新增 |
| `code/agent_workbench/api/tests/test_storage_reliability.py` | 增量修改 |
| `code/agent_workbench/api/tests/test_vault_scan.py` | 增量修改 |
| `code/agent_workbench/web/src/components/DocumentCatalog.vue` | 新增 |
| `code/agent_workbench/web/src/components/EvidenceSummary.vue` | 新增 |
| `code/agent_workbench/web/src/components/GuestReplays.vue` | 新增 |
| `code/agent_workbench/web/src/components/IncidentReviews.vue` | 修改 |
| `code/agent_workbench/web/src/components/IncidentTaskCenter.vue` | 新增 |
| `code/agent_workbench/web/src/components/LibraryMediaCard.vue` | 修改 |
| `code/agent_workbench/web/src/components/RetrievalDebugger.vue` | 新增 |
| `code/agent_workbench/web/src/lib/documentCatalog.ts` | 新增 |
| `code/agent_workbench/web/src/lib/documentImport.ts` | 增量修改 |
| `code/agent_workbench/web/src/lib/incidentTasks.ts` | 新增 |
| `code/agent_workbench/web/src/lib/knowledgeSession.ts` | 增量修改 |
| `code/agent_workbench/web/src/lib/knowledgeSource.ts` | 增量修改 |
| `code/agent_workbench/web/src/lib/publicQuestions.ts` | 修改 |
| `code/agent_workbench/web/src/lib/retrievalDebug.ts` | 新增 |
| `code/agent_workbench/web/src/views/DocumentsView.vue` | 增量修改 |
| `code/agent_workbench/web/src/views/HomeView.vue` | 增量修改 |
| `code/agent_workbench/web/src/views/KnowledgeView.vue` | 增量修改 |
| `code/agent_workbench/web/src/views/LibraryView.vue` | 增量修改 |
| `code/agent_workbench/web/src/views/ObservabilityView.vue` | 修改 |
| `code/agent_workbench/web/src/views/StudioPrototype.vue` | 修改 |
| `code/agent_workbench/web/tests/documentCatalog.test.mjs` | 新增 |
| `code/agent_workbench/web/tests/incident-tasks.test.mjs` | 新增 |
| `code/agent_workbench/web/tests/quick-start.test.mjs` | 修改 |
| `code/agent_workbench/web/tests/reliability.test.mjs` | 增量修改 |
| `code/agent_workbench/web/tests/retrievalDebug.test.mjs` | 新增 |
| `code/stage6/engineering_docs_rag/knowledge_agent.py` | 增量修改 |
| `code/stage8/incident_change_review_agent/incident_mcp_server.py` | 修改 |
| `docs/iteration-2-verification.md` | 新增 |
| `docs/knowledge-notes/01-生产级RAG与pgvector混合检索.md` | 增量修改 |
| `docs/knowledge-notes/02-LangGraph持久化HITL与MCP多Agent实战.md` | 修改 |
| `docs/knowledge-notes/03-Redis中间件认证隔离长期记忆与多模态.md` | 增量修改 |
