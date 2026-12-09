## 0.5.49 - 2026-12-09

- **Runner 租约与命令恢复更可靠**：租约失效后旧 worker 停止领新任务；数据库命令与任务状态在一个事务完成；外部清理结果不确定时保留核查记录，避免重复执行副作用。
- **统一任务身份和追更路径修复**：修复新直链提交、旧 submission ID 映射、workflow phase 持久化及追更子任务的原子创建/幂等；旧子任务身份和媒体字段在重置时正确核验、清理。
- **115 接收与 CMS 索引修复**：目录分页完整覆盖 500 项以上内容；超时与风控转等待/冷却；CMS cloud index 读取 WAL 并区分缺失和查询失败。
- **质量与 STRM 清理加固**：只删除归属明确的 STRM；未知分享、直链混合、文件并发替换、越界路径或复扫错误时保留文件并等待处理。
- **HDHive 解锁加入报价确认**：以服务端最新价格签发一次性确认，变价重新确认；无任务 ID 时保留已解锁结果以便重试，并合并并发 token 刷新。
- **设置、迁移和备份可靠性提升**：凭据原子保存且重启后生效；海报经同源代理；迁移先验证再原子发布；WAL 感知快照及备份轮换在失败时保留有效数据。
- **部署与性能改进**：CMS 升级按指定 Compose 服务校验并支持回滚；正式镜像标签依赖 CI，预发布不覆盖 `latest`；任务和 HDHive 查询批处理，减少重复数据库和远程调用。

## 0.5.48 - 2026-11-01

- **诊断写入不再丢掉正在执行的阶段（线上任务 648）**：整理已经找到目标目录，但助手把诊断写进 metadata 时顺手改了 `updated_at`。这个字段是认领阶段的版本号，一改，成功结果被判过期丢掉，任务留在运行中且认领不再续租。现在任务仍被认领执行时，metadata 补丁只改内容，不改版本号。

## 0.5.47 - 2026-09-22

- **缺的分享 STRM 按季补，不再逐集建分享**：CMS 写下又被守卫删掉的 `/d/` 直链，在目录还在、同一集没有 `/s/` 时记为洞。维护循环按季目录合并成一次分享再写 `/s/`；115 限制分享就整批停下，不继续打。不新建目录。
- **助手收窄到当前运维**：去掉陪聊和文件搜索。分享风控、排除目录、115 限制分享由规则结案，不调模型、不自动重跑。缺 strm 用只读 `strm_holes` 现查，不写进记忆。

## 0.5.46 - 2026-09-20

- **消息不再无声消失（线上事故）**：用户报“20:59 搜索无反应”，取证没有找到任何报错——因为老轮询循环是「先确认、后处理」：`offset = update_id + 1` 在 `handle_update` 之前就赋值，handler 一旦抛异常（发送抖动、SQLite 瞬时锁、115/CMS 异常都算），Telegram 认为该 update 已被消费，消息永久消失且日志里连一行都没有。改为 `dispatch_updates()`：整轮先算出 `next_offset`，失败的消息**不确认**（下一轮原地重投，不再是旧逻辑的“最多等 10 分钟”），同一条 update 连续失败 3 轮才记 `Dropped update payload`（带 update_id / 类型 / 用户文本 / chat_id）后跳过，批次里后续消息照常处理——队列不会被一条毒消息堵死。
- **发送失败不再被误记成无害抖动**：`log_polling_error` 曾把 handler 内部的发送失败（`Cannot reach .../sendRichMessage ... SSL EOF`）当成轮询抖动降级成 WARNING 噪声，因为它与 getUpdates 失败文本一模一样。现在只对 getUpdates 自身的抖动降级，其余一律 `LOG.exception("Polling loop failed")`。
- **搜索异常不再静默吞掉**：`/搜索` 候选查询只捕 `HdhiveSelectionError` / `HdhiveProxyError`，其它异常穿透后同样无声。现在兜底 `except Exception` 记 traceback 并回一条 `HDHive 搜索失败：…`。
- 回归：新增 `tests/test_poll_update_dispatch.py`（7 用例：成功推进、失败不确认、3 轮后跳过并保留 payload、批次继续、抖动分级）与端到端 `test_run_forever_redelivers_update_when_handler_fails`（断言 `get_updates` 收到的 offset 序列是 `None, None, 8`）。

## 0.5.45 - 2026-09-20

- **超长编辑不再把正文丢光**：0.5.44 的 `_telegram_bounded_text` 取的是按行装箱后的第一片，遇到「短标题 + 超长正文」时第一片只有标题——线上 PROBE 实测 9000 字符的正文只剩 `超长编辑…（内容过长已截断）` 15 字符。现在改为按整段文本裁前缀（保留标题与正文，最多 3800 字符 + 截断标注），并新增 `test_edit_message_text_keeps_body_when_heading_is_short` 钉住这个形状。

## 0.5.44 - 2026-09-20

- **超长消息不再整条丢失**：0.5.43 上线后的线上 PROBE 实测到更深的坑——富文本降级成纯文本时，若 `to_plain()` 超过 4096 字符，`sendMessage` 自己会吃 `400 Bad Request: message is too long`（实测 4840 字符必现），异常照旧穿透、消息照旧消失。分片下沉到 `TelegramClient.send_message`：超过上限（按 3800 留余量）自动按行装箱分片，键盘只挂最后一片；所有降级路径最后都走 `send_message`，所以一处修覆盖全部发送方（富文本降级、任务通知、助手回复）。编辑消息和图注只有一条、不能分片，改为截断并标注「…（内容过长已截断）」（图注上限是 1024，单独收口）——宁可少一段，不能整条被拒。

## 0.5.43 - 2026-09-20

- **检索结果不再整条消失**：线上用户搜一下就“没反应”，日志里是 `sendRichMessage` 撞上 `[SSL: UNEXPECTED_EOF_WHILE_READING]`。0.5.42 只给 `/sendMessage` 补了重试，漏了兄弟端点：富文本发送遇到抖动既不重试、也不降级（`_is_rich_format_failure` 明写「抖动不算格式问题 → 上抛」），异常直接穿透到轮询循环，回复就没了。现在所有发送类 POST 共用一个重试外壳 `TelegramClient._post_send`（`sendRichMessage` / `sendMessage` / `editMessageText` / `sendPhoto`），抖动最多试 3 次（退避 0.5s、1.0s）；重试仍失败时富文本**降级为纯文本再发**：排版可以让步，送达不让步。旧断言 `test_network_error_does_not_fall_back` 把「网络错误就别降级」当成了契约，但线上断的是单次抖动（0.5.42 自检时第 1/3 次失败、第 2 次就成功），已改为「重试后仍失败才降级」。
- **删掉一个被同名方法遮蔽的死代码**：`TelegramClient.edit_message_text` 定义了两次，只有 4 参（带 `reply_markup`）的版本生效，3 参那份改它不会有任何效果。新增 `test_edit_message_text_retries_transient_eof` 用 `reply_markup` 钉住 4 参版本，防它复发。

## 0.5.42 - 2026-09-20

- **助手不再因发送失败而“无法工作”**：容器日志里能看到 pi 已经算出回复，却死在回程 — `sendMessage` 抛 `Remote end closed connection without response`，占位消息那一步把整个 try 拽进兜底分支，而兜底分支自己也要 `send_message`，同样断，异常穿到工作线程外面，回复就此丢掉，用户只看到一条“正在分析”再无下文。两层修复：
  - `TelegramClient.send_message` 对可重试的抖动错误（EOF / 连接被关 / 5xx / 超时）最多试 3 次，退避 0.5s、1.0s。HTTP 层刻意不对 POST 重试（`test_post_does_not_retry_transient_network_error`），但发出去的消息丢了就找不回来，所以发送这一层自己补。非可重试错误（如 `chat not found`）仍立即上抛，不放大重试风暴。
  - 确认语与占位消息只是安抚和流式编辑的锚点，不再是硬依赖：发不出去就退化成“最后另发一条”，分析照跑；`work()` 里新增 `deliver()` 兜底，送达失败只记日志（连同回复正文），绝不让发送失败结束助手线程。

## 0.5.41 - 2026-09-19

- **复用已有自有分享不再卡死在清理阶段（线上任务 627、630、631）**：同剧新任务走 `_reusable_dest_own_share` 复用路径时（事件文案「已存在自有 115 分享」），只抄分享码/接收码/链接，不把原任务的 `share_created_at` 带过来；而该字段只有真正创建分享才写入，于是 `cleaned` 阶段 `_advance_share_review` 缺少观察期起点，保守判 invalid 转 needs_action，重新提交/重跑永远在同一位置撞墙（AI 助手 emby→restore→reprocess 三连也修不掉）。现在复用时把 owner 的 `share_created_at` 一并写入新任务 metadata（owner 缺失时维持原有保守拦截）。存量 3 个任务已于 2026-09-19 直接回填 metadata 解卡（回填后全部 succeeded）。
- **审核失败的 needs_action 文案带上真实原因**：单目标「自有分享在异步审核中已变为不可用…」与多目标「自有分享审核失败…」原先一律掩盖 `_advance_share_review` 的具体失败原因（真实原因只埋在 metadata 的 `share_review_error`），人和 AI 助手都会把「缺少 share_created_at」这类本地保守拦截误读成 115 风控。现在文案统一为「自有分享审核未通过（具体原因）…」，TG 推送、Web、助手、人工看到的是同一句真话。

## 0.5.40 - 2026-09-19

- **助手不再被 `grep /` 撑爆会话后连续超时**：读工具加路径笼子（禁止 `/`、`/data`、整个 `/mnt/user`，只许 `/app` 与具体剧目路径）；去掉镜像里没有 `fd` 的 `find`；流式调用用 timer + `killpg` 杀掉挂住的 grep 子进程；jsonl 超过 256KB 自动换新会话。线上一次全盘 grep 把会话喂到 72 万字 / 22 万 token，随后每句都 120 秒超时。

## 0.5.39 - 2026-09-13

- **助手可以安全地删媒体库多余目录、扫 Emby**：新增白名单工具 `library_action`（`delete` / `emby_scan`），仍不给 bash。路径必须落在 `STRM_LIBRARY_MAP` 媒体库根之内；不能删库根、不能删库外、不能删文件、symlink 逃逸拒绝。`delete` 必须用户本轮明确确认（例如「帮我执行」），自动巡检禁止删除。Emby 密钥仍不进 pi 环境，动作脚本需要时从 PID 1 补回。

## 0.5.38 - 2026-09-12

- **不再产生永不调度的幽灵任务（线上 624）**：云任务的 `share_code` 是内部形式 `cloud:ed2k:…`，而它那一行的 `source_key` 是 `ed2k:…`；`TaskStore.upsert_task` 和 `get_or_create_share_task` 靠 `ON CONFLICT(source_type, source_key)` 去重，键不同就命不中既有云行，于是同一个分享又被插了一条 `received` 的新行（`next_run_at` 保持 -1，永远不会被调度，健康检查一直报「不在自动调度队列」）。工作流随后按 `share_code` 查回的仍是先建的那条云行，所以云任务本身照常跑完（线上 623 正常 `cleaned`，624 是空等到人工处理的副本）。现在两处入口在插入前先看同一个 `share_code` 是否已有非 `share` 来源的行：有就直接复用，不再插新行；`ON CONFLICT DO UPDATE` 刷新 url/chat_id 的行为不变，因为那条分支只在既存行本身就是 `share` 行时才会走到。

## 0.5.37 - 2026-09-12

- **关停时收掉后台循环，CI 不再偶发 `Errno 39`**：`bridge.py` 的 `run_forever` 原先不收回三个后台循环（自有分享维护、AI 自动巡检、CMS 版本检查）的线程句柄就走了，线程会拖到测试临时目录被删之后才首次访问数据库——SQLite 于是在原位置重建一个空库文件，清理时报 `Directory not empty`，CI 的 Unit tests 因此随机变红。现在三个循环统一收回句柄并各最多等待 5 秒；`app/cms_updater.py` 的版本检查循环也从「起线程就查库」改为「先等再查库」（否则同样会拖到调用方收掉数据库之后）。
- **测试里 29 处 sqlite 连接不再泄漏**：`with sqlite3.connect(...)` 只提交/回滚事务、并不关闭连接，测试跑完会累积大量未关连接；改为显式关闭（也是 CI 偶发红色的成因之一）。
- 改动行的类型门禁：CI 新增一步只对本次改动的新增/修改行跑 pyright，存量类型债不拦，避免新代码继续累债（`scripts/typecheck_diff.py`）。

## 0.5.36 - 2026-09-12

- **分享升级提示不再只说一个状态码**：死分享的 `share_unavailable_reason` 现在带上 115 自己的用词与能否申诉——`share/snap` 的 `forbid_reason` / `user_appeal.can_appeal`，`share/slist` 的 `share_state_text` / `can_appeal`（线上实测有分享报“违规”“暴恐涉政”，且只有部分可申诉）。原先文案只显示裸状态码（`115 分享状态不可用：6`），人工看不出是违规、过期还是被取消。同时删掉两处永远不会命中的 `forbid_reason`/`can_appeal` 取值：真正不可用的分享在 `share_snap` 内部就抛 `P115ShareUnavailableError`，消费方读到的 `status` 里根本没有这两个字段；`share/slist` 也不返回 `forbid_reason`，只有 `share_state_text`。
- **排除目录升级提示能定位到具体文件**：整理时文件落进「冗余/已存在」的人工提示原先只有目录名（`整理到了排除目录「redundant-a」`），人工无从下手。现在补上「具体位置：冗余/剧名」与「涉及文件：…」（超过 5 个显示总数），取自同一轮实时目录树的祖先路径与文件命中。顺带修掉读错键名的缺陷：`folder_path` 返回的是 115 原始项（名称在 `n`），旧代码读 `name`，导致目录名退化成裸目录 id、路径永远为空——改用 `p115_file_name` 统一取值。

## 0.5.35 - 2026-09-12

- **整理阶段不再空转到超时（线上任务 335、445）**：候选目标落在排除目录（冗余/已存在）时，115 搜索索引按 id 往往查不到文件夹记录，`_folder_record_for_dest` 于是在多目标场景下返回 None，旧逻辑当场按“没整理完”返回 INCOMPLETE，任务就此空等到 organizing 超时。现在用实时目录树兑底（`_excluded_dest_ancestor` 走 `folder_path` 向上找排除目录、`_excluded_dest_hit` 再用实时列目录核验文件确实在那儿），认出排除目录就立即升级人工处理并在提示里说明是哪个目录，与 2026-09-05 任务 595 的口径一致。
- **排期只可延后、不可提前**：质量巡检与 AI 自动修复落地命令时，原先把 `next_run_at` 一律写成 0（立即可跑），会把任务已经排好的等待时间抹掉，让任务比排期更早开跑。现在这两类 actor 写入前先过 `automatic_schedule_floor`：任务已有未到点的排期就保持不动（只允许延后），未排期或已过期仍按立即可跑。人工路径（网页 / Telegram / AI 助手）不受限制，点按钮仍即刻执行。

## 0.5.34 - 2026-09-12

