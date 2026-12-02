# 全链路代码审计与修复记录（2026-11）

本轮基于基线提交 `914f50b` 对 StreamWeave 全链路（夸克适配与播放代理、自愈探针与 Emby 集成、搜索匹配与审计纠错、Worker 调度与全库维护、API 路由与 React 管理后台）完成系统审计，并在第二轮针对“影片播放返回 502”与“存在原盘/蓝光却存低画质”两大线上痛点进行了深度排查，累计对核实的 **22 组问题（涉及 60 个代码文件）** 实施了统一修复。

> 当前修改均保留在工作区，尚未提交 Git，待部署环境实测验收确认后再创建专用提交。

## 修复总览

### 一、夸克适配、转存、播放代理与缓存清理

| # | 审计问题 | 实施修复 | 主要文件 |
| --- | --- | --- | --- |
| 1 | 大合集分享（>100 集/嵌套目录）查不到文件、并发建目录竞态、异步转存失败状态误判与任务字典泄漏、特殊字符 Cookie 截断、已删文件 `IndexError` | `_share_item` 支持完整分页遍历与根目录递归兜底；`_folder_id` 并发冲突自动回查；`get_transfer_status` 精准识别非 `{None,0,1,2}` 失败态并 `pop` 释放已完成任务；新增 `_merge_cookie_header` 替代 `SimpleCookie.load`；`get_playback_url` 对 `data == []` 抛出 `FileNotFoundError` | `adapters/quark/direct.py` |
| 2 | 永久失效判定将 URL/参数含 `404` 误杀正常源；单集失效连带拉黑整份合集索引；转存等待确定性错误仍死等 90 秒谎报 503；首播冗余请求与损坏副本遗留 | `is_permanent_source_error` 剥离 URL 与 ID 参数并排除 401/403/408/429/5xx/超时；`_mark_source_invalid` 仅在 `whole_share=True` 时失效合集索引；`_wait_for_copy` 遇确定性错误立即退出；复用首播校验得到的 `prefix_bytes` 省去 2 次 `/file/download`；损坏副本置 `cleanup_pending=True` 并尽力即时删云盘文件；`target_path` 补全与隐藏任务唤醒兜底 | `internal/discovery/source_health.py`、`internal/transfer/service.py` |
| 3 | 并发 Range 开播互顶 `__puus`；`redirect` 模式 PNG 前缀文件走代理不命中缓存；直链命中 Redis 仍触发 2 次 `/file/download` 反杀直链；旧副本失踪报错不重转存 | `resolver.py` 引入按事件循环隔离的单飞锁 `_resolve_lock`；放宽缓存代理读取允许 `redirect` 模式下 PNG 前缀文件命中；直链命中跳过远端校验；捕获 `FileNotFoundError` 标 `missing` 后自动重转存 | `internal/playback/resolver.py` |
| 4 | 播放代理未启用 302 跟随；`401` 不触发刷源；过期 `file_size` 截断闭区间 Range；后缀 Range 叠加 PNG `prefix_bytes` 产生负 `Content-Range` 与 PNG 头泄漏；续传无重试与刷新复用长会话 | 代理 HTTP 客户端启用 `follow_redirects=True`；`401` 纳入重试与刷源状态码；显式闭区间不被库内旧 `file_size` 截断；后缀 Range 夹紧至 0 并通过 `skip_initial_bytes` 剥离 PNG 前缀；续传改为 3 次有界重试与 401/403/412 刷源；`refresh_parallel_source` 使用独立短事务 | `apps/api/routes/playback.py` |
| 5 | 缓存清理：僵尸 `pending` 任务永不回收；共享副本虚增候选数与预估释放量；删网盘文件漏检同 `quark_file_id` 其他条目的播放活动租约 | 僵尸任务超时改为 `started_at or created_at`；预览与执行阶段过滤 `shared_copy` 并清理越界/共享残留 `cleanup_pending`；删除前检查所有关联同一 `quark_file_id` 的 `media_file_id` 租约 | `internal/transfer/cache_cleanup.py` |

