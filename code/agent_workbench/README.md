# 三玖 · Agent 学习工作台

把课程里做出来的 Agent 和 RAG 核心接到同一个 Vue 3 + FastAPI 界面里，直接看输入、每一步运行过程和最终输出。

## v2 产品工作区

登录入口为 `/login`。访客可查询公开资料，登录账号可按租户导入、检索、管理个人记忆、运行可恢复的人工审批并查看请求记录。启动方式、接口和发布证据见[产品总览](../../docs/knowledge-notes/00-AI工作台演进总览与面试高频追问清单.md)与[部署复盘](../../docs/knowledge-notes/04-量化评估可观测与云端部署复盘.md)。

## 迭代三的本地使用

- 在 `/incidents` 启动单、双角色对照。两次诊断共用一份取证快照，对照表把共享取证与各自分析分开计数。节点只对暂时性故障重试，整次运行默认允许 1 次重试，最多 2 次。运行中或待审批时可以取消，已发出的外部调用可能仍会计费。
- 登录成员打开 `/studio` 时从任务列表读取 `server_stream`。新接口 `POST /api/studio/tasks/stream` 接受与知识问答相同的 `question`、`mode` 和 `use_memory`。响应头提供 `X-Task-Id` 与 `X-Trace-Id`，事件通过 SSE 逐条返回。服务端先保存进度与终态，再通知浏览器。断网后从任务列表重新打开记录。显式停止使用 `POST /api/studio/tasks/{id}/cancel`。原快照接口仍支持旧客户端，服务端执行的任务拒绝客户端覆盖。
- 知识问答、工作室均可停止查询、用当前检索设置重新执行上次问题、复制引用。登录成员可直达 `/observability?trace=...`。访客只在当前标签页保留任务，重跑同样消耗共享额度。
- 在 `/observability` 查看最近 100 条可见记录。成员用 `GET /api/observability/metrics` 获取统计，单次请求用 `GET /api/observability/traces/{id}`。访客只读取 `public-summary?include_metrics=true` 的公开汇总。首字按服务端给出首段回答正文计时。固定题集与回归命令见[持续评测](evaluation/README.md)。
- 长期记忆默认关闭。启用后，仅对本账号有效且匹配的记忆做本地加权，问答结果显示所用记忆的编号、类型与原因。成员令牌升级后需重新登录。管理员可通过 `GET /api/admin/security/audit` 查看本租户审计，通过 `POST /api/admin/security/revoke/{username}` 撤销本租户成员的全部旧会话。多实例必须共享签名密钥、账号文件与状态卷。

## 迭代二的本地使用

1. 登录后在 `/documents` 打开文档管理中心。每批最多 8 份 MD、TXT 或文本型 PDF，共 8 MiB，单份 4 MiB。文本使用 UTF-8，PDF 最多 200 页。提取后的单份正文最多 1 MiB。逐文件显示处理结果，失败时保留已有版本。容量按正文的 UTF-8 字节数和片段数统计，原始文件不落库。
2. 配置了笔记目录的租户需要先执行一次「同步」。之后文件变动也由这里同步。普通问答、检索调试和状态查询只读取已有索引并核对访问范围。同步确认某篇笔记已清空时，会移除该篇旧正文和索引。读取失败会保留原快照，扫描不完整时不会批量清理未扫描到的文件。手动删除笔记索引会保留磁盘文件，下次同步仍可收录。媒体文件由资料库维护。
3. 在 `/knowledge` 输入问题，展开「检索调试」。混合检索显示关键词、向量、按名次融合的 RRF 排序、重排和最终片段。调试本身不生成答案。普通回答可核对原文位置、引用覆盖率和未支撑提示。词面与数字检查不能保证语义正确。
4. 在 `/incidents` 的「Agent 任务中心」按状态找回本账号的任务和检查点。升级前仅保存了单向摘要的旧任务，首次凭原链接或会话编号找回后才会加入列表。审批只保存评审决定。工具策略和校验在 `api/incident_tools.py`，审计可从任务检查点回读。
5. 在 `/library` 查看本账号的文本导入队列。排队任务和运行任务优先显示，结束记录保留 7 天。允许重试的失败记录可直接用原文重试。如果正文已经入库、任务还没收到成功回执，删除文档时会先确认对应的导入任务已完成，避免旧任务重试时写回正文。需要重新收录时可重新提交文本。
6. 访客首页提供三组只读历史案例，分别取自工单说明的本地检索与拒答、内置支付服务诊断和审批、临时损坏后恢复 PDF 副本的演练。回放只切换本地步骤。示例根据访客身份下的 `public_samples` 启用，进入示例只填问题。提交问答仍使用访客共享的 24 小时 10 次额度。