- **删除确认不再承诺“永久删除”**：网页任务列表的删除按钮（桌面表格与手机卡片两处）弹出的确认文案写的是“将永久删除本地任务、时间线和操作记录”，但后端 `delete_task_record` 实际调用 `archive_task`，只写 `archived_at` 并取消待执行命令，事件、操作记录和任务行全部保留。归档行仍占据数据库里 80% 的时间线条目（线上 302 条归档任务对应 5223/6533 条事件）。现改为如实描述“记录和时间线仍保留在数据库中”，并补了回归测试防止文案回退。

## 0.5.33 - 2026-09-11

- **修掉彻底清理归档任务时的外键报错**：清理维护接口 `TaskStore.purge_archived_task` 只删 `task_events`、`task_operations`、`task_commands` 三张子表，漏了 `legacy_submission_map`（它的 `task_id` 是 `NO ACTION` 外键且无级联）。任何从旧版迁移过来的任务一旦被彻底清理就抛 `FOREIGN KEY constraint failed`，任务留在归档态、数据删不掉。现在按顺序先删映射行再删任务，并补了回归测试。注：该接口目前仍无网页/TG 入口，本次仅修崩溃。

## 0.5.32 - 2026-09-11

- **死掉的 claim 不再锁住整队**：领任务用心跳 300 秒窗口判定 claim 是否还活着，锁冲突却用默认的 21600 秒（6 小时）。容器升级重启后旧容器的 claim 会滞留，线上实测 335 的旧 claim 同时堵住 410/445/616（等整理锁）和 430（等 115 锁）。现在锁冲突用与领任务相同的心跳窗口，死 claim 最多挡 5 分钟，随后连任务本身一起被回收。
- **锁冲突只认任务当前阶段**：冲突判定先读 holder 元数据里的 `_lock_key`，而那是旧版本写下的值。335 的 `_lock_key` 还是升级前的 `115:global`，于是它明明在整理（只应占 `cms:global`），却把等 `115:global` 的 430 堵了 304 秒。现在一律按 holder 的当前阶段推导锁，元数据不再参与判定。

## 0.5.31 - 2026-09-11

- **修掉「整理阶段占着 115 全局锁」**：`organizing` 只轮询 CMS、完全不碰 115，却和接收/下载/建分享/清理共用 `115:global` 锁。它单阶段最多 defer 30 次，期间整条 115 流水线全被堵住（线上实测：335 在整理，410/432/445/616/430 五个任务排队空等）。现在整理独占 `cms:global`，与 115 阶段可并行，而多个整理任务之间仍串行。

## 0.5.30 - 2026-09-11

- **修掉「等 Emby 确认入库」永久等待**：同一个 tmdb 只要在 Emby 里已经有了别的目录名（如按旧命名建过的 `羊毛战记 (2023) {tmdb-125988}`），Emby 就会把剧集条目的 `Path` 钉在那个旧目录上。旧判定要求条目 `Path` 必须落在本次目标目录内，于是 432 一直 defer（实测 `_defer_count=7`）永远等不到确认。现在除了条目 `Path`，还会看该剧集的分集路径 —— 只要本任务目标目录里确实有分集被 Emby 收录（432 实测 29 集里 19 集如此），就算确认；分集全在别处时仍然继续等。

## 0.5.29 - 2026-09-11

- **通知失败不再拖垮阶段**：Telegram 抖动（实测日志里 55 次 `Cannot reach api.telegram.org`）会让已经落盘的阶段整体判成失败 —— 432 因此停在 `moved`，29 个 STRM 已生成，Emby 确认和源文件清理却没跑。现在阶段内 5 处通知改走 `notify_telegram()`，发不出去只记一条 WARNING，阶段照常完成。
- **助手不再被自己的诊断封死**：风险词嗅探会把助手自己写的诊断回复也扫一遍，而诊断必然复述风险词 —— 432 的 `assistant_diagnosis` 里同时记着 `auto_repair_applied=True`，那份记录反而封死了下一次自愈。现在扫描时排除自身诊断文本。
- **陈旧风险词只说明过去**：分享复验成功后管线会写回 `share_validation_status=valid`，但历史事件里的旧风险词仍在嗅探窗口内，使 410/432 永久卡在「需人工处理」。现在结论性成功值（`valid`/`passed`）优先，文本标记只在没有结论时兜底；`pending`/`unknown` 仍不放行。

## 0.5.28 - 2026-09-11

- **修掉空壳剧集**：115 会给仍然正常的分享打 `have_vio_file` 标记（实测 8 个被标记的分享里 5 个 `share_state=1` 且播放正常），旧逻辑单凭这个标记就判「分享失效」，任务停在分享验证阶段、STRM 一棵都没生成。现在以 `share_state` 为准（`0`/`1`/`true` 即视为可用），标记只在状态缺失时兜底。受影响的任务（618 剑风传奇 2016、410、432）可继续整理。
- **统一判定口径**：原先 8 处各自实现 `have_vio_file` 硬拦截，现统一走 `share_availability()` / `share_unavailable_reason()`，不会只修一处而漏掉其余。真实违规（`share_state=6` 等）仍然拦截并保留源文件。
- **修掉失效回退**：自有分享列表不再把不存在的 `is_collect` 当成违规回退值（含义是「被转存」，不是违规）。

## 0.5.27 - 2026-09-11

- **助手可观测**：`system_stats` 与诊断快照给出助手自身健康（连续失败、token 累计、已执行动作）；`/记忆`、`/忘记 <序号>` 和 Web「记忆」按钮可查看与删除长期记忆。
- **动作可追溯**：pi 通过 `task_action` 执行的动作回写任务诊断 metadata（`auto_repair_source: pi`），巡检不会重做同一动作，任务详情能看到是助手动手的。
- **更安全的自动化**：自动巡检会话硬拦 `terminate`（扩展与脚本双层）；读工具拒读密钥/凭据/会话/数据库文件；确认字只认明确短确认（问句或长句不算）。
- **更省更稳**：pi 子进程并发上限（默认 3）与同会话串行，排队超时回「助手繁忙」；pi 会话文件保留 7 天 / 最多 300 个；快照 health 只留诊断用得上的字段，开放任务列表不再附事件流。
- **清理**：删掉失效的 `PI_ASSISTANT_AUTO_REPAIR_COOLDOWN`（是否重试由「已试动作」判断）。

## 0.5.26 - 2026-09-11

- **巡检诊断打开工具**：needs_action 自动诊断可调 `task_detail` / `task_action`，不再 `--no-tools`。`terminate` 仍需本轮确认字。
- **归属歧义自动继续整理一次**：不再当成分享风险拦截；`have_vio` 仍不自动修。
- **整理跳过广告片**：DDHDTV 等宣传片不参与 dest 绑定，避免假冲突。

## 0.5.25 - 2026-09-11

- **自动巡检不再空转**：同一 needs_action 原因不重复打 LLM（忽略质量巡检时间戳和「已入队」事件）；同一自动修复动作不重做，失败后最多再试一次 `reprocess`，然后停并短通知「仍需人工」。
- **TG 不再推长诊断**：结论只写任务详情；巡检调用 pi 关掉工具。归属歧义任务直接拦截，不再自动继续整理。

## 0.5.24 - 2026-09-09

- **HDHive 订阅 LLM 季集兜底**：正则无法识别且标题/备注有集数线索时，复用现有 OpenAI 推断季号。高置信且季号在 TMDB 季列表才自动入队，否则进入待确认。

## 0.5.23 - 2026-09-09

- **HDHive 官网域名切换**：剧集订阅接受 `https://re0.me/tv/<slug>`，旧 `hdhive.com` 链接仍可用并规范到新域名再抓取页面。
- **订阅季集识别**：标题里的季（`第二季` / `S02`）和备注里的集（`更新至07集`、`第12集`、`E01-E08`）会拼在一起解析，避免多季资源一直落成「无法识别」。

## 0.5.22 - 2026-09-07

- **助手工具失败走 isError**：`cms-tools.ts` 不再把 python 失败吞成普通文本，pi 能看见工具失败。
- **terminate 由 tool_call 拦截**：本轮用户消息（不含系统快照）没有确认字样时直接 block，不再只靠模型自觉。
- **task_id 收成整数**：`Type.Integer` + `prepareArguments`，模型传 `"445"` 不再 schema 失败。
- **动作拒绝不再当崩溃**：`assistant_ops.py` 资格不符 `applied:false` 仍 exit 0；库不存在才 exit 1。
- **工具能打到真库**：`sanitized_env` 放行 `DATABASE_PATH` 与 `CMS_TOOLS_*`。
- **快照变瘦**：开放任务只留 `last_event`，不再每轮塞 15×3 事件；过期工具结果和旧快照在 `context` 里丢掉。
- **输出截断走 pi 内置**：`truncateHead` / `truncateTail` + `AbortSignal`。

## 0.5.21 - 2026-09-07

- **巡检降敏**：默认间隔 2 分钟 → 15 分钟（`PI_ASSISTANT_WATCH_INTERVAL`，秒）。
- **自动修复冷却**：同一任务成功自动修复后 6 小时内不再修（`PI_ASSISTANT_AUTO_REPAIR_COOLDOWN`）。线上 #445 整理超时后反复「继续整理」。
- **自动诊断冷却**：同一任务 6 小时内不因新事件重复诊断（`PI_ASSISTANT_DIAGNOSIS_COOLDOWN`）；已诊断的分享失效任务不再反复打 LLM。

## 0.5.20 - 2026-09-06

- **自动修复空转修复**：分享已变为不可用 / 有风险标记 / 源文件已保留时，不再自动执行任何动作（含 emby/restore）。线上 #430 曾每 2 分钟重复 Emby 检查，入库成功后清源仍失败。
- **诊断失败不再冲掉 auto_repair 记录**：覆盖 metadata 时合并旧字段，避免 #432 因诊断超时被二次 reprocess。

## 0.5.19 - 2026-09-06

- **needs_action 自动修复**：巡检诊断完成后，对安全动作直接入队，减少人工点按钮。
  - 自动执行：`retry`、`resume_organizing`、`emby`、`restore`。
  - `reprocess` 仅执行一次，且事件/诊断含 `have_vio_file`、分享不可用、违规等风险标记时跳过。
  - `terminate` / 删除任务永不自动。
  - 存量已诊断任务也会补修一轮；成功会推送「🛠️ AI 已自动执行 …」到 Telegram，结果写入 `assistant_diagnosis.auto_repair_*`。
- 关闭开关：`PI_ASSISTANT_AUTO_REPAIR=0`（诊断仍可开）。单测覆盖一次性 reprocess、违规跳过、retry 优先。

## 0.5.18 - 2026-09-06

- **修复 task_action 工具路由**：0.5.17 中扩展把动作执行错误地指向了只读脚本（`assistant_read.py: invalid choice: 'act'`），现拆分 READ_SCRIPT/OPS_SCRIPT 两个路由——查询走 assistant_read.py，动作走 assistant_ops.py。线上实测：needs_action 任务 #601 由助手执行 resume_organizing 成功重新入队。

## 0.5.17 - 2026-09-06

- **助手从"只读"升级为"可执行"（修复只读不合理的缺口）**：新增 `task_action` 工具，助手可以对任务执行修复动作——retry（失败点重试）/ reprocess（从头重跑）/ resume_organizing（继续整理）/ emby（重新确认入库）/ restore（恢复 STRM）/ terminate（终止任务）。与 Web 管理台按钮**同一入口**（`app.task_actions.apply_task_action`，自带资格校验与幂等），`actor="AI助手"` 可审计。
- **护栏**：动作白名单硬编码（删除任务记录等破坏性操作不在其中）；系统提示与工具描述强制"先说明、获用户明确同意（最新消息出现确认字样）才可执行，terminate 尤其要确认，执行后如实报告"；动作经 `scripts/assistant_ops.py` 执行（`DATABASE_PATH` 隔离，只开这一条写通道）。
- 部署形态不变：`pi-extensions/cms-tools.ts` + `scripts/` 随镜像分发，`PI_ASSISTANT_TOOLS=0` 仍可整体回退纯快照模式。
- 实测：needs_action 任务由助手执行 retry 后重新入队；生产容器验证通过。单测新增 3 项（终止/幂等/白名单拒绝），后端 1935 项全部通过。

## 0.5.16 - 2026-09-06

- **助手进化：从"看快照的报告生成器"到能自己动手查证的智能体（pi 原生能力放开）**：
  - **只读工具**：随镜像内置 pi 扩展（`pi-extensions/cms-tools.ts`）+ 只读查询 CLI（`scripts/assistant_read.py`），助手可实时调用 `task_detail` / `query_tasks` / `task_events` / `system_stats` 查任务库，配合内置 `read/grep/find/ls` 核实文件——回答前先查证，不再依赖提问瞬间的静态快照。不给 bash/edit/write：不能改代码、改库、执行任意命令。
  - **流式回复（TG）**：`pi --mode json` 的 `text_delta` 事件流接入 Telegram——占位消息随生成进度渐进编辑（≥2.5s 节流），首 token 前保持"正在输入"指示，完成后原位落稿；超长回复自动分段。Web 端保持同步返回。
  - **环境脱敏**：助手子进程环境剥掉 TG/CMS/Emby/115/AI key 等业务密钥（`sanitized_env`），工具与 pi 用不到它们。
  - 人格升级：系统提示明确"能查证、不臆测；既能运维诊断也能正常陪聊"。
- 开关：`PI_ASSISTANT_TOOLS=0` 关闭工具（回退纯快照模式）。
- 单测新增 4 项（工具 argv/关闭回退/环境脱敏/流式解析），助手 37 项、后端全量通过。

## 0.5.15 - 2026-09-06

- **智能助手获得 hermes 式长期记忆**：借鉴 pi-hermes-memory 的设计，助手现在跨会话认识你——每轮对话（TG 与 Web）结束后在后台用 flash 模型提取值得长期记住的信息（用户偏好、纠正、系统事实、失败教训），写入数据卷 `<数据库目录>/assistant-memory/MEMORY.md`（一行一条带日期，与 hermes 文件格式兼容）；下次提问时注入系统提示，助手能引用历史偏好、接受纠正不再重复犯错。
- 防护：密钥/token/密码形态的行永不落盘（secret 过滤）；条目自动去重；超过 6000 字符自动裁剪保留较新记忆；提取调用一次性会话（--no-session），45s 超时，失败静默不影响对话。`PI_ASSISTANT_MEMORY=0` 可整体关闭，`PI_ASSISTANT_MEMORY_DIR` 可自定义存储位置。needs_action 自动诊断不写记忆。
- 单测新增 7 项（注入/提取/去重/密钥拦截/裁剪/异步学习），后端 1928 项全部通过。

## 0.5.14 - 2026-09-06

- **TG 智能助手免前缀**：Telegram 里直接发文字提问即可使用 AI 助手，无需 `/助手` 指令（`#任务号 问题` 格式仍可聚焦单个任务）。兜底路由只在消息既不是链接、指令、追更、HDHive 链接/搜索会话时触发；115/磁力/ED2K 入库、追更、订阅等既有语义不受影响。pi 未配置时保持原静默行为（不刷"未启用"提示）。`/助手` 与 `/诊断` 指令保留。
- 单测新增 5 项（免前缀提问、#任务号聚焦、pi 缺席静默、115 链接不被劫持、追更不进助手），后端 1921 项全部通过。

## 0.5.13 - 2026-09-06