### 二、播放自愈、健康探针、巡检与 Emby 集成

| # | 审计问题 | 实施修复 | 主要文件 |
| --- | --- | --- | --- |
| 6 | Emby 挂载路径硬编码 `/media/`；剧集 `SearchTerm=剧名` 查不到单集导致预热/媒体信息失效；`sync_anime_library_path` 可能误清自定义路径；`refresh_missing_local_metadata` 漏分页、对 `Series` 错取 `.parent` 且阻塞事件循环；全局预热误判集合非空 | 统一相对 `/STRM/` 路径匹配与“Series → ParentId 查 Episode”两步兜底查询；动漫库路径由现有库推导挂载前缀；补全 2000/页分页、修正 `Series` 路径与本地文件检测入线程池；修复 `prewarm.py` 误用 `if _suppress_scheduling` 为 `media_file_id in _suppress_scheduling` | `internal/emby/client.py`、`internal/playback/prewarm.py` |
| 7 | 播放自愈：`redirect` 模式下跟随 302 误判校验；`public_api_base=localhost` 导致 Worker 容器自连失败；多集纪录片与第 2+ 季剧集误判替换；旧副本未标待清理与暂存记录泄漏；新源校验失败死锁；失败任务无限重试与复发被旧告警吞掉 | `redirect` 校验关闭 `follow_redirects` 验证 302 `Location`；`localhost` 不可达自动回退 `http://streamweave-api:8080`；多集纪录片按剧集处理并保留 `Season N/` 上下文；替换时标旧副本 `cleanup_pending` 并删暂存文件，校验失败记黑名单并清空 `staged_file_id`/`search_job_id`；引入 `MAX_REPAIR_ATTEMPTS=8` 与终态 `failed`，复发重开与告警指纹带尝试次数；`finally` 容错 `LeaseUnavailable` | `internal/playback/repair.py` |
| 8 | 资源巡检单共享大目录超时误杀；确认损坏副本未标待清理及失效来源 | 拆分列表 60s 与单缺失文件 25s 独立超时；损坏副本置 `cleanup_pending=True` 并失效对应 `MediaSource` | `internal/playback/resource_check.py` |
| 9 | 区间探针 Python 3.12 关服死锁（`wait_closed` 挂死）；`ffprobe` 字段 `"N/A"` 崩溃；PNG 前缀偏移与 VBR 大文件静态窗口无包；`unknown` 诊断覆盖已有 `warning` 告警 | `close_bridge` 先取消并等待全部活动连接再 `wait_closed`；新增 `_safe_int`/`_safe_float` 与 `block()` 2 次瞬时重试；全链路透传 `prefix_bytes`；VBR 稀疏中点无包时用有流量上限的 `ProbeBridge` 补采；区间诊断 `unknown` 不覆盖既有 `warning` | `internal/playback/interval_probe.py`、`internal/playback/health.py`、`apps/api/routes/catalog.py` |

### 三、搜索匹配、季集号解析、定向搜索、榜单与审计纠错

