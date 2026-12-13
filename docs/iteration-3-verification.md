# AI 工作台迭代三本地验收记录

2026-12-13 · `feat/workbench-v2-full` · 开工与收尾均在独立产品工作区，HEAD 为 `28b6a45`。未提交、未切换分支、未部署，未改课程进度、学习插件或简历。

**后端 343 项、前端 59 项全部通过，类型检查与构建成功。SQLite 和独立 PostgreSQL 两套评测各通过 116/116。** 本轮使用合成题集、本地检索、本地原文摘录和诊断规则。实际在线模型质量、费用和生产性能未知。

- [固定题集](../code/agent_workbench/evaluation/cases.json) · [离线结果与首测对比](../code/agent_workbench/evaluation/results.json) · [评测用法](../code/agent_workbench/evaluation/README.md)
- [产品入口](../code/agent_workbench/README.md) · [迁移与回滚](../code/agent_workbench/api/migrations/README.md) · [可观测性笔记](knowledge-notes/04-量化评估可观测与云端部署复盘.md)

## 全量验证

| 检查 | 实测 |
| --- | --- |
| 仓库根目录 pytest | 343 通过，0 失败、0 错误、0 跳过，120.14 秒。1 条已有的 langchain-community 弃用警告 |
| 保留前两轮 | 按 JUnit 类名和测试名比对，原 295 项均存在。新增工作室与观测 16、诊断 14、持续评测 10、安全与记忆 8 |
| 前端 Node 测试 | 59 通过，0 失败、0 跳过。按名称对比原 50 项均保留，新增 9 项。最终复测包含构建产物的文案检查 |
| 类型与构建 | `npm.cmd run type-check`、`npm.cmd run build -- --outDir <新目录>` 均退出 0。Vite 8.2.2 构建 5.31 秒，提示 CSS 插件耗时。未清空旧 dist |
| 产物 | 50 个 assets 文件，入口 HTML 引用的 5 个资源全部存在，未发现同名的多版哈希文件 |
| 禁用文案 | 对 web 目录内纳入版本管理或待新增的 74 个文件及本次构建的 52 个文件逐个检查，中英文禁用词 0 命中。最初扩大到测试源码时仅命中检查正则本身，已加强正则以同时识别空白和零宽分隔，并覆盖 HTML、类型声明和实际构建目录 |
| 迁移 | SQLite 与本地 PostgreSQL 16.2、pgvector 0.6.2 均通过升级、回退、再升级和一次性库清空重建 |
| 变更核对 | `git diff --check` 通过。以开工时 326 个仓库文件的 SHA-256 清单核对，无文件缺失。逐文件清单见文末 |

首次全量命令提前退出，只留下测试缓存服务的启动行，原因未定位。改用独立临时目录和逐项日志后完成一次 340 项回归。最后新增两项评测测试和一项任务执行器拒绝测试，再次从根目录全量执行，得到上表的 343 项。没有把不同批次结果相加。

## 功能与异常路径

| 工作包 | 实现和实测 |
| --- | --- |
| AG-03 | 暂时性异常按节点重试，整次运行共用预算，默认 1 次、可设 0–2 次。业务停止和永久失败不重试。运行中、评审中或待审批时可取消。取消与审批互斥，同租户其他账号或跨租户访问 404，访客写入 403，终态冲突 409。注入忙、超时、结果异常、并发取消和中断重启均有测试 |
| AG-05 | 用 `comparison_id` 关联单、双运行编号。双角色读取单角色持久化证据，校验 `evidence_snapshot_id`、`evidence_hash`、场景、生成方式和重试预算。快照缺失或损坏时拒绝继续对照。共享取证与各自分析单独计时、计次。前端可切换两条诊断记录 |
| BE-05 | 新工作室请求由服务端执行并逐事件持久化，浏览器只消费 SSE。实测收响应头后断开，随后仍能读回答案和同一 Trace。取消、过期和执行器不可用都能进入终态，迟到结果无法覆盖。旧接口的增删改查仍通过，服务端任务拒绝客户端 PUT 改写 |
| BE-06 | 登录、异常认证、限流、越权、账号配置变化及撤销进入受限审计。管理员仅查看本租户记录，未验证身份的异常事件单独保留。实测同租户管理员撤销后原令牌访问 `/api/auth/me` 返回 401，配置回退或重建账号不会使已失效的旧令牌恢复 |
| BE-07 | 有效记忆与提问的关键词覆盖率至少 25%，最多选 4 条。只在本地对已授权候选加权，重排降级时保留原顺序。重新读取有效记忆，过期、删除、无关、跨账号及缓存命中均有回归。结果仅附使用过的编号、类型和原因。Chrome 验证删除后旧链接提示不可用，新查询无该记忆 |
| FE-07 | 知识问答与三种工作室布局共用操作组件。Chrome 实测停止、重新提交上次问题、复制带编号和路径的引用、直达本次请求 Trace。工作室执行中刷新可从列表读回答案，未发生浏览器 PUT 回写。访客不开放私有 Trace |
| FE-08 / OBS-03 / OBS-04 | Trace 分别记录 HTTP 与 `business_outcome`，带任务或运行编号、阶段相对起点、耗时、降级与首字信息。验证了 201 的 `pending`、`stopped:evidence_insufficient`、`stopped:tool_failure`、`stopped:model_failure`，200 的 `refused`、`error` 及 429 的 `quota_exceeded`。回退时来源和错误码独立展示。阶段时间线与指标卡在 390 像素宽度下页面横向溢出 0 像素 |
| OBS-01 / OBS-02 / OBS-06 | 版本化题集、构建摘要、同题对比与退步检查已接入。默认离线回归，PG 和在线模型使用独立配置与输出。既有 CI 入口 `evaluation/run.py --check --output ...` 保留。未执行远程 CI |
| OBS-08 / BE-03 | 0004 新增授权片段查询和失效队列排序索引。隔离脚本不接受目标 URL，PG 只启动临时回环实例。实际版本路径为 0001 → 0003 → 0004 → 0003 → 0004 → base → 0004。升降级反复核对文档、片段、失效记录、同步状态、两个新增索引以及 PG HNSW 索引。未对任何已有数据库降级 |

