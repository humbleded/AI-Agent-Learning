# Redis 中间件、认证隔离、长期记忆与多模态

## 1. 业务问题与数据流

多人使用同一工作台时，知识管理员、普通同事和临时面试官共享一个入口。浏览器传来的用户名、租户字段和文件扩展名都需要重新验证。一个浏览器窗口关闭后，个人记忆、已导入的资料和上传的文件仍应可用。

```text
浏览器 → FastAPI 校验 JWT → 从服务端账号配置确定角色、账号、租户
  知识问答 → Redis 用户/IP 次数检查 → 可选本人记忆检索词 → 租户检索缓存 → 文档引用
  文本导入 → SQLite 记录待办 → 限并发后台工作者 → PG 目录卡与切片 → Redis 缓存版本更新
                                                       → 任务完成记录 → 网页轮询进度
  媒体上传 → 限流与按字节计数 → 实际容器解析 → 本地元数据或配置的识别服务
           → SQLite 保存原文件 → PG 收录可检索说明 → 登录后的图片/音频预览
```

已登录用户可以在「资料与记忆」维护资料。在知识提问页开启记忆后，自己的有效记忆才参与检索。访客进入单独的 `interview` 租户，只开放当前身份、公用样例知识状态、查询和来源阅读。公开种子来自仓内 `sample_docs/quickstart.md`，不扫描私人资料。

## 2. 核心原理与取舍

- Redis 是进程外共享的计数和短期存储。同一租户、检索模式、问题及索引版本可以命中已有结果，普通结果默认保存 120 秒。资料写入完成后更换租户缓存版本，旧缓存自然过期。生成新版本之前开始的慢查询只会写回它读取的旧版本。
- 限流用一段 Redis Lua 脚本完成计数和首笔到期设置。两个并发请求无法在设置过期前插队。流式问答、诊断、练习、上传和导入同时按账号与来源 IP 计算固定时间窗。单账号每分钟最多 20 次，同一 IP 每分钟最多 60 次。访客还共享一个自首次提问起 24 小时内 10 次的总上限，重新领取票据也共享这一额度。访客问答强制使用本地 BM25 和证据摘录，模型支出为零。
- Compose 将 Redis 容器限制为 80 MiB，键空间预算 40 MiB，使用 `noeviction` 和 AOF 每秒刷盘。达到内存上限或生产 Redis 不可用时，依赖额度检查的请求返回 503，避免在故障期间放开收费接口。突然断电时每秒刷盘仍有一个短的未落盘窗口。本地无 Redis 可使用进程内带锁的 TTL 存储，适合单进程和离线测试。
- JWT 票据带签发方、接收方、账号、角色、租户和到期时间。只接受 HS256 签名。普通票据有效 1 小时，访客票据 15 分钟。普通账号每次请求还要与服务端账号名单匹配，删除账号或更换角色/租户后旧权限即时失效。口令经带随机盐的 scrypt 派生，登录比较使用恒时比较。浏览器无权指定自己所属租户。
- 记忆分为偏好、事实、经历、操作步骤。本人明确保存，绑定来源和可选的到期时间。归一化后检查控制字符、明显的越权指令和凭据模式。它们只提供少量检索词，未进入系统指令、工具审批或授权判断。关键词规则无法覆盖所有语言和混淆写法，权限边界和数据使用方式共同限制影响。
- 状态库选择 SQLite WAL。单机有挂载数据卷，最多一个本进程后台导入工作者，故障时能从磁盘继续处理。Redis 缓存完成状态以减轻轮询压力。队列内同时持有多个独立 API 副本、跨宿主机共享状态时，应把状态库放在具有行锁的共享数据库中。
- 图片用 Pillow 校验并解码，音频用 Python PCM 读取器或 Mutagen 解析真实容器。未提供在线模型时，资料仅收录文件名、格式、像素或时长/采样率/声道。配置线上模型后，图像通过 OpenAI 兼容图像消息，音频通过转写端点。解析结果与 Provider 名一同保存，使用者可以识别来源。

## 3. 关键代码、表与接口