| # | 审计问题 | 实施修复 | 主要文件 |
| --- | --- | --- | --- |
| 10 | 季集号解析误把 `DTS5.1`/`Atmos7.1` 当季集、父目录 `S01-S02/S02` 取错季、漏 `S01.E01`/`[01]`/中文数字/超 999 集、把 `4K`/`720P`/`60帧` 当集号；同分享替换集数蒸发；网络异常标 `SourceStatus.invalid` | 全面收紧季集正则边界并改为叶到根倒序寻季；支持中文集号、方括号集号与千集番剧；排除分辨率/帧率数字；自然排序分配 fallback；过滤 `MediaFile.status != invalid` 防替换集数丢失；支持多集纪录片；移除宽泛 `Exception`/`TimeoutError` 失效误杀 | `internal/catalog/quark_expand.py` |
| 11 | 年份提取把 `1920x1080`/采样率当年份；片名含年份（如《请回答1988》）与后续季被年份误杀；纯数字/短英文/单字中文片名（《1917》《F1》《影》）别名丢失；画质漏 `DoVi`/`WEB_DL`/`H_265` 且 `48000Hz` 误判 | `extract_years` 排除分辨率与采样率；扣除 `title_years` 并放宽后续季年份；保留主标题短词/数字别名配严格边界匹配；补全画质正则与分辨率前后数字边界 | `internal/discovery/resource_matching.py`、`internal/discovery/media_quality.py` |
| 12 | 本地搜索索引丢日文假名与韩文、词项截断过小、单字标题无法召回、3 字片名被挤出候选窗口；TMDB S00 特别篇导致已播集数归零且未持久化别名/原名/分季元数据、`trending()` 缺 `rank` | 保留假名/韩文、词项上限提至 256、单字走 `normalized_text` 精准查、SQL 按命中词数优先排序；`tmdb.py` 忽略 S00 影响并持久化原名/别名/分季日期到 `extra_meta`、补上 1-based `rank` | `internal/discovery/search_index.py`、`internal/discovery/tmdb.py` |
| 13 | 豆瓣 Top250 缺 `import httpx` 直接 `NameError`；AniList 丢假名/韩文且单条报错回滚整批；`tv`/`anime` 重复双份入库 | 补 `import httpx`；AniList 保留假名/韩文并隔离单条异常；`hot_targets` 与 `anilist` 跨 `tv`/`anime` 复用已有目标与媒体条目 | `internal/discovery/hot_targets.py`、`internal/discovery/anilist.py` |
| 14 | 自动补库：忽略 `http://` 分享链接；单资源帖截断前文丢片名；空频道异常；二轮追 4K 报错或覆写丢失已验证结果；漏 `documentary`；`ResourceRejection` 不跨 `tv`/`anime`；挂读事务跑长外网搜索；展开前未写原名元数据 | 规范化 `http://` 为 `https://`；单链接帖保留完整上下文；空频道短路返回；二轮追 4K 加异常保护并择优保留已有验证结果；补加载 `documentary`；拒绝表跨 `tv`/`anime` 共享；外部搜索前 `commit()` 释放读事务；入库展开前先 `apply_tmdb_details` | `internal/discovery/supplement.py` |
| 15 | 定向搜索组合推荐 $O(2^N)$ 锁死 API；S00 特辑计入集数覆盖；二轮追 4K 无异常保护；定向应用并发冲突键仅单向检查、`retryable` 漏瞬时网络错 | `recommend_result_combination` 增加并集前置剪枝、同 mask 去重、支配子集剪枝、精确搜索池限制（18/≤5）与贪心集合覆盖兜底（30 候选实测耗时 ~3.8ms）；过滤 S00 特辑；应用入队双向检查 `tmdb:` 与 `item:` 冲突键，瞬时异常进 `partial` 重试，跨 `tv`/`anime` 校验拒绝 | `internal/discovery/directed_search.py`、`internal/discovery/directed_application.py` |
| 16 | 历史匹配审计漏别名、缺季上下文误报合法多季剧；`asyncpg` 游标内嵌套写告警报错；修复仅清单集未联动同分享其余集数、漏清 `source_id=NULL` 副本、未清理阻塞重补的 `PlaybackRepairJob` | 审计读取别名与 `MediaEpisode.season_number`/分季上下文；先物化结果再写告警；修复时统一清理同作品同 `share_url` 全部集数、标关联所有 `ready` 副本待清理、删除未完成修复任务并刷新可发布状态 | `internal/discovery/resource_audit.py` |

### 四、Worker 调度、全库维护、STRM 目录生成与告警清单

