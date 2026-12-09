# cms-tg-ingest v0.5.48 全量代码审查

审查基准是提交 `b39834b`（`v0.5.48`）。工作区原有修改保留在 [app/workflows/self_share.py](app/workflows/self_share.py) 与 [tests/test_bridge_task_engine.py](tests/test_bridge_task_engine.py)，本轮未改动项目源码，也未创建提交。

## 验证结果

- Python 3.14.4：2080 项 unittest 全部通过，耗时约 58.5 秒。
- Python 3.12.12：2078/2080 通过，2 项失败均来自 macOS 的 `DirFdGuardTest`，属于已复现的真实兼容缺陷。
- Node 测试：35/35 通过。
- Vite 生产构建：通过，主包约 407 kB，gzip 约 124 kB。
- Docker Compose 配置检查：通过。
- Docker Desktop daemon 当前未连接，因此镜像构建、容器启动、WAL 挂载和真实 CMS 升级流程尚未进行运行态验证。

## P1 需要优先修复

### 1. TaskRunner 租约失效后仍可继续执行

[app/task_runner.py:283](app/task_runner.py#L283) 到 [app/task_runner.py:296](app/task_runner.py#L296) 忽略 `renew_runner_lease()` 返回的 `False`。`run_once()` 也没有在领取任务或提交阶段结果前校验当前 runner 租约仍属于本进程。

实测中 runner A 执行阻塞阶段期间租约被 runner B 接管。A 的续租返回 `False`，但 A 仍继续执行后续任务，数据库中的租约所有者已经是 B。这会让两个 runner 并行产生外部副作用。

修复方向是把 runner lease token 纳入领取、阶段提交和命令执行的 CAS。续租失败后立即停止 A 的调度循环，并让正在运行的阶段进入人工复核状态。

### 2. 已领取命令在进程崩溃后永久卡住

[app/task_store.py:3816](app/task_store.py#L3816) 到 [app/task_store.py:3837](app/task_store.py#L3837) 只查询 `pending` 命令。命令被标记为 `claimed` 后进程退出，重启或时间前移后仍没有重新领取路径。同一个幂等键再次提交只会返回原来的 `claimed` 行。

实测重开 TaskStore 并把当前时间推进到 1000000 秒，命令仍未被领取，关联任务也不会继续。

修复方向是按 `claimed_at` 和租约超时把过期命令原子回收为 `pending`，同时保留 claim token 的栅栏，避免旧进程迟到提交结果。

### 3. 全新直链任务被误判为已有 CMS 提交记录

[app/workflows/direct.py:165](app/workflows/direct.py#L165) 到 [app/workflows/direct.py:186](app/workflows/direct.py#L186) 会把 [app/task_store.py:4011](app/task_store.py#L4011) 返回的统一库 facts 当成旧 SubmissionStore 行。刚创建的 TaskStore 任务已经有 facts，因此 [app/workflows/direct.py:263](app/workflows/direct.py#L263) 会返回 `cms_task_id_missing`，CMS POST 次数为 0。

生产装配路径是 [bridge.py:4636](bridge.py#L4636)、[bridge.py:4682](bridge.py#L4682)、[bridge.py:4716](bridge.py#L4716)。当前直链测试使用旧 SubmissionStore，未覆盖生产适配器。

修复方向是区分“统一任务事实投影”和“已有 CMS 提交记录”。只有存在 `cms_task_id`、明确已接受标记或成功的提交 operation 时才走历史恢复分支。

### 4. 迁移后的旧 submission_id 可能写入另一条任务

迁移保留旧 `submission_id` 元数据，见 [app/unified_migration.py:411](app/unified_migration.py#L411)。统一适配器的 [app/task_store.py:4007](app/task_store.py#L4007) 把参数直接当成 TaskStore 任务 ID。两个 ID 撞号时，[app/workflows/self_share.py:1361](app/workflows/self_share.py#L1361) 和 [app/workflows/direct.py:165](app/workflows/direct.py#L165) 会先读到另一条任务，再把当前任务 facts 混入返回对象。

实测任务 10 携带旧 submission_id=20，而任务 20 也存在。任务 10 进入识别阶段后，任务 20 的 TMDB 事实被写成任务 10 的内容。

修复方向是迁移时清除旧 submission ID 或改存显式映射。工作流查询统一任务时只使用当前 `task.id`，并核验 share identity、source key 和提交身份一致。

### 5. 统一库缺少追更子任务准备实现

[bridge.py:3838](bridge.py#L3838) 调用 `store.prepare_series_update_child()`。生产适配器 [app/task_store.py:3981](app/task_store.py#L3981) 到 [app/task_store.py:4172](app/task_store.py#L4172) 没有该方法，只有测试用的 legacy store 实现。

实测“追更 #历史任务 新链接”进入 `series_update_prepare_failed`，任务转为人工处理。

修复方向是在统一库中以事务写入子任务事实、父任务绑定和幂等键，再补一条真实 WorkflowRowAdapter 端到端测试。

### 6. workflow_phase 未被统一适配器持久化，CMS 整理会重复触发

[app/workflows/self_share.py:2977](app/workflows/self_share.py#L2977) 到 [app/workflows/self_share.py:2985](app/workflows/self_share.py#L2985) 依赖 `workflow_phase` 避免重复调用 `cms.run_auto_organize()`。但 [app/task_store.py:4077](app/task_store.py#L4077) 的 `update_self_share` 映射没有 `workflow_phase`，facts 投影也没有该字段。

生产适配器实测连续三次运行 organizing，CMS auto-organize 调用为 3 次，`workflow_phase` 始终为空。

修复方向是在 task_shares 或任务元数据中存储该阶段，并让 `update_self_share` 与 `_project_workflow_facts` 成对读写。

### 7. 失效分享会删除同一媒体目录中的有效内容

[app/task_runner.py:840](app/task_runner.py#L840) 到 [app/task_runner.py:867](app/task_runner.py#L867) 只验证整目录一次，然后对目录执行 `shutil.rmtree`。两个任务共用一个剧集目录时，一个失效分享会把另一个仍有效分享的 STRM 一并删除。

实测同一目录包含 `lost` 和 `live` 两个分享，处理失效命令后目录和两个 STRM 都消失，`live` 任务仍标记为 valid。

修复方向是按当前任务的 share marker 逐文件删除，保留其他 share marker、普通媒体元数据和有效 STRM。目录为空时再删除目录。

### 8. 混合 `/s/` 与 `/d/` STRM 的目录校验会放行

[app/media/strm.py:412](app/media/strm.py#L412) 到 [app/media/strm.py:429](app/media/strm.py#L429) 对单文件返回错误文本，调用方通过错误文本中是否出现 `/d/` 判断直链。错误文本本身是文件路径，通常不含 `/d/`。

实测目录中一条有效 `/s/` 和一条 `/d/` 时，单文件校验能识别直链，但整目录校验返回空问题。后续合并流程可能覆盖同名目标。

修复方向是返回结构化分类，或在目录校验中直接检查文件内容。发现一条直链时立即阻止目录合并。

### 9. file_info 的暂时性失败会永久丢弃接收文件

当前工作区修改新增了 [app/workflows/self_share.py:2183](app/workflows/self_share.py#L2183) 到 [app/workflows/self_share.py:2213](app/workflows/self_share.py#L2213)。`file_info` 抛出 timeout、网络错误或 115 风控时，代码保留旧搜索结果，后续 [app/workflows/self_share.py:2215](app/workflows/self_share.py#L2215) 到 [app/workflows/self_share.py:2235](app/workflows/self_share.py#L2235) 仍可能把该文件当作已消失。

实测两个接收文件中第二个 `file_info` timeout，整理结果只绑定第一集，并把第二集写入 `intake_skip_names`。这会让仍存在的文件被永久排除，并可能触发源目录清理。

修复方向是区分“确认不存在”和“查询失败”。查询失败应返回 `INCOMPLETE`，风控异常应停止本轮调用，不应继续对剩余文件逐个请求。

### 10. 新增 live file_info 刷新带来线性 115 调用和风控压力

同一修改会对每个 expected file ID 调用一次 `file_info`。24 集夹具在 2 秒最小间隔下产生 24 次请求和约 46 秒等待。`P115RiskControlError` 被通用 `Exception` 吞掉后仍会继续遍历其余 ID。

修复方向是优先使用批量目录结果，仅刷新搜索命中中存在父目录歧义的 ID。遇到风险控制异常立即结束本轮并使用 `DEFER`。

### 11. 剧集 STRM 目录识别可能把 Season 目录当成媒体根

[app/media/strm.py:191](app/media/strm.py#L191) 到 [app/media/strm.py:217](app/media/strm.py#L217) 会把包含 STRM 的季目录作为候选。调用方 [app/workflows/direct.py:601](app/workflows/direct.py#L601) 以该目录名规划目标。

实测 12 季目录只返回 `Show/Season 12`，目标相对分类根为 `Season 12`，剧名目录被丢失，其余季未纳入计划。

修复方向是先按 token 或 TMDB 选媒体根，再把季目录作为源文件的相对路径处理。媒体根扫描结果应按路径去重。

### 12. 分享状态未知时，质量清理仍会删除 STRM

[frontend/src/views/Quality.vue:164](frontend/src/views/Quality.vue#L164) 到 [frontend/src/views/Quality.vue:173](frontend/src/views/Quality.vue#L173) 把所有非 `valid` 项预选。后端 [app/quality_automation.py:1314](app/quality_automation.py#L1314) 到 [app/quality_automation.py:1349](app/quality_automation.py#L1349) 只保护明确 `valid` 的分享。

实测 115 探测异常返回 `unknown` 时，`allow_alive=false` 仍删除文件。JSON 字符串 `"false"` 也会被 [app/web.py:2474](app/web.py#L2474) 的 `bool()` 当成真，绕过保护。

修复方向是只预选 `invalid`。执行阶段对 `unknown` 保留文件并返回原因，布尔参数使用显式解析函数。

### 13. HDHive 费用未知或临时变价时会直接解锁

[frontend/src/views/TaskDetail.vue:63](frontend/src/views/TaskDetail.vue#L63) 到 [frontend/src/views/TaskDetail.vue:79](frontend/src/views/TaskDetail.vue#L79) 对 `null` 或 0 报价首次点击就发送 `confirmed=true`。[app/hdhive_subscriptions.py:705](app/hdhive_subscriptions.py#L705) 到 [app/hdhive_subscriptions.py:717](app/hdhive_subscriptions.py#L717) 将未知费用折算为 0。

实测未知报价首次点击触发了解锁并成功入队。列表显示免费、提交时价格上涨也会直接放行。

修复方向是后端重新取价。未知或高于阈值时返回确认状态，并把资源、价格、用户和确认时刻绑定到一次性确认凭据。

### 14. HDHive 解锁成功后没有任务 ID 仍被标记为 enqueued

[app/hdhive_subscriptions.py:1222](app/hdhive_subscriptions.py#L1222) 到 [app/hdhive_subscriptions.py:1238](app/hdhive_subscriptions.py#L1238) 无条件调用 `mark_item_enqueued()`。`enqueue_links` 返回 `None` 或空字典时，item 仍保留 unlocked URL 并进入 enqueued，后续孤儿判断也会跳过它。

实测第一次检查显示 enqueued=1、task_id=NULL，第二次检查不再重试。

修复方向是 task ID 缺失时保留 `unlocked` 或新增 `intake_pending` 状态，记录错误并允许后续重试。

### 15. Web 凭据覆盖值重启后没有回灌真实客户端

[bridge.py:4623](bridge.py#L4623) 到 [bridge.py:4629](bridge.py#L4629) 只按环境构造 Emby、TMDB 和 AI 客户端。Web 保存路径 [app/web.py:2921](app/web.py#L2921) 到 [app/web.py:3021](app/web.py#L3021) 只在当前进程热更新。

实测重启后设置接口显示 Web 地址，但实际 Emby 客户端仍使用 env 地址。环境未设置 TMDB key 时，保存 key 后实例仍是 `TmdbWebResolver`，后续调用继续抓网页。

修复方向是启动阶段使用与 Web 相同的 override resolver，并在凭据类型变化时重建对应客户端，而非只动态添加属性。

### 16. 凭据多字段保存会留下半更新状态

[app/web.py:2933](app/web.py#L2933) 到 [app/web.py:2937](app/web.py#L2937) 先写入 base URL，再校验 API key。合法地址配短 key 时接口返回 400，但数据库已经持久化新地址，客户端仍是旧地址。

修复方向是先完成所有字段校验，再以一个事务提交整组凭据。失败时保留旧值和旧客户端状态。

### 17. 迁移输出不是原子发布，竞争进程会互删结果

[app/unified_migration.py:386](app/unified_migration.py#L386) 到 [app/unified_migration.py:389](app/unified_migration.py#L389) 直接初始化最终输出库。[app/unified_migration.py:655](app/unified_migration.py#L655) 到 [app/unified_migration.py:660](app/unified_migration.py#L660) 失败时删除输出路径。

单进程中断会留下可打开但闸门状态不完整的空库。两个并发导入进程实测一方成功、另一方唯一键冲突后删除了成功方的输出文件。

修复方向是同目录独立临时库，完成校验后使用原子 rename 发布，并用独占创建或锁文件保护最终路径。失败只清理自身临时库。

### 18. 迁移报告路径可以覆盖输入数据库

[scripts/migrate_unified_db.py:24](scripts/migrate_unified_db.py#L24) 到 [scripts/migrate_unified_db.py:27](scripts/migrate_unified_db.py#L27) 直接写报告。[scripts/migrate_unified_db.py:43](scripts/migrate_unified_db.py#L43) 到 [scripts/migrate_unified_db.py:47](scripts/migrate_unified_db.py#L47) 未校验报告路径与任务库、提交库、输出库是否同一文件。

实测把 `--report` 指向 `--tasks` 后，原 SQLite 被 JSON 截断，CLI 仍返回 0。

修复方向是解析 symlink、hardlink 和 `samefile` 关系后拒绝重合路径。报告使用同目录临时文件写完再 rename。

### 19. CMS 升级脚本在多服务 Compose 中会替换错服务

[scripts/cms-strm-guard/update-cms.sh:52](scripts/cms-strm-guard/update-cms.sh#L52) 到 [scripts/cms-strm-guard/update-cms.sh:77](scripts/cms-strm-guard/update-cms.sh#L77) 取 services 下第一个服务和 compose 中第一条 image。[scripts/cms-strm-guard/update-cms.sh:121](scripts/cms-strm-guard/update-cms.sh#L121) 也取第一条 container_name。

PostgreSQL 排在 CMS 前时，实测脚本把 `postgres:16` 换成 CMS 镜像，真正 CMS 保持旧版本，脚本仍输出升级完成。

修复方向是显式传入目标 service，或用 `docker compose config --format json` 精确读取目标服务，再用 `docker compose ps -q SERVICE` 取得对应容器验收。

### 20. CMS cloud_data 只挂载主数据库文件，WAL 更新会被漏读

[docker-compose.yml:18](docker-compose.yml#L18) 只读挂载单个 `cms-online.db`。SQLite WAL 提交后的新行可能位于同目录的 `-wal` 文件中。索引 [app/cms_cloud_index.py:297](app/cms_cloud_index.py#L297) 到 [app/cms_cloud_index.py:307](app/cms_cloud_index.py#L307) 读不到新行时直接返回 `False`。[app/workflows/self_share.py:5291](app/workflows/self_share.py#L5291) 到 [app/workflows/self_share.py:5304](app/workflows/self_share.py#L5304) 会把它当作清理完成。

临时 WAL 数据库实测完整目录视图可查到 file ID，只投影主 `.db` 的视图查不到。

修复方向是挂载 CMS 配置目录，或同时挂载 db、wal、shm。索引读失败应返回等待或错误状态，让阶段保留源文件。

## P2 需要安排修复

### 21. 质量页人工 reprocess 路由固定返回 404

[frontend/src/views/Quality.vue:66](frontend/src/views/Quality.vue#L66) 到 [frontend/src/views/Quality.vue:76](frontend/src/views/Quality.vue#L76) 发送 `quality/action/reprocess`。[app/web.py:2418](app/web.py#L2418) 的 JSON 路由集合没有 `reprocess`，而执行处理器已经支持 body 中的该动作。

复用 `execute` 路由或补上 `reprocess` 路由，并增加前端按钮到后端的契约测试。

### 22. AI 设置页保存模型时会把已启用状态改成关闭

[frontend/src/views/Settings.vue:23](frontend/src/views/Settings.vue#L23) 初值为 false，[frontend/src/views/Settings.vue:30](frontend/src/views/Settings.vue#L30) 到 [frontend/src/views/Settings.vue:41](frontend/src/views/Settings.vue#L41) 未同步后端 enabled，[frontend/src/views/Settings.vue:165](frontend/src/views/Settings.vue#L165) 每次都提交该 false 值。

实测后端已启用时，修改模型发出的 payload 仍为 `enabled:false`。加载设置时同步开关，或只发送用户实际修改的字段。

### 23. Emby 海报 URL 被通用脱敏逻辑破坏

[app/web_api.py:1118](app/web_api.py#L1118) 到 [app/web_api.py:1131](app/web_api.py#L1131) 生成带 apiKey 的 URL，[app/web_api.py:835](app/web_api.py#L835) 到 [app/web_api.py:837](app/web_api.py#L837) 再经过通用 `_safe_api_value`，最终 Vue 收到 `apiKey=***`。[frontend/src/views/EmbyBoard.vue:87](frontend/src/views/EmbyBoard.vue#L87) 直接把它交给浏览器。

实测完整 dashboard 响应中的 poster URL 已被掩码。建议增加同源图片代理端点，由服务端携带凭据，浏览器只收到无密钥路径。

### 24. 任务 API 对异常 ID 和标量 ids 的处理不完整

[app/web.py:2263](app/web.py#L2263) 到 [app/web.py:2274](app/web.py#L2274) 收到标量 `ids` 时会逐字符或抛类型错误。[app/web.py:2683](app/web.py#L2683) 到 [app/web.py:2698](app/web.py#L2698) 对超出 SQLite 范围的 ID 可能抛 `OverflowError`。

在访问数据库前统一做列表类型、正整数和 SQLite 范围校验，返回结构化 400。

### 25. 健康检查会把停摆的 Runner 报为健康

[doctor.py:516](doctor.py#L516) 到 [doctor.py:554](doctor.py#L554) 只读取心跳、租约和数据库完整性，没有判断心跳新鲜度、租约有效期与 `write_gate` 的关系。

实测心跳时间为 1970、无有效租约、闸门为 open 时仍返回 `ok=True`，Compose healthcheck 会继续通过。

复用 [app/task_health.py:77](app/task_health.py#L77) 到 [app/task_health.py:86](app/task_health.py#L86) 的新鲜度规则，并设置启动宽限期。

### 26. 旧备份会在失败备份时被清理

[app/backup.py:155](app/backup.py#L155) 到 [app/backup.py:180](app/backup.py#L180) 每次运行后都会轮换过期快照，包括本次没有成功生成新快照的 source。第一天成功、之后源库损坏时，实测最后一份有效快照被清掉。

同一逻辑还把重试次数跨自然日累积，[app/backup.py:294](app/backup.py#L294) 到 [app/backup.py:308](app/backup.py#L308) 会造成后续日期只尝试一次。

只轮换已验证发布成功的 source，并按调度时区日期重置 retry counter。

### 27. 交换迁移输入仍可生成“有效”空库

[app/unified_migration.py:115](app/unified_migration.py#L115) 到 [app/unified_migration.py:119](app/unified_migration.py#L119) 对缺失表返回空列表。交换 tasks 和 submissions 输入时，迁移和 validate 都成功，但任务、映射和事件全部为零。

导入前校验两边的必需表、列和关键身份字段。输入角色错误时直接返回迁移失败。

### 28. 只读助手每次查询都会初始化 TaskStore 并重建索引

[scripts/assistant_read.py:43](scripts/assistant_read.py#L43) 到 [scripts/assistant_read.py:48](scripts/assistant_read.py#L48) 每次工具调用都构造 TaskStore。[app/task_store.py:446](app/task_store.py#L446) 到 [app/task_store.py:580](app/task_store.py#L580) 会执行初始化、DDL 和索引检查。

实测一次只读 stats 调用就触发 schema/index 初始化。多路助手并发时会争用 SQLite 写锁。

只读查询应使用只读连接和现有 schema，迁移与索引维护放到启动或独立维护命令。

### 29. 任务 API 存在明显 N+1 查询

[app/task_store.py:586](app/task_store.py#L586) 到 [app/task_store.py:596](app/task_store.py#L596) 每个任务分别读取六张事实表。[app/task_store.py:642](app/task_store.py#L642) 到 [app/task_store.py:643](app/task_store.py#L643) 在列表序列化时逐任务叠加。

500 条任务库请求 20 条 overview 时，实测打开 501 个连接并执行约 3501 条 SELECT。

增加批量任务快照查询，使用 LEFT JOIN 或一次性按 task_id 集合读取事实表，再进行内存合并。

### 30. 质量巡检空目标路径会遍历当前工作目录

[app/quality_automation.py:532](app/quality_automation.py#L532) 到 [app/quality_automation.py:535](app/quality_automation.py#L535) 把空 `dest_path` 转成 `Path("")`，其值是当前目录。`_directory_fingerprint` 随后执行 os.walk。

20 个缺少目标目录的任务实测触发 40 次工作目录遍历。

在 fingerprint 前先判断原始字符串为空，空路径直接返回 None。

### 31. 首页会反复外查无海报任务

[app/media/classify.py:611](app/media/classify.py#L611) 到 [app/media/classify.py:649](app/media/classify.py#L649) 只在 `poster_path` 非空时停止。网页 TMDB resolver 成功结果没有 poster_path，补丁仍写空字符串。

12 个任务连续两次概览请求触发 24 次解析器调用。Vue 首页 [frontend/src/views/Overview.vue:23](frontend/src/views/Overview.vue#L23) 到 [frontend/src/views/Overview.vue:31](frontend/src/views/Overview.vue#L31) 每 15 秒轮询，也没有请求在途保护。

记录“无海报”或最近尝试时间，或把媒体补全移到后台任务。前端轮询增加 in-flight guard。

### 32. 日志限频字典无淘汰

[app/logging_system.py:439](app/logging_system.py#L439) 到 [app/logging_system.py:462](app/logging_system.py#L462) 将完整消息文本作为 key 写入 `_rate_buckets`，历史淘汰只作用于 `_entries`。

1 万条不同夹具消息后，历史保留 5000 条，而 rate bucket 仍保留 1 万条。

发布新日志前删除早于限频窗口的 bucket，并设置数量上限。

### 33. HDHive 页面存在全量 N+1 与高频轮询

[app/web_api.py:825](app/web_api.py#L825) 到 [app/web_api.py:832](app/web_api.py#L832) 为单个订阅重新序列化整页订阅。[app/web_api.py:767](app/web_api.py#L767) 到 [app/web_api.py:808](app/web_api.py#L808) 还会查询全部 item 和账户。

5 个订阅的单订阅序列化实测产生 5 次 item 查询和 1 次账户查询。[frontend/src/views/Hdhive.vue:28](frontend/src/views/Hdhive.vue#L28) 到 [frontend/src/views/Hdhive.vue:34](frontend/src/views/Hdhive.vue#L34) 在后台任务期间每 400 ms 重载整页，最多 20 次。

按 ID 查询单订阅。轮询只取后台 job 状态，任务完成后刷新一次数据。

### 34. 同一媒体根被重复扫描

[app/media/strm.py:220](app/media/strm.py#L220) 到 [app/media/strm.py#L279](app/media/strm.py#L279) 对每个季目录重新调用 `newest_mtime(media_root)`。12 季实测同一媒体根被递归扫描 13 次。

按媒体根缓存 mtime 和 STRM 目录集合，最后再按唯一 token/TMDB 候选决策。

### 35. 只读健康接口重复读取大型 Docker 日志

[app/web_api.py:439](app/web_api.py#L439)、[app/web_api.py:484](app/web_api.py#L484) 和 [app/web_api.py:529](app/web_api.py#L529) 分别读取 `tail=100000`。一个冷缓存 overview 会完整读取同一容器日志三次。

将一次读取结果传入三个 marker 检查，或为容器日志建立短 TTL 的共享缓存。

### 36. HDHive token 刷新锁会触发重复 CMS refresh

[app/clients/hdhive.py:169](app/clients/hdhive.py#L169) 到 [app/clients/hdhive.py:197](app/clients/hdhive.py#L197) 只锁住 refresh 调用，没有在锁内重新读取 token。两个并发过期请求实测触发两次 CMS refresh。

在锁内读取 token generation。若另一请求已经刷新，复用新 token 并跳过第二次 refresh。

### 37. Runner 状态异常时 Web 健康页仍可能显示绿色

[app/task_health.py:82](app/task_health.py#L82) 只在存在旧心跳且超时才设置 stale。[app/web.py:1180](app/web.py#L1180) 到 [app/web.py:1189](app/web.py#L1189) 需要同时把 disabled、error、stopped 和从未心跳列为告警。

实测 `runner_state=error` 且未有心跳时，旧字段 `runner_heartbeat_stale` 为 false。复用旧版页面已有的状态优先级。

## P3 与发布流程

- [bridge.py:4133](bridge.py#L4133) 到 [bridge.py:4139](bridge.py#L4139) 的 Telegram 反馈映射遗漏 `resume_organizing`，动作已经入队但反馈阶段抛 `KeyError`。
- [app/clients/p115.py:1282](app/clients/p115.py#L1282) 与 [app/media/intake_identity.py:139](app/media/intake_identity.py#L139) 对目录默认只取 500 项。超过 500 个顶层视频时会把第一页当作完整清单，应按 offset 读取到末页。
- [scripts/cms-strm-guard/sitecustomize.py:177](scripts/cms-strm-guard/sitecustomize.py#L177) 在 Python 3.12 macOS 上把 `bytearray(1024)` 传给 `fcntl.fcntl(F_GETPATH)`，触发 TypeError 后吞掉异常，导致 dir_fd 路径为空。两个回归测试失败，替换为 `bytes(1024)` 后 10 项守卫测试全部通过。
- [app/assistant.py:1207](app/assistant.py#L1207) 的流式助手在子进程 stderr 大量输出时存在管道读取时序风险。当前实测普通错误只返回“无输出”，应把 stderr 与 stdout 一并消费或用线程收集。
- [app/clients/p115.py:622](app/clients/p115.py#L622) 的 GET 缓存以 URL 和 params 为 key，依赖单实例单 Cookie。若运行时热替换 cookie，旧缓存可能被新 cookie 复用，应在 Cookie 变更时清空缓存。
- [app/unified_migration.py:296](app/unified_migration.py#L296) 只对主数据库文件计算 hash，WAL 中尚未 checkpoint 的数据没有进入迁移 ID。导入前应使用一致性读事务和完整快照。
- [app/backup.py:179](app/backup.py#L179) 的清理策略需与成功发布结果绑定，防止故障期继续轮换。
- [.github/workflows/ci.yml:3](.github/workflows/ci.yml#L3) 只响应 main push 和 PR。[.github/workflows/release-images.yml:3](.github/workflows/release-images.yml#L3) 直接响应 `v*` 并推送镜像。发布前没有强制依赖通过 CI，且 [release-images.yml:43](.github/workflows/release-images.yml#L43) 会让 alpha 预发布标签更新 `latest`。

## 建议修复顺序

1. 先修 TaskRunner 租约栅栏、命令恢复、统一适配器身份映射和迁移原子发布。
2. 再修失效分享清理、混合 STRM 校验、file_info 暂时失败和 HDHive 扣费确认。
3. 同步修正 CMS 升级脚本、WAL 挂载和健康检查，否则运维动作会得到错误状态。
4. 之后处理统一快照批量查询、质量空路径遍历、TMDB 负缓存、日志 bucket 淘汰和 HDHive 页面轮询。
5. 最后补齐发布 workflow、API 边界输入、Telegram 反馈映射与跨平台守卫测试。

## 复杂度审查

本轮没有找到可以在保留旧 Telegram、legacy 页面和统一 TaskStore 兼容层的前提下安全删除的模块。现有主要复杂度集中在兼容投影和双入口迁移逻辑，优先按上述身份映射和批量查询方向收敛。

## 本轮决定

本轮保持工作区原有两处未提交修改，没有直接合并修复。原因是 P1 问题横跨迁移、TaskRunner、统一适配器、Web 和外部集成，单点改动会掩盖其余生产路径。报告中的每个 P1 都有本地临时数据库、假客户端、假 Docker 或现有测试证据，修复时应先补对应回归测试，再分批提交。

---

## 修复结果与验收

原审查中的 20 项 P1 和 17 项 P2 均已在工作区修复。下表沿用原编号，便于从发现追到修复行为和回归用例。

| 原编号 | 修复后的行为 | 回归用例 |
| --- | --- | --- |
| 1、2 | Runner 失去租约后停止取新任务，迟到的结果不会覆盖新状态。数据库命令与执行结果一起提交。清理开始后进程中断时，保留记录供人工核实。 | [Runner 接管与崩溃恢复](tests/test_runner_recovery.py) |
| 3–6 | 新直链任务首次提交 CMS 一次。统一库按当前任务身份读取事实，保留旧 ID 映射。追更新链接、绑定剧集和入队在同一事务完成。旧子任务已有自有分享时保持原记录，整理和恢复同步在重开数据库后仍遵守重试窗口。 | [统一工作流、事务回滚与重试](tests/test_workflow_adapter_regressions.py) |
| 7、8、11、34 | 清理按分享码和提取码逐文件核对，保留共用目录中的其他剧集和媒体文件。混有直链的源目录会停在校验步骤。多季扫描按剧名目录归并。 | [混合目录、文件归属与多季扫描](tests/test_strm_media_regressions.py) |
| 9、10、20 | 115 优先使用目录清单，遇到超时保留全部接收 ID，首个限流响应即进入冷却。CMS 索引读取同目录 WAL，区分存在、确认不存在、读取失败。只有确认不存在才推进删除后的检查。 | [接收、分页、限流与 WAL](tests/test_intake_index_regressions.py) |
| 12、21、30 | 质量清理保护状态未知的分享。删除前再核对路径和内容，直链需重新探测确认失效。复扫异常保留人工处理状态。空目标路径跳过遍历，人工重新处理接口可用，并发巡检只占用一次修复尝试。 | [质量清理与并发巡检](tests/test_quality_automation.py) |
| 13、14、36 | HDHive 付费洗版按服务端最新报价二次确认，变价重新报价。确认令牌绑定资源、任务、聊天和价格，只可使用一次。未取得有效任务 ID 时保留已解锁链接供重试。两个并发过期请求共用一次凭据刷新。 | [报价、确认和入队](tests/test_hdhive_wash_regressions.py) · [凭据刷新](tests/test_hdhive_client.py) |
| 15、16、22–24 | 凭据整组校验并原子保存，重启后的实际客户端取到保存值，清除后恢复环境配置。修改 AI 模型保留开关状态。Emby 海报走同源代理。异常任务 ID 与批量参数返回 400。 | [启动、设置与代理](tests/test_web_integration_regressions.py) · [Web API](tests/test_web_api.py) |
| 17、18、26、27 | 迁移校验输入角色和完整快照，在临时库验证成功后原子发布。报告路径与数据库重合时停止。备份按每个数据源的成功结果轮换，失败时保留已有快照。 | [迁移与并发发布](tests/test_unified_migration.py) · [备份与轮换](tests/test_backup.py) |
| 19、25、37 | CMS 升级按指定 Compose 服务定位镜像及运行容器，守卫检查失败触发回滚。数据库开放给 Runner 时，健康检查核验心跳、租约及运行状态，Web 健康页显示异常。 | [升级及回滚](tests/test_cms_upgrade_regressions.py) · [健康检查](tests/test_doctor.py) |
| 28、29、31–33、35 | 任务列表在 SQL 层限量并批量读取关联表。助手统计使用只读连接。概览跳过海报远程查询，守卫共享一次日志读取。HDHive 轮询单个作业状态。日志限频记录按时间和数量淘汰。 | [查询与远程调用计数](tests/test_read_performance_regressions.py) · [日志容量](tests/test_logging_system.py) |

**P3 与发布流程。** Telegram 的恢复整理按钮已覆盖回执和实际入队。目录分页覆盖第 501 项，并能识别服务端重复返回同页。macOS 的 `dir_fd` 路径守卫已兼容 Python 3.12。流式助手并行消费 stderr，自动诊断遵守工具和自动修复开关。发布镜像前运行 CI，只有正式语义版本标签更新 `latest`。115 客户端在构造时绑定 Cookie，当前代码库没有运行中切换该实例 Cookie 的入口，因此保留现有缓存策略。[Telegram 回归](tests/test_bridge_v02_integration.py) · [助手回归](tests/test_assistant.py) · [发布流程回归](tests/test_release_workflows.py)

### 性能实测

| 本地场景 | 审查基线 | 修复后 |
| --- | --- | --- |
| 500 条任务中请求 20 条开放任务 | 501 个数据库连接，3501 次 SELECT | 1 个连接，7 次 SELECT |
| 助手查询最近 200 条任务的统计 | 207 个连接，1406 次 SELECT，并触发库初始化 | 1 个只读连接，7 次 SELECT，0 次写入 |
| 12 条无海报任务连续刷新两次概览 | 24 次 TMDB 查询 | 0 次 |
| 冷缓存概览检查三个 CMS 守卫 | 3 次容器日志读取 | 1 次 |
| 定位 24 集，剧集目录和季目录清单完整 | 24 次逐文件详情请求 | 2 次目录查询，0 次逐文件详情请求 |

计数来自临时数据库和外部服务替身，衡量的是相同输入下的查询或请求次数。[SQLite 与概览测试](tests/test_read_performance_regressions.py) · [115 目录测试](tests/test_intake_index_regressions.py)

### 最终验证

| 检查 | 结果 |
| --- | --- |
| Python 3.12.12 全量 unittest | 2170/2170 通过 |
| Python 3.14.4 全量 unittest | 2170/2170 通过 |
| 前端 Node 测试与 Vite 生产构建 | 35/35 通过，构建成功 |
| 静态检查 | 31 个 Python 文件的改动行类型检查通过，Python 编译、两个 CMS 脚本的 Bash 语法检查及 `git diff --check` 通过 |
| 浏览器验收 | 清理弹窗只预选失效文件，有效和未知文件禁选。21 积分洗版首次点击停在报价确认，解锁调用次数为零。AI 启用状态与保存值一致，Runner 异常在健康页可见。 |
| Compose 与容器 | Compose 配置解析通过，CMS 配置目录以只读方式挂载到 `/cms`。Docker daemon 未连接，真实镜像构建、容器启动和 CMS 升级仍待运行态验证。 |

两次全量测试期间源码指纹一致。外部服务使用替身，本地浏览器使用临时数据库。交付为当前工作区的未提交改动。