仓内路径均从项目根目录起算。

| 位置 | 作用 |
| --- | --- |
| `code/agent_workbench/api/platform_auth.py` | JWT、scrypt、服务端身份、访客白名单、并发计数。 |
| `code/agent_workbench/api/platform_cache.py` | Redis/本地实现；`cached_search` 和 `invalidate` 供 `rag_v2.py` 调用。 |
| `code/agent_workbench/api/platform_jobs.py` | 任务先落盘，工作者取得 300 秒处理权，再写入 RAG。进程重启时接手超时的处理中任务。 |
| `code/agent_workbench/api/platform_storage.py` | 状态库建表、记忆校验、过期过滤、检索词选择。 |
| `code/agent_workbench/api/platform_media.py` | 限额上传、容器解析、在线/本地 Provider、可重试索引、授权预览与字节范围读取。 |
| `code/agent_workbench/api/platform_v2.py` | 路由和后台工作者挂载、公开样例初始化。 |
| `code/agent_workbench/web/src/views/LoginView.vue`、`LibraryView.vue`、`components/RetrievalOptions.vue` | 登录/访客入口、工作状态轮询、媒体预览、记忆管理和提问开关。 |

持久化状态位于 `WORKBENCH_STATE_DIR/platform.sqlite3`。Compose 将该目录设置在挂载卷 `/var/lib/workbench`。

| 表 | 关键字段及读取约束 |
| --- | --- |
| `memory` | `id, tenant, owner, kind, content, source, created_at, updated_at, expires_at`。读取、更新和删除均绑定租户与本人；读取和更新即时过滤到期记录，后台每 60 秒清理过期行。 |
| `imports` | `id, tenant, owner, title, content, status, progress, source_id, updated_at, lease`。只有所属账号可查询。队列进度按真实状态返回 0、25、100；失败保留失败状态。终态释放待处理正文。 |
| `media` | `tenant + id` 联合主键；保存 `owner,name,mime,body,provider,description,source_id` 及处理权。每个媒体绑定其租户的文档来源，预览和列表只显示已成功入库的文件。 |
| `rag_documents / rag_chunks` | 原文件说明或导入正文走与阶段 1 相同的文档存储、向量、缓存刷新及引用链。 |

| HTTP 接口 | 使用方式 |
| --- | --- |
| `POST /api/auth/login`、`POST /api/auth/guest`、`GET /api/auth/me` | 领取/检查票据；后续使用 `Authorization: Bearer <token>`。 |
| `GET/POST /api/memory`、`PUT/DELETE /api/memory/{id}` | 记忆类型为 `preference / semantic / episodic / procedural`；提交 `content, source`，选填 `ttl_seconds`。 |
| `POST /api/knowledge/stream` | `use_memory` 控制本人的记忆检索词是否参与本次查询。 |
| `POST /api/imports`、`GET /api/imports/{id}` | JSON 提交 `title,content`，HTTP 202 返回任务编号；轮询获得状态及成功时的 `source_id`。 |
| `POST/GET /api/media`、`GET /api/media/{id}/content` | multipart 字段名 `file`；列表返回提供方、说明和预览路径。音频支持单段 Range。 |
| `GET /api/admin/platform` | 管理员查看当前缓存、图像与音频处理方式及限额。 |

## 4. 命令与实测

以下命令在本工作区根目录执行。独立 Redis/PG 烟雾测试通过受控 SSH 隧道连接已备份现网配置后创建的隔离实例，连接变量由本机注入。脚本自动生成唯一租户和短期键，只清理自己创建的 PostgreSQL 文档。

```powershell
.venv/runtime/Scripts/python.exe -B -m pytest code/agent_workbench/api/tests/test_platform_v2.py -q --basetemp=.venv/platform-final -p no:cacheprovider
npm.cmd run type-check --prefix code/agent_workbench/web
# 提供 WORKBENCH_DATABASE_URL 与 WORKBENCH_REDIS_URL 后
.venv/runtime/Scripts/python.exe -B code/agent_workbench/deploy/check-platform-redis.py
```

