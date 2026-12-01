# 故障诊断如何保存进度、采集证据和等待人工审批

## 1. 业务问题与数据流

值班人员收到支付超时告警，先取日志和配置，再评审变更。一个人可以采集和评审，也可以把证据交给第二个角色核对。人工审批可能跨班次，浏览器刷新或 API 重启后仍要找回此前的建议、证据及处理结果。

```text
登录用户 → POST /api/incidents/runs → 服务端分配会话编号
         → 用租户、用户名、会话编号定位私有检查点
         → 无信号 / 步数为零 → 记录停止原因
         → MCP 客户端启动只读子进程并发现工具
         → 读取服务事件、超时与连接池配置、健康状态
         → 单角色直接提出建议，或由采集角色交接给评审角色
         → 保存建议 → interrupt() 暂停，前端展示审批卡
         → 接受原文 / 修改后接受 / 拒绝 → 保存最终状态
         → 可按原会话编号读取进度和历史
```

工作台保留原有流式教学诊断入口。新诊断页默认使用持久化流程。审批记录的是人对建议的决定，实际变更仍由运维另行执行。

## 2. 框架、边界与选型

- LangGraph 的检查点保存每个步骤的状态、待运行节点和中断信息。正式栈使用官方 `PostgresSaver`，本地使用 `SqliteSaver`。图使用同步持久化，写完当前步骤再推进下一步。SQLite 方便离线复现，PostgreSQL 允许多个 API 进程共享进度。
- 图内 `interrupt()` 把建议交给浏览器，恢复时图从该节点重新进入。审批节点在中断前只构造待确认数据。只读采集和模型调用位于此前已保存的节点。若进程刚写完建议就中断，恢复入口先让图进入正式的审批等待点。
- MCP 使用官方 Python SDK 1.30.0 和标准输入输出协议。API 通过 `initialize → list_tools → call_tool` 访问独立进程，客户端只调用约定的三个工具。每次运行只启动一个子进程，三个工具共用会话和同一版本快照。其启动成本计入诊断耗时。
- 采集角色交接 `from / to / summary / evidence_ids`。评审者校验接收角色及全部证据编号，本地模式再核对摘要。图最多执行 2 个角色、1 次交接、3 次只读调用。可选在线模式每角色最多 1 次推理，每次输入正文最多 3072 个 UTF-8 字节，输出申请上限 192 个 Token，SDK 重试为 0。另设图递归上限 6 步。输入字节数是体积护栏，实际 Token 取供应商回报。
- 默认本地规则直接从事件种类、次数、健康状态及配置生成建议，在线模式由操作员设置 `WORKBENCH_INCIDENT_API_KEY`、`WORKBENCH_INCIDENT_MODEL`，兼容网关还可设置 `WORKBENCH_INCIDENT_BASE_URL`。在线服务没返回用量时显示未知并停止；本轮对照使用本地规则，两个角色模式的模型用量都为零。

## 3. 代码、存储和接口定位

| 位置 | 可以核对的内容 |
| --- | --- |
| `code/stage8/incident_change_review_agent/incident_graph.py` | `ReviewState`、`build_review_graph`、角色路由、硬上限和审批节点 |
| `code/stage8/incident_change_review_agent/incident_mcp_server.py` | 只读服务、快照结构、字段白名单、工具审计 |
| `code/agent_workbench/api/incident_runs.py` | 选择存储、发现并调用 MCP、核对租户、审批去重、对照指标 |
| `code/agent_workbench/api/tests/test_incident_runs.py` | 独立进程重启、并发重复审批、越界访问、断点恢复、真实 MCP 与异常分支 |
| `code/agent_workbench/web/src/components/IncidentReviews.vue` | 同题对照、原始快照、审批卡、会话编号和按时间回放 |

SQLite 实库有 `checkpoints` 和 `writes` 表。前者以线程、命名空间、检查点编号标识状态，后者记录任务和步骤的待处理写入。PostgreSQL 由 SDK 维护 `checkpoint_migrations`、`checkpoints`、`checkpoint_blobs`、`checkpoint_writes`。首次连接某个库时，进程获取 PostgreSQL 会话锁后执行 `setup()`，后续请求复用已完成的初始化结果。

| 接口 | 请求 / 响应 |
| --- | --- |
| `POST /api/incidents/runs` | `preset_id` 选 normal、no_signals、step_limit；`mode` 选 single、multi；`provider` 选 local、online。返回会话编号、状态、证据、建议、轨迹和统计 |
| `GET /api/incidents/runs/{id}` | 重新加载当前进度 |
| `GET /api/incidents/runs/{id}/history` | 按时间返回检查点及其下一步、证据、建议；单次读取上限 20 项，覆盖本图的完整有界历史 |
| `POST /api/incidents/runs/{id}/resume` | 传 `decision` 和 `idempotency_key`。选择 edit 时提供 1–1000 字修改文本。相同请求重试返回已保存答案，已处理后的冲突请求返回 409 |

数据库配置读取 `WORKBENCH_INCIDENT_POSTGRES_DSN`；SQLite 可以通过 `WORKBENCH_INCIDENT_DB` 指定文件。运行标识由服务端根据已认证租户、用户和随机会话编号计算。其他租户或同租户的其他用户读取该编号，接口均返回 404。

## 4. 实际命令、结果和测量口径

2026-12-02，从项目根目录执行专项检查。Python 和 npm 安装包均沿用项目声明的版本。