| # | 审计问题 | 实施修复 | 主要文件 |
| --- | --- | --- | --- |
| 17 | TMDB 404 条目反复捞出卡死 Stage 2；缺集剧集每小时击穿指数退避；片名清洗 `EDR` 误截断 `Cathedral`/`Bedroom`/`Pedro`；停止任务被每秒重复取消打断 `finish()`；全量 STRM 每次把未变更剧集加入刷新引发 Emby `FullRefresh` 风暴；`preserve_item_ids` 阻塞事件循环与心跳；`backfill_artwork` 缺预加载触发 `MissingGreenlet`；热门目录残留悬空软链 | 404 写入版本标记防死循环；仅首次由 `matched` 切回 `pending` 时清空退避；英文噪声词加非字母数字边界；`task_execution` `shield` 保护 `finish()` 且 `control_loop` 对取消 handle 去重；仅实际文件变更才写入 `result.paths` 并稳定选主/递增无集号文件；`rglob` 移入 `publication_io` 线程池；`backfill_artwork` 补全 `selectinload` 与 `publication_lease`；同步清理热门目录软链 | `internal/discovery/metadata_enrichment.py`、`internal/common/paths.py`、`internal/task_execution.py`、`internal/catalog/coordination.py`、`internal/generator/publication.py`、`internal/generator/catalog_generator.py`、`internal/metadata/backfill.py` |
| 18 | 内部隐藏任务产生无法处理的僵尸告警；坏片修好重置为 `unknown` 不自动关告警；Webhook 串行阻塞 25s；取消订阅/失去可用源未清旧通知导致复发不提醒；未配置 Emby 导致刷新阶段报错；`tmdb_sync` 跳过同步时误传空集 `cleanup_hot=True` 清空精选目录；连载剧单集缓存冻结整剧生成；后台收尾完不把 `resource_availability` 恢复为 `success`；多批补库覆盖前批结果、`expand_lock` 包裹漫长外网抓取、实时速率/ETA 长期为空 | `resolve_incident` 支持可选 `reset_fingerprint`（默认 `False` 兼容去重单测）；`sync_incidents` 跳过 `INTERNAL_TASK_KEYS` 并将 `unknown` 视为解除告警；Webhook 改为有界并发发送；退订与失源时重置通知指纹；Emby 未配置统一优雅跳过；精选发布从 DB 实时补齐上榜条目且同步跳过时禁用 `cleanup_hot`；细化 `protected` 不冻结已可发布连载剧；补源收尾同步将 `repair` 阶段置 `success`；补库外网搜寻移出全局 `expand_lock`、多批统计累加并在 `tmdb_sync` 阶段等锁同步进度；`update_task_progress` 运行中实时估算速率与 ETA | `internal/incidents.py`、`internal/watchlist.py`、`internal/monitoring.py`、`internal/library_maintenance.py`、`apps/worker/main.py` |

### 五、API 路由、系统设置、Nginx 与 React 管理后台

