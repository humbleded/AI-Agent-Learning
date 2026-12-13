# 检索库迁移与回滚

## 本轮范围

Alembic 管理检索库。当前版本 `0004_retrieval_indexes` 只在分片表增加 `(tenant, chunk_id)` 联合索引，在失效队列表增加 `queued_at` 索引。回到 `0003_document_management` 仅移除这两个索引，原有文档、向量、同步清单和待刷新记录保留。已有 PostgreSQL 的 HNSW 向量索引继续使用。创建索引会占用存储并可能阻塞写入，大表需要单独评估维护窗口。

| 版本 | 正向操作 | 退回上一版会丢失的内容 |
| --- | --- | --- |
| `0001_rag_catalog` | 创建文档和片段，PG 上启用 vector 与 HNSW | 文档和全部片段。保留数据库扩展 |
| `0002_rag_cache_invalidations` | 增加待刷新记录 | 尚未处理的缓存失效任务 |
| `0003_document_management` | 增加租户同步状态和清单 | 所有同步状态、清单及扫描统计 |
| `0004_retrieval_indexes` | 增加上述两个索引 | 只失去这两条查询的索引支持 |

应用的 SQLite 本地模式使用 SQLAlchemy 自动建表。旧版自动建表库若无 `alembic_version` 且已有表，先在副本上比对列、约束、索引和数据，再决定迁移路径。不要向未核对的库直接写版本号。本脚本使用全新 SQLite 文件走完整版本链。

工作室任务、记忆、安全审计和令牌版本保存在 `platform.sqlite3`，按启动时的增量建表逻辑维护。Trace 保存在 `trace.sqlite3`。诊断索引与对照表由诊断存储幂等创建，随 LangGraph 检查点使用其独立数据库。以上状态均不随检索库降级。回退旧应用前要核对旧客户端与撤销校验兼容性，避免旧会话恢复有效。多实例需使用相同认证版本。

## 隔离演练

以下命令从仓库根目录运行。使用已安装产品依赖的 Python。可选的 PG 测试要求本地有安装 pgvector 的 PostgreSQL，目录内包含 initdb、postgres 和 pg_ctl。以普通用户运行，临时目录应有可写空间。

```powershell
python code/agent_workbench/api/verify_migrations.py
python code/agent_workbench/api/verify_migrations.py --pg-bin $localPostgresBin
```

脚本不接受目标连接串。它为 Alembic 提供独立连接，忽略进程现有的 `WORKBENCH_DATABASE_URL`。PG 模式只监听回环地址，使用临时随机认证信息和独立数据目录，先核实服务使用的目录，最后停库。两个模式都会拒绝已有表的库。

1. 升至 0001，插入单条文档和 384 维向量片段。
2. 升至 0003，写入同步状态和失效记录。
3. 升至 head、降回 0003、再次升至 head。逐次核对四类数据、两条新增索引、PG 的 HNSW 及版本号。
4. 仅在这个一次性空白环境内退至 base，核对只剩版本表，再从空库升至 head。检查失败会以非零退出码结束。

## 受控升级和回退

对已有实例先确认目标、备份并在副本上验证恢复，记录当前数据库版本、表行数与扩展版本。连接信息由运行环境安全注入。命令在 `code/agent_workbench/api` 内执行。变更共享环境前需具备相应授权。

- 用 `python -m alembic current` 和 `python -m alembic heads` 确认起点和目标。预期已有检索库的起点为 0003，当前仓库只有一个 head。
- 升级用 `python -m alembic upgrade head`。核对索引和行数，检查健康接口、入库、授权检索、跨租户拒绝、重建与删除。PG 的扩展安装权限和版本需提前满足。
- 当前版本为 0004 且仅需撤销本轮索引时，可在确认目标后执行 `python -m alembic downgrade 0003_document_management`，再核对版本、四类数据和应用读写。如果需要回退更早版本或恢复数据，使用已验证的备份和独立恢复计划，避免在有数据的库运行 `downgrade base`。