PostgreSQL 使用前需要在 `code/agent_workbench/api` 下通过已配置的独立数据库连接运行 `python -m alembic upgrade head`，当前版本为 `0004_retrieval_indexes`。SQLite 本地模式自动建表。LangGraph 任务目录与检查点共用各自的 SQLite 或 PostgreSQL 存储。版本范围和演练步骤见[迁移与回滚](api/migrations/README.md)。

| 变量 | 作用 |
| --- | --- |
| `WORKBENCH_RERANK_TIMEOUT_SECONDS` | 在线重排每个 HTTP 阶段的超时，默认 5 秒，范围 0.1 至 60 秒。 |
| `WORKBENCH_RERANK_FALLBACK` | 默认 1。超时或临时故障时使用本次已授权的融合结果，标记降级且不缓存。设为 0 可让这些故障中止检索。 |
| `WORKBENCH_REDIS_URL` | 多实例应使用同一 Redis。练习状态按租户、账号和题目标记隔离，保留 30 分钟。生产缺少 Redis 或已配置的 Redis 故障会报 503，仅未配置 Redis 的本地环境使用内存。 |

## 升级前的教学基线

- **我的知识库（`/studio`）**：只读 `WORKBENCH_VAULT_ROOT`（本机默认 `D:/AI-Knowledge`）下的 `02-Concepts`、`03-Courses`、`05-Papers`，通过 LangChain BM25 + DeepSeek 搜索笔记并附带原文出处（单次最多检索 2 次，每次最多 4 片段）。提供任务指挥台（`cockpit`）、知识研究工作室（`research`，默认）和可视流程画布（`canvas`）三种模式，刷新清空页内问答。
- **知识练习（`/practice`）**：基于同一组允许目录，按主题即时生成点选题、简答题或两轮排查场景题，用于平时保手感自测（不影响正式课程进度）。
- **工程文档（`/documents`）**：预览样例文档解析结果，并触发 `stage6` 的 LangGraph 导入流水线，把 MD / TXT / PDF 切成带出处的资料卡片。
- **故障诊断（`/incidents`）**：运行已通过验收的 `stage8` 故障诊断 LangGraph 核心，支持真实 DeepSeek 流式节点展示与安全停止场景。
- **模式与外观**：`/gallery`（工作模式切换）、`/themes`（配色切换，仅存浏览器 `localStorage`）。

## 教学基线的本地启动

在仓库根目录开两个 PowerShell 终端：

```powershell
# 终端一：启动后端（端口 8765）
.\.venv\Scripts\python.exe -m uvicorn main:app --app-dir code/agent_workbench/api --host 127.0.0.1 --port 8765

# 终端二：启动前端（端口 5173，/api 自动代理到 8765）
npm.cmd --prefix code/agent_workbench/web run dev
```