| # | 审计问题 | 实施修复 | 主要文件 |
| --- | --- | --- | --- |
| 19 | `ENCRYPTION_KEY` 轮换致全站 500 无法进设置页；数值/枚举设置缺范围校验；`.env` 凭据弹窗回显空白且无法显式清空密钥；换夸克账号测连接遇旧副本报 `IndexError`；豆瓣模式下 TMDB 测连接假绿灯、OpenList 不校验登录凭据；找资源页常驻假“补库已暂停”横幅；任务 `stop`/`scan` 残留 `run_payload` 劫持后续运行或覆盖排队清理；盘搜同步报错被事务回滚吞掉；定向搜索历史清除漏 `interrupted`、`probe_result` 缺 Cookie 500、`select_media` 不更新简称标题；仪表盘挂载检测阻塞且缓存并发写冲突；Nginx 1MB 上传 413 与 60s 504 | 解密失败降级记告警不崩全站；`Settings` 补齐数值范围与 `Literal` 校验；`get_group_secrets` 回退有效配置并支持 `clear_keys` 清空密钥；夸克/TMDB/OpenList 校验改为真实有效探测；修复 `supplement_paused` 误报；`tasks.py`/`maintenance.py` 安全解析 JSON、清理残留 `run_payload`、拒绝覆盖运行中清理任务与绕过破坏性确认；`search_sources.py` 报错前提交 `last_sync_error`；补全 `interrupted`、无 Cookie 分享探测、更新标准标题与单集归属校验；`dashboard.py` 挂载检测入线程池与唯一临时文件原子替换；`nginx.conf` 设 `client_max_body_size 10m` 与 `300s` 代理超时（完整保留 `X-Forwarded-For $remote_addr`） | `internal/config/runtime.py`、`internal/config/settings.py`、`apps/api/routes/settings.py`、`apps/api/routes/watchlist.py`、`apps/api/routes/tasks.py`、`apps/api/routes/maintenance.py`、`apps/api/routes/search_sources.py`、`apps/api/routes/directed_search.py`、`apps/api/routes/dashboard.py`、`apps/web/nginx.conf` |
| 20 | 前端交互与安全：定向搜索按错前缀把 409 渲染成绿色成功条、切历史残留预览弹窗、选条目缺防重与报错、`partial` 提前停吐司、单集输入缺防抖；找资源下拉含后端不支持类型与允许对已找到项点搜索；媒体页 URL 变化抽屉不同步与快速/深入加载态混淆；上传失败后无法重选同名 JSON；仪表盘报错隐藏计划任务区且改调度误清缓存预览；设置页缺数值边界与清空密钥；实时日志翻页不暂停轮询；日志时间缺东八区时区对齐；区间诊断关闭不中止后端请求；登录页明文将管理员密码写入 `localStorage` | 全面修复上述交互状态、弹窗防误关、Mutation 重置、URL 路由同步（`useLocationSearch`）、显式 `tone` 告警、防抖、东八区统一格式化、`AbortController` 诊断取消及清除 `localStorage` 明文密码（仅记住用户名） | `apps/web/src/lib/router.tsx`、`apps/web/src/pages/DirectedSearchPage.tsx`、`apps/web/src/pages/WatchlistPage.tsx`、`apps/web/src/pages/MediaPage.tsx`、`apps/web/src/pages/IncidentsPage.tsx`、`apps/web/src/pages/SearchSourcesPage.tsx`、`apps/web/src/pages/DashboardPage.tsx`、`apps/web/src/pages/SettingsPage.tsx`、`apps/web/src/pages/LogsPage.tsx`、`apps/web/src/pages/LoginPage.tsx`、`apps/web/src/components/LogsDrawer.tsx`、`apps/web/src/components/PlaybackDiagnosis.tsx` |

### 六、专项深挖：播放 502 / 无法播放 与 原盘/蓝光却存低画质