```powershell
.venv/incident/Scripts/python.exe -m pytest code/agent_workbench/api/tests/test_incident_runs.py code/stage8/incident_change_review_agent/test_incident_graph.py -q --basetemp=.venv/incident/pytest-final
Push-Location code/agent_workbench/web
npm.cmd run type-check
Pop-Location
```

后端 **20 passed in 10.56s**；Vue 类型检查运行 `vue-tsc --build`，退出码 0。跨进程测试先在 FastAPI 测试客户端创建待审批会话，再启动新的 Python 解释器打开同一个 SQLite 文件并批准，最后回到旧客户端核对历史和重复提交。双角色完整历史为 running → reviewing → pending → completed。

同一支付超时演示快照、同样 3 种工具、按顺序启动各角色。两次对照都是单次样本。耗时为角色节点实际工作时间之和，包含启动 MCP 和取证，无人员等待；测量先后顺序、文件缓存和主机负载会影响读数。

| 检查点数据库 | 单角色耗时 | 双角色耗时 | 工具数（单 / 双） | 交接数（单 / 双） | 模型 Token（单 / 双） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 本机 SQLite | 1415.572 ms | 1317.189 ms | 3 / 3 | 0 / 1 | 0 / 0 |
| 腾讯云独立限额 PostgreSQL、本机执行 API 和 MCP | 2184.924 ms | 1727.678 ms | 3 / 3 | 0 / 1 | 0 / 0 |

腾讯云验证通过已备份配置后的专用数据库和隧道完成。对每种模式执行创建、批准、重发同一份批准、拉取历史，含隧道、数据库写入和读取的整轮耗时分别是 8720.0 ms、4052.5 ms。两次批准响应一致，最终均只记录一次审批。云端验证中的身份由测试客户端注入，真实 JWT 与访客配额的验证见阶段 3。此处确认的是数据库通路和真实 MCP 执行，使用的是明确标识的演示快照。

在启用 JWT 的工作台复查同一流程，可使用下列 PowerShell 命令，`$base` 和 `$headers` 使用当前实例的地址和登录会话授权头。输出聚焦指标与状态。

```powershell
$run = Invoke-RestMethod "$base/api/incidents/runs" -Method Post -Headers $headers -ContentType application/json -Body '{"preset_id":"normal","mode":"multi","provider":"local"}'
$run.metrics
$approval = @{ decision="approve"; idempotency_key="smoke-"+$run.thread_id } | ConvertTo-Json
Invoke-RestMethod "$base/api/incidents/runs/$($run.thread_id)/resume" -Method Post -Headers $headers -ContentType application/json -Body $approval | Select-Object status
(Invoke-RestMethod "$base/api/incidents/runs/$($run.thread_id)/history" -Headers $headers).snapshots | Select-Object time,status
```

## 5. 踩坑记录与安全护栏

- 登录后服务端计算线程键。客户端只提交业务会话编号，无法指定底层线程键、数据库地址、快照路径、命令或工具地址。访客不能创建或审批运行。修改审批数据仅限该会话所属用户。
- 检查点保证保存状态；并发防重还需要锁住“读旧状态 → 决定是否恢复 → 写审批”。SQLite 使用独立小库的立即写事务，避免持有检查点库本身的写锁；PostgreSQL 用按线程划分的会话锁。断开连接即释放锁。
- MCP 的工具结果可能在 `structuredContent`，也可能在普通文本内容块中编码成 JSON。实测读到了后者，客户端解析两种合法表示。服务端只接收 payment 服务，可选日志条数最多 10；未注册工具、陌生服务和越界条数在协议回归中都会报错。
- 默认数据源标为 `bundled_demo`。部署者若设置 `WORKBENCH_INCIDENT_SNAPSHOT_DIR`，服务端只读取其中由租户摘要派生的 JSON 文件。快照限 32 KiB，并验证事件枚举、数值范围和配置字段。异常文件停止流程并计为工具失败。审计输出工具名、来源和结果，源文件、令牌、授权头及自由文本不写入审计。
- 每个 API 进程同时至多启动一个 MCP 子进程，忙时记录 `diagnostics_busy`。协议会话限 25 秒，每次工具调用限 4 秒。双角色按顺序执行；若在线模型缺配置、无用量信息、超时或输出不完整，则记录停止原因。离线与在线指标可按 `provider` 区分。

## 6. 面试追问

**断电后为什么还能在原位置继续？** 每个步骤用相同的线程键写入持久化检查点。恢复请求重新构图并加载尚未消费的中断，通过 `Command(resume=...)` 给原审批节点传值。独立解释器测试覆盖了从旧进程创建、到新进程执行的完整链路。

**同一份批准在两个浏览器窗口同时提交怎么办？** 恢复接口先按业务线程加锁，再读取最新状态。若已记录的决定、修改内容和幂等键都相同，则直接返回。不同决定在已完成的线程上返回 409。最终历史只有一笔审批。

**两个角色的价值怎么验证？** 固定场景、快照、生成方式和工具边界，比较建议、轨迹、交接次数、耗时与模型用量。本地规则模式验证了交接与审批机制，只跑一次无法证明谁通常更快；评估推理质量和在线成本还需要有标注的样本、多轮重复测试以及真实供应商用量。

**只读工具能获得什么权限？** 父进程只把受控文件位置交给标准输入输出子进程，没有提供远程 shell、任意路径或写配置能力。三个工具读同一份已验证快照，输出经过结构限制的事件、允许的配置数值和健康枚举。

**如果审批后要自动执行外部变更怎么办？** 当前交付的终点是保存人的决定。接入实际执行器需要把变更动作和唯一业务键持久化，并由执行端去重、回传结果；检查点本身不足以保证外部系统只执行一次。
