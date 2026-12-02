# AGENTS.md — AI 工作台全量产品化升级分支（独立产品工作区）

本目录 `C:\Users\26823\Desktop\AI-Agent-Learning-workbench-v2` 是从原学习仓库独立克隆的产品工程升级工作区（分支 `feat/workbench-v2-full`），与原学习仓库 `C:\Users\26823\Desktop\AI-Agent-Learning` 物理隔离。

## 核心规则
1. **产品化交付授权**：用户已明确授权在本独立产品工作区中完整实现并迭代 AI 工作台的产品化能力（生产级 RAG + PostgreSQL/pgvector、LangGraph 持久化/HITL/MCP/多 Agent 对照、Redis/JWT/长期 Memory/多模态、评估/Trace/云端限额部署），不受学习仓库的“禁止代写练习答案”约束。
2. **禁止触碰台账**：不要修改 `tracker/`、`daily/` 或任何课程 `PASS` 记录，不要在提交信息中宣称课程通过。
3. **公网只读访问与安全红线**：
   - 公网工作台（`https://193.112.172.173`）采用免登录 0 点击直进公开只读模式（自动静默签发公开访客会话，顶栏保留低调登录入口，前端禁止出现“面试官”或 `interviewer` 文案）。
   - 后端 JWT 校验、租户隔离、公开访客写操作 `403`、跨租户私有资源 `404`、以及 24 小时共享问答限额防刷机制严禁松动。
4. **洁净发布与云端约束**：
   - 前端镜像构建前必须清空 `dist` 与容器 `/usr/share/nginx/html`，确保零历史哈希文件残留。
   - 腾讯云 `193.112.172.173`（2C4G）所有部署操作前必须先备份现网配置并严控容器内存上限，滚动更新后保持 compose 镜像标签一致且不影响 `workbench-jenkins`、HTTPS 证书续期与数据库数据。
5. **多模态与真实性边界**：
   - 绝不向代码、提交记录、日志或文档写入真实密钥、密码或私钥。
   - 严禁伪造测试结果、评测指标或虚假的多模态/向量识别输出；公开图片/音频测试样本必须经真实 `platform_media.persist()` 与 `seed_public_samples.py` 幂等入库（当前支持 PNG/JPEG/WebP 图片与 WAV/MP3/M4A 音频，暂未接入视频）。
6. **知识点强制落盘**：所有架构变更、中间件原理与上线复盘笔记统一写入本工作区 `docs/knowledge-notes/`（并同步至桌面目录 `C:\Users\26823\Desktop\AI工作台演进与知识点记录\`）。
7. **输出规范**：经 `codex-task-console` 派发时直接返回清晰通俗的中文 Markdown 结论、实测数据和文件路径，不使用硬编码数字黑话，不将技术语境 `contract` 生硬翻成“契约”或“合同”。