| # | 线上痛点与深层根因 | 实施修复 | 主要文件 |
| --- | --- | --- | --- |
| 21 | **播放 502 / 无法播放**：① 夸克 `_download_data` 仅合并当次响应 `Set-Cookie`，一旦后续响应省略 `__puus` 即退回旧 Cookie 致 CDN 拒流 403/412；② 未命中缓存时 1 秒内连打 3 次 `/1/clouddrive/file/download`（存在性校验+头校验+取播放地址），且 `get_ready_copy` 缺异常保护易直崩；③ 代理单请求默认 8 路并发在播放器多 Range 开播时易冲垮夸克 CDN 限流，重试仅 2 次无退避且缺真实上游错误日志；④ 单源转存遇网络抖动零重试直接 502；⑤ 无 Range + PNG 前缀 `GET` 遇上游返回 `200 OK` 时直接报 502 | ① 适配器维护会话级 `_session_cookies` 与 15s 短期 `_download_cache` + per-file 锁，将 3 次 `/file/download` 合并为 1 次；新增 `invalidate_download_session()` 在 401/403/412 刷源时以干净基础 Cookie 强制重签 `__puus`；② `get_ready_copy` 对 `get_personal_file` 加异常区分保护（仅 `FileNotFoundError` 标 `missing`，瞬时异常保守放行）；③ 单源非永久转存失败增加 1 次短退避原地重试；④ 代理并发调优为 4（后台 16）、首包重试增至 3 次并按 429/5xx/超时短退避与打详细警告日志；⑤ 无 Range + PNG 前缀遇 `200 OK` 时通过 `skip_initial_bytes` 安全剥离前 8 字节流式输出 | `adapters/quark/direct.py`、`internal/transfer/service.py`、`internal/playback/resolver.py`、`apps/api/routes/playback.py` |
| 22 | **有原盘/蓝光却存低画质**：① `_is_video` 与 `media_validation` 漏 `.m2ts`/`.mts`，全部 BDMV 文件夹原盘直接被过滤丢弃，且 `BDMV/STREAM/` 多分段易触发多文件歧义丢弃或纯数字误判短剧；② `media_quality` 不认中文“蓝光”，文件名含 `x265`/`x264` 抹杀父目录 `BluRay` 标签，无分辨率标注的蓝光/原盘（如 `00001.m2ts`）分数竟低于 `720p/480p`；③ 电影验源丢弃帖子上下文与体积下限，导致极简命名的 48GB 真原盘败给 1.5GB `1080p WEB-DL`；④ 补源 `verify()` 硬截断仅验前 8 条，排在第 9+ 位的真原盘永不验证；⑤ `dedup.py` 合并同电影多版本时死保已发布低画质旧文件、把新入库 4K 原盘标 `invalid` 当低优先级备胎；⑥ 定向搜索电影追 4K 未在常规搜索无原盘时补搜 `4K`/`蓝光` 关键词 | ① 全链路支持 `.m2ts`/`.mts` 与 BDAV 192 字节头校验；`resource_matching` 放行 `BDMV/STREAM/` 数字片名并按 BDMV 根目录折叠仅保留最大主正片；② 识别中文“蓝光”/BD25~100/UHD-BD，仅限制重编码文件不继承 `REMUX/原盘` 而保留父目录 `BluRay`，为无分辨率标注的原盘/蓝光和大体积极简电影提供保底分辨率并支持帖子上下文弱补充（附 ≥12GiB 防标题党校验）；③ SQL 预排序纳入 `蓝光`/`BluRay` 分级；④ `supplement.verify` 改为分批探测（最多 3 批直到找到 4K 原盘）；⑤ `dedup.py` 未发布按画质选主，若新并入文件画质严格高于已发布 `primary`，原地保持 `primary.id` 稳定但提升高画质源优先级、升级元数据并标旧低画质副本待清理重转存；⑥ `directed_search` 电影常规搜索未命中 4K 原盘时自动补搜 `片名 4K` / `片名 蓝光` | `adapters/quark/direct.py`、`internal/media_validation.py`、`internal/discovery/media_quality.py`、`internal/discovery/search_index.py`、`internal/discovery/resource_matching.py`、`internal/discovery/supplement.py`、`internal/catalog/dedup.py`、`internal/catalog/quark_expand.py`、`internal/discovery/directed_search.py` |

## 验证记录与边界说明

### 本机已完成验证
1. **Python 全量语法编译**：全部 47 个修改过的 `.py` 文件执行 `python3 -m py_compile` 全部通过（0 错误）。
2. **核心纯逻辑回归校验**：使用 `.venv/bin/python` 运行两轮共 16 组边界断言脚本，全部通过：
   - 第一轮 10 组：夸克 Cookie 合并保真、永久失效状态分类、季集号解析、年份与短标题/数字别名边界、画质解析、标题清洗、区间探针 `"N/A"` 安全转换、Emby 相对 `/STRM/` 匹配、定向搜索 30 候选剪枝组合（3.8 ms）、`Settings` 越界校验；
   - 第二轮 6 组：`.m2ts`/`.mts` 192 字节 BDAV 包头校验、中文“蓝光”/`x265` 目录保留/无标签原盘与极简大文件打分及防标题党校验、BDMV 主正片折叠（含根目录直放 `BDMV/STREAM/`）、`DirectQuarkAdapter` 15 秒短期去重合并 3→1 次 `/file/download` 与 `__puus` 会话累积/强制刷新、`dedup.py` 已发布低画质原地升级 4K 原盘并标旧副本待清理、`supplement` 跨批次探测（10 候选跨 3 批捞出第 10 条 4K BDMV 原盘）及原有 5 组选优单测矩阵。
3. **前端严格类型编译**：执行 `cd apps/web && ./node_modules/.bin/tsc -b` 全部通过（0 错误）。
4. **Nginx 代理头契约校验**：核对 `apps/web/nginx.conf` 所有 `proxy_pass` 区块均严格保留 `proxy_set_header X-Forwarded-For $remote_addr;`。