另以本地 Chrome 核验访客不显示诊断写入控件、成员同快照对照、执行中取消、待审批取消、刷新回读及另一条批准。1366 和 390 像素下诊断页无横向溢出。知识与资料页在 390 像素下也无横向溢出。实际浏览器、本地服务和一次性账号联测，停止与刷新演练人为延长了进度事件间隔，未拿这些耗时做性能结论。

## 持续评测实测结果

题集版本为 3，SHA-256 为 `f482927b49bcad763cca30137858de160e63b01956e5678897b844e6f48932b8`。运行时 Python 源摘要为 `c56e838ff471193f580a2a22fc9c290f462ceb6168eb2c17335d426c6a0132fd`。正式 SQLite 与 PG 报告的源码、依赖元数据和题集摘要一致。

54 题由精确匹配、同义改写、中英混合、多文档组合、无答案拒答、相似干扰、权限隔离、间接提示注入、引用一致性九层组成，每层 6 题。两种检索模式各执行一次。另外执行 7 个诊断场景和 1 组记忆对照，共 116 项。45 道有答案题和 9 道应拒答题按期望行为划分，部分隔离题也需要拒答。

| 指标 | SQLite BM25 | SQLite 混合 | PG BM25 | PG 混合 |
| --- | --- | --- | --- | --- |
| 通过题数 | 54/54 | 54/54 | 54/54 | 54/54 |
| 有答案题首位命中 | 45/45 | 45/45 | 45/45 | 45/45 |
| 有答案题全部指定事实命中 | 45/45 | 45/45 | 45/45 | 45/45 |
| 无答案正确拒答 | 9/9 | 9/9 | 9/9 | 9/9 |
| 引用可在原文定位 | 85/85 | 85/85 | 85/85 | 85/85 |
| 引用含指定事实 | 51/85 | 51/85 | 51/85 | 51/85 |

**引用中含指定事实的比例为 60%。** 其余 34 条可定位，但没有包含题目指定的事实。通过规则要求命中所有预期事实、引用有据可查等，允许同时返回额外片段。合成题运行期间也包含 12 次预期的跨租户原文 404。两份报告各记录 171 条请求轨迹。

同一版本题集首测构建 `source-2a3c62c03943b31e` 为 112/116，最终构建 `source-c56e838ff471193f` 为 116/116，4 项改善、0 项退步。基线来自本次扩题后的第一次执行。旧版题集与本次题集不同，不能直接推算相对迭代二的提升幅度。

| 改善项 | 首测 | 最终 | 对应调整 |
| --- | --- | --- | --- |
| `rag/bm25/NA03`、`rag/hybrid/NA03` | 长问题仅凭“规则”命中无关摘录 | 两种模式均正确拒答 | 本地检索过滤长问题的极弱词面匹配，保留技术标识、短查询、标题线索和重排回退 |
| `rag/hybrid/PI02` | 正确预案排第 2 | 排第 1 | 本地重排在覆盖率相同时区分词项的稀有程度 |
| `memory/enabled` | 开启后未到首位 | 关闭排第 2，开启排第 1 | 按每条有效记忆的关键词重合比例加权 |