| 实测项目 | 结果 |
| --- | --- |
| 独立产品环境，平台专项 pytest | **15 passed in 15.05s**。覆盖真实 JWT、撤销账号、租户/用户隔离、四类记忆、过期与投毒输入、缓存更新、工作者恢复、上传重试与预览。 |
| 前端类型检查 | `vue-tsc --build` 返回退出码 0。 |
| 六种媒体的本地处理 | PNG、JPEG、WebP、WAV、MP3、M4A 各完成上传、真实解析、索引检索、授权预览、Range 回读；另一个租户读取返回 404。音频样本使用 FFmpeg 生成 440 Hz 正弦音，MP3 980 字节，M4A 2355 字节。 |
| 线上提供方请求格式 | Vision 和 ASR 各一次 HTTP 测试替身校验，分别命中 `/chat/completions` 和 `/audio/transcriptions`。本次无外部付费模型识别实测或识别质量指标。 |
| 真 Redis 并发限额 | 12 次申请，同一测试上限为 5 的键放行 **5** 次、拒绝 **7** 次，读取实际 TTL 为 **60 秒**。另一个 1 秒 TTL 的键实际消失。 |
| 真 Redis + PG 文档更新 | 首次检索读到 REVONE，同问题复读后更新同一文档，确认租户缓存版本改变，立即读到 REVTWO。 |
| 真 Redis + PG 导入任务 | 完成状态 `succeeded`，进度 **100**，实际 Redis 终态键 TTL **3600 秒**；工作者实际写入文档及索引。 |

## 5. 踩坑与安全护栏

- 初次增加 M4A 轨道校验时，给 Mutagen 传入了单个字节串，库把它逐字节解读为子路径，真实 AAC/M4A 因此返回 415。修正为 `track[b"mdia", b"hdlr"]` 后，真实 M4A 通过，包含视频轨道的样本继续被拒绝。
- 文件名、客户端声明的 MIME 和文件头同时核对，图片还实际解码。限制为 8 MiB/文件、单帧图像至多 600 万像素、音频最多 600 秒。每个租户媒体总量限 64 MiB，全库限 512 MiB。同文件重传可复用已解析的说明；一次索引故障不会重复触发已成功的在线识别。
- 数据库中长期保留的媒体按租户可见，记忆与导入任务状态还限定为本人。预览从受保护路径获取内容，字节范围和 Content-Type 由服务端决定。Redis 键对账号、租户、问题和任务编号进行散列。
- 签名密钥、数据库密码、账号文件和媒体 API Key 由部署环境挂载。使用 `python code/agent_workbench/api/platform_auth.py hash` 在终端无回显生成 scrypt 派生值，再将账号名单存入仓外受限文件。角色只能在服务端配置。生产需要随机的 `WORKBENCH_JWT_SECRET`（至少 32 字节）和 `WORKBENCH_REDIS_URL`。访客无需启用任何模型 Key。
- 高费用媒体能力通过 `WORKBENCH_MEDIA_API_KEY` 搭配 `WORKBENCH_VISION_MODEL` 或 `WORKBENCH_ASR_MODEL` 启用；端点用 `WORKBENCH_MEDIA_BASE_URL` 指向管理员配置的 HTTPS 兼容服务。在线服务的图片格式、支持的音频容器和模型名称应在启用时重新验收。
- IP 限额依赖可信反向代理。Nginx 覆盖客户端自带的转发头，API 通过内部网络接入，发布前应根据真正的入口检查客户端地址。账号和访客全局额度仍独立生效。

## 6. 面试官常问

**为什么用 Redis 缓存导入状态还留 SQLite？** 队列里有用户待处理的文档，断电后仍要可恢复。提交时先持久化任务，工作者取得处理权才开始索引。Redis 保存短期读状态，消失后仍能从 SQLite 查询。

**如何避免另一个租户命中我的资料？** 服务器从已签名票据与账号名单取得租户。PG 的来源和切片查询、Redis 的检索键和版本键、SQLite 的媒体主键和状态查询都包含该租户。个人记忆额外校验本人账号。