### 生产服务器部署与端到端实测验证（2026-11-30）
- **部署目标**：生产服务器 `<production-host>`（`<deploy-dir>`），保持 `sw-postgres`、`sw-redis`、`sw-openlist`、`sw-emby` 不中断。
- **远端线上补丁无损融合**：部署前识别并融合了服务器 2026-10-16/17 的 17 处线上更新（含 `adapters/quark/share_guard.py` 分享接口并发限流、`internal/discovery/retry_policy.py` 6 次有界退避与 `stopped` 终态、`WatchlistPage.tsx` 停止态展示及 `playback.py` 内部异常 503 降级），避免覆盖回退。
- **回滚快照**：已创建镜像回滚标签 `streamweave-audit-rollback-{api,worker,web}:20261130`、源码包 `.deploy-backups/source-before-20261130.tar.gz` 与数据库逻辑备份 `.deploy-backups/pg-before-20261130.dump`。
- **容器构建与启动**：`streamweave_streamweave-api`（含 Python 3.12）、`streamweave_streamweave-worker`、`streamweave_streamweave-web`（含 `tsc -b && vite build` 与 Nginx 1.27）全部一次构建成功并平滑重启，`sw-api`、`sw-worker`、`sw-web` 均进入 `healthy` 状态，`/health`、`/ready`（`database: true, redis: true`）与 Web 3001 端口全部正常。
- **服务器 Python 3.12 自动化测试**：
  - 核心模块套件（`test_direct_quark_adapter`、`test_resource_matching`、`test_quark_expand`、`test_catalog_supplement`、`test_playback_transfer`、`test_admin_console` 配置项及修复后的 3 处回归用例）全部通过；
  - 新版 `test_media_quality.py` 全部 19 项通过；
  - 并在实测中顺带发现并补修了中文 `4K60帧`/`4K120帧` 分辨率正则漏判问题。
- **真实播放与管理端到端验证**：
  - 《星际穿越》74.3 GB 4K BluRay REMUX（`qmf_2f33e64768fa2163a4f74f9e`）：`HEAD` 0.80s 返回 `200 OK`；3 路并发 `GET Range` 1.17s 全部返回 `206 Partial Content`（日志证实仅触发 1 次上游解析，零 502/403，Matroska 容器头有效）；
  - 此前 11 月 17 日失败的《凡人修仙传》S01E195（`qmf_390de688044598829ee5d1d8`）：`GET Range` 0.65s 返回 `206 Partial Content`，ISO-BMFF 文件头有效；
  - 经由 `sw-web` Nginx（3001 端口）验证前端首页与 `/api/v1/dashboard`、`/api/v1/tasks`、`/api/v1/incidents`、`/api/v1/watchlist`、`/api/v1/settings`、`/api/v1/catalog/items`、`/api/v1/directed-search/jobs` 全部返回 `200 OK`。

### 第三轮功能增强与生产验证（2026-12-01 ~ 2026-12-02）
1. **豆瓣 Top 250 全量画质洗版与错绑纠偏**（新增脚本 `scripts/upgrade_douban_top250.py`）：
   - 匿名查分享、原地保留 STRM ID、只升不降并纠偏历史错绑，累计升级/纠偏 **147 部**；
   - `2160p / 4K REMUX` 由 22 部提升至 **68 部（+46）**，`4K` 合计由 70 部提升至 **124 部（+54）**，`1080p REMUX` 由 16 部提升至 **39 部（+23）**，未知画质由 49 部降至 **17 部（-32）**；
   - 实测洗版后的 `#3 泰坦尼克号`（85.03 GB 4K REMUX DV，4.78s 返 206）与 `#24 教父`（79.95 GB 4K REMUX，4.45s 返 206）首次自动转存 + 拉流成功、Matroska 头有效、零 502。