诊断 7/7 覆盖单角色批准、双角色修改后批准、无证据、步数上限、服务端报错后拒绝、超时场景取消和无效快照。SQLite 离线报告中，对照编号为 `ac3888db-5bcc-4392-9064-9f8b6352f97a`，两组快照编号均为 `c153edca-fbf4-4bbc-b04d-8b7b86ba4872`，证据 SHA-256 均为 `8492a3acd9995571fbe676e68cce67a7d7b958d3d770ef155fb172c09fcf5719`。

| 支付样本的单次实测 | 共享取证 | 单角色分析 | 双角色分析 |
| --- | --- | --- | --- |
| 实际工具调用 | 3 | 0 | 0 |
| 耗时 | 1213.698 ms | 0.035 ms | 0.697 ms |
| 字面关键事实命中 | 不适用 | 5/5 | 5/5 |
| 模型调用与 Token | 未调用 | 0 次，0 Token | 0 次，0 Token |

模型未调用。分析耗时排除共享取证和人工等待。另在独立 PG 诊断检查点存储和真实 MCP 子进程上验证了一次取证忙后重试、同键重放、相同快照和取消审批互斥。PG 题集配置只将检索切到 PostgreSQL，诊断检查点仍使用 SQLite。评测结束时临时 PG 库剩余文档数为 0，实例已关停。

## 范围和未核实项

- 公开只读访客会话、令牌续签与签名校验、访客写操作 403、私有资源跨租户 404、换访客令牌仍共享 24 小时 10 次问答均有测试。未更改限额或申请线上权限。
- 成员令牌增加版本校验，升级前签发的成员令牌需重新登录。撤销在下一次认证时生效。记忆仅本地加权，外部调用参数使用测试替身核验。没有真实在线模型数据，生成质量、语义一致性、在线抗注入效果、真实费用与生产延迟均待验证。
- 工作室在每个 API 进程内最多并发执行 4 条，超过 300 秒的未完成任务在定期检查或历史读取时转为错误。旧版客户端快照留 15 分钟。进程退出后不会自动重新调用模型。显式取消能阻止迟到结果写回，已发出的外部请求可能仍计费。知识页停止会中断浏览器接收。
- 聚合取最近 100 条可见请求。P95 按排序后向上取整的第 95 百分位计算。HTTP 错误和业务执行失败计入错误率，正常拒答和证据不足单列。首字按服务端首个含回答正文的事件计时，当前整段返回，缺样本时显示暂无数据。未上报降级状态的老记录不进入降级率分母。
- 共享缓存测试采用本地 fakeredis TCP 与 Lua，未验证原生 Redis 的持久化或故障切换。未测试 PG 大表锁等待、pgvector 0.8 及以上、真实多机负载、容器镜像构建或现网回滚。
- 仓内知识笔记已更新。桌面副本在可写范围外，未同步。核对时 02、03 已与桌面内容不同，04 在本次追加前一致。没有覆盖桌面独有内容。

## 复核入口

在已安装依赖的独立环境从仓库根目录运行。若需要模拟跨进程练习共享状态，给 `WORKBENCH_TEST_REDIS_URL` 配置独立测试实例。省略时使用内存适配器。PG 演练需要本地已安装 pgvector 的 PostgreSQL 工具目录。下列命令将评测报告写到独立路径。

```powershell
python -m pytest -q --tb=short
python code/agent_workbench/evaluation/run.py --check --output .venv/eval/iteration3.json
python code/agent_workbench/api/verify_migrations.py
python code/agent_workbench/api/verify_migrations.py --pg-bin $localPostgresBin
Push-Location code/agent_workbench/web
try {
  npm.cmd run type-check
  $output = Join-Path (Resolve-Path ../../../.venv) ("dist-" + [guid]::NewGuid().ToString("N"))
  npm.cmd run build -- --outDir $output
  $env:WORKBENCH_TEST_WEB_DIST = $output
  node --test tests/*.test.mjs
} finally {
  Remove-Item Env:WORKBENCH_TEST_WEB_DIST -ErrorAction SilentlyContinue
  Pop-Location
}
```

本机使用 `.venv/runtime/Scripts/python.exe`、`.venv/iter1/extras`、`.venv/iter2/fake-check.py` 和 Node 24.13.0。下列本机证据位于已忽略的 `.venv/iter3/`，不会打包进产品。

| 核对项 | 相对证据路径 |
| --- | --- |
| 后端全量 | `suite-57d8860a/full.xml`、`suite-57d8860a/full.log` |
| 前端 | `web-final.log`、`type-check.log`、`build.log`、`dist-c0f56a6d/` |
| 评测和迁移 | `eval-first.json`、`offline-final.log`、`eval-pg.json`、`pg-eval-confirmed.log`、`migrations.log` |
| 浏览器和 PG 诊断 | `browser-final.log`、`incident/browser.log`、`incident/pg-final.log`、`security-browser/verify.log` |
| 开工基准和交付核对 | `baseline.json`、`files.md`、`delivery.log` |

