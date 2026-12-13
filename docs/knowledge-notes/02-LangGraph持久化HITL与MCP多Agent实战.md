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

## 7. 迭代二的任务中心、首次启动去重和工具审计

**重新找回诊断**。登录后进入「故障诊断」中的「Agent 任务中心」。`GET /api/incidents/runs?status=pending&limit=5&offset=0` 按最近更新时间倒序返回 `items` 和 `has_more`。租户和账号取自服务端验证过的 JWT，管理员也只能查看自己的诊断。访客无权访问私有任务接口。点击任务可读原建议、审批结果和每个检查点的下一步。

| 列表筛选 `status` | 工作流原始状态 `graph_status` |
| --- | --- |
| `running` 运行中 | 已登记，正在采集或评审 |
| `pending` 待审批 | 已保存建议，等待人工处理 |
| `completed` 已完成 | `completed` 通过或修改后通过，`rejected` 拒绝 |
| `failed` 已失败 | `stopped` 触发停止条件，或 `failed` 执行异常。具体原因见 `stop_reason` |

**避免启动两次**。前端给每次 `POST /api/incidents/runs` 附带 `Idempotency-Key`，即同一次启动重试时重复使用的编号。对照运行给单角色、双角色各用一个编号。浏览器在收到完整响应前按租户、账号和选项暂存启动键。旧客户端省略键时，仍为每次请求创建独立任务。

后端在调用工具前，先把任务写入检查点数据库的 `incident_runs` 表。租户、账号、启动键摘要组成唯一约束。并发请求只有一个能首次写入并执行。首个请求成功返回 201，同键同参数重试会拿到同一会话，执行中返回 202，已有结果返回 200。同键不同参数返回 409。审批沿用原有独立去重逻辑。

**异常恢复**。列表只查当前账号的目录，避免扫描全部检查点。查询时最多修复 10 条超过 5 分钟仍在运行的记录。已有建议或最终检查点就恢复对应状态，缺少完成证据就标记 `execution_interrupted`，不自动重跑模型。旧版检查点只保存会话的单向摘要，首次通过旧链接或原会话编号成功定位后才补进目录。

**MCP 调用**。`incident_tools.py` 给三个内置只读工具分别规定参数、返回结构和超时。客户端与子进程均限制服务为 `payment`，日志上限为 10 条。客户端还检查事件数是否超出本次请求、快照来源是否与服务端配置一致，以及配置值、事件和健康状态是否合法。失败时停止诊断，按拒绝、参数错误、返回错误、超时、协议或传输问题分类。检查点中的 `trace` 保存调用编号、开始时间、策略、工具名、耗时、结果和错误码。请求 Trace 记录工具名、耗时和失败码。审计字段不记录原始参数、密钥或异常正文。

## 8. 迭代三的重试预算和取消

启动接口支持整数 `retry_budget`，默认 1，范围 0 至 2。每次诊断共用一份预算。例如采集已经重试 1 次，预算为 1 时评审再超时就会停止。评审节点重试只执行评审，已经成功的取证和交接保留。取证节点重试会重新执行该节点的只读采集，之前尝试的调用仍计入审计。SDK 自动重试关闭，图内记录 `retries_used` 以及每次重试的节点、原因和预算。

| `failure_kind` | 典型情况 | 处理 |
| --- | --- | --- |
| `recoverable` | 工具忙、连接失败、超时、模型限流或服务端临时异常 | 预算内短暂退避并重试，耗尽后保留最后的错误码 |
| `business_stop` | 证据不足、步骤上限为零 | 不追加外部调用 |
| `permanent_failure` | 工具策略拒绝、返回格式错误、模型配置缺失 | 停止，先修复配置或输入 |

接口沿用 `status=stopped` 和具体的 `stop_reason`，新增上述分类。创建请求返回 201 只表示已创建记录。Trace 的 `business_outcome` 单独标记 `pending`、`stopped:evidence_insufficient`、`stopped:tool_failure` 或 `stopped:model_failure`，同时关联 `run_id`。

任务中心或待审批面板可调用 `POST /api/incidents/runs/{run_id}/cancel`。仅本租户原账号可以取消运行中、评审中或待审批的任务。访客收到 403，跨租户或跨账号收到 404，已结束或已取消的记录收到 409。取消与审批共用线程锁。取消标志先写入目录，后到的运行结果无法覆盖。正在执行的模型或工具请求可能已经发出并计费，工作流会在后续工具、推理、重试前检查取消。进程意外退出后沿用任务中心的过期修复逻辑，避免无人确认时重新调用模型。

## 9. 同快照对照的复核方法

前端选择「两种方式同题对照」。两次 `POST /api/incidents/runs` 使用同一 `comparison_id`，先 `mode=single` 再 `mode=multi`，保留各自的启动键。后端按租户、账号和对照编号预留两个运行编号，要求场景、生成方式、重试预算一致。首次取证写入检查点，第二次读取这份证据，按字段排序后计算规范 JSON 的 SHA-256。快照编号或哈希不一致时返回 409，避免悄悄重新读取变化后的数据。

检查点库同库的 `incident_comparisons` 表由 `incident_index.setup()` 幂等创建，支持 SQLite 和 PostgreSQL。调用 `GET /api/incidents/runs/comparisons/{comparison_id}` 可重新读取原始对照报告，人工修改建议不会重算原始分数。

- `shared` 只记录一次取证的工具调用、耗时和重试数。两个角色方案进入分析时剩余预算相同。单次运行页面保留完整轨迹，比较方案时使用对照报告的分析耗时，排除共享取证和人员等待。
- `single` 和 `multi` 分别记录运行编号、快照编号、证据哈希、关键事实覆盖率、额外工具调用、模型调用、交接数、Token 和分析耗时。任一次模型调用缺少用量时，汇总 Token 显示未知。
- 关键事实覆盖率按原始建议中与证据一致的事件及次数、健康状态、请求超时和连接池上限计算。未生成建议时为未知。字面规则可能漏掉同义改写，也无法判断建议是否正确。

本轮本机独立 PostgreSQL 16.2 测试注入一次采集忙，再通过实际 MCP 子进程读取内置支付演示快照。两组使用同一证据指纹，共调用 3 次工具，单、双角色关键事实均命中 5/5。本地规则模式的模型调用和 Token 都是 0。跨租户读取、取消后审批、审批后取消分别返回 404、409、409。测试数据库已关停。Chrome 在 1366 和 390 像素宽度验证了对照面板，页面横向溢出均为 0 像素。未调用在线模型，不能从该样本推断在线成本或方案优劣。
