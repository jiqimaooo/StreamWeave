# 后端审计修复与验收

本轮针对架构审计确认的问题实施修复，保留既有开源准备改动。修复已于 2026-09-06 部署，生产复核记录见下文。此前的自动化验证使用隔离数据库和媒体目录。

架构修复验证（2026-09-06）：全套 **410 项测试通过，无跳过**，耗时 119.79 秒；包含真实 PostgreSQL/Redis 集成测试。Web 生产构建、Python wheel 构建、Compose 主配置及可选 FUSE/Emby 配置校验通过；41 个 Python 运行时依赖和 npm 依赖未检出已知漏洞，待交付文件秘密扫描零命中。GitHub SSH 仓库读取成功。这些结果对应当时版本和扫描时间。

| 审计问题 | 实施结果 | 回归证据 |
| --- | --- | --- |
| API 与 Worker 运行时配置不一致 | 业务依赖统一读取数据库覆盖配置；适配器指纹覆盖文件大小过滤和公共 URL | `test_runtime_dependencies.py` |
| 定时任务重复领取、重启后假运行 | await 前本地领取、Redis owner 租约、DB owner/heartbeat、条件写回；仅恢复过期所有权 | `test_task_execution.py`、`test_service_integration.py` |
| 任务部分失败/跳过被显示为成功 | success/partial/skipped/failed/interrupted 分开显示；索引等待锁，监督循环故障后恢复 | `test_task_scheduling.py`、`test_admin_console.py` |
| 转存旧锁删除新锁、长任务租约过期 | 随机 token、原子续租/释放、失租取消；provider I/O 前结束短事务 | `test_distributed_leases.py`、`test_playback_transfer.py` |
| 应用确认重复消费、早报成功、失败不可恢复 | HTTP 202 持久化申请；确认消费与申请同事务；按阶段恢复和 owner 条件写回，目录/Emby/清理完成后成功 | `test_directed_application.py`、`test_directed_search.py` |
| 单集替换后旧 URL 缓存继续命中 | URL/headers 缓存绑定具体 PersonalCopy 和云盘文件版本 | `test_playback_transfer.py` |
| 长播放中缓存被删除 | ASGI 活动租约持续到流关闭；同资源锁内重查活动/保留期/共享副本；待删除记录持久化恢复 | `test_quark_cache_cleanup.py`、`test_distributed_leases.py` |
| 健康摘要漏掉视频断帧、缺样本假健康 | 仅视频轨独立时间窗检测；无足够包返回 unknown；深入探测注册活动租约 | `test_media_health.py`、`test_runtime_dependencies.py` |
| 搜索取消迟缓、running 重启遗留 | 原子领取、心跳、取消监听与提交时所有权检查；中断状态可重试 | `test_task_execution.py` |
| 预热任务无限驻留、退出不释放 | 超时、并发上限、冷却 TTL、shutdown 取消与回收 | `test_playback_prewarm.py` |
| API/Worker 目录并行修改 | 共用 catalog 写租约；发布使用共享目录文件锁；失败生成不清除之前的发布文件 | `test_task_execution.py`、`test_runtime_dependencies.py` |
| 启动时并行改表、缺少版本链 | 独立 Alembic 命令，兼容旧库；生产启动只检查版本；PG 事务锁串行迁移 | `test_service_integration.py`、`test_runtime_dependencies.py` |
| Redis/适配器连接泄漏、登录阻塞事件循环 | 共享 Redis 生命周期；退休适配器等待在途请求；密码校验进线程，登录共享限流 | `test_runtime_dependencies.py` |

实现按职责拆出任务执行、定向搜索执行、持久化资源应用、catalog 协调、文件发布、租约、客户端管理和版本迁移模块，保持现有单体部署。

## 验证边界

自动化测试使用独立 SQLite、合成媒体、模拟 provider，以及在临时目录编译启动的真实 PostgreSQL/Redis。真实数据库测试使用随机 schema，Redis 使用独立键前缀；没有运行生产清理或转存。CI 同样包含 PostgreSQL/Redis 集成测试和容器构建。

本机已执行 Web 生产构建、Python wheel 构建并核对迁移文件随包发布、Compose 主配置与可选 FUSE/Emby 配置校验。本机没有 Docker daemon；容器构建和实际启动随后在部署环境完成验证。

另已在隔离 PostgreSQL/Redis 实例运行真实 API 和 Worker 子进程，使用 production 配置与仅内存保存的随机测试凭据。验证了未迁移数据库拒绝启动、显式迁移及重复迁移、`/ready`、未登录访问拒绝、登录和账号查询、手动元数据任务 `queued → skipped`（缺少 TMDB 凭据）、数据库租约释放，以及 SIGTERM 完整退出。该运行启用只允许回环网络的保护，没有尝试访问外部服务；测试进程、独立数据库和 Redis 已清理。

生产部署前已备份数据库和配置，迁移至 `0004_application_owner`；API、Worker、Web 完成替换，PostgreSQL、Redis、OpenList、Emby 保持运行。健康检查、既有管理员登录及一个现有副本的播放 HEAD 请求通过，响应支持 Range，活动租约随后释放。Worker 装载原有计划和暂停状态。长时间播放、快进/续播和完整替换恢复流程仍未作为本轮端到端验收完成，后续部署仍应执行[备份及迁移流程](deployment.md)。

## 短片名误匹配修复与复核

《地母》的候选曾因简介中的“当地母亲”误命中短片名，实际资源为《谣言》的 `04.mp4`。共享标题判定现对两至三个东亚文字字符的别名保留边界，补库、定向搜索和资源审计使用同一判定。无其他可用来源的错误文件随审计修复标为 invalid；存在备用来源时保留文件可用状态。

该修复的完整测试运行结果为 **404 passed、9 skipped**（临时容器未配置相关集成测试环境）。随后补充无备用来源时的文件失效逻辑，最终相关 **32 项回归测试全部通过**。API/Worker 已部署相同代码。生产错误来源、索引和副本已失效，错误发布目录已移除，旧地址返回 HTTP 410。

2026-09-13 复核：API 健康检查通过，修复代码哈希一致；9 月 11 日补搜没有重新匹配错误来源。对 138 个已配置频道分别查询中文名和原名均无候选，Emby 无残留《地母》条目，正确资源仍待找到。Worker 的既有目录归属冲突、Top250 同步超时和动漫数据源 HTTP 403 仍单独保留，不能据健康检查宣称所有后台任务均无错误。

302 重定向后的外部播放器不能向 API 持续发送活动心跳。没有可用 Emby 播放状态时，已播放的直连云盘缓存会保守保留。资源清理仍沿用默认暂停和手动确认边界。

已确认但尚未发布的失败应用可以“放弃本次应用”，释放作品占用；暂存副本进入持久化待清理状态。目录切换已经生效的应用只能从当前阶段恢复，避免用取消操作留下未完成的发布。