2. **豆瓣电影 Top 250 播放器严格 1–250 排序改名**（`internal/generator/catalog_generator.py`）：
   - `STRM/豆瓣电影Top250` 镜像生成时，`.strm` 统一增加 `Top 001.`–`Top 250.` 前缀（保留软链，不影响 `STRM/电影/` 正式库原名）；
   - 生成独立 `movie.nfo`，写入 `<title>Top 1. 肖申克的救赎</title>` 与 `<sorttitle>Top 001</sorttitle>`（热门榜同步写入 `<sorttitle>{rank:03d}</sorttitle>`）；
   - 线上 249 部可播影片全部重构完成并执行 Emby NFO 重载刷新，Emby 中实测按 `Top 1. 肖申克的救赎` → `Top 2. 霸王别姬` → … → `Top 10. 楚门的世界` 严格有序。
3. **新增「综艺」独立目录与豆瓣热门综艺全链路接入**（`internal/discovery/douban.py`、`hot_targets.py`、`supplement.py`、`catalog_generator.py`、`internal/emby/client.py`、`internal/common/paths.py`、`apps/worker/main.py`、`internal/library_maintenance.py`、`apps/api/routes/dashboard.py`、`tests/test_variety_catalog.py`）：
   - 接入豆瓣热门综艺数据源 `GET /rexxar/api/v2/subject/recent_hot/tv?category=show&type=show`，并在 `_resolve_douban_row` 增加多季季号（`第X季`/尾数字）与副标题（`·`/`：`）剥离回退及续季年份放宽，将热门综艺 TMDB 匹配率提升至 **51 / 55（92.7%，Top 15 命中率 100%）**；
   - 零数据库迁移，以 `extra_meta.content_kind = "variety"` 标记综艺并独立发布至 `STRM/综艺/<地区>/...` 与 `STRM/豆瓣热门综艺/001. ...`（不混入 `STRM/电视剧/` 和 `STRM/豆瓣热门剧集/`）；补源针对综艺放宽多季总集数严卡、保留标题身份与排除词核验，并在 `supplement_catalog` 分配独立配额与定向补源全量跑满；
   - `EmbyClient.sync_variety_library_paths()` 自动在 Emby 创建「综艺」与「豆瓣热门综艺」两个媒体库、同步排除精选库全局搜索并更新首页顺序；
   - 服务器 Python 3.12 单测 `test_variety_catalog.py` 5/5 全通，关联回归套件 105/105 全通；
   - 首轮全量抓取与补源成功上架 **38 部豆瓣热门综艺 / 1,207 期 STRM**，抽检《后会友期 (2026)》S01E01 实播 Range 206 在 4.45 秒返回有效 MP4 数据流、零 502。
4. **Emby 透明去重反代（消除跨库重复播放记录）**（新增 `apps/emby_proxy/main.py`、`tests/test_emby_proxy.py`，更新 `docker-compose.yml`）：
   - 部署轻量反代容器 `sw-emby-proxy` 接管宿主机 `8096`（`sw-emby` 保留内网 `emby:8096` 与宿主机本地 `127.0.0.1:18096` 备用直连口，客户端免修改地址）；
   - 仅对全局播放记录/继续观看 JSON 接口（`/Users/{uid}/Items/Resume`、`/Shows/NextUp`、无 `ParentId` 的 `IsResumable`/`IsPlayed`/`DatePlayed` 查询）按 `ProviderIds`（`streamweave`/`Tmdb`/`Imdb`）实时去重，优先保留主库条目、保持原排序并补偿首页 `Limit`，其余 HTTP 与 WebSocket（`/embywebsocket`）全部流式原样透传；
   - 部署前已在服务器 `.deploy-backups/emby-proxy-20261202/` 备份原配置、镜像标签与一键回滚脚本 `rollback.sh`；
   - `tests/test_emby_proxy.py` 4/4 全通；线上对比验证 `IsResumable` 从 20 条重复去重为 13 条干净主库记录，`DatePlayed` 前 8 条零重复，单库 `豆瓣电影Top250` 排序、图片流及 WebSocket 握手均通过，并经用户 SenPlayer 实测验收通过。

> 全部已验收修复与增强功能均已按阶段创建本地专用 Git 提交（尚未执行 `git push`）。
