# 三玖 · Agent 学习工作台

把课程里做出来的 Agent 和 RAG 核心接到同一个 Vue 3 + FastAPI 界面里，直接看输入、每一步运行过程和最终输出。

## v2 产品工作区

登录入口为 `/login`。访客可查询公开资料，登录账号可按租户导入、检索、管理个人记忆、运行可恢复的人工审批并查看请求记录。启动方式、接口和发布证据见[产品总览](../../docs/knowledge-notes/00-AI工作台演进总览与面试高频追问清单.md)与[部署复盘](../../docs/knowledge-notes/04-量化评估可观测与云端部署复盘.md)。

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
| `GET /api/incidents/presets` | 获取故障诊断预设场景 |
| `POST /api/incidents/stream` | 流式运行故障诊断工作流 |
| `GET /api/rag/sample` | 解析并返回示例 Markdown 原文 |
| `POST /api/rag/import` | 运行工程文档导入图并返回片段卡片 |
| `GET /api/knowledge/status` | 返回知识库只读范围与候选笔记数量 |
| `POST /api/knowledge/stream` | 流式执行知识库检索与带引用问答 |
| `GET /api/knowledge/source/{source_id}` | 按受限编号查看原文（禁止任意路径访问） |
| `POST /api/practice/questions` | 按主题与题型生成一道练习题 |
| `POST /api/practice/answers` | 提交作答并返回逐项解析或下一轮场景观察 |

## 教学基线的云端部署与本地验证

公网部署采用独立 Nginx 网关 + 双前端实例（`web` / `web-replica`）+ 双后端实例（`api` / `api-reader`）+ Jenkins 双执行位并行构建，完整运维命令见 [deploy/README.md](deploy/README.md) 与知识库云端部署手册。

本地回归验证命令：

```powershell
.\.venv\Scripts\python.exe -m pytest code/agent_workbench/api/tests -q
npm.cmd --prefix code/agent_workbench/web run build
```

> 第三方组件许可证清单见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。助手搭建的演示外壳不替代课程独立验收。