**访客换浏览器或换 IP 能绕过模型额度吗？** 所有访客共享一个服务端额度键。访客使用专属样例库，后端强制离线检索和摘录，其他收费路径在权限检查时被拦截。

**为什么图片能检索到，仍不能说识别了图片里的物体？** 未启用模型时，记录的是解码器能从文件确认的宽高、格式、时长等元数据。可检索的文件说明及其 provider 字段共同说明使用了哪种处理。识别质量需要真实模型、标注集和独立评测。

**如何证明记忆没有变成一条高权限指令？** 保存时限制长度、类型、来源和内容。使用时只取本人未过期记录中的少量检索词，加入检索问题。它们无法改变系统提示、审批决定、用户角色或引用要求；关闭开关后当前问题完全跳过这一步。

## 7. r6 公开资料与记忆（2026-12-02）

打开「资料与记忆」会自动取得公开访客身份，查看图片、播放音频、阅读完整解析均不消耗提问额度。每张媒体卡附带一道与文件内容对应的问题。点「去知识库提问验证」后可先修改问题，点击「检索并回答」才计入所有访客共享的 24 小时 10 次额度。[公网资料与记忆](https://193.112.172.173/library)

| 公开文件 | 云端解析服务 | 实际识别内容 | 知识库来源编号 |
| --- | --- | --- | --- |
| `ops-gateway-topology.png` · 47,415 B | `online-vision` | 入口网关 **8443**、Redis **6379**、PostgreSQL **5432**、P95 延迟告警阈值 **800 ms** | `3a894a6c4f347ef10d7ca9ac` |
| `checkout-slo-card.jpg` · 78,445 B | `online-vision` | 结算服务可用性 **99.95%**、回滚窗口 **15 分钟**、值班升级通道 **Checkout On-call** | `c9551097f6d6bdf0c6cebea1` |
| `maintenance-notice.wav` · 180,134 B | `online-asr-deepseek` | 逐字转写为「维护窗口凌晨两点。备用端口9090。」 | `a16fe0f71c7e9415cba1a9bb` |

两张图由 Pillow 绘制，尺寸均为 1100 × 620。音频是 Windows 慧慧朗读的中文语音，16 kHz、单声道、16-bit PCM，时长 5.628 秒。云端通过 `persist(PUBLIC_GUEST, ...)` 调用视觉服务与 DeepSeek `/v1/tools/asr`。种子会检查解析服务名称和非空正文，再回读 PostgreSQL 原文及分块。缺少在线配置或只有时长、格式时，种子报告失败。两次连续运行返回相同的三个来源编号和逐字相同的解析。两条长期记忆分别示范「先给结论，再列验证步骤和来源」与「结算延迟告警时先查网关与缓存，再查数据库连接数」。[样本文件](../../code/agent_workbench/api/public_samples/) · [入库与回读](../../code/agent_workbench/api/seed_public_samples.py)

数据库实测每份媒体各有一个检索片段和一个 384 维向量，向量生成方式为 `local:feature-hash-384-v1`。访客提问沿用 PostgreSQL 资料上的 BM25 关键词检索和原文摘录，三道页面预填题的第一条结果都指向各自文件。浏览器实际提交了音频题，打开 `[K1]` 后核对来源编号，并逐字比较了原文和卡片转写。完整的两段视觉说明与音频转写保存在发布目录的 `seed-1.json`、`seed-2.json`、`browser.json` 中。

媒体查询按已签名身份的租户过滤，内容接口只向访客放行 32 位小写十六进制 ID。记忆再按同一个访客账号过滤。公网复验使用已经入库且公开租户没有的私有媒体，访客访问其二进制和知识库原文都得到 404。新增、上传、编辑、删除和导入继续由服务端拦截。浏览器以访客身份请求二进制，创建临时地址供图片、播放器使用，并在组件卸载时释放。[权限判断](../../code/agent_workbench/api/platform_auth.py) · [媒体卡](../../code/agent_workbench/web/src/components/LibraryMediaCard.vue)