打开 [工作台首页](http://127.0.0.1:5173/) 或 [API 文档](http://127.0.0.1:8765/docs)。首次安装依赖可执行 `pip install -r code/agent_workbench/api/requirements.txt` 与 `npm.cmd --prefix code/agent_workbench/web ci`。模型密钥统一从后端 `.env` 读取，前端不接触密钥。

## 代码结构

```text
web/      Vue 3 + TypeScript + Vite 前端（HTTP 请求 / SSE 流式接收）
api/      FastAPI 统一入口（校验输入、转发核心、整理返回与错误提示）
  ├─ stage8/incident_change_review_agent/incident_graph.py   故障诊断核心
  ├─ stage6/engineering_docs_rag/ingest.py                   工程文档导入核心
  └─ stage6/engineering_docs_rag/knowledge_agent.py          知识库检索演示核心
deploy/   腾讯云 Docker + Nginx + Jenkins 发布脚本（详见 deploy/README.md）
```

## 核心接口

| 接口 | 作用 |
| --- | --- |
| `GET /api/health` | 检查后端与各模块加载状态 |
| `GET /api/health/live` | 仅检查 API 进程能否应答，不访问存储和模型。 |
| `GET /api/health/ready` | Compose 就绪检查。访问资料库、任务状态库及配置的缓存后端，任一失败返回 503，响应只含各项布尔值和总体状态。 |
| `GET /api/incidents/presets` | 获取故障诊断预设场景 |
| `POST /api/incidents/stream` | 流式运行故障诊断工作流 |
| `POST /api/incidents/runs` | 支持请求头 `Idempotency-Key`。同账号同键同参数复用任务，参数冲突返回 409。兼容未带键的独立创建请求。 |
| `GET /api/incidents/runs` | 按 JWT 的租户和账号分页，支持 `status=running/pending/completed/failed`、`offset`、`limit`。 |
| `GET /api/incidents/runs/{id}/history` 和 `POST /api/incidents/runs/{id}/resume` | 查看检查点及提交人工决定。 |
| `GET /api/rag/sample` | 解析并返回示例 Markdown 原文 |
| `POST /api/rag/import` | 运行工程文档导入图并返回片段卡片 |
| `GET /api/rag/documents` 和 `POST /api/rag/documents` | 从目录读取 `version`。上传采用 multipart，按 `files` 顺序逐个提交 `versions`，新文件留空，同名更新使用选取文件时的版本。旧客户端省略版本时只能新增或原样重传。全部冲突返回 409，混合批次返回 200 并在 `file_errors` 中逐个标注 `DOCUMENT_CHANGED`。遇到冲突请先核对最新正文，再重新选择文件。 |
| `DELETE /api/rag/documents/{source_id}` 和 `POST /api/rag/documents/{source_id}/reindex` | 移除索引或从已保存正文重建，前端传入列表中的 `version`，版本冲突返回 409。 |
| `GET /api/imports` 和 `POST /api/imports/{id}/retry` | 分页读取本人文本任务历史及重试失败任务。 |
| `GET /api/knowledge/status` | 返回已授权的知识库状态，访客额外得到已核验的公开样本文件名。 |
| `POST /api/knowledge/sync` 和 `GET /api/knowledge/sync` | 异步启动笔记同步，查看同步状态、统计和最近成功时间。 |
| `POST /api/knowledge/debug` | 仅成员可用。输入与问答相同，按阶段查看已授权片段及排名。 |
| `POST /api/knowledge/stream` | 流式执行知识库检索与带引用问答 |
| `GET /api/knowledge/source/{source_id}` | 按受限编号查看原文（禁止任意路径访问） |
| `POST /api/practice/questions` | 按主题与题型生成一道练习题 |
| `POST /api/practice/answers` | 提交作答，返回逐项解析或下一轮场景观察。批改和重放反馈时会复核出题资料。资料已删除、清空、变更或旧题缺少版本信息时，返回 404 `PRACTICE_NOT_FOUND`，请重新出题。超过 30 分钟返回 422 `PRACTICE_EXPIRED`。 |

## 教学基线的云端部署与本地验证

公网部署采用独立 Nginx 网关 + 双前端实例（`web` / `web-replica`）+ 双后端实例（`api` / `api-reader`）+ Jenkins 双执行位并行构建，完整运维命令见 [deploy/README.md](deploy/README.md) 与知识库云端部署手册。

本地回归验证命令：

```powershell
.\.venv\Scripts\python.exe -m pytest code/agent_workbench/api/tests -q
npm.cmd --prefix code/agent_workbench/web run build
```

> 第三方组件许可证清单见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。助手搭建的演示外壳不替代课程独立验收。
