# cms-tg-ingest

Cloud Media Sync（CMS）的 Telegram 自动入库外挂：把 115 分享、磁力、ED2K 或 HDHive 资源交给 Bot，自动完成 CMS 整理分类、STRM 生成、媒体库移动和 Emby 入库确认。共享 STRM 模式还会创建自有永久分享并在安全门槛满足后清理 115 源文件。

```text
115 分享/磁力/ED2K -> 115 接收或云下载 -> CMS 整理分类 -> 自有永久分享 -> 分享 STRM -> Emby 入库 -> 清理转存源
```

**0.5.2** 起运行时只有一份 SQLite 任务库（`DATABASE_PATH=/data/cms-tg-ingest.db`）和唯一的 TaskRunner 写入者：观察者只入队命令，接收/建分享/同步/删除带不可变 journal，失败后接着跑而不是重做上游。当前镜像 `icekale/cms-tg-ingest:0.5.49`。

它只编排你已经拥有权限的 CMS、115、HDHive 和 Emby 工作流，不提供媒体资源，也不绕过任何服务的权限或风控机制。

## 你可以用它做什么

- **发链接自动入库**：Telegram 接收一条或多条 115 分享、磁力、ED2K 链接，自动去重、排队和处理。
- **CMS 优先**：整理、改名、TMDB 匹配和分类由 CMS 完成，外挂不会用低准确率模型覆盖 CMS 结果。
- **两种 STRM 模式**：shared 模式继续“只入库自有分享 STRM”，使用自己的 115 分享链接生成 STRM 并保留分享；`direct` 使用 CMS 普通同步生成的直链 STRM，不创建自有分享，也不清理源文件。
- **保留 CMS 目录名**：新建分享直接使用 CMS 整理后的规范目录名；历史 `asset-*` 别名任务继续兼容。
- **审核观察可配置**：Web 设置可选择推荐的 10 分钟单检查点、关闭观察或使用环境配置；观察通过后才删除转存源，不取消永久分享。
- **违规保留源文件**：确认分享不可用或命中风险标记时进入人工处理，不自动改名、重建或重复分享，避免误删源文件和触发风控。
- **多目录任务**：一个任务可以包含多个 CMS 整理目标；每个目标独立维护 TMDB、分类、自有分享、CMS 同步、STRM 和 Emby 状态，全部目标完成后才清理 115 接收源，任一目标失败都保留源文件。
- **安全继续整理**：整理冲突任务可在已有接收成功记录的前提下继续整理，不重复接收或创建自有分享。
- **Emby 结果确认**：刷新后检查媒体是否入库，并返回命中的媒体库名称。
- **任务可追踪**：统一任务库记录接收、整理、识别、建分享、STRM、移动、Emby、清理等阶段；TaskRunner 是唯一工作流写入者，普通删除归档并释放分享身份。
- **低频和风控保护**：低频 115 调用，限制扫描预算和重试频率；检测到风控后进入冷却，不连续轰击 115。
- **HDHive 搜索与解锁**：复用 CMS 已授权的单个 HDHive 账号，按 TMDB 匹配影片/剧集、筛选网盘、单条或批量解锁。
- **HDHive 剧集订阅**：可在 Web `/app/hdhive` 或用 `/订阅 <HDHive剧集链接>` 创建订阅，按计划检查新集，费用未知或较高时等待确认。
- **Web 运维台**：查看队列、阶段耗时、健康状态、质量巡检和 HDHive 订阅。
- **AI 运维助手**：以 [pi coding agent](https://github.com/earendil-works/pi-coding-agent) 为基座，覆盖 Web 与 Telegram 两端。Web 管理台「AI 助手」页对话诊断；Telegram 里直接发文字提问即可（免指令，`#任务号 问题` 可聚焦单个任务），也保留 `/助手 [任务号] <问题>` 与 `/诊断` 一键体检。提问自动附上健康状态、任务队列和任务事件的系统快照；任务进入 needs_action 时自动跑 AI 诊断并推送到 TG，结果存任务详情「AI 诊断」卡片。助手拥有 hermes 式长期记忆（跨会话记住你的偏好、纠正和踩过的坑）、**只读查证工具**（实时查任务库、事件流和缺失的分享 STRM，不搜文件、不陪聊）和**执行能力**（经你确认后可直接执行 retry/reprocess/resume_organizing/terminate 等修复动作，与 Web 按钮同源、白名单内、可审计），Telegram 里流式回复、越用越懂这套系统。助手只建议不执行修改类操作，动作建议落到 Web/Telegram 已有入口。需要在容器内配置 pi 凭据（见「AI 助手配置」）。
- **Emby 看板**：独立媒体仪表盘——数据概览（电影/剧集/集数/媒体库数）、我的媒体库（各库代表海报 + 数量）、最近入库海报流，点击直达 Emby 详情/播放。Emby API Key 只在服务端使用，不外泄到浏览器。
- **暗色模式**：Web 管理台跟随系统深浅色，顶栏可手动切换并记住选择；登录页同步适配。
- **CMS 版本检测与一键升级**：Web 设置页「立即检查」对比本地 CMS 版本与 Docker Hub 最新 tag；发现新版可直接「升级」，在容器内完成拉取、重建和 STRM 守卫校验，失败自动回滚。
- **质量人工队列**：Web 和 Telegram 展示规则、风险、尝试次数和脱敏证据；支持确认后执行、重跑、暂缓、忽略和恢复评估。
- **Vue 管理台**：访问根路径 `/` 默认进入 `/app/`；旧 Python 页面和 POST 路由继续保留，旧版概览可从 `/legacy` 回退访问。

> 当前 HDHive 使用 CMS 中的一个 OAuth 授权账号。它支持该账号的免费次数/积分查询和扣费，但尚未实现多个 Telegram 用户分别绑定不同 HDHive 账号。

## 快速部署

### Unraid 推荐方式

1. 确认 CMS 已运行，并准备好 115 Cookie、待整理目录、STRM 根目录和媒体库路径。
2. 在 Unraid 的 `/mnt/user/appdata/cms-tg-ingest/.env` 写入配置。
3. 使用 Docker Hub 完整 Compose 配置，或在 Unraid Compose Manager 中创建 `cms-tg-ingest` 服务，并将镜像设置为 `icekale/cms-tg-ingest:0.5.49`。
4. 拉取固定版本并启动：

```sh
docker compose pull
docker compose up -d --no-build
```

当前项目的 Unraid 示例使用 `8788:8787`，所以 Web 地址通常是：

```text
http://<unraid-ip>:8788/
```

### Docker Compose 本地构建

```sh
git clone https://github.com/icekale/cms-tg-ingest.git
cd cms-tg-ingest
cp .env.example .env
# 编辑 .env 后启动
docker compose up -d --build
```

上面的仓库 Compose 用于本地构建；如果只想使用 Docker Hub 镜像，请使用上一节链接中的完整 Compose，不要同时保留 `build: .`。

本地 compose 默认映射 `8787:8787`，访问：

```text
http://<host-ip>:8787/
```

生产环境建议固定版本号，不要盲目使用 `latest`。镜像支持 `linux/amd64` 和 `linux/arm64`。

### Docker Hub 直接部署

不需要本地构建时，直接使用 Docker Hub 的完整 Compose 配置：

- [Docker Hub 完整 Compose 配置](https://hub.docker.com/r/icekale/cms-tg-ingest)
- [GitHub `.env.example`](https://github.com/icekale/cms-tg-ingest/blob/main/.env.example)

Compose 中的 `env_file: .env` 会加载 Bot、CMS、115、Emby 和 HDHive 配置。Unraid 建议将 `.env` 放在 `/mnt/user/appdata/cms-tg-ingest/.env`，并把宿主机端口映射为 `8788:8787`。

## 使用前提

- 已部署并可访问 Cloud Media Sync。
- CMS 已有可用的 115 Cookie 和待整理目录。
- 已创建 Telegram Bot，并知道自己的 Telegram Chat/User ID。
- 已配置 STRM 目录和媒体库映射。
- 如需 Emby 入库确认，需提供 Emby 地址和 API Key。
- 如需 HDHive，先在 CMS `转存下载 -> 影巢账号` 完成 OAuth 授权。

## 最小配置

复制 `.env.example` 后，至少填写：

```env
TG_BOT_TOKEN=你的 Telegram Bot Token
TG_ALLOWED_CHAT_ID=你的 Telegram 用户或聊天 ID
CMS_BASE_URL=http://192.168.1.10:9527
CMS_USERNAME=你的 CMS 用户名
CMS_PASSWORD=你的 CMS 密码

WORKFLOW_MODE=self_share_sync
STRM_DEFAULT_MODE=shared
P115_COOKIE_PATH=/config/115-cookies.txt
SELF_SHARE_RECEIVE_CID=你的待整理目录 CID
SELF_SHARE_STRM_ROOT=/mnt/user/Unraid/strm/share
SELF_SHARE_OWN_SHARE_PASSWORD=1212
SELF_SHARE_REVIEW_GRACE_SECONDS=86400
SELF_SHARE_REVIEW_CHECKPOINTS_SECONDS=600,3600,21600,86400
SELF_SHARE_REVIEW_LIST_CACHE_SECONDS=300
STRM_LIBRARY_MAP=华语电影=/mnt/user/Unraid/strm/转存/Movie/电影/华语电影,欧美电影=/mnt/user/Unraid/strm/转存/Movie/电影/欧美电影

DATABASE_PATH=/data/cms-tg-ingest.db
# Unified SQLite stays on rollback-journal (DELETE). WAL passed a short Unraid concurrent-reader test, but the app does not enable it.
BACKUP_ENABLED=true
BACKUP_TIME=03:30
BACKUP_TIMEZONE=Asia/Shanghai
BACKUP_DIR=/data/backups
BACKUP_RETENTION_DAYS=14
WEB_ENABLED=true
WEB_HOST=0.0.0.0
WEB_PORT=8787
# Web 认证（推荐用户名密码，与 WEB_TOKEN 二选一）
WEB_USERNAME=admin
WEB_PASSWORD=change-me
WEB_TOKEN=

EMBY_BASE_URL=http://192.168.1.10:8096
EMBY_API_KEY=你的 Emby API Key
EMBY_USER_ID=你的 Emby 用户 ID（可选，留空自动取第一个用户）
```

敏感信息只放在 `.env` 或挂载文件中，不要提交到 GitHub、Docker Hub、截图或 issue。

可选但推荐（增强 Web 体验）：

```env
# 媒体墙海报/评分（Overview 与 Emby 看板降级兜底、历史任务海报补齐）
TMDB_API_KEY=你的 TMDB v3 API Key
# CMS 版本远程检测（Web 设置「立即检查」对比 Docker Hub 最新 tag）
CMS_VERSION_CHECK_ENABLED=true
CMS_UPDATE_IMAGE=imaliang/cloud-media-sync:latest
```

待整理目录也可以在新版 Web UI 的“设置”中查看和修改。Web 保存值写入 TaskStore，优先于 `SELF_SHARE_RECEIVE_CID`，重启后仍保留；点击“使用环境配置”可清除 Web 覆盖并恢复 `.env` 值。该设置同时用于 115 转存和云下载目标目录。

### AI 助手配置

「AI 助手」页面以 [pi coding agent](https://github.com/earendil-works/pi-coding-agent) 为基座（镜像已内置 pi，无需额外安装）。pi 负责模型接入与会话记忆，只需把 pi 的凭据放到数据卷：

1. 在宿主机准备 `pi/agent/auth.json`（可在装了 pi 的机器上用 `pi auth` 导出，或手工按 pi 文档编写）。
2. 挂载到容器：`-v /path/to/pi/agent:/data/pi/agent`（镜像内 `PI_CODING_AGENT_DIR=/data/pi/agent`）。
3. 重启后打开 Web 管理台「AI 助手」页面即可提问；pi 未配置时接口返回 503 并提示。

可选环境变量：`PI_ASSISTANT_BIN`（pi 路径，默认 PATH）、`PI_ASSISTANT_MODEL`（默认用 pi 配置的默认模型）、`PI_ASSISTANT_TIMEOUT`（单次调用超时秒数，默认 120）、`PI_ASSISTANT_SESSION_DIR`（会话存储目录，默认 `<数据库目录>/assistant-sessions`，自动保留 7 天 / 最多 300 个会话文件）、`PI_ASSISTANT_MAX_CONCURRENCY`（同时最多几个 pi 子进程，默认 3）、`PI_ASSISTANT_QUEUE_TIMEOUT`（排队超时秒数，默认 30，超时回「助手繁忙」）、`PI_ASSISTANT_AUTO_DIAGNOSIS`（设 `0` 关闭 needs_action 自动诊断，默认开启）、`PI_ASSISTANT_AUTO_REPAIR`（设 `0` 关闭诊断后的自动修复，默认开启；terminate/删除永不自动，reprocess 仅非违规且每事件一次）、`PI_ASSISTANT_WATCH_INTERVAL`（巡检间隔秒数，默认 900）、`PI_ASSISTANT_DIAGNOSIS_COOLDOWN`（同一任务自动诊断冷却秒数，默认 21600）、`PI_ASSISTANT_MEMORY`（设 `0` 关闭长期记忆，默认开启）、`PI_ASSISTANT_MEMORY_DIR`（记忆存储目录，默认 `<数据库目录>/assistant-memory`，MEMORY.md 与 hermes 格式兼容，可手工编辑；`/记忆`、`/忘记 <序号>` 或 Web「记忆」按钮可查看与删除）、`PI_ASSISTANT_TOOLS`（设 `0` 关闭 cms-tools，默认开启）。助手隔离运行（`--no-extensions` 等）并加载 cms-tools；Web 对话和 needs_action 巡检诊断均可调 `task_action`（terminate 需本轮明确短确认，自动巡检会话一律拦截）。读工具拒读密钥/凭据/会话/数据库文件；助手连续失败、token 用量和已执行动作可在 `system_stats` 与诊断快照里看到。会话文件保存在数据卷中，可用「新对话」开启新会话。

### 首次启动检查

```sh
docker compose config
docker compose up -d
docker compose ps
docker compose exec cms-tg-ingest python /app/doctor.py
curl http://<host-ip>:8787/api/v1/health
```

Unraid 将上面的端口替换为 `8788`。只有容器显示 `healthy`、健康接口返回 `runner_heartbeat_stale=false` 且 Bot 能收到 `/help` 回复，才算首次部署完成。

## Telegram 怎么用

### STRM 模式

默认模式由 `STRM_DEFAULT_MODE` 控制：

- `shared`：CMS 整理完成后创建自有永久分享，使用 CMS 分享同步生成 STRM，移动入库并按原安全门槛清理源文件。
- `direct`：CMS 普通同步生成直链 STRM，校验后直接移动入库，绝不创建分享或删除 115 源文件。

磁力和 ED2K 云下载任务始终锁定为 `shared`，即使全局默认模式是 `direct`，也不会生成直链 STRM；云任务完成后会把所有输出项移动到待整理目录，再触发 CMS 整理。

Web 的 `/app/` 和 `/api/v1/settings/strm-mode` 可修改默认模式；任务进入建分享、STRM 或之后阶段后模式会锁定，避免同一任务半路切换导致直链/分享 STRM 混用。任务级模式优先于默认值。

新建自有分享会保留 CMS 整理后的规范目录名，例如 `H-黑金-2011-[tmdb=77221]`，不再改成 `asset-*`。分享访问码可在 Web“当前任务”页设置；优先级为 Web 设置、CMS `share_115_sync` 的 `SHARE_115_PASSWORD`、`SELF_SHARE_OWN_SHARE_PASSWORD`、默认 `1212`。Web API 只返回掩码和来源，不返回明文；修改仅影响之后新建的分享，已有任务继续使用各自保存的访问码。

待整理 CID 可在 Web“设置”中修改，也可使用 `SELF_SHARE_RECEIVE_CID`；修改只影响之后的新接收/云下载尝试，运行中的任务继续使用提交时保存的 CID。

### 普通入库

直接发送链接即可：

```text
https://115cdn.com/s/xxxx?password=abcd
magnet:?xt=urn:btih:...
ed2k://|file|example.mkv|10|ED2K_HASH_PLACEHOLDER|/
```

- 115 分享进入接收流程。
- 磁力和 ED2K 进入 115 云下载。
- 两者都会进入 CMS 整理、自有分享 STRM、Emby 和清理流程；云下载输出最多按 3 页、每页 30 项查找，避免无界扫描 115。
- 一条消息可以包含多个链接。

### 常用命令和按钮

| 操作 | 命令/按钮 | 作用 |
| --- | --- | --- |
| 搜索 HDHive | `/搜索` | 通过 TMDB 搜索电影或剧集，再查询 HDHive 资源 |
| 兼容旧命令 | `/hdhive_search` | `/搜索` 的旧命令名，继续支持 |
| 创建订阅 | `/订阅 https://re0.me/tv/<slug>` | 创建 HDHive 剧集订阅，不立即解锁 |
| 订阅管理 | `HDHive 订阅` 或 `/hdhive_subscriptions` | 查看、暂停、恢复、删除、立即检查和确认解锁 |
| 最近任务 | `/status` | 查看当前队列、阶段和操作按钮 |
| 历史记录 | `/history` | 查看最近已处理任务 |
| 健康检查 | `/health` | 查看容器、TaskStore、115 冷却和外部服务状态 |
| 质量巡检 | `/quality` | 查看本地 STRM 和任务问题 |
| 清理历史 | `/clear_history` | 清理已结束的本地历史，不删除媒体文件 |
| 帮助 | `/help` | 查看当前帮助文本 |

### HDHive 搜索与解锁

1. 点击 Telegram 菜单中的 `HDHive 搜索`，或发送 `/搜索`。
2. 输入片名、剧名或 TMDB ID。
3. 选择 TMDB 候选媒体。
4. 查看 HDHive 资源，默认筛选 `115`，也可以切换其他网盘。
5. 点击单条解锁，或选择多个资源后批量解锁。
6. 费用超过自动阈值或费用未知时，点击 `确认解锁`。
7. 成功的 115 链接会自动进入现有入库流程；其他网盘链接只返回给你，不会误提交到 115 流程。

HDHive 配置：

```env
HDHIVE_ENABLED=true
HDHIVE_PROXY_BASE_URL=https://authx.771885.xyz
HDHIVE_TOKEN_CONFIG_PATH=/config/cms-config/hdhive-openapi.json
HDHIVE_SEARCH_SESSION_TTL_SECONDS=900
HDHIVE_AUTO_UNLOCK_MAX_POINTS=20
```

OAuth 文件建议挂载整个 CMS 配置目录，而不是只挂载单个文件，确保 CMS 刷新 OAuth 后外挂能读取新文件：

```yaml
- /mnt/user/appdata/cloud-media-sync/config:/config/cms-config:ro
```

### HDHive 剧集订阅

Web 管理台 `/app/hdhive` 也可以粘贴 HDHive 剧集页面链接，或填写 TMDB 剧集 ID 创建订阅。直接发送 HDHive 剧集页面链接也可以创建订阅：

```text
https://re0.me/tv/<slug>
```

更明确的写法是：

```text
/订阅 https://re0.me/tv/<slug>
```

订阅不会立即解锁。程序每天按配置时间检查新增资源，默认每天 `01:30`（`Asia/Shanghai`）。每一集只选择一个最佳的 115 资源；费用未知或超过阈值时进入待确认状态，点击 `确认解锁` 后才会继续。

#### 剧集智能判断

- 可在 Telegram 按钮或新版 Web UI 设置集数过滤，例如 `S01E01-S01E10,S02`；未填写时默认跳过特殊集 `S00`。
- 多季资源按 `SxxExx` 识别；Emby 已有集数会跳过，不重复解锁。
- 通过 TMDB 完结状态和季集数据进行判断；TMDB 返回完结/取消且预期集数全部达到终态后，订阅标记为“已完结”，第一次完结发一条 Telegram，之后不再每日检查，仍可手动恢复。
- 无法解析季集的资源、费用未知或超过自动阈值的资源只进入待处理/确认状态，不自动解锁。

```env
HDHIVE_SUBSCRIPTION_AUTO_ENABLED=true
HDHIVE_SUBSCRIPTION_TIME=01:30
HDHIVE_SUBSCRIPTION_TIMEZONE=Asia/Shanghai
```

Web 管理页：

```text
http://<unraid-ip>:8788/hdhive
```

新版管理台（根路径会自动跳转到这里）：

```text
http://<unraid-ip>:8788/app/
```

API 位于 `/api/v1/overview`、`/api/v1/tasks`、`/api/v1/health`、`/api/v1/quality` 和 `/api/v1/hdhive`，并提供任务操作、质量报表/设置、历史清理和 HDHive 订阅操作的 POST 接口。它们沿用 Web Token 认证，不返回 Cookie、访问令牌或 115 分享密码。

可查看 OAuth 状态、订阅来源、最近/下次检查、发现/入队/待确认/失败统计，并执行暂停、恢复、删除、立即检查和确认解锁。

## 完整工作流

1. Telegram 收到 115 分享、磁力或 ED2K 链接。
2. 115 分享进入接收目录，磁力/ED2K 进入云下载；随后按任务 STRM 模式执行 shared 或 direct 流程。
3. 外挂等待 CMS 完成整理、改名、TMDB 匹配和分类。
4. 外挂保存 CMS 的标准目录和分类，使用该规范目录创建自己的永久分享。
5. 自有分享即时验证通过后进入异步审核观察期；检查点全部通过后，删除 115 转存源，但不取消自有永久分享。
6. 调用 CMS 分享同步，使用自己的分享链接生成 STRM。
7. 校验 STRM 使用自己的分享码，并实际探测播放端点。
8. 按 CMS 分类把 STRM 文件夹移动或合并到媒体库。
9. 调用 Emby 刷新并确认入库，返回命中的媒体库名称。
10. 任务完成后保留自己的永久分享，清理已确认的转存残留。

**重要安全门槛**：只有在自有分享、STRM marker、媒体库路径、Emby 入库、TaskStore 成功事件和 115 异步审核检查点均满足条件时，程序才会执行安全清理；风控、未知状态、路径不明确或验证失败都会保留源文件。

在 TaskRunner 路径中，自己的永久分享状态验证通过后仍会继续生成分享 STRM、移动和 Emby 入库，但源文件会保留到默认 24 小时观察期结束；后续 STRM 只使用自己的分享链接生成。

## TaskStore 和 Web 管理

### v0.2 Alpha.2：TaskStore 接管新链接

v0.2 的任务引擎让真实 Telegram/CMS 工作流的新自分享链接默认由 TaskStore authoritative runner 执行。Telegram 收到链接后创建 task，并按以下阶段推进：接收、整理、识别、建分享、生成 STRM、移动、Emby、清理。

这意味着 **TaskStore 接管新链接**，不再只是旁路时间线：

- Web 管理页读取 TaskStore，显示当前阶段、等待原因、重试次数和最近错误。
- Telegram 新链接接收回复会返回任务 ID和当前阶段。
- `/status` 和 `/history` 优先读取 TaskStore。
- /status 会附带详情、重试、查 Emby、恢复 STRM、从头重跑按钮。
- Web 任务详情页提供重试、查 Emby、恢复 STRM、从头重跑按钮。
- Web 和 Telegram 使用相同的状态保护和 `TASK_MAX_RETRIES` 重试上限；云任务从头重跑会清除旧的云下载尝试元数据后重新提交。
- Vue 任务详情页和旧任务详情页都保留这些操作，并显示事件时间线、阶段耗时和 115 调用统计。
- /health 会显示 TaskStore 本地队列健康、worker 心跳和 115 风控冷却。
- /quality 会先执行 TaskStore 本地轻量巡检。
- Web `/quality` 页面只读取本地 TaskStore 和 STRM 文件；Vue 和旧版页面都支持本地巡检和只读报表，不扫描 115，默认不入队修复。
- 新链接由 TaskRunner 执行，不再回退旧轮询路径。

关键设置：

```env
DATABASE_PATH=/data/cms-tg-ingest.db
WEB_ENABLED=true
WEB_HOST=0.0.0.0
WEB_PORT=8787
TASK_WORKER_INTERVAL_SECONDS=5
TASK_MAX_RETRIES=3
```

### Web 管理台页面

- **运行概览** `/app/overview`：统计卡（活跃任务 / 需处理 / 锁等待 / 默认 STRM）+ 当前队列，三秒判断系统是否正常。
- **Emby 看板** `/app/emby-board`：数据概览（电影 / 剧集 / 总集数 / 媒体库数）、我的媒体库（各库代表海报 + 数量）、最近入库海报流；点击海报跳 Emby 详情/播放。需要 `EMBY_BASE_URL` + `EMBY_API_KEY`；Emby 不可达时页面显示空态引导，不影响其它页面。
- **当前任务** `/app/tasks`：任务列表（阶段 / 状态 / STRM 模式 / 为什么慢），支持终止与删除。
- **质量巡检** `/app/quality`：本地巡检、只读报表、历史与设置。
- **本地健康** `/app/health`：Runner 心跳、CMS STRM 守卫、直链拦截守卫状态。
- **HDHive 订阅** `/app/hdhive`：订阅管理与解锁记录。
- **实时日志** `/app/logs`：SSE 流式日志，支持级别/关键字过滤。
- **设置** `/app/settings`：STRM 模式、分享审核观察、访问码、待整理目录、CMS 版本检测。

所有页面支持**暗色模式**：默认跟随系统，顶栏太阳/月亮按钮手动切换并记住选择。

## 质量巡检

定时扫描默认关闭。开启后也只生成报表，不会自动重跑或占任务。同一剧集目录里指向任一仍有效自有分享的 STRM 视为健康：

```env
QUALITY_AUTO_ENABLED=false
QUALITY_AUTO_REPAIR_ENABLED=false
QUALITY_AUTO_TIME=02:50
QUALITY_AUTO_TIMEZONE=Asia/Shanghai
QUALITY_AUTO_MAX_TASKS=50
QUALITY_AUTO_115_CHECK_LIMIT=3
QUALITY_ARCHIVE_AFTER_SECONDS=604800
QUALITY_UNFIXABLE_RETENTION_DAYS=0
```

质量巡检只读取本地 TaskStore 和 STRM 文件，检查缺失 STRM、直链 STRM、以及不属于该目录任何仍有效分享的异常文件。它不扫描整个 115 网盘。风控、未知分享状态和路径不安全时只记录问题，不自动删除文件。`QUALITY_AUTO_REPAIR_ENABLED` 默认关闭，不建议打开。

失效 STRM 清理（可选，默认关闭）：转存目录按剧集文件夹复用时会残留旧分享世代的 STRM（`unexpected_strm`）。设置 `QUALITY_STRM_CLEANUP_ENABLED=true` 后，质量页每个任务行出现“失效 STRM”按钮：先预览引用“无存活任务分享码”的文件清单，勾选后显式确认才逐文件删除；直链文件不参与自动清理；删除后若任务问题清空且等待人工，会自动恢复评估。每个文件的操作记录写入任务详情。

## 数据库备份

程序默认每天在 `03:30`（`Asia/Shanghai`）使用 SQLite 在线备份 API 快照 `/data/cms-tg-ingest.db`，保存到 `/data/backups`，默认保留 14 天。备份文件命名为 `cms-tg-ingest-<UTC>.db`；临时快照通过 `PRAGMA quick_check` 后才会原子发布。`/health` 和 Web `/api/v1/health` 只显示最近一次备份的状态、文件数和错误摘要，不显示备份绝对路径或任何凭据。

```env
BACKUP_ENABLED=true
BACKUP_TIME=03:30
BACKUP_TIMEZONE=Asia/Shanghai
BACKUP_DIR=/data/backups
BACKUP_RETENTION_DAYS=14
```

`./data` 已映射到容器 `/data`，不需要新增 volume。首次部署后可检查：

```sh
docker compose exec cms-tg-ingest python /app/doctor.py
docker compose exec cms-tg-ingest sh -c 'ls -lh /data/backups'
```

恢复前先停止容器并备份当前数据库；将快照复制回 `/data/cms-tg-ingest.db` 后再启动：

```sh
docker compose stop cms-tg-ingest
cp data/cms-tg-ingest.db data/cms-tg-ingest.db.before-restore
cp data/backups/cms-tg-ingest-YYYYMMDDTHHMMSSZ.db data/cms-tg-ingest.db
docker compose up -d --no-build
```

备份只覆盖本程序的 SQLite 数据库，不包含 115 Cookie、CMS 配置、媒体文件或 Emby 数据库；这些内容需要按各自服务的方式单独备份。若磁盘或 SQLite 临时故障导致备份失败，程序会写入健康状态并在当天下一次调度 tick 重试，不会等到第二天。

## 路径与风控配置

容器内路径必须和 `.env` 保持一致：

```yaml
volumes:
  - ./data:/data
  - /mnt/user/Unraid/strm:/mnt/user/Unraid/strm:rw
  - /mnt/user/appdata/cloud-media-sync/config/115-cookies.txt:/config/115-cookies.txt:ro
  # 只读挂载数据库所在目录，确保 CMS 的 WAL 提交可见；库路径仍为 /cms/cms-online.db。
  - /mnt/user/appdata/cloud-media-sync/config:/cms:ro
  - /mnt/user/appdata/cloud-media-sync/config:/config/cms-config:ro
```

`CMS_PARENT_CID_CATEGORY_MAP` 用于把 CMS 整理后的 115 父目录映射到分类，`STRM_LIBRARY_MAP` 用于把分类映射到媒体库目录。两者都和个人目录结构相关，不能直接复制别人的 CID。

建议保留这些保护：

```env
P115_MIN_REQUEST_INTERVAL_SECONDS=2
P115_RISK_COOLDOWN_SECONDS=900
MOVE_CONFLICT_POLICY=merge
STRM_STABLE_SECONDS=30
```

115 风控后，程序会暂停新的全局 115/CMS 阶段，避免连续重试。整理目录查找使用分层搜索早停和整理目录扫描预算，降低频繁扫描风险；云任务状态查询最多检查最近 90 个任务，不会无限翻页。HTTP 错误中的 Bot Token、Cookie、API Key、访问码和响应正文会先脱敏再写入错误信息。

## 更新、诊断和回滚

更新固定版本：

```sh
# 先备份 /data 中的 cms-tg-ingest.db 和 .env
docker compose pull
docker compose up -d --no-build
```

从 0.4.x 升级到 0.5.0 必须先用 `scripts/migrate_unified_db.py` 导入遗留 `tasks.db`/`submissions.db`，确认 `write_gate=closed` 且无待执行任务后，再按 `closed → runner_open → open` 打开闸门。打开写入后只向前修，不能回退导出。

查看日志和健康状态：

```sh
docker compose logs --tail=200 -f cms-tg-ingest
docker compose exec cms-tg-ingest python /app/doctor.py
docker compose exec cms-tg-ingest python /app/doctor.py --quiet
```

### 实时日志

- 默认 Compose 使用 `8787:8787` 时，打开 `http://<host-ip>:8787/app/logs`；Unraid 改为 `8788:8787` 时，打开 `http://<unraid-ip>:8788/app/logs`。页面支持重要/错误/全部、关键字和 1000/2000/5000 行筛选。
- “清空”只清空当前浏览器内容，不删除磁盘日志。
- 日志同时输出到 `docker logs` 和 `/data/logs/cms-tg-ingest.log`；当前文件达到 20 MiB 后轮转，保留 4 个备份。
- 容器继续使用现有 `./data:/data` 挂载，不需要增加日志 volume；重启后恢复最近最多 5000 行。
- 配置 `WEB_TOKEN` 时，先通过 `/app/?token=...` 建立 HttpOnly Cookie，再进入 `/app/logs`；EventSource URL 不携带 Token。
- `/api/v1/logs/stream` 是仅供页面读取实时流的内部只读 SSE 端点。
- 日志页支持级别、关键字和来源（logger）过滤；慢客户端丢行时页面会提示并自动重连。
- 可选开启 `LOG_RATE_LIMIT_ENABLED=true`，相同级别+来源+消息 1 秒内只保留一条，减少高频重复日志（默认关闭）。
- AI 分析接口：`GET /api/v1/logs/analyze?lines=500&since_seconds=3600&logger=task_runner&keyword=失败&level=ERROR` 返回结构化日志摘要（错误/告警统计、重复模式、修复提示和最近条目），方便外部 AI 直接分析并调用现有任务/清理 API 修复。
- CMS 版本检测：设置 `CMS_VERSION_CHECK_ENABLED=true` 后，程序定时探测 CMS 版本，出现新版本时通过 Telegram 通知并标记 `update_ready`；可配置 `CMS_UPDATE_IMAGE` 与 `CMS_AUTO_PULL_ENABLED=true` 在检测到新版本时自动拉取镜像。设置页「升级」会在容器内重建 CMS 并校验 STRM 守卫，失败自动回滚。
- Web 设置页新增“CMS 版本更新”配置：可开关检测、设置频率（分钟）、镜像、容器名、Docker Socket 与自动拉取；保存后写入 TaskStore，优先于 `.env`，点击“恢复环境默认”可回到环境配置。

如果任务卡住：

1. 先看 `/status` 或 Web 当前队列，确认卡在哪个阶段。
2. 看 `/health` 的 115 风控冷却和 worker 心跳。
3. 不要连续点击重试；等待冷却结束后再重试当前阶段。
4. 只有确认状态安全时，才使用“从头重跑”或质量修复。

### 恢复、并发与人工任务

- 操作记录为 `started` 或 `uncertain` 时，远端结果未知。程序可能执行只读核对，但会刻意禁止自动重放对应的接收、建分享、CMS 同步、删除或 HDHive 解锁。
- 显式重处理前，先查看 Web 任务详情中的事件时间线，并在数据库副本上查询 `task_operations` 和 `task_events`。例如使用 `sqlite3 'file:/path/to/tasks-copy.db?mode=ro'`，按任务 ID 查询 `operation_type`、`status`、`attempt_count`、`stage`、`message` 和时间字段；确认远端实际状态后再决定是否从头重跑。显式重处理会创建新的操作代次，可能再次产生远端成本。
- Web 和 Telegram 触发的质量巡检、HDHive 全量检查、订阅检查和条目确认共用一个单 worker 后台队列；相同任务键会去重，同时在途任务最多 8 个。
- 只部署一个应用容器。任务 lease 能避免新 worker 抢走仍有新鲜心跳的 claim，并允许 lease 过期后恢复，但这不是通过启动第二个容器提高并发的许可。

回滚到上一版本：

```sh
docker compose down
docker pull icekale/cms-tg-ingest:0.2.48
# 将 compose 的 image 改为 0.2.48
docker compose up -d
```

### 常见问题

| 现象 | 优先检查 |
| --- | --- |
| Bot 没有回复 | `.env` 中的 `TG_BOT_TOKEN`、`TG_ALLOWED_CHAT_ID`，以及 `docker compose logs --tail=200 cms-tg-ingest` |
| Web 显示 Forbidden | 局域网免鉴权时留空 `WEB_TOKEN`；配置了 Token 时使用 `/app/?token=...` 首次登录 |
| 容器不健康 | `/data`、STRM 目录、115 Cookie、`cms-online.db` 是否按 Compose 正确挂载，先运行 `doctor.py` |
| HDHive 显示授权失效 | 在 CMS `转存下载 -> 影巢账号` 重新授权，并确认整个 CMS 配置目录已挂载到 `/config/cms-config` |
| 生成了直链 STRM | 检查 `STRM_DEFAULT_MODE=shared`；任务进入建分享或 STRM 阶段后模式会锁定 |
| 任务变慢 | 查看 `/health` 的 115 冷却、CMS 整理、分享 STRM 和 Emby 等待原因，不要连续点击重试 |

## 开发与发布

本地测试：

```sh
python3 -m py_compile bridge.py doctor.py
python3 -m unittest discover -s tests -q
python3 scripts/typecheck_diff.py origin/main   # 类型检查：只报本次改动行上的问题，需 npx
```

CI 除了跑上面这些，还会在改动行上跑一次 pyright（存量类型债不拦），所以新增代码
带上类型错误会被拦下；想复现就用上面第三条命令。

发布版本通过 GitHub Actions 构建并推送 GHCR 和 Docker Hub：

```sh
git tag v0.2.90
git push origin v0.2.90
```

如果 fork 后要发布自己的 Docker Hub 镜像，在 GitHub Secrets 中配置：

- `DOCKERHUB_USERNAME`：Docker Hub 用户名或命名空间。
- `DOCKERHUB_TOKEN`：Docker Hub access token。

镜像：

```sh
docker pull icekale/cms-tg-ingest:0.5.49
docker pull icekale/cms-tg-ingest:latest
```

## 安全说明

- 不要公开 `.env`、115 Cookie、Telegram Bot Token、Emby API Key、OAuth 文件或 OpenAI/TMDB Key。
- Web 管理台在局域网使用时可以留空 `WEB_TOKEN` 直接访问；如果通过公网、反向代理或不可信网络暴露，必须设置随机 `WEB_TOKEN`。
- HDHive 当前使用 CMS 已授权的单个账号，不要把 OAuth 配置文件复制到公共目录。
- 生产环境固定版本号，不建议盲目使用 `latest`。
- 批量操作前先用一个小体量资源测试完整链路。
- `SELF_SHARE_CLEANUP_AFTER_EMBY=true` 的安全清理依赖 TaskStore authoritative runner；Web 未设置覆盖时按环境配置执行，关闭观察后会在 Emby 入库确认完成时直接删除源文件。

## 相关链接

- GitHub：[github.com/icekale/cms-tg-ingest](https://github.com/icekale/cms-tg-ingest)
- Docker Hub：[hub.docker.com/r/icekale/cms-tg-ingest](https://hub.docker.com/r/icekale/cms-tg-ingest)
- Web 管理页：`http://<unraid-ip>:8788/`