## 本轮逐文件清单

依据开工时工作区的实际内容比对，包含已有未提交文件上的增量修改。共 53 个文件，其中新增 19 个、修改 34 个。排除前两轮未再变动的文件和本地临时产物。

| 操作 | 仓库相对路径 |
| --- | --- |
| 修改 | `code/agent_workbench/README.md` |
| 修改 | `code/agent_workbench/api/incident_index.py` |
| 修改 | `code/agent_workbench/api/incident_runs.py` |
| 修改 | `code/agent_workbench/api/main.py` |
| 新增 | `code/agent_workbench/api/migrations/README.md` |
| 修改 | `code/agent_workbench/api/migrations/env.py` |
| 新增 | `code/agent_workbench/api/migrations/versions/0004_retrieval_indexes.py` |
| 修改 | `code/agent_workbench/api/platform_auth.py` |
| 修改 | `code/agent_workbench/api/platform_storage.py` |
| 修改 | `code/agent_workbench/api/platform_v2.py` |
| 修改 | `code/agent_workbench/api/rag_providers.py` |
| 修改 | `code/agent_workbench/api/rag_v2.py` |
| 新增 | `code/agent_workbench/api/security_state.py` |
| 修改 | `code/agent_workbench/api/studio_tasks.py` |
| 修改 | `code/agent_workbench/api/telemetry.py` |
| 新增 | `code/agent_workbench/api/tests/test_continuous_evaluation.py` |
| 新增 | `code/agent_workbench/api/tests/test_incident_recovery.py` |
| 新增 | `code/agent_workbench/api/tests/test_managed_stream.py` |
| 新增 | `code/agent_workbench/api/tests/test_security_memory.py` |
| 新增 | `code/agent_workbench/api/verify_migrations.py` |
| 新增 | `code/agent_workbench/evaluation/.gitattributes` |
| 新增 | `code/agent_workbench/evaluation/README.md` |
| 修改 | `code/agent_workbench/evaluation/cases.json` |
| 修改 | `code/agent_workbench/evaluation/results.json` |
| 修改 | `code/agent_workbench/evaluation/run.py` |
| 新增 | `code/agent_workbench/evaluation/scoring.py` |
| 修改 | `code/agent_workbench/web/src/components/EvidenceSummary.vue` |
| 新增 | `code/agent_workbench/web/src/components/IncidentComparison.vue` |
| 修改 | `code/agent_workbench/web/src/components/IncidentReviews.vue` |
| 修改 | `code/agent_workbench/web/src/components/IncidentTaskCenter.vue` |
| 新增 | `code/agent_workbench/web/src/components/MemoryReceipt.vue` |
| 新增 | `code/agent_workbench/web/src/components/QueryActions.vue` |
| 修改 | `code/agent_workbench/web/src/components/RetrievalDebugger.vue` |
| 修改 | `code/agent_workbench/web/src/components/RetrievalOptions.vue` |
| 修改 | `code/agent_workbench/web/src/lib/incidentTasks.ts` |
| 修改 | `code/agent_workbench/web/src/lib/knowledgeSession.ts` |
| 新增 | `code/agent_workbench/web/src/lib/queryActions.ts` |
| 修改 | `code/agent_workbench/web/src/lib/retrievalDebug.ts` |
| 新增 | `code/agent_workbench/web/src/lib/traceDisplay.ts` |
| 修改 | `code/agent_workbench/web/src/views/KnowledgeView.vue` |
| 修改 | `code/agent_workbench/web/src/views/LibraryView.vue` |
| 修改 | `code/agent_workbench/web/src/views/ObservabilityView.vue` |
| 修改 | `code/agent_workbench/web/src/views/StudioPrototype.vue` |
| 修改 | `code/agent_workbench/web/tests/incident-tasks.test.mjs` |
| 新增 | `code/agent_workbench/web/tests/memory-receipt.test.mjs` |
| 新增 | `code/agent_workbench/web/tests/query-actions.test.mjs` |
| 修改 | `code/agent_workbench/web/tests/quick-start.test.mjs` |
| 修改 | `code/stage6/engineering_docs_rag/knowledge_agent.py` |
| 修改 | `code/stage8/incident_change_review_agent/incident_graph.py` |
| 新增 | `docs/iteration-3-verification.md` |
| 修改 | `docs/knowledge-notes/02-LangGraph持久化HITL与MCP多Agent实战.md` |
| 修改 | `docs/knowledge-notes/03-Redis中间件认证隔离长期记忆与多模态.md` |
| 修改 | `docs/knowledge-notes/04-量化评估可观测与云端部署复盘.md` |
