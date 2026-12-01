# Step 0 · 云端服务器体检与环境基线记录

> **记录时间**：2026-12-02  
> **目标**：启动 AI 工作台全量产品化升级前，核验独立隔离基线、本机开发工具链以及腾讯云生产主机（`193.112.172.173`）的真实资源余量，防止新增中间件导致线上 OOM。

---

## 一、独立隔离与代码基线

- **原学习仓库（零改动保护）**：`C:\Users\26823\Desktop\AI-Agent-Learning`（`main` 分支保留所有 `R6-01` 练习代码、`tracker/`、`daily/` 原状）
- **独立产品升级仓库**：`C:\Users\26823\Desktop\AI-Agent-Learning-workbench-v2`（分支 `feat/workbench-v2-full`，已独立克隆并将 `/practice` 练习页与近期工作台增量改动整合为干净基线，远端仍指向 `https://github.com/humbleded/AI-Agent-Learning.git`）
- **桌面知识点沉淀目录**：`C:\Users\26823\Desktop\AI工作台演进与知识点记录\`（由 Codex 在新仓库 `docs/knowledge-notes/` 逐阶段写入，Gemini 定时巡检同步至此）

---

## 二、腾讯云 `193.112.172.173` 实测体检数据（2026-12-02 00:15–00:17）

| 指标 | 实测结果 | 工程架构决策 |
| :--- | :--- | :--- |
| **CPU** | 2 个逻辑 CPU（1/5/15 分钟负载 0.09 / 0.14 / 0.10） | 常规轻量请求宽裕，但重型批量入库与 Jenkins 构建需错峰 |
| **内存** | 总计 `3654 MiB`，可用 `1480–1505 MiB` | **核心瓶颈**：PostgreSQL（pgvector）与 Redis 必须配置容器内存上限（如 PG 256–384 MiB、Redis 64–128 MiB），避免云端常驻重型 PyTorch 模型 |
| **Swap** | 总计 `2047 MiB`，已用 `588 MiB` | 有缓冲但不应依赖 Swap 扛常驻推理 |
| **系统盘** | 总计 `59 GiB`，已用 `22 GiB`，可用 `35 GiB`（38%） | 空间充足，可容纳镜像与 PostgreSQL 数据卷 |
| **现网运行容器** | 共 7 个容器：Jenkins `~695 MiB`、主 API `~274 MiB`、只读副本 `~308 MiB`，网关与双前端合计 `~15 MiB` | 全部容器 `OOMKilled=false`、`RestartCount=0`，内存等待压力 `0.00%` |

---

## 三、本机环境与中间件选型基线

- **本机工具链**：Python `3.13.13`、Node.js `v24.13.0`、npm `11.11.0`、Git `2.53.0`；容器联调通过 WSL Docker 与腾讯云限额容器协同验证。
- **Embedding / Rerank / 多模态选型原则**：
  - 抽象可插拔 Provider 接口（`EmbeddingProvider` / `RerankProvider` / `MediaIngestProvider`）。
  - 生产云端首选 **OpenAI 兼容在线 API**（几乎零服务器内存占用）；无外部 Key 时自动降级为可真实运行的轻量本地回退并在状态接口透明标注。