- **助手进程级失败自动重试一次**：容器冷启动后的首次 pi 调用可能撞上 pi 自身 bootstrap 的瞬态失败（线上实测 `spawn git ENOENT` 式崩溃），`run_pi` 现在对非零退出重试一次再放弃——避免首跑失败让任务背上 6 小时诊断退避。超时仍直接抛出不重试。
- 线上已切 `PI_ASSISTANT_MODEL=k4le/gemini-3.8-flash-high`（自建代理，pi models.json 自定义 provider），needs_action 重新诊断验证通过（TG 推送 + metadata 落库均走 Gemini）。

## 0.5.12 - 2026-09-06

- **助手模型切换到 Gemini 3.8 Flash + 运行时修复（线上实测）**：pi 助手改走自建代理（`PI_ASSISTANT_MODEL=k4le/gemini-3.8-flash-high`，供应商在 pi `models.json` 里以自定义 provider 配置）。部署中发现两个运行时问题并修复：① 镜像缺 `git`——pi 某些启动/会话路径会 `spawn git`，alpine 运行时崩溃（spawn git ENOENT），运行时镜像补装 git；② pi 配置目录必须可写（settings.json.lock），compose 挂载从 `:ro` 改为可写。
- 线上验证：容器内 k4le/gemini-3.8-flash-high 真实调用通过；needs_action 任务重新诊断成功写入 metadata。切换模型只需改 `PI_ASSISTANT_MODEL`（格式 `<provider>/<model>`），无需改代码。

## 0.5.11 - 2026-09-06

- **新增内置 AI 运维助手（以 pi 为基座，Web + Telegram 双端）**：基座为 [pi coding agent](https://github.com/earendil-works/pi-coding-agent)（`pi -p --mode json` 非交互模式），pi 负责模型接入、凭据与会话记忆（`--session-id` 跨请求延续对话），本应用负责采集系统快照（健康状态、开放任务 + 最近 3 条事件、可选任务详情）附在提问里。
- **Telegram 接入**：`/助手 [任务号] <问题>` 对话式诊断（后台线程执行不阻塞轮询、回复按 4096 上限分段发送、同一 TG 会话复用同一 pi 会话支持追问）、`/诊断` 一键体检；/help 与菜单按钮同步更新。
- **needs_action 自动诊断（兜底）**：巡检循环（默认 120s）发现进入 needs_action 且原因未诊断过的任务时，自动跑 AI 诊断——结果写任务 metadata（Web 任务详情新增「AI 诊断」卡片）并推送到 Telegram；同一事件只诊断一次，失败 6 小时后才重试，`PI_ASSISTANT_AUTO_DIAGNOSIS=0` 可关闭。
- **安全边界**：助手以 `--no-tools --no-extensions --no-skills --no-context-files` 运行，不接触容器 shell、不受本机编码配置影响；只基于快照做诊断与建议，不执行任何操作（动作建议指向 Web/Telegram 已有能力）。
- **配置**：镜像内置 pi 0.83.0（复用前端构建阶段的 Node 运行时 + libstdc++）；凭据放数据卷 `/data/pi/agent/auth.json`（`PI_CODING_AGENT_DIR` 即 agent 目录本身，镜像已设为 `/data/pi/agent`）。可选环境变量：`PI_ASSISTANT_BIN`（默认 PATH 中的 pi）、`PI_ASSISTANT_MODEL`（默认 pi 配置的默认模型）、`PI_ASSISTANT_TIMEOUT`（默认 120s）、`PI_ASSISTANT_SESSION_DIR`（默认 `<数据库目录>/assistant-sessions`）。pi 未安装/未配置时接口返回 503 并给出安装提示。
- **API**：`POST /api/v1/assistant/chat`（question、session_id、task_id 聚焦任务），会话 ID 由后端生成/校验；Web 助手与 TG 命令共用同一快照构建（`assistant.build_snapshot`）。
- 实测：真实服务器 + 真 pi + 真模型端到端通过——Web 端助手准确指出 needs_action 任务及事件原文原因、给出 reprocess/delete 建议、发现 pending 任务 `next_run_at=-1` 不会被调度；TG 端 `/助手 1 <问题>` 与自动诊断 sweep 均正确产出带依据的诊断并写入 metadata，同一事件不重复诊断；同会话追问记忆正确。单测新增 19 项，后端 1914 项全部通过；前端构建通过。

## 0.5.10 - 2026-09-05

- **AI 端点兼容性修复（Gemini 等非官方端点）**：`_extract_json` 增加 markdown 代码块剥离与首尾大括号截取容错（Gemini 代理忽略 json_schema 且输出被 ``` 包裹）；`identify_media` 字段宽容转换（缺 ok/confidence 字段、media_type 叫 type、年份为数字）；max_output_tokens 300→700（reasoning token 计入上限易截断）。
- 线上实测（gemini-3.8-flash-high + 真实历史中断任务批量验证）：8 个样本端到端 3 个正确识别（蜘蛛侠：纵横宇宙、头号玩家、末日地堡），其余正确拒绝（GTA VI 预告未上映、Cold War 双年份重名、Phoenix 幻觉 id 被词元校验拦截）。

## 0.5.9 - 2026-09-05

- **AI 辅助识别防幻觉加固 + 模型建议**：线上实测发现 LLM 会幻觉出不存在的 tmdb 对应关系（把演唱会视频匹配成同名电影且被 lookup 存在性确认放行）。修正：**清洗标题重搜升为首选路径**（TMDB search 返回的 id 是 TMDB 自己给的）；LLM 的 tmdb_id 降为兜底，且 lookup 标题必须与 LLM 标题有词元交集才采信，任一侧纯中文无法交叉验证时宁缺勿滥。
- **模型建议 gpt-5.4-mini**：实测对比（追龙混淆名案例）——gpt-5.4 深度推理 45s+ 超时失败，gpt-5.4-mini 4s 正确识别（tmdb_id 449043，置信 0.98）。名字清洗任务不需要重推理，快模型又快又准。已通过 AI 设置接口热更新线上模型，无需改 .env。

## 0.5.8 - 2026-09-05

- **AI 辅助识别超时放宽 20s → 45s**：线上实测 gpt-5.4 思考耗时约 14-21s，20s 超时会误伤慢请求导致好名字识别失败（端到端实测 14s 完成：混淆名 → AI 清洗 → TMDB 重搜确认）。

## 0.5.7 - 2026-09-05

- **新增 AI 辅助识别**：资源站混淆名导致 TMDB 识别失败时，在 marker 与原生搜索都失败后调用 LLM 清洗资源名（提取真实标题/年份/类型/TMDB ID），再用清洗结果重搜 TMDB 确认——**TMDB 仍是唯一事实源**，AI 只做名字清洗，幻觉无法污染识别结果（tmdb_id 必须经 TMDB lookup 确认；置信度 <0.6 直接忽略）。
- **性能**：仅 TMDB 两条路径失败后才调用 LLM；专享 20s 超时；同名识别结果（含失败）缓存 6 小时、上限 256 条，任务重试不重复消耗配额。
- **设置页新增「AI 辅助识别」卡片**：启用开关、API Base URL、模型、API Key（脱敏显示），Web 写入存 runtime_state（重启保留）+ 保存热更新运行中的 classifier（无需重启），「恢复环境配置」还原 .env 值。复用 OPENAI_CLASSIFY_ENABLED / OPENAI_BASE_URL / OPENAI_MODEL / OPENAI_API_KEY 环境变量。
- 测试：后端 1893 项全部通过（新增 AI 身份解析 6 项 + AI 凭据 API 2 项）；前端 34 项全部通过。

## 0.5.6 - 2026-09-05

- **整理卡死快速升级（任务 595 事故加固）**：CMS 偶发把接收文件误移进排除目录（冗余/已存在）且日志误报成功，旧逻辑只会按"未整理完"空等 20 分钟再报笼统的"整理超时"。现在 organizing 阶段一旦定位到接入文件位于排除目录，**实时核验**（live 列目录防搜索索引滞后误报）确认后立即转 needs_action，提示指出具体目录与两条处理路径（手动移入媒体库后点「继续整理」/ 不需要则删任务）。核心保护不变：排除目录绝不会被绑定为整理目标。
- 修复 `test_release_metadata` 的版本号硬编码（每次发布必碎），改为 semver 格式断言。
- 测试：后端 1886 项全部通过（新增排除目录升级 2 项 + 语义升级 2 处）。

## 0.5.5 - 2026-09-04

- **新增洗版功能（quality upgrade）**：当库内已有版本质量较低（如 WEB-DL、1080p）时，发现并替换更高质量资源。
  - **手动洗版**：任务详情页新增「尝试洗版」按钮（仅限已成功且有 TMDB ID 的任务）→ 按 TMDB 搜索 HDHive 资源 → 列出严格更优的候选（质量徽章 + 积分 + 网盘类型）→ 两段式积分确认后解锁入队，新任务完成后自动清理旧版本 STRM。
  - **订阅自动洗版**：HDHive 订阅新增「洗版模式」开关。开启后，已入库的集继续监控，发现严格更优资源（如 1080p→2160p、WEB-DL→REMUX）自动解锁入库替换；关闭时保持原有 emby_exists 跳过行为。
  - **质量模型**（`app/release_quality.py`）：从资源名解析分辨率（8k~480p）与片源等级（REMUX > BluRay > WEB-DL > WEBRip/HDTV）；`is_upgrade` 严格比较防止同质量重复解锁；旧版 STRM 清理按「归一化集名分组保留最新」执行，只删早于新任务创建时间的文件，绝不误删新版本。
  - 任务 API 新增 `quality` 字段（分辨率/片源徽章）与 `GET/POST /api/v1/tasks/{id}/wash`；订阅新增 `upgrade_mode` 字段与 `POST /api/v1/hdhive/subscriptions/{id}/upgrade-mode`。
- 测试：后端 1883 项全部通过（新增质量解析/严格比较/旧版清理/洗版路由/订阅洗版路径 20+ 项）；前端 34 项全部通过。

## 0.5.4 - 2026-09-03

- **整理丢掉已消失的接收文件**：intake 里有的文件在 115 上已经删掉时，不再卡住等待 CMS；用剩下的文件绑定已整理目录。
- **接收过滤**：同一 TMDB 片库里已有的文件名、以及整理时记下的已排除文件名，转存时不再接收。分享是整目录时会展开一层再过滤。

## 0.5.3 - 2026-09-01

- **Telegram 底部菜单**：常驻键盘改为搜索、最近任务、订阅；旧按钮文字仍可用。

## 0.5.2 - 2026-08-31

- **接收后不再因 title 崩溃**：adapter `upsert_submission` 不再把 `title` 传给 `upsert_task`，真实 115 入库可以过 `received`。

## 0.5.1 - 2026-08-31

- **doctor 只读检查**：统一库 `runtime_state` 行用 sqlite Row 读取，避免 write_gate=closed 时健康检查崩溃。

## 0.5.0 - 2026-08-31

- **统一任务库**：运行时只使用 `DATABASE_PATH=/data/cms-tg-ingest.db`；TaskRunner 是唯一工作流写入者，观察者只入队命令。`/cms/cms-online.db` 仍是外部 CMS 状态。
- **切库迁移**：从遗留 `tasks.db`/`submissions.db` 一次性导入；写入闸门 `closed → runner_open → open` 单向。打开写入后只向前修，不能回退导出。
- **删除即归档**：普通删除归档并释放分享身份，永久清除需显式 purge。

## 0.4.33 - 2026-08-31

- **关闭竞争写入**：engine 模式不再由 self-share maintenance 移动/恢复任务文件，失效分享探测只记录观察，自动质量修复暂时只读。
- **447 单调收敛**：`strm_ready` 在源目录已消失但目标目录已验证为自有分享 STRM 时，按已完成移动继续，不再误判为等待源目录。

## 0.4.32 - 2026-08-30

- **重跑复用已接收状态**：self-share 任务已有成功 `receive_share` 时，完整重跑保留并复用接收快照，不再向 115 重复接收同一分享。
- **整理冲突可继续**：organizing 阶段进入 `needs_action` 后提供 `resume_organizing`，并兼容旧版直达 `needs_action` 的整理任务。

## 0.4.31 - 2026-08-29

- **重启后重试卡住的建分享**：`create_share` 停在 `started` 超过 15 分钟且 115 上找不到对应分享时，重新发起创建，避免发版重启后一直「等待 115 完成分享创建」。

## 0.4.30 - 2026-08-29

- **同 dest 复用一个自有分享**：多条 ed2k/剧集任务绑到同一个 115 剧目录时，不再各自建分享、各自全量 CMS 同步；已有同目录分享则复用，已同步过的跳过 CMS。

## 0.4.29 - 2026-08-29

- **云下载按文件名认领单集**：同一接收目录里多条 ed2k/磁力完成后，不再把兄弟文件都记成每个任务的产出；能唯一对上任务名时只保留该文件及同名字幕。
- **季目录也能绑 dest**：接收文件已经在 `Season 03` 里时，不再把剧根当成无关目录拒掉；云下载完成后补 `intake_identity`，整理按 fid 定位。

## 0.4.28 - 2026-08-29

- **Telegram 报表排版**：运营表格收窄到 4 列以内，状态中文化并加粗，长路径/错误/来源放进详情，标题更醒目。

## 0.4.27 - 2026-08-29

- **拒绝把冗余/待整理当片库 dest**：单文件被 CMS 丢进「冗余」后，不再把整个剩余目录当成整理目标去建分享、铺 STRM；dest 落在排除目录或其子夹时继续等待整理。

## 0.4.26 - 2026-08-29

- **Telegram Rich Message 运维展示**：HDHive、任务、健康、质量和入队结果使用结构化 Rich Message，保留原有权限、状态机、键盘与 callback 数据；短确认和回退路径继续使用纯文本。
- **Telegram 展示安全加固**：统一对 URL、分享码、接收码、访问凭据、路径和上下文数字 code 做脱敏，补齐 Rich 发送/编辑失败回退及小长度限制测试。

- **整理快照走进发布组季目录**：接收根下子目录里有视频就会记 fid，不再只认 `Season 01` / `第X季`；`D.P.S01.KOREAN.2160p...` 这类季包不会再空转「等待 CMS 整理完成」。
- **空 files 时补拍接收根**：organizing 发现 intake 快照为空会再扫一遍接收根；仍无视频才继续等待，不会按标题误绑旧 dest。

## 0.4.24 - 2026-08-23

- **串行化多目录 CMS 同步**：每个目标等待自己的 STRM 源目录生成后才提交下一个 `share115` 同步，避免 CMS 异步任务互相覆盖。

- **补齐继续整理入口**：Telegram callback 和旧版 Web 任务详情页都可使用安全的 `resume_organizing`；legacy intake identity 也要求每个接收根和文件 ID 有效。

- **兼容旧整理超时 metadata**：即使旧版本的质量终态记录清除了 `_defer_stage`，只要仍有完整接收快照、成功 `receive_share` 且没有任何建分享 operation，也可安全继续整理。

- **支持单任务多目录整理**：每个目标独立识别、创建自有分享、同步 CMS、生成和移动 STRM、确认 Emby 入库；所有目标完成后才统一清理 115 接收源，任一目标失败都保留源文件。
- **安全继续整理**：对已有成功接收记录的整理冲突任务提供 `resume_organizing`，不重新接收、不重复创建分享或改变 operation generation。

- **整理目录冲突不再无限等待**：整理文件被 CMS 分到多个 TMDB 目录时，继续汇总全部接收 fid 后触发现有人工处理保护，不再在第一个部分目录处反复等待。

## 0.4.19 - 2026-08-22

- **整理用 115 `files/get_info` 按 fid 取当前位置**：全文搜索不认数字 fid；改名后的剧集按文件信息里的父目录上溯 dest。

## 0.4.18 - 2026-08-22

- **整理按接收 fid 搜索当前位置**：旧名和错误 TMDB 都对不上时，用 `files[].id` 搜 115；识别跟 CMS dest 目录名走，不再被标题搜索挡住。

## 0.4.17 - 2026-08-22

- **整理按 dest 子项 fid 绑定，不再依赖 CMS 改名前的文件名**：TMDB 目录下列到的视频和季内文件只要 fid 对上就认；旧名搜到无关结果不会卡住。

## 0.4.16 - 2026-08-22

- **整理 dest 按规格补完定位**：无 TMDB 时用 115 路径从季目录上溯到剧根；`dest_id` 仍在且文件还在其下就不再搜索；搜到部分视频后列 dest / 季夹补齐其余 fid。

## 0.4.15 - 2026-08-22

- **整理和清理改为跟踪接收到的视频 fid**：不再用分享 ID 或标题搜索当所有权；电影整夹会绑 CMS 新建的 C- 目录，清理只删待整理/冗余里的接收根。

## 0.4.14 - 2026-08-22

- **修复同时发多条 115 链接时同剧入库会绑错目录、清理误删片库**：Season 根目录用子文件名提前认 TMDB；整理只绑定含本次接收项的目录；片库目录不再当清理目标；片库内容变化后重建自有分享；已 `moved` 仍合并缺季 STRM；分享探测把 302 当成功。

## 0.4.13 - 2026-08-22

- **Telegram 结构化报表改为原生富文本**：`/status`、`/history`、`/metrics`、`/health`、HDHive 订阅列表和质量告警用表格和折叠详情发送；短确认和 `/quality` 一行摘要不变。`sendRichMessage` 不可用时回退纯文本。

## 0.4.12 - 2026-08-21

- **运行概览「当前队列」只列未完成任务**：不再把最近完成的记录顶到队列上；停留在页面时每 15 秒静默刷新。

## 0.4.11 - 2026-08-21

- **管理台按钮对齐**：页头操作与标题垂直居中；表单里「保存 / 添加」与输入同一基线；订阅过滤框和按钮同高；确认框不再把相邻按钮顶歪。

## 0.4.10 - 2026-08-21

- **HDHive 订阅刚完结时发一条 Telegram**：第一次从运行中变为已完结时通知剧名、TMDB 状态和已齐集数，之后不再每日检查；已完结后再手动检查不重发。Web 列表仍显示「已完结」。

## 0.4.9 - 2026-08-21

- **HDHive 单季剧能识别无季号的「更新至 N 集」**：检查时若 TMDB 只有一个正季，把 `更新至01集` 这类备注解析为该季集数，避免绿灯军团这类新剧入库成功后订阅页仍报「无法识别季集编号」。多季剧仍然不猜季号。
- 测试：新增真实备注解析与单季/多季 TMDB 覆盖。

## 0.4.8 - 2026-08-21

- **质量巡检改为身份模型 + 安静报表**：同一 dest+tmdb 下任一仍有效自有分享都算健康，不再用最新一集分享码误报旧集。定时巡检默认可扫不修：不自动重跑/恢复/复检、不推 Telegram 操作队列、不因开启扫描停掉 invalid-share probe、默认不删除不可修复任务记录。Web 质量页以降级批量修复，保留立即巡检和失效 STRM 人工清理。

## 0.4.7 - 2026-08-21

- **Web 可直接添加 HDHive 剧集订阅**：`/app/hdhive` 支持粘贴 `https://hdhive.com/tv/<slug>` 或填写 TMDB 剧集 ID 创建订阅；不调用 HDHive 官网订阅接口，复用现有本地检查、解锁和入库流程。创建后不会立即解锁。
- **CMS 一键升级后写入已安装版本**：成功升级后清除客户端缓存，并把设置页当前版本更新为刚安装的 tag，避免仍显示旧登录版本。

## 0.4.6 - 2026-08-21

- **Web 可直接添加 HDHive 剧集订阅**：`/app/hdhive` 支持粘贴 `https://hdhive.com/tv/<slug>` 或填写 TMDB 剧集 ID 创建订阅；不调用 HDHive 官网订阅接口，复用现有本地检查、解锁和入库流程。创建后不会立即解锁。
- 测试：新增 Web 创建订阅接口与表单覆盖。

## 0.4.5 - 2026-08-19

- **Telegram HDHive 搜索片名可读**：候选消息列出完整片名、年份、类型和 TMDB ID；按钮只留 `序号. 片名`，超长末尾 `…` 且不超过 64 字；点进资源页后标题带上刚选的片名，不再只显示 `movie / TMDB 550`。
- 测试：后端 1508 项全部通过。

## 0.4.4 - 2026-08-19

- **管理台可访问与窄屏**：设置/质量/HDHive 表单项有可见名称；批量修复先确认；任务按钮改中文；窄屏宽表改卡片，触控目标至少 44px；跳过链接、主导航名称、手切主题同步 `theme-color`。
- **品牌色对齐**：Logo / favicon / 登录页图标与 UI 主色统一为 `#4c5fd5`；辅助字对比度提到 AA。
- 测试：后端 1499 项、前端 32 项全部通过。

## 0.4.3 - 2026-08-19

- **修复 CMS 一键升级把容器建成网络名**：`docker_create_container` 遍历 `Networks` 时复用了参数 `name`，Compose 网络 `cms_default` 覆盖了 `cloud-media-sync`。结果是新建未启动的 `cms_default`，再 start 正式名就 404 并回滚。现网已因此从 `0.4.9.2` 升到 `0.4.9.3`。
- 测试：后端 1499 项、前端 29 项全部通过。

## 0.4.2 - 2026-08-19

- **设置页一键升级 CMS**：发现远程新版后可直接「升级」，经 docker.sock 拉取指定 tag、按现网配置重建容器、校验 STRM 守卫，失败自动回滚；不再需要在 Unraid 手贴 `update-cms.sh`。
- **HDHive 订阅检查诊断**：Web/TG 显示检查结论和跳过原因；没有任务也没有解锁链接的假 `enqueued` 会打回重试，避免订阅看起来已入队却从未入库。
- **修复质量巡检 Telegram 消息刷屏**：点质量消息上的操作按钮（忽略/恢复评估等）时，队列内容未变化（按钮已过期/任务正忙/重复操作）时 Telegram 拒绝相同内容的原地编辑（`message is not modified`），旧逻辑退回发送全新消息——新消息带同样的按钮，再点任意副本又生成一条，形成无限重复刷屏。修复：编辑报 `message is not modified` 时静默跳过，不再补发；其他编辑失败（如消息被删）仍走补发兜底。
- **修复质量巡检通知去重失效**：`should_notify_quality_run` 的 `failed_count` 无条件通知分支绕过了签名去重，同样的失败每次运行都会重复告警。修复：按签名去重（失败计划已包含在签名内）；运行级崩溃（无计划详情）保留按次告警，带 error 文本的崩溃按错误文本去重。
- 测试：后端 1498 项、前端 29 项全部通过。

## 0.4.1 - 2026-08-11

- **设置页新增 Emby / TMDB 凭据写入**：可在 Web 管理台直接配置 Emby 地址、Emby API Key、TMDB API Key 与 Bearer Token，无需改 .env 重启。写入 TaskStore runtime_state（重启保留），保存后**热更新**运行中的客户端（Emby 看板、入库确认、媒体刮削立即生效）；「恢复环境配置」一键还原 .env 值。凭据只返回脱敏形态（`前4****后4`），`_safe_api_value` 增加凭据 payload 透传避免二次掩码。
- 测试：后端 1480 项全部通过（新增凭据保存/清除/热更新/校验 4 项）。

## 0.4.0 - 2026-08-11

- **Emby 看板媒体库改横版横幅卡片**：媒体库根图是横向品牌横幅（实测 800×450 = 16:9），之前套用电影/剧集竖版 2:3 海报框不适合。媒体库卡片改为 16:9 横版海报框 + 两排 grid 铺开（1280 宽每排 4 个，8 库正好 4+4 一眼看全），最近入库仍保持竖版横向流。

## 0.3.9 - 2026-08-11

- **修复 os 级守卫被 `dir_fd` 旁路致三删（哑舍 2025）**：任务 #378 提交后 CMS `auto_tidy` 消费哑舍转存源删除事件，rmtree 删除 `转存/TVCN/Y-哑舍`（2026-08-11 21:00，守卫零日志）。根因：Python 3.12 的 `shutil.rmtree` 删目录内文件走 `os.unlink(entry.name, dir_fd=fd)`——target 只是相对文件名，旧守卫按进程 cwd `open()` 解析失败 → 判定"非 self-share"放行。修复：`_strm_is_self_share` 支持 `dir_fd`，用 `os.open(name, O_RDONLY, dir_fd=fd)` 以目标目录为基准读内容；`os.remove`/`os.unlink` 包装器把 `kwargs["dir_fd"]` 传入。目录级误删由 `self_share_health` 巡检兜底恢复。
- 测试：新增 `tests/test_sitecustomize.py` 守卫单测 4 项（真实 `shutil.rmtree` + 模拟 `os.unlink(dir_fd=fd)`；self-share 拦截 / 直链与普通文件照常删除）。后端 1476 项全部通过。

## 0.3.8 - 2026-08-11

- **修复 /api/v1/health 未透传 os 级守卫字段**：v0.3.7 只把 `cms_os_guard` 加进了 `/api/v1/overview` 路由，`/api/v1/health`（Health.vue 实际调用的端点）漏了，导致 Web 健康页看不到「CMS 删除兜底守卫」。补上路由透传 + 路由级回归测试（health 与 overview 都断言三个守卫字段）。
- 测试：后端 1472 项全部通过（新增路由级守卫透传 2 项）。

## 0.3.7 - 2026-08-11

- **修复 CMS STRM 守卫被旁路导致二次误删**：龙族 S03E03 转存库 `/s/` strm 再次被 CMS 增量同步误删（2026-08-11 18:40，任务 372 转存源删除事件延迟消费）。根因：方法级守卫只挂钩 `MediaSync.delete_local_file`，但 CMS 增量同步消费 115 `delete_file` 生活事件的本地删除不走该方法，守卫从未输出过 skip 日志 = 系统性旁路。
- **新增 os 级删除兜底守卫**：sitecustomize.py 在导入期同步包装 `os.remove`/`os.unlink`（进程内一切文件删除的最终咽喉，含增量同步旁路与 `shutil.rmtree` 内部调用），删除 `.strm` 前读内容，指向 `/s/` 自有分享则跳过；方法级守卫改用宽松参数提取（兼容 item_db 对象/dict 行/裸路径）。新 marker `STRM-GUARD os-level delete-protect installed on` 独立检测，verify.sh / doctor.py（`cms_os_strm_guard`）/ Web 健康页同步。
- 线上已部署并实测：CMS 重启后 3 个守卫 marker 全齐、容器内实弹验证 self-share strm 存活；转存库 S03E03 已从 share 目录拷回。
- 测试：后端 1470 项全部通过（新增 os 守卫单测 4 项、doctor/web_api 同步 6 处）。

## 0.3.6 - 2026-08-11

- **修复升级后仍误报有新版**：CMS 上报版本带 `v` 前缀与 `- PRO` 后缀（如 `v0.4.9.2 - PRO`），Docker Hub tag 是纯数字（`0.4.9.2`），字符串比较永不相等 → `update_available` 恒 true。新增 `_version_core()` 提取数字核心比较，升级到同核心即判定无更新。
- **CMS 已升级到 0.4.9.2**：宿主机执行 `update-cms.sh`（带 `CMS_GUARD_FILE=/mnt/user/appdata/cloud-media-sync/config/patches/sitecustomize.py`），守卫验证 PASS + 自动回滚闭环正常；守卫状态 ok:true。
- 测试：后端 1465 项全部通过（新增版本核心比较 2 项）。

## 0.3.4 - 2026-08-11

- **补发 Emby 媒体库封面修复**（v0.3.3 遗漏 `app/clients/emby.py`，线上未生效）：媒体库代表图优先取库根条目的封面（`PrimaryImageItemId` 的 `/Images/Primary`，即 Emby 媒体库自己的品牌横幅图），无封面才回退库内最新可加载条目。

## 0.3.3 - 2026-08-11

- **修复 Emby 媒体库封面**：之前用库内最新电影的海报（需真实校验才可用），现优先取 Emby 库根条目的封面（`PrimaryImageItemId` 的 `/Images/Primary`，即 Emby 媒体库自己的品牌横幅图），无封面才回退库内条目。
- **CMS 升级体验**：设置页「立即检查」发现新版后新增「拉取镜像」按钮（后端 `POST /api/v1/cms/version/pull` 通过 docker socket 拉取 `CMS_UPDATE_IMAGE`），成功后显示宿主机升级指引（`docker cp` 拷出 update-cms.sh + 执行含守卫验证/自动回滚的升级命令）。容器切换仍在宿主机完成，守卫验证闭环不被绕过。
- 测试：后端 1462 项、前端 28 项全部通过。

## 0.3.2 - 2026-08-11

- **修复 Emby 看板媒体库代表海报（深层）**：`Images=true` 过滤不可靠（Emby 元数据声称有图但图片文件 404 时仍返回）。改为「取每库最近 5 条 Movie/Series（递归跳过虚拟文件夹子项）→ 对每条真实 HEAD 校验 `/Images/Primary` → 选第一个可加载的」。同时修复嵌套虚拟文件夹库（如 UnraidHD1 的最近条目是子文件夹）取不到媒体条目。线上实测 8 个媒体库海报全部真实可加载（含此前的 Strm亚洲电影、UnraidHD1电影）。
- 测试：后端 1457 项、前端 27 项全部通过。

## 0.3.1 - 2026-08-11

- **修复 Emby 看板部分媒体库无封面**：`library_summary()` 用 `SortBy=DateCreated` 取每库最新条目作代表海报，但最新条目可能是未刮削记录（`/Images/Primary` 返回 404），前端只能降级为文字卡。代表条目查询增加 `Images=true` 过滤，只选真正有海报的条目。线上实测 8 个媒体库（含此前无封面的 Strm亚洲电影、UnraidHD1电影）海报全部可加载。
- 测试：后端 1457 项、前端 27 项全部通过。

## 0.3.0 - 2026-08-11

- **侧栏菜单调整**：Emby 看板移到第二位（概览之后）。
- **主页回归纯运维**：Overview 去掉「最近入库」媒体墙，保留统计卡 + 当前队列；最近入库完全由 Emby 看板承担（数据更真实、点击直达 Emby）。后端历史海报补齐逻辑保留，Emby 看板与设置页仍可用。
- **部署与功能介绍完善**：README 与 Docker Hub 展示文档补充 Emby 看板、暗色模式、CMS 版本远程检测、Web 认证（用户名密码推荐）、完整 Compose（含 docker.sock 挂载说明）、TMDB_API_KEY/CMS_UPDATE_IMAGE 可选配置；镜像标签统一为 0.3.0。
- 测试：后端 1457 项、前端 27 项全部通过（compose 镜像断言改为版本无关正则）。

## 0.2.99 - 2026-08-11

- **登录页品牌化优化**：独立卡片式登录页加入内联品牌 Logo（复用 media vault 图形，未认证时不受 `/app/brand` 静态资源 303 限制）、「入库助手」标题与副标题、品牌色径向渐变背景光晕、细边框卡片 + 柔和阴影、输入框聚焦品牌色焦点环、主按钮 hover 态。亮/暗两套完整适配（跟随系统）。测试断言（`type="password"`、错误文案、`/login` action、session 流程）全部保留。
- 测试：后端 1457 项全部通过。

## 0.2.98 - 2026-08-11

- **修复 Emby 看板两个前端问题**：统计卡空白（`NStatistic` 未从 naive-ui 导入导致渲染为空元素）；媒体库/最近入库海报加载失败时破图（`@error` 未绑定，缺失 `posterFailed` 降级机制）。现统计卡正常显示四项数据，海报失败自动降级为文字卡（与 Overview 媒体墙一致的降级约定）。
- 测试：前端 27 项全部通过。

## 0.2.97 - 2026-08-11

- **修复 Emby 看板 `emby_not_configured`**：v0.2.96 中 `call_maybe_start_web_server` 检测的参数名是 `emby_client`，但 `maybe_start_web_server` 实际参数名是 `emby`，导致 Emby 客户端从未被透传到 WebApp，看板恒返回 `not_configured`。改为 `supports_keyword("emby")` + `kwargs["emby"] = emby`；`maybe_start_web_server` 内部再转 `emby_client` 传给 `start_web_server` → `WebApp`。已用 fake starter 断言两条透传路径均携带 Emby 客户端。
- 测试：后端 1457 项、前端 27 项全部通过。

## 0.2.96 - 2026-08-11

- **新增 Emby 看板**（独立菜单页，参考 TgtoDrive 看板形态）：数据概览（电影/剧集/总集数/媒体库数）、我的媒体库（各库代表海报 + 数量徽标）、最近入库（海报流，点击跳 Emby Web 详情）。后端新增 `GET /api/v1/emby/dashboard` 聚合端点：复用容器内 `EMBY_API_KEY`（**key 不出容器**，海报 URL 由服务端拼成浏览器可直接加载的完整地址），`/Items/Counts` 统计 + `/Library` 媒体库 + `recent_items` 最近入库，60 秒进程内缓存（「刷新」按钮经 `X-Emby-Dashboard-Refresh` 头绕过）。Emby 未配置 → `available:false` 空态引导；Counts 失败 → `emby_unreachable`；单库失败静默跳过。`bridge.py` 将 `emby` 客户端经 `maybe_start_web_server` → `start_web_server` → `WebApp` 注入。
- 测试：后端 1457 项、前端 27 项全部通过（新增 dashboard 4 项 + 前端 api 1 项）。

## 0.2.95 - 2026-08-11

- **修复媒体墙历史任务封面空白**：v0.2.93 之前入库的任务 metadata 只有 `tmdb_id`/`category`，没有 `poster_path`/`vote_average` 等 TMDB 媒体字段，媒体墙全部降级为文字卡。新增 `enrich_task_media_metadata` 按需补齐：Web 读取任务列表时，对有 `tmdb_id` 但缺海报的成功任务，用 TMDB resolver 拉取详情写回 metadata 并持久化（补过不再补，每次最多补齐 12 个限制 TMDB 用量，lookup/持久化失败静默跳过不影响 overview）。`api_tasks` 新增 `media_enricher` 参数，bridge 把 `tmdb_resolver` 经 `maybe_start_web_server` → `start_web_server` → `WebApp` 接线；无 TMDB key 或 resolver 不可用时整体跳过。
- 测试：后端 1453 项全部通过（新增补齐函数 4 项 + api_tasks 集成 2 项）。

## 0.2.94 - 2026-08-11

- **修复 CMS 远程版本检测失败**：`fetch_remote_latest_tag` 用 `quote(repo, safe='')` 构造 Docker Hub tags API URL，repo 中的 `/` 被转义成 `%2F`，Docker Hub 返回 400（图片 pull API 需要 `%2F`，但 tags API 的路径语义不同），导致设置页「立即检查」`remote_version` 恒为空、永远检测不到 CMS 新版。改用 `safe='/'` 保留路径分隔符。新增回归测试捕获请求 URL（断言不含 `%2F`）。
- 测试：后端 1447 项全部通过（新增 URL 构造回归 1 项）。

## 0.2.93 - 2026-08-11

- **全站暗色模式**：Vue 管理台默认跟随系统，顶栏新增太阳/月亮切换按钮（`system/light/dark` 三态，选择持久化到 localStorage `cms-theme`，`[data-theme]` 驱动；首帧内联脚本避免暗色用户闪白）。naive-ui 亮暗两套 `themeOverrides`；`styles.css` 全量重构为 CSS 变量（亮/暗两套 token），日志控制台保持常暗终端风。SSR 旧页面（`/legacy` `/health` `/hdhive` 等）与登录页通过 `prefers-color-scheme` 跟随系统，无需手动切换。
- **首页「最近入库」媒体墙**：运行概览顶部从纯文字列表升级为横向海报墙——TMDB 海报、评分徽标、年份、剧集信息、类型/格式标签、任务状态点，点击直达任务详情。海报加载失败自动降级文字卡、无海报元数据直接文字卡、加载中骨架屏。数据链路：`classify.py` 的 `_normalize_details` 新增 `vote_average`/`release_date` 透传，`apply_tmdb_hint/search_resolution` 把 `poster_path`/`genres`/`overview`/`vote_average`/`release_date` 写入任务 metadata（`_safe_metadata` 透传前端）。历史任务无这些字段会降级为文字卡，新入库任务完整展示。
- **主题色微调**：品牌蓝向现代蓝紫调校准（亮色 primary `#4C5FD5`、暗色 `#8B93FF`，暗色主按钮文字 `#0e0f1a` 保证 WCAG 对比度）；所有颜色过对比度校验（body ≥4.5:1）。
- **修复未登录显示空数据**：`/app/` 下未登录请求被后端 303 到 `/login`，`fetch` 跟随重定向后 status 仍为 200，前端把登录页 HTML 当 JSON 解析得到空数据。现在 `api.js` 检测 `response.redirected && url.endsWith('/login')` → 整页跳转登录页（token 模式的 303 重定向回原路径不受影响）。
- **CMS 版本远程检测**：`CmsVersionChecker` 原来只读运行中容器的当前版本（`cms.get_version()`），从不查询远程，CMS 发布新版后本地版本不变永远"检测不到"。新增 `fetch_remote_latest_tag()` 查询 Docker Hub tags API（跳过 `latest` 取最新 tag，仅支持 `owner/name:tag` 格式，registry 前缀/摘要引用跳过），`check()` 新增 `remote_version`/`update_available` 字段——只提示、不自动 pull、不翻转 `update_ready` 既有语义。设置页「立即检查」与状态行展示「当前版本/远程最新」，检测结果区分本地变化 / 远程有新 / 已最新。需要 `CMS_VERSION_CHECK_ENABLED=true` + `CMS_UPDATE_IMAGE=imaliang/cloud-media-sync:latest`。
- 测试：后端 1446 项、前端 26 项全部通过（新增 CMS 远程检测 5 项 + `_split_image` 6 项、api 登录跳转 2 项、useTheme 5 项）。

## 0.2.92 - 2026-08-09

- **修复云下载任务整理竞态卡死**（任务 375 现场复现）：CMS 整理完成前 organizing 阶段可能通过"近期更新"回退窗口选中**其他任务**刚被 CMS 移入媒体库的目录；在无 TMDB 标识时该目录会被 `_conflicting_folder_owner` 误判为"已被其他 TMDB 任务占用"→ `needs_action` 终态永久卡死（runner 不 claim、重试按钮被引擎禁止）。现在 `_stage_organizing` 采纳目录前用 `CmsCloudDataIndex.folder_contains_cloud_output` 校验"该目录确实包含本任务自己的云输出文件"（CMS 移动/改名不改变 115 fid，沿 `cloud_data.pid` 向上验证归属）；非自有目录一律拒绝并落入现有「等待 CMS 整理完成」defer，CMS 整理完成后下一轮即命中自有目录。持久化的自有目录跳过校验，不改 `_conflicting_folder_owner` 真实冲突语义。
- 测试：1441 项全部通过（新增目录归属校验 4 项 + organizing 归属守卫 3 项）。

## 0.2.91 - 2026-08-09

- **CMS 直链 STRM 拦截守卫**（`scripts/cms-strm-guard/sitecustomize.py`）：媒体库不再出现"先入库直链 strm（`/d/`）、再用共享 strm（`/s/`）替换删除"的中间态。CMS 的 `auto_organize` 会把云文件先落地为媒体库 `/d/` 直链 strm，随后才被 `/s/` 共享 strm 接管——本守卫在 CMS 容器内 monkey patch `MediaSync` 的 strm 写入方法，采用"先写后删"：原方法照常写（不破坏 CMS 状态机），随即校验内容，若指向 `/d/` 直链且路径落在媒体库根目录（`STRM_GUARD_LIBRARY_ROOTS`，默认 `/mnt/user/Unraid/strm/转存`）则立即删除并记日志。与既有删除守卫同模式（幂等安装、惰性轮询、全程 try/except、方法名变化时保守发现 + `STRM-GUARD NOT INSTALLED` 明确日志），CMS 升级走 `update-cms.sh` 时自动验证。
- **验证闭环同步**：`verify.sh` 同时检查删除守卫 + 直链拦截守卫两个 marker；`doctor.py` 新增 `cms_direct_strm_guard` 检查（与 `cms_strm_guard` 共享一次 docker 日志读取）；Web `/api/v1/health` 新增 `cms_direct_strm_guard` 字段，"本地健康"页新增"CMS 直链拦截守卫"标签，失效即标红。marker 可经 `CMS_GUARD_DIRECT_MARKER` 覆盖。
- **建议关闭直链修复循环**：`MEDIA_STRM_REPAIR_ENABLED` 默认注释改为 `false`（`.env.example`）——修复循环会在共享 strm 缺失时用 `/d/` 直链写回媒体库，与直链拦截守卫目标冲突；缺失的 strm 交由现有巡检/重跑机制处理。
- **部署**：CMS 容器 `docker-compose.override.yml` 增加 `STRM_GUARD_LIBRARY_ROOTS` 环境变量；直链拦截守卫直接挂钩模块级 `create_strm_file(file_path, content)`（2026-08 版 CMS 实测：所有 strm 文件都经此函数写出，build_direct / save_file / save_video / sync_file_to_local 均调用它），CMS 升级后若此函数被移除会记 `STRM-GUARD NOT INSTALLED` 明确日志。
- 测试：1434 项全部通过（新增直链守卫 doctor 1 项、web_api 6 项）。

## 0.2.90 - 2026-08-09

- **Telegram 长轮询自适应超时**：部分网络环境（代理/NAT 中间设备）会在 getUpdates 长轮询的空闲窗口掐断连接（`SSL: UNEXPECTED_EOF_WHILE_READING`），导致消息/回调间歇性丢失——HDHive 搜索这类多步交互（搜索→候选→资源→解锁）任一步回调丢失即中断。现在 `TelegramClient` 连续遇到瞬时错误时自动把有效轮询超时降半（30→15→10→5 秒，下限 5s），让连接在设备掐断前返回；连续干净成功后逐步回升。建议配合 `TG_POLL_TIMEOUT=10` 使用。
- 测试：1427 项全部通过（新增自适应超时 3 项）。

## 0.2.89 - 2026-08-09

- **修复 CMS 守卫状态假阳性**：`doctor.py` 与 `web_api.py` 读 CMS 容器日志时 `tail` 从 300 提升到 100000。守卫 marker 只在容器启动时打印一次，而 CMS 日志跨天累积（数千行/天），`tail=300` 会在运行 1-2 天后把 marker 挤出窗口，导致 doctor healthcheck 与 Web UI 误报"守卫未安装"（容器 health 从 healthy 掉到 unhealthy）。
- **修复 `update-cms.sh` 作用域与幂等**：脚本提取目标服务名，`pull`/`up`/回滚重建限定为该服务（未来 CMS compose 增加第二个服务时不会误操作）；`image:` 标签改用 awk 状态机仅在目标服务块内替换（其他服务不动）；修复 awk 吞掉 `services:` 行导致第二次调用（回滚路径）替换失效的问题。`verify.sh` 延迟确认从 30s 放宽到 90s，覆盖 CMS 冷启动 + 守卫安装窗口，避免健康升级被误回滚。
- **CMS 更新流程**：新增 `scripts/cms-strm-guard/update-cms.sh`（备份 compose → 切标签 → pull → 重建 → 验证守卫 → 失败自动回滚）；CMS 固定基线版本后升级显式指定新版本；`sitecustomize.py` 找不到模块/方法时记 `STRM-GUARD NOT INSTALLED` 明确日志、方法改名时自动匹配 delete+local 候选。
- 测试：1424 项全部通过。

## 0.2.88 - 2026-08-08

- **Web 管理台显示 CMS STRM 守卫状态**：`/api/v1/health` 新增 `cms_strm_guard` 字段，通过 docker socket 读 CMS 容器日志确认 STRM 删除守卫是否安装（`installed`/`missing`/`unknown`/`not_applicable`），"本地健康"页新增"CMS STRM 守卫"标签——守卫失效时页面直接标红提示，CMS 更新后无需再手工跑 verify.sh 也能及时发现回归。进程内 60 秒缓存，docker socket 不可用时降级为"状态未知"，不阻塞健康端点。容器名/`docker.sock`/marker 可经 `CMS_GUARD_CONTAINER`/`CMS_GUARD_DOCKER_SOCKET`/`CMS_GUARD_MARKER` 覆盖，工作流模式由 `WORKFLOW_MODE` 决定是否启用检查（`self_share_sync` 才展示）。
- 测试：1424 项全部通过（新增守卫 API 状态 6 项）。

## 0.2.87 - 2026-08-08

- **CMS STRM 删除守卫加固**（`scripts/cms-strm-guard/`）：`sitecustomize.py` 守卫方法改为 `*args/**kwargs` 签名透传，CMS 更新改变 `delete_local_file` 签名时守卫也不会使删除流程崩溃（找不到 `item_db` 则直通原方法）；新增 `verify.sh` 一键验证守卫安装状态（本机或 SSH，含容器重启后的延迟确认）。
- **doctor 增加 `cms_strm_guard` 检查**：通过 docker socket 读 CMS 容器日志，确认 STRM 删除守卫标记存在；CMS 更新导致守卫静默失效时 doctor 报阻塞失败，避免误删回归悄悄回来。docker socket 不可用时降级为"状态未知"（非阻塞）；`CMS_GUARD_CONTAINER` / `CMS_GUARD_DOCKER_SOCKET` / `CMS_GUARD_MARKER` 可覆盖默认值。
- 测试：1418 项全部通过（新增守卫检查 4 项）。

## 0.2.86 - 2026-08-08

- **Web 管理台用户名密码登录**：设置 `WEB_USERNAME` + `WEB_PASSWORD` 后，访问管理台改走 `/login` 表单登录，签发 7 天有效的 HttpOnly SameSite=Strict 会话 Cookie（HMAC 签名，签名密钥进程启动随机生成、登出时轮换使全部旧会话失效）；`WEB_TOKEN` 与用户名密码互斥（同时配置拒绝启动）。未配置任何认证时绑定全网卡仍拒绝启动。原有 `WEB_TOKEN` 方式保持不变。
- 审计修复（配置与安全）：`Config` 数字环境变量改用带变量名的可读报错（`env_int`，原裸 `int()` 报 `invalid literal`）；`parse_bool_env` 对拼写错误的布尔值告警而非静默当作 `False`；HDHive 订阅 `record_check`/`finish_run` 持久化的异常文本递归脱敏（原先绕过日志脱敏直接渲染到 Web 页面，可能泄漏带 token 的 URL）。
- 审计修复（存储卫生）：`quality_auto_run:{date}` 运行记录键 7 天自动清理（原每日一行永久累积）；后台任务快照上限 512 条（逐出最旧已完成项）；115 GET 缓存键不再内嵌完整 Cookie、缓存条目上限 512（过期优先驱逐）。
- 审计修复（并发）：HDHive 集数过滤挂起状态 `_HDHIVE_PENDING_FILTERS` 加专用锁（Telegram 轮询线程与订阅调度线程并发读写）；`set_invalid_probe_enabled` 与关闭时的巡检线程快照共用一把锁，防止并发 Web 请求重复启动巡检或与 shutdown 竞争。
- 审计修复（Web/工具）：前端构建产物（Vite 内容哈希文件名）加 `immutable` 缓存头、SPA 入口 `no-cache`；doctor 审计以 `mode=ro` 只读打开 SQLite（不再产生 journal 或与运行中写锁竞争）；STRM 目录 mtime 无法 stat 时记录日志（原永久判"不稳定"且无提示）；质量描述 `or/and` 混合条件显式加括号防止误读。
- 测试：1414 项全部通过。

## 0.2.85 - 2026-08-08

- 新增 CMS STRM 删除守卫（`scripts/cms-strm-guard/sitecustomize.py`）：CMS 增量同步消费 115 `delete_file` 生活事件时会删除本地对应文件，但它不感知媒体库 strm 已被自有分享 `/s/` 链接接管，导致仍有效的媒体库 strm 被误删（线上 龙族 S03E06 两次被删、Emby 报 `library.deleted`）。守卫以 sitecustomize 注入 CMS 容器，包裹 `MediaSync.delete_local_file`：删除 `.strm` 前读取内容，若指向自有分享链接则跳过删除；直链 `/d/`、普通文件的删除行为不变。安装方式见 `scripts/cms-strm-guard/README.md`（Unraid override 加 `PYTHONPATH=/cms/cms-api:/config/patches`）。
- 审计修复（High）：HDHive 订阅 TMDB-hint 回填改用已定义的 `ShareKey`（原 `_ShareKey` NameError 被吞、提示从未生效）；直链存活探测不再污染 24h 冷却表（确认失效的才记录，避免把仍在播放的直链 STRM 当死链删掉）；115 `share_state` `"0"` 视为有效（与 p115.py 及自有分享流程一致，旧映射可能删掉仍有效分享的 STRM）；探测其他分享时用各 STRM 内嵌的接收码而非当前任务的码，让 `share_still_alive` 保护真正生效；Web 管理台未配置 `WEB_TOKEN` 时拒绝绑定全网卡启动（fail closed，doctor 报阻塞故障）；`serialize_task` 隔离脏 `strm_mode`，单个脏任务不再拖垮整个 task/overview/health API。
- 审计修复（Medium）：`record_event` 不再静默改写已认领 RUNNING 任务的阶段/状态/时间戳，外部状态同步只追加事件、保留 worker CAS 状态，防止阶段重跑重放外部副作用；CMS `share_down` 扫描分页（带边界与同页守卫），旧任务不再卡在 organizing 无限期；备份同日重试计数成功时清零，早期失败计数不再把每日重试永久限制为一次；`cms_cloud_index` 拒绝 `local_path` 越界组件，媒体 STRM 修复不会写到媒体根目录之外；STRM 扫描/移动/指纹/清理路径用 `os.walk(followlinks=False)` 替代 `rglob`（符号链接环/逃逸不再越界递归或打崩阶段），`find_strm_source_dir` 与 `find_recent_library_strm_source_dir` 每个根只遍历一次（O(N²) → O(N)）。
- 测试：1405 项全部通过，新增 claim CAS 持久化、strm 符号链接、路径穿越拒绝、`WEB_TOKEN` 启动拒绝、已认领任务事件守卫等回归用例。

## 0.2.84 - 2026-08-07

- 修复媒体库 STRM 缺失巡检漏检：原实现对 `cloud_data` 的原始查询加了 SQL `LIMIT`，按 fid 排序时可能跳过靠后的真实缺失文件；现改为全量查询后先做存在性检查，再按每轮上限截断修复，保证每一轮覆盖整个媒体库。

## 0.2.83 - 2026-08-07

- 新增媒体库 STRM 缺失巡检：CMS `cloud_data` 标记 `action=STRM, status=1` 的媒体文件若本地 `.strm` 缺失（增量同步误删、人工清理等），CMS 自动整理会因洗版规则跳过重建（线上 龙族 S03E06）。现在按 `MEDIA_STRM_REPAIR_ENABLED`（默认开）、每 6 小时、最多 200 个，从 CMS `DIRECT_115_302_DOMAIN` + pick_code 自动重建缺失 strm。

## 0.2.82 - 2026-08-07

- 修复 HDHive 订阅解锁任务无法识别剧集的问题：订阅解锁入队时把订阅标题（带 `{tmdb-<id>}`）写入任务与提交记录，`_hint_source_name` 优先使用该订阅提示；修复前像 `Season 3（衣柜）` 这类不包含剧名的分享在 organizing 阶段会一直等待 CMS 整理（线上 #372）。

## 0.2.81 - 2026-08-07

- 修复 HDHive 订阅重复解锁：同一订阅发现两个集数范围重叠的资源（如 `S03E01-S03E05` 与 `S03E01-S03E07`）时，范围被更完整资源完全覆盖的那组会标记为 `filtered` 并跳过解锁，不再为同一批集数重复创建任务（线上 #371/#372）。

## 0.2.80 - 2026-08-07

- 自有分享目录恢复守卫：每次成功触发 CMS `auto_organize`（云下载整理或普通 organizing 阶段）后，安排一次一次性延迟校验（15–60 秒），提前执行已有的 `restore_missing_self_share_library_folders` 恢复路径；CMS 增量同步消费积压 115 删除事件误删 `/media/share` 目录时，恢复窗口从 300 秒维护周期缩短到秒级，降低 Emby 误报 `library.deleted` 的概率。模块级去重避免任务突发时重复调度。

## 0.2.79 - 2026-08-06

- 任务续租失败防御：心跳续租失败时任务不再可能被静默重新认领重跑（阶段可能已执行外部副作用），而是标记为需人工处理（`NEEDS_ACTION`，原因 `claim_renewal_failed`）并清除 claim；阶段结果因 claim 过期被丢弃时也触发同一标记。仅当 claim 仍属于当前 worker 时才生效，不影响其他实例的认领。

## 0.2.78 - 2026-08-06

- 直链 STRM 自动探测：定时巡检对 `/d/` 文件调用 CMS `probe_strm_url` 确认是否死链，结果写入任务元数据（24h 冷却，web 页面零外部调用）；确认失效的升级为 `dead_direct_link` 高优先规则（可忽略/可清理），与普通 `direct_strm`（疑似）区分。
- 失效 STRM 清理支持“已确认失效”的直链文件（dry-run 候选 `dead_direct_link_confirmed`，可删除并记录内容快照）；未确认的直链仍不参与自动清理。

## 0.2.77 - 2026-08-06

- 失效 STRM 清理增加分享存活标注与保护：dry-run 支持 `check_shares`（逐个调用 115 `inspect_share` 验证候选分享码，带缓存与 20 码上限），每条候选标注 `share_state`（有效/失效/未知）；执行默认保护“分享在 115 仍有效”的文件（`share_still_alive` 跳过），需显式 `allow_alive=true` 才删除——避免把仍可播放的分享 STRM 当死链删掉（线上 #368 教训：22 个 unexpected_strm 实为有效播放链接）。前端对有效分享的文件默认不勾选并标红提示。

## 0.2.76 - 2026-08-06

- 失效 STRM 清理删除前保存文件内容快照到操作记录（`request_json.content`）：任何删除都能精确回滚，即使之后 115 分享失效；每条快照约 300 字节，操作记录随任务历史清理，占用可忽略。
- 清理操作 key 加入时间戳，同一路径在文件重建后再次清理不再冲突（各自独立成记录）。
- `TaskStore.list_operations(task_id)` 暴露任务操作历史（供测试与后续任务详情展示）。

## 0.2.75 - 2026-08-06

- 新增失效 STRM 清理动作（`QUALITY_STRM_CLEANUP_ENABLED`，默认关闭）：质量页每行新增“失效 STRM”按钮，先预览引用“已无存活任务分享码”的 STRM 清单，勾选后显式确认才逐文件删除；直链文件不参与；删除前按最新扫描逐文件复检（文件变化/分享复活/路径越界则跳过）；每个文件写入一条任务操作记录；删除后任务问题清空且等待人工时自动恢复评估。
- `TaskStore.list_live_share_codes`：判定“存活”自有分享码（分享未确认失效、任务未归档、源未被删除）。
- Web API：`POST /api/v1/quality/cleanup/dry-run` 与 `POST /api/v1/quality/cleanup/run`（开关关闭时返回 409），`/api/v1/quality` 新增 `cleanup_enabled`。
- 新增 `docs/quality-stale-strm-cleanup.md` 实现说明（安全判定、执行形态、验收标准）。

## 0.2.74 - 2026-08-06

- 质量巡检人工接管不再死锁：`repeated_failure`（尝试达上限）任务的手动动作放开为 `view/snooze/ignore/resume`，`manual_required` 状态下的任务在规则允许时也可暂缓/忽略，不再只能查看和恢复而陷入无限循环；风险控制、无效 STRM 模式等受限规则仍保持 `view/resume`。
- `unexpected_strm`（STRM 不是预期分享链接）不再自动重跑：此类问题多为同目录残留的旧分享世代 STRM（合并只覆盖同名文件、不清理残留），重跑只会再次轮换分享码而无法修复（线上 #368 实证）；改为人工决策（暂缓/忽略/恢复评估）。
- 质量巡检页：新增“文件数”列展示合并后的问题文件数；证据列只显示前 3 条，超出显示“等 N 条”。
- 新增 `docs/quality-stale-strm-cleanup.md`：失效 STRM 清理动作的 dry-run 设计（预览候选 → 显式确认后逐文件删除，含存活任务保护与操作日志）。

## 0.2.73 - 2026-08-06

- TaskRunner 活动度观测：心跳同步写入 `task_runner:activity` 运行时状态（当前任务 id/阶段/开始时间/上次认领尝试），`/api/v1/health` 新增 `runner_active`、`runner_active_task_id`、`runner_active_stage`、`runner_active_since`、`runner_last_claim_attempt_at` 字段，前端"本地健康"页新增"Runner 当前"展示；新增 `docs/multi-worker-analysis.md` 多 worker 成本收益分析（结论：维持单 worker，附观察方法）。
- 任务详情页动作按钮不再依赖前端启发式判断，改由后端 `available_actions`（生命周期动作 ∪ 任务动作）统一下发，`canRetry`/`canEmby`/`canRestore`/`canReprocess` 与后端状态保持一致。
- 自分享接收 cid 安全脱敏：API 不再回显原始值，只返回 `masked`（首4+`****`+尾4）与 `configured`，设置页展示脱敏结果。
- 修复 `claim_quality_cleanup` 误判：改用 `conn.total_changes` 判断是否真正更新（原 `rowcount` 在部分驱动下恒为 1，导致已无任务可领时仍报成功）。
- HDHive 订阅解析支持无季度前缀的"更新至第N集"（用资源自身季度兜底）；订阅解锁异常不再静默吞掉，记录 warning 与堆栈。
- `SHARE_SYNC_SUBMITTED` 阶段加入 defer 次数上限（30），与其余阶段一致，避免无限期推迟。
- 修复 `update_ready` 粘性标记：检测到容器重启（`StartedAt` 变化）后自动清除，避免重启后仍提示"有更新"；新增 Docker Engine API 读取启动时间，异常时安全降级。
- 修复恒定时间比较对非 ASCII token 抛 `TypeError` 的问题：先按 UTF-8 编码再比较，编码失败即拒绝（fail-closed）。
- HTTP 重试尊重 `Retry-After` 但设 300 秒上限，防止异常/恶意超长等待值挂起请求。
- 媒体分类修复：印度语 2 字符标记改为带词边界的匹配（原去空格后词边界失效可能误匹配）；`extract_tmdb_search_query` 多词优先、单字符标记仅在紧随标记时回退；`extract_year_from_name` 剥离分辨率后缀，与 115 目录匹配行为一致。
- 备份保留修复：旧备份清理改为扫描目标目录全部 `*.db`（原按当前备份 stem 前缀匹配会漏清理历史备份）；同日失败重试设 4 次上限（保留每小时重试设计，不再整天重试）。
- 修复 `quality_automation.py` 缺失的 `Any` 导入（ruff F821）。

## 0.2.72 - 2026-08-05

- 配置健壮性：只设置 `SELF_SHARE_REVIEW_GRACE_SECONDS`（如 3600）而不同步设置检查点时会直接启动失败；现在未显式配置 `SELF_SHARE_REVIEW_CHECKPOINTS_SECONDS` 时自动以宽限期作为唯一检查点，显式配置仍严格校验末尾必须等于宽限期。
- Web 安全：`X-Web-Token`、URL query token 与 cookie 校验改用恒定时间比较（`hmac.compare_digest`），避免时序侧信道。
- 前端按路由拆包：路由组件改为动态导入，移除 main.js 的 naive-ui 全局注册（各视图显式导入所需组件），主包从约 677KB 降到约 326KB，消除 Vite chunk 体积警告，并修复 Overview 页 `NStatistic` 缺少显式导入的问题。

## 0.2.71 - 2026-08-04

- 修复 CMS 版本检测的 `enabled` 回显：`GET /api/v1/cms/version`、`GET/POST /api/v1/settings/cms-version` 与手动检查接口不再强制返回 `enabled=true`，Web 设置里关闭检测会真实生效并正确回显。
- 修复 auto-pull：Docker 拉镜像改为完整读取响应流（避免大镜像被提前断开导致假成功），并修正 digest 引用不再误传 `tag=latest`；连接超时放宽到 10 分钟。
- 修复前端设置页：加载后正确初始化检查频率；频率输入为 0 时不再被误当成 1440 分钟；无法获取 CMS 版本时给出明确提示。
- CMS 登录失败时不再缓存返回的版本字段。

## 0.2.70 - 2026-08-04

- 修复 CMS 版本检测读不到版本号：实测该 CMS（cloud-media-sync）仅在登录接口 `/api/auth/login` 返回 `version`（如 `v0.4.9.1 - PRO`），原探测的 `/api/version` 等路径全部 404。现在优先从登录响应缓存版本，登录失败时仍回退探测。

## 0.2.69 - 2026-08-04

- 修复 CMS 版本检测 auto-pull 的 Docker API 请求：镜像引用带 tag（如 `imaliang/cloud-media-sync:latest`）时不再被整体当作 `fromImage` 导致 400；tag 单独解析，并使用非固定 API 版本路径，兼容新旧 Docker 守护进程。

## 0.2.68 - 2026-08-04

- CMS 版本检测与更新支持 Web 设置：设置页新增“CMS 版本更新”面板（开关、频率、镜像、容器名、Docker Socket、自动拉取），保存写入 TaskStore 并优先于 `.env`；检查循环始终运行，未启用时静默跳过。
- 新增 `GET/POST /api/v1/settings/cms-version` 与 `POST .../reset` 接口，前端提供 `cmsVersion` 系列 API。

## 0.2.67 - 2026-08-03

- 系列目录移动合并不再被“非本任务的历史直链 STRM”阻塞：目标目录中与本任务无关的直链文件会保留，本任务要更新的文件仍严格校验并覆盖。修复 `#368` 因目录中既有直链 STRM 反复失败的问题。

## 0.2.66 - 2026-08-03

- 系列目录移动合并同样支持多分享标记：目标目录中来自其它合法自有分享的旧 STRM 不再阻塞合并，只要源目录存在匹配当前分享的文件；直链 STRM 仍立即失败。修复 `#368` 在移动阶段被旧季 STRM 卡住的问题。

## 0.2.65 - 2026-08-03

- 系列文件夹支持多分享标记：源目录中只要存在匹配当前自有分享的 STRM 即视为有效，其它季/集来自其它合法自有分享的 STRM 不再导致整体失败；直链 STRM 仍立即失败。修复 `#368` 类“新增单集到既有剧集目录”的场景。

## 0.2.64 - 2026-08-03

- 修复 `#283` 类问题：任务已确认 Emby 时允许按 TMDB 匹配旧目录条目并更新路径，不再因 Emby 路径与任务目录不同而反复超时。
- 修复 `#368` 类问题：自有分享 STRM 同步尚未生成新分享标记时，`STRM_READY` 阶段改为延迟重试而不是直接失败（直链 STRM 仍立即失败）。
- 新增 CMS 版本检测与更新：`CMS_VERSION_CHECK_ENABLED=true` 时定时探测 CMS 版本，出现新版本通过 Telegram 通知并标记 `update_ready`；可配置 `CMS_UPDATE_IMAGE` + `CMS_AUTO_PULL_ENABLED=true` 自动拉取镜像；容器切换在宿主机执行 `scripts/update-cms-container.sh`。
- 新增 `GET/POST /api/v1/cms/version` 状态与手动检查接口。

## 0.2.63 - 2026-08-03

- 日志功能：修复历史恢复遇到毫秒时间戳丢失级别/logger 的问题；`configure_logging` 重复调用时按新参数重建；hub 只保存脱敏后的消息正文并避免重复脱敏。
- 日志页面：新增来源（logger）过滤、慢客户端丢行提示（含丢行数）、前端 DOM 上限与“加载更早”。
- 日志可选节流：`LOG_RATE_LIMIT_ENABLED=true` 时相同级别+来源+消息 1 秒内只保留一条（默认关闭）。
- 新增 AI 日志分析接口 `GET /api/v1/logs/analyze`：返回错误/告警统计、重复模式、修复提示与最近条目，供外部 AI 直接分析并调用任务/清理 API 修复。

## 0.2.62 - 2026-08-03

- 修复已完成任务因过期 `share_validation_status=invalid` 被自愈恢复排除的问题：自动巡检会用 115 实时状态复验，分享恢复可用时自动清除失效标记，恢复流程继续。
- 修复质量自动恢复只读任务 metadata 的 `move_status` 导致部分已完成任务无法自动恢复的问题：现在会回退读取提交记录。
- 修复 `_restore_missing_moved_destination` 把瞬时恢复失败（如 STRM 源目录仍在稳定期）直接判为失败的问题：`move_failed` 改为延迟重试，避免需要人工再次排入。

## 0.2.61 - 2026-08-03

- 自动复检候选收敛：复检次数耗尽或仍在冷却的等待任务不再每天扫描，转为终态归档候选，避免无限巡检循环。
- 归档时间确定性：任务首次进入终态记录 `quality_terminal_since`，归档年龄不再被 `updated_at` 刷新无限推迟；新增 `QUALITY_ARCHIVE_AFTER_SECONDS` 可配置。
- 任务联动删除：新增 `POST /api/v1/tasks/purge`（支持 `dry_run`），任务与其提交记录可一次删除，前端提供 `purgeTasks` API。
- 不可修复任务自动保留策略：`terminal_invalid_share`/`unsafe_path`/孤儿终态任务超过保留期自动删除（默认 30 天，`QUALITY_UNFIXABLE_RETENTION_DAYS` 可配置，0 关闭）。
- 失效分享自动复验：`share_validation_status=invalid` 的分享任务在冷却后自动清除失效标记并重新验证（最多 3 次），分享恢复可用后不再需要手工处理。

## 0.2.60 - 2026-08-03

- 修复自动恢复 STRM 入队到 `EMBY_CONFIRMED` 阶段的问题：当任务已确认 Emby 且目录缺失时该阶段会直接完成、不恢复 STRM。现在自动恢复改入 `MOVED` 阶段，并要求 `move_status=moved`，确保真正执行恢复并继续后续阶段。

## 0.2.59 - 2026-08-03

- 自动巡检通知消噪：仅在新问题、实际入队/失败或预算截断时发送 TG 提醒，不再每天重复通知历史终态任务。
- 恢复后自动复检：`needs_action` 且带有可恢复 STRM 问题的任务，在目录恢复后自动重新入队原重试阶段；6 小时冷却、最多 3 次，避免人工重复处理。
- 巡检历史与趋势：每次巡检写入历史表，Web 质量页新增近 30 天趋势。
- 历史遗留问题归档：`unsafe_path`/失效分享等终态任务超过 7 天自动归档，不再每天重复扫描与通知；可在 Web/TG 恢复评估。
- 扫描性能：已归档、不可恢复终态、冷却中的任务跳过扫描；目录指纹（文件数/大小/最新 mtime）不变时复用上次巡检结论。
- 自动恢复 STRM：已完成但媒体目录缺失、且拥有完整分享证据的任务，自动入队 `restore`，恢复仍由 TaskRunner/自愈维护执行并受去重与冷却保护。

## 0.2.58 - 2026-08-03

- 修复追更准备阶段重置原任务提交记录失败时误报“原任务记录不存在”的问题；现在会区分重置失败与记录缺失，并在失败事件中保留原始异常细节。

## 0.2.57 - 2026-08-03

- 修复自有分享 STRM 目录缺失恢复时在同一维护轮重复提交 CMS 同步，避免固定任务键互相覆盖。
- 恢复同步提交超过 60 秒未生成源目录时允许重试，并在等待或提交后停止本轮后续同步。

## 0.2.56 - 2026-07-31

- 修复 115 返回数值 `share_state: 0` 时被误判为状态缺失，导致有效自有分享长期停留在验证阶段的问题。

## 0.2.55 - 2026-07-31

- 修复 CMS 增量同步删除已完成的共享 STRM 目录后，任务仍显示成功但 Emby 实际缺少媒体的问题。
- 自愈维护会恢复历史任务的自有分享 STRM，并在恢复后刷新对应 Emby 媒体库；任务详情会提示已完成但媒体目录缺失的状态漂移。

## 0.2.54 - 2026-07-31

- 修复任务列表、质量巡检和任务详情等长页面将品牌页脚推到内容末尾的问题；页面内容改为独立滚动，页脚始终保持在视口底部。

## 0.2.53 - 2026-07-30

- Web 管理台页脚升级为品牌签名栏，统一显示 Logo、产品名称、工作流说明和版本标签，并适配窄屏布局。

## 0.2.52 - 2026-07-30

- 新增“媒体仓”品牌 Logo、浏览器 favicon 和移动端图标。
- Web 管理台顶部品牌区统一使用 SVG Logo，并保留 `/app/` 基路径兼容性。

## 0.2.51 - 2026-07-30

- Web 任务列表、详情、概览、质量巡检和健康页统一优先显示 CMS 整理后的 115 文件夹名称。
- 后端新增兼容的 `display_title` 字段，保留原有 `title` 字段和旧版 API/页面行为。

## 0.2.50 - 2026-07-30

- 修复追更任务复用同一媒体目录后，质量巡检仍使用旧自有分享码而误报 STRM 异常的问题。
- 巡检现在只采用同目录、同 TMDB、已完成移动且未确认失效的最新自有分享身份。
- 收敛无资源、无分享、无 claim 的冗余 TaskStore 任务时保留 submission 审计记录，避免重复追更任务阻塞队列。

## 0.2.49 - 2026-07-30

- 收紧 115 残留清理的任务身份、年份和时间边界，统一可观测的 429 冷却，避免误删与隐藏重试。
- 为云下载、CMS 自动整理、TaskRunner claim 和 STRM 覆盖补齐崩溃恢复边界；副作用 GET 不再由 HTTP 层自动重试。
- 修复 Web DELETE、递归凭据脱敏和 SSE 停止清理，并覆盖 URL 查询参数中的 Token、API Key 与分享访问码。
- HDHive 在 Emby 查询失败时停止自动解锁；备份和质量巡检隔离局部故障并采用有界退避与目录缓存。

## 0.2.48 - 2026-07-30

- 新增 Vue Web 实时日志页，支持级别、行数和关键字筛选及 SSE 实时更新；日志统一写入 stdout、轮转文件和受限内存历史，并补齐凭据脱敏、连接上限及异常清理保护。
- 修复 115 普通单文件接收记录缺失真实文件 ID 时的恢复问题；新任务保存并按 `fid` 恢复，历史同名歧义场景拒绝自动认领。

## 0.2.47 - 2026-07-29

- 修复历史 ED2K 任务地址包含特殊 Unicode 字符时，Web 任务 API 在 URL 脱敏阶段异常断开的问题。

## 0.2.46 - 2026-07-29

- 新 Vue 任务列表增加安全的终止与删除操作：运行中任务在当前调用结束后停止后续阶段，删除仅移除已结束任务的本地记录。
- 增强 TaskStore claim、结果提交和删除的事务竞态保护；旧版任务引擎模式禁用不安全操作，并向 Web 返回明确的中文失败原因。

## 0.2.45 - 2026-07-29

- 增强 direct/source-share 模式下 CMS 变更的持久化恢复，补齐后台凭据脱敏，并保护同标题歧义场景下的 115 分享恢复。
- 增加重处理 direct STRM 的当前运行截止时间，避免恢复流程越过本次运行边界。

## 0.2.44 - 2026-07-29

- 新增显式新链接追更剧集更新，沿用历史任务的 TMDB、类型和分类身份，并保护跨 TMDB 任务不会复用错误的自有分享。
- 增强追更更新的中断恢复和并发保护，避免重复接收、错误认领或在状态变化后继续写入。

## 0.2.43 - 2026-07-27

- Web 设置新增分享审核观察策略，可选推荐的 10 分钟单检查点、关闭观察或继续使用环境配置。
- 切换策略后立即唤醒正在等待分享审核的清理任务，关闭观察时在 Emby 入库确认后直接清理 115 源文件。

## 0.2.42 - 2026-07-27

- 修复 115 自有分享创建请求错误使用预检参数，导致接口只返回文件统计而不生成 `share_code` 的问题。
- 恢复 115 正式分享确认参数，并增加回归测试，避免任务被错误标记为“等待 115 完成分享创建”。

## 0.2.41 - 2026-07-27

- 固化磁力/ED2K 云任务的 shared STRM 路径，防止全局 direct 配置生成错误的直链 STRM。
- 云任务增加 claim 防重复、全量输出发现、部分移动幂等恢复和提交前持久化；云下载完成后立即触发 CMS 整理。
- 固化任务尝试使用的待整理 CID；Web/TG 重试、重跑和人工动作统一走 TaskStore 状态保护，`TASK_MAX_RETRIES` 全链路生效。
- 115 云任务查询最多检查 3 页、每页 30 项；HTTP 请求 URL、fragment、响应正文中的 Bot Token、Cookie、API Key、访问码等敏感信息统一脱敏。
- 增加云任务重复提交、移动中断恢复、CMS 暂时失败后恢复和最终清理的端到端故障注入测试；不增加并发或 115 扫描频率。

## 0.2.40 - 2026-07-27

- 115 云下载的真实媒体移动到待整理目录后立即触发 CMS 自动整理，不再等待下一轮任务调度。
- CMS 触发暂时失败时改为低频重试，保留已移动文件，不重复提交云下载或查询云下载状态。

## 0.2.39 - 2026-07-27

- 修复 115 云下载实际生成在“云下载”容器中的文件未移动到待整理目录，导致 CMS 无法整理的问题。
- 云下载完成后按文件名定位真实媒体项，只移动当前任务文件，并保留原有 CID 配置。

## 0.2.38 - 2026-07-27

- 修复运行中的 115 云下载任务在待整理 CID 变更后，使用新 CID 校验旧任务输出的问题；已有任务继续使用提交时记录的目标，新任务使用最新配置。

## 0.2.37 - 2026-07-27

- 新增 Web 设置中的待整理目录 CID 配置，保存到 TaskStore，优先于 `.env` 并在重启后保留。
- 115 转存和云下载阶段动态读取最新待整理目录，修复 CID 变更后仍使用旧目录的问题。

## 0.2.36 - 2026-07-27

- 质量巡检新增 Telegram 人工队列，支持执行、重跑、暂缓、忽略和恢复评估，并通过规则版本和 CAS 避免过期按钮误操作。
- Vue 管理台质量页面展示规则、风险、状态、尝试次数和脱敏证据，支持确认后执行人工动作并自动刷新。
- 质量问题按任务和规则去重，减少同一任务多条扫描结果造成的重复操作。

## 0.2.35 - 2026-07-27

- 修复自动质量巡检只扫描最近少量任务，导致较早的直链/异常 STRM 长期未进入修复计划的问题；扫描范围与修复上限分离。
- 修复质量巡检排队的 STRM/媒体库/Emby 等待阶段沿用固定 20 次上限，约半小时后提前转人工的问题；增加 24 小时截止时间并保留 115/CMS 整理阶段的风控上限。
- 质量修复完成后清理排队标记，并在 Web 管理台显示扫描、问题、排队和失败数量。

## 0.2.34 - 2026-07-27

- 修复异步恢复已有 115 分享时未保存分享创建时间，导致任务完成入库后无法进入安全清理观察流程的问题。

## 0.2.33 - 2026-07-27

- 修复共享 STRM 生成后，媒体库中残留同名直链 STRM 导致任务移动阶段失败的问题。
- 仅在源目录已验证为当前任务的分享 STRM 时替换对应相对路径的旧直链，其他直链仍保留并阻止移动。

## 0.2.32 - 2026-07-27

- 修复 115 异步创建分享已成功但响应暂未返回 `share_code` 时，任务反复调用创建接口并长期等待的问题。
- 后续检查会按 CMS 整理后的精确目录名找回已生成的分享码，避免重复创建并自动继续后续流程。

## 0.2.31 - 2026-07-27

- 修复 HDHive 资源只在 `remark` 中携带季集信息时被错误标记为未解析的问题。
- 支持 `S03E01-E05`、中文季集范围和“更新至”格式，并按完整集数集合判断 Emby 是否已有资源。
- 修复 `OpenAPI token refresh required` 未触发 CMS OAuth 刷新重试的问题。

## 0.2.30 - 2026-07-26

- 修复 Emby 剧集查询未请求 `ProviderIds`，导致 HDHive 订阅无法识别已入库剧集并错误提示“Emby 集数检查不可用”的问题。

## 0.2.29 - 2026-07-26

- Web 管理台新增设置页，可统一选择自有分享 STRM、直链 STRM 或直接使用原始 115 分享生成 STRM，并显示程序版本。
- 新增原始分享工作流：跳过转存、CMS 整理、自有分享和 115 源文件清理，直接调用 CMS 分享同步并完成分类、移动和 Emby 入库。
- 115 分享创建处于异步处理时不再立即失败；可从处理中链接提取分享码，尚未返回分享码时改为低频等待重试。

## 0.2.28 - 2026-07-26

- 新任务保留 CMS 整理后的规范目录名，不再生成 `asset-*` 分享别名；历史别名任务继续兼容。
- 自有分享访问码支持 Web 设置，并按 Web、CMS、环境变量、默认值顺序解析；Web 读取只显示掩码和来源。
- 修复 legacy 流程未读取 TaskStore Web 访问码的问题，并以 115 更新分享接口返回的实际访问码为准。

## 0.2.27 - 2026-07-26

- 修复 CMS 返回业务成功但不返回任务 ID 时被错误标记为失败的问题，避免重复提交并支持后续恢复整理状态。
- 兼容 CMS 数字状态、重复任务记录和标题中的 TMDB ID，降低直链 STRM 分类与任务归属错误。
- 补充分类映射和旧的精确 TMDB 直链 STRM 恢复逻辑。

## 0.2.26 - 2026-07-26

- 文件名或接收标题中的显式 TMDB ID 作为任务身份依据，不能被错误的 CMS 识别结果或已生成目录覆盖。
- 115 接收后保存前后目录快照并验证本次新文件；无法唯一确认时不触发 CMS 整理，避免复用旧同名文件。
- CMS 整理目录、直链 STRM 和 Emby 路径在后续阶段执行 TMDB 一致性校验；不一致时停止建分享、移动和清理。
- 从头重跑时统一清除旧接收 ID、扫描游标、分享/移动/Emby/清理派生状态；Web、TG 和质量巡检入口只原子入队，由接收阶段统一清理跨库状态。
- 只有来源文件名明确带 TMDB ID 时才覆盖高置信 CMS 识别；115 待整理目录满页时不再假定快照完整，避免同名旧文件被误认成新任务。
- 质量重跑会清除旧的修复排队标记；多个客户端接收分享时串行执行快照、接收和结果解析，避免并发同名文件错配。

## 0.2.25 - 2026-07-26

- 限制 115 整理目录扫描预算，并持久化分页游标，避免重复扫描触发风控；风控响应继续交由任务冷却机制处理。
- 修复自有分享 STRM 维护任务在别名目录为空、移动失败或目录路径嵌套时的恢复逻辑。
- 任务重新处理时清理过期的整理目录和扫描游标，避免旧状态阻塞新任务。

## 0.2.24 - 2026-07-25

- Telegram `answerCallbackQuery` 遇到瞬时 HTTPS EOF 时自动重试一次；确认请求失败不会再把已完成的 HDHive 订阅检查误报为失败。
- Telegram Bot API 错误中的 Bot token 统一脱敏，避免错误消息或日志泄露凭据。

## 0.2.23 - 2026-07-25

- 兼容 HDHive 代理返回的 `OPENAPI_REAUTH_REQUIRED`，仍先交由 CMS 使用有效 OAuth 刷新令牌，再重试原请求。

## 0.2.22 - 2026-07-25

- HDHive OAuth 刷新失败时统一转换为可操作的错误提示，避免 Telegram 直接显示底层 `OpenAPI token refresh required`。
- 为 HDHive 令牌刷新增加进程内互斥，避免多个订阅/解锁请求同时刷新授权。

## 0.2.21 - 2026-07-25

- 115 自有分享增加异步审核观察期，确认风险或未知状态时保留源文件，不自动改名、重建或重复分享。
- 历史分享巡检改用批量状态查询；旧兼容路径和质量巡检不再绕过审核删除 115 源文件。

## 0.2.20 - 2026-07-25

- 新增每日 SQLite 在线备份，默认 `03:30`（`Asia/Shanghai`）保存 `submissions.db` 和 `tasks.db` 到 `/data/backups`，默认保留 14 天。
- `/health`、Web 健康 API 和 `doctor.py` 增加备份状态与配置检查；备份失败会在当天下一次调度 tick 重试。
- 将备份调度接入主进程生命周期，使用项目日志输出并在停机时等待线程退出。

## 0.2.19 - 2026-07-25

- HDHive 订阅支持多季识别、集数过滤、跳过 Emby 已有集数和 TMDB 完结判断。
- HDHive 订阅 Web/TG 状态补充智能判断结果、跳过原因和可恢复的完结状态。

## Unreleased

- 完成运行时副作用稳定性发布门禁：任务 lease 和操作日志支持崩溃恢复，未知远端结果不自动重放，HDHive 解锁结果先落库，后台人工任务有界去重，SQLite 备份防碰撞并在发布前校验完整性。
- 115 自有分享增加异步审核观察期：默认在 10 分钟、1 小时、6 小时和 24 小时检查点全部通过后才清理转存源。
- 115 分享创建不再忽略平台警告；确认违规、未知状态、风控或网络错误时保留源文件，不自动改名、重建或重复分享。
- 历史失效分享巡检改用一次批量分享列表和短期缓存，降低 115 调用频率与风控概率。
- 旧 SubmissionStore 兼容路径和质量巡检清理入口不再绕过异步审核删除 115 源文件；自动清理统一由 TaskRunner 审核阶段负责。
- 新增 `/订阅 <HDHive剧集链接>` 命令，明确创建 HDHive 剧集订阅。
- Telegram HDHive 搜索命令新增中文别名 `/搜索`，原 `/hdhive_search` 继续兼容。
- 修复 HDHive Web 管理页在调度器完成一次运行后读取最近运行摘要时的异常。
- 修复 Cloudflare 浏览器签名拦截 HDHive 代理请求的问题。
- 改为挂载 CMS 配置目录，确保 OAuth 刷新替换文件后外挂读取到最新令牌。

## 0.2.16 - 2026-07-24

- Web 管理台支持局域网免 Token 模式；`WEB_TOKEN` 留空时直接访问，配置后仍启用鉴权。
- 115 风控冷却持久化到 TaskStore，重启或更换 TaskRunner 后继续遵守冷却窗口。
- HDHive 解锁增加 SQLite 原子抢占和过期状态恢复，避免并发重复解锁或永久停在 `unlocking`。
- Emby API Key 改用 `X-Emby-Token` 请求头，并在 HTTP 错误 URL 中脱敏敏感查询参数。

## 0.2.17 - 2026-07-24

- 支持局域网免 Token Web 模式；`WEB_TOKEN` 留空时可直接访问，配置后仍启用鉴权。

## 0.2.18 - 2026-07-24

- TaskRunner 写入阶段结果时增加阶段、Worker claim 和更新时间 CAS，避免旧结果覆盖用户重跑或新阶段。
- 115 客户端增加短期 GET 去重缓存，任何变更请求会立即清空缓存，降低重复查询和风控概率。
- 保留重启时释放固定 Worker 未完成 claim 的断点恢复逻辑。

## 0.2.8 - 2026-07-24

- 增加基于 CMS OAuth 授权账号的 HDHive Telegram 搜索、网盘筛选、单条/批量解锁和 115 自动入库。
- 增加费用阈值确认、无效资源禁选、非 115 链接不误提交和 HDHive 健康状态。
- `doctor.py` 在 HDHive 开启但 OAuth 配置文件未挂载时直接报告具体路径。
- 增加 HDHive 剧集订阅、每日调度和 Web 管理页。
- 修复 115 云下载文件经 CMS 改名后无法定位整理目录的问题。
- 增加“限制分享”风控提示识别和订阅数据库健康检查。

## 0.2.7 - 2026-07-20

- 增加每日质量巡检调度，默认时间 `02:50`，支持 IANA 时区、单次任务上限和 115 检查预算。
- 质量修复通过 TaskStore 原子 lease 接入现有 TaskRunner，避免重复重跑和并发抢占。
- 增加缺失/直链 STRM 自动恢复与重跑规划；风控、未知分享状态和不安全路径只记录并通知，不自动删除。
- 增加自有分享、STRM、媒体库、Emby 和最新成功事件的清理门槛，并支持崩溃 lease 恢复和幂等清理。
- Web `/quality` 增加自动巡检状态、立即运行、设置保存和恢复环境默认操作。

## 0.2.6 - 2026-07-19

- 兼容 115 离线任务真实状态码：`0/1` 等待或下载中、`2` 完成、`-1` 失败，并读取 `wp_path_id` 作为目标父目录。

## 0.2.5 - 2026-07-19

- 修复 115 云下载提交协议：使用 `lixian.115.com` RSA 加密接口和 Android 客户端 UA，支持磁力/ED2K 正确进入云下载。
- 云下载提交响应缺少任务身份时，通过任务列表按源哈希或完整链接精确回查，避免误认其他任务。
- 云下载状态查询改用 115 离线任务列表接口。

## 0.2.4 - 2026-07-19

- 支持 Telegram 接收磁力和 ED2K 链接，统一进入 115 云下载、CMS 整理、自有分享 STRM、Emby 和清理流程。
- 云下载状态查询默认至少间隔 30 秒；任务身份按 `info_hash`/任务 ID 精确匹配，失败或超时不会清理源文件。
- Web/TG 增加“115 云下载”阶段显示，doctor 会拒绝不安全的云下载轮询配置。
- 增加 fake 115/CMS/Emby 全链路测试，验证最终 STRM 使用自有分享而不是直链。

## 0.2.3 - 2026-07-19

- 修复 Telegram `getUpdates` 遇到 `RemoteDisconnected` 时未进入底层重试的问题。
- 连续断开时将其归类为瞬时网络波动，避免健康的轮询线程被记录成错误堆栈。

## 0.2.2 - 2026-07-19

- 外部 HTTP 的 GET/HEAD 请求在网络错误、超时、408、425、429 和 5xx 时最多保守重试一次；POST 不自动重试，避免重复接收、建分享或提交任务。
- TaskRunner 增加独立本地心跳，长时间等待或外部阶段执行时不会误报心跳停止；Web `/health` 会标记真正 stale 的任务引擎。
- `doctor.py` 增加 Web 未配置 `WEB_TOKEN` 和遗留 `TASK_MAX_CONCURRENT` 的非阻断安全提示。
- `.env.example` 移除当前不生效的 `TASK_MAX_CONCURRENT` 配置，继续保持单 worker 和 115 低频调用策略。

- 增加共享别名层：CMS 标准名称与 115 分享名称解耦，媒体库仍恢复标准目录和剧集文件名。
- 增加分享别名准备、分享验证、CMS 删除落库三个 TaskStore 阶段，并在 Web/TG 中显示等待原因。
- `have_vio_file` 改为风险提示；分享仍可访问时不会误删 STRM，第二级中性文件名后停止自动改名。
- 分享 STRM 移动前增加实际 Range 播放探测，验证失败会保留媒体库现有版本。
- 修复源文件提前删除后任务被旧状态桥误判为全部完成的问题。
- 修复别名分享的 STRM 恢复和搁置任务修复会落入 `asset-*` 媒体库目录的问题。

## 0.2.0-alpha.2 - 2026-07-10

- 增加任务等待原因、等待次数和下一次检查时间展示，长时间等待会转入 NEEDS_ACTION 方便人工恢复。
- 优化本地 STRM 就绪检查，缩短分享同步后等待时间，同时不增加 115 扫描频率。
- 继续拆分 `bridge.py` 中的 Telegram UI 和旧轮询逻辑，降低后续维护成本。
- 启用 TaskStore authoritative runner：真实工作流进度写入 TaskStore，新自分享链接由 TaskStore 创建任务并由 TaskRunner 推进真实工作流。
- 后端内部拆分为 config、service clients、media STRM operations、classification、self-share workflows。
- `bridge.py` 保持可执行入口和兼容 facade。
- 强化自分享 STRM 安全校验，禁止 direct `/d/` STRM 作为最终媒体库输出。
- Web 管理页读取 TaskStore，失败阶段可见，Web 重试会重新排队实际任务；Telegram 新链接接收回复在 authoritative 模式下可返回 TaskStore task ID 和当前阶段，`/status` 和 `/history` 优先读取 TaskStore。
- TG /status 增加任务操作按钮：详情、重试、查 Emby、恢复 STRM、从头重跑；/quality 增加 TaskStore 本地轻量巡检，不扫描 115。
- Web 任务详情页增加重试、查 Emby、恢复 STRM、从头重跑按钮；Web /quality 增加 TaskStore 本地轻量巡检，不扫描 115。
- /health 增加 TaskStore 本地队列健康摘要，Web /health 只读取本地 TaskStore，不扫描 115。
- Web 详情页支持懒回填旧 SubmissionStore 记录，打开旧任务 ID 时会同步成 TaskStore 任务后展示。
- TaskEngine 开启时禁止新 self-share 链接回退旧轮询路径，TaskStore 不可用会直接失败提示配置问题。
- SubmissionStore 保留为兼容、审计和修复元数据；可用 `TASK_ENGINE_ENABLED=false` 回滚到旧执行路径。
- 自分享 TaskRunner 创建自己的 115 永久分享后立即清理 115 转存源；分享同步 STRM 源目录会提前拒绝直链或非预期分享码 STRM。
- 自分享等待默认从 90 秒缩短到 15 秒，分享 STRM 移动稳定等待最多 5 秒；CMS 自动整理每条任务只触发一次，等待期间不反复刺激普通同步。
- 已完成任务会重新校验目标 STRM 是否匹配当前自有分享；单集恢复要求指定集文件存在，避免旧 STRM 被误判为成功。
- 单集恢复只覆盖当前集的同名 STRM，不再删除同季其他集；恢复完成后会重新刷新对应 Emby 媒体库。

## 0.2.0-alpha.1 - Unreleased

- 增加任务状态机和任务事件表。
- 增加轻量 Web 管理页，用于查看任务和从失败阶段重试。
- 增加 v0.2 配置项：`TASK_DB_PATH`、`WEB_ENABLED`、`WEB_PORT`、`WEB_TOKEN`、`TASK_MAX_RETRIES`。
- 增加任务质量检查模块，识别直链 STRM、缺失目标目录和缺失 STRM。

## 0.1.0 - Unreleased

- Initial GitHub-ready release candidate.
- Telegram ingestion for 115 share links.
- CMS self-share workflow support.
- STRM folder move/merge and Emby confirmation.
- Optional OpenAI-compatible classification fallback.
- Offline `doctor.py` diagnostics.
- Docker Compose example and CI workflow.

## 0.3.5 - 2026-08-11

- **修复设置页升级指引内容为空**：`POST /api/v1/cms/version/pull` 直接返回 `checker.pull()` 的原始 dict，缺少 `upgrade_hint` 字段（该字段由 `api_cms_version` 基于持久化状态注入），页面指引块出现但内容空白。pull 路由改为拉取后重新经 `api_cms_version` 序列化，`upgrade_hint` 正确返回。
- 测试：后端 1463 项、前端 28 项全部通过（新增 pull 路由注入 1 项）。
