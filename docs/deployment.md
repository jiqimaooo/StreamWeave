# 部署、升级与恢复

本文面向自行管理的实例。首次安装入口见 [README](../README.md#快速开始)；是否公开仓库仍待项目所有者决定。

## 新建实例

使用 Docker Compose v2 和 Python 3.12。在仓库根目录运行：

```bash
python3.12 scripts/init_env.py
```

编辑配置并按下一节准备数据目录权限后，启动服务：

```bash
docker compose config -q
docker compose up -d --build
docker compose ps
curl --fail http://127.0.0.1:8080/health
```

脚本创建 `.env` 并生成随机秘密，已有文件时拒绝覆盖。先用本地编辑器完成配置，再启动服务。`docker compose config` 的完整输出可能包含解析后的秘密，因此校验使用 `-q`。初始化后默认使用生产安全设置和 mock 网盘模式；接入真实账号时配置 Cookie、TMDB 和 Emby，并把 `PUBLIC_API_BASE` 改为媒体客户端可访问的地址。

管理员用户名和初始密码取自 `.env`；API 仅在数据库中不存在该用户名时创建账号。后续修改 `ADMIN_PASSWORD` 不会自动改变已存在账号的密码，也不要通过删除数据库恢复登录。

内置 Emby 为可选 profile。默认 Compose 包含 `/dev/dri` 设备映射，仅适用于存在该设备的主机；其他主机应使用现有 Emby，或在部署配置中明确调整设备映射后再启用。

## 首次安装的数据目录权限

API 和 Worker 以容器内 UID/GID `1000:1000` 运行。普通 Linux Docker 的绑定挂载保留宿主机权限；若源码目录属于 root 或其他 UID，健康检查可能通过，但生成媒体目录或 mock 缓存时仍会失败。仅对尚无运行数据的新实例准备以下三个目录：

```bash
mkdir -p data/media-library data/mock-quark-cache data/logs
sudo chown 1000:1000 data/media-library data/mock-quark-cache data/logs
```

不要对整个 `data/` 递归更改属主或开放全部写权限：PostgreSQL、Redis、OpenList 和 Emby 有各自的用户及持久数据权限。已有实例应保留原权限，单独核查必要目录后再安排迁移。rootless Docker 或用户命名空间映射环境须按实际 UID 映射准备权限；macOS Docker Desktop 通过共享文件系统处理宿主机目录，应启用目录共享并实际验证写入，不照搬 Linux 的属主设置。

## 网络与访问

管理界面使用 Tailwind CSS 4，浏览器要求为 Safari 16.4+、Chrome 111+ 或 Firefox 128+；此要求不影响 Emby 等媒体客户端的播放接口。版本要求见 [Tailwind 升级说明](https://tailwindcss.com/docs/upgrade-guide#browser-requirements)。

PostgreSQL 和 Redis 默认不发布宿主机端口。需要本地调试连接时，通过仅绑定 `127.0.0.1` 的部署覆盖配置单独开放；不要向互联网开放无认证 Redis。API、Web、OpenList 和可选 Emby 的端口按 Compose 配置发布，部署者需配置网络边界。

内置 Web 与 API 通过专用 `api_proxy` 网络通信，默认网段为 `172.30.253.0/29`，Web 地址为 `172.30.253.2`，API 地址为 `172.30.253.3`。两个服务都使用固定地址，避免先启动的 API 自动占用 Web 的地址。API 只信任 Web 地址提供的客户端 IP，Web 会覆盖访问者自带的 `X-Forwarded-For`，使登录限流按实际连接 Web 的地址分别计数；直接访问 `8080` 的客户端不能通过该头伪造来源。如果网段与现有 Docker 网络或局域网冲突，在 `.env` 同时设置 `API_PROXY_SUBNET`、`WEB_PROXY_IP` 和 `API_PROXY_IP`，两个 IP 必须是该网段内不同的可用地址，然后执行 `docker compose config -q`。已有实例应用此网络调整时需要同时重建 API 和 Web 容器；无需重建数据库和 Redis。若 Web 前面还有自己的反向代理，须在 Web 的 real-IP 配置中明确列出可信代理地址并核对限流；不能直接将 API 的 `FORWARDED_ALLOW_IPS` 设置为 `*`。

媒体客户端必须能访问 `PUBLIC_API_BASE`。容器内的 `localhost` 指向该容器自身，通常不能用来指代宿主机 API。OpenList 只读挂载媒体目录，但只读不等于私密；STRM 中的令牌赋予播放能力，仍需设置读取权限。

通过互联网访问时，为管理与播放入口配置 HTTPS、反向代理和适当的访问控制。不要在代理访问日志中记录查询串、Authorization 或 Cookie。排障时仅分享已脱敏的时间、媒体 ID、请求路径和状态码。

## 备份、升级与回滚

### 核心恢复快照与隔离演练

在 Docker 宿主机执行下面的工具，输出目录放在项目、媒体库和公开下载目录以外的持久磁盘。工具核对 `sw-api`、`sw-worker`、`sw-postgres` 的 Compose 项目及服务标签；现有实例默认使用项目名 `streamweave`，其他名称用 `--project-name` 指定。主机 Python 3.9 以上即可执行，不要求安装应用依赖。

```sh
python3 scripts/backup_instance.py --project-dir /path/to/StreamWeave \
  --output /private-backups/streamweave-2026-09-13 --stop-writers
python3 scripts/verify_backup.py /private-backups/streamweave-2026-09-13
```

`--stop-writers` 是一致快照的必填授权：API 和 Worker 暂停期间管理及播放入口短暂不可用，正在执行的任务依靠持久状态在恢复后处理。脚本记录它们原本的运行状态，在备份失败时也只恢复原来运行的容器；不会启动原本停止的 Worker，不会操作相邻服务。备份目录为 `0700`，文件为 `0600`；生产环境仍应把快照加密存入独立备份介质。`/tmp` 仅适合临时演练，必须迁往持久位置，不能作为最终备份保留策略。

快照包括 PostgreSQL custom-format 逻辑备份、每张业务表的行数、原始 `.env` 和 Compose 文件、API 容器实际环境（用于保留生效的加密密钥）、媒体库中的 STRM/NFO/JSON/M3U 文本及相对符号链接；保留 `.strm-links` 和条目之间的对应关系。SHA-256 清单检测文件损坏。图片、原始视频、Redis、OpenList 数据、Emby 配置与播放记录、外部 Secret 文件不在这个**核心恢复快照**内，应按下文完整实例备份要求另行保存；图片可重新生成，这个工具不代表已备份视频内容。

验证工具先检查哈希和归档路径，再使用快照记录的 PostgreSQL/API 镜像 ID，在临时内部 Docker 网络和临时数据卷中恢复数据库，不发布宿主机端口，也不加入生产网络。它比较全部表的行数，并使用快照中实际生效的 `ENCRYPTION_KEY` 解密恢复库里的全部加密设置，最后销毁演练容器、卷和网络。所需镜像必须仍在宿主机；请与快照一起保留对应镜像或可拉取的镜像摘要。验证成功会保存 `verification-*.json`，不输出密钥或凭据。

出现 `INCOMPLETE`、哈希错误、解密失败或表行数不一致时，快照不能视为通过验证。演练只证明核心数据可恢复，不能证明登录、转存、Emby 播放和第三方 Cookie 仍有效；上线回退前仍需验证这些实际流程。脚本没有“覆盖生产数据库”入口，正式恢复必须选择明确的恢复时点、停止写入，并把数据库、配置和媒体文本还原到同一快照；若 `.env` 与当时容器环境有差异，必须对照私密的 `runtime-api-environment.json` 恢复实际生效的加密密钥。

数据库由 `migrations/versions/` 中的 Alembic 版本链升级。生产 API 和 Worker 仅检查数据库版本，不在启动时改表。Compose 的一次性 `streamweave-migrate` 服务成功后，业务服务才会启动；多个迁移进程通过 PostgreSQL 事务级 advisory lock 串行执行。首次升级会兼容没有版本号的旧库，并保留业务数据。

升级前先停止会写入数据库和媒体目录的 API、Worker，记录当前源码版本、镜像摘要、Compose 文件及配置，然后建立一致备份：

- PostgreSQL 逻辑备份，或在数据库停止后进行一致物理备份；不要直接复制正在写入的数据库目录。
- `.env`、外部 Secret 以及与数据库配套的 `ENCRYPTION_KEY`，加密保存并限制权限。
- `data/media-library/`、`data/openlist/`、`data/emby/`（如启用）、`data/redis/` 和实际启用的其他服务状态。
- 自定义来源、rclone 配置及需要保留的运维配置。

备份应放在仓库和公开下载目录之外。定期在隔离环境恢复，验证登录、加密凭据解密、目录与个人副本映射；只有生成了备份文件不足以证明能够恢复。不要对正在工作的实例执行 `docker compose down -v` 或删除 `data/`。

在备份及测试实例验证之后，升级流程为：

```sh
docker compose stop streamweave-api streamweave-worker
docker compose build streamweave-api streamweave-worker streamweave-migrate
docker compose run --rm streamweave-migrate
docker compose up -d streamweave-api streamweave-worker
```

非 Compose 部署先运行 `python -m scripts.migrate_db`（同一生产环境配置），再启动 API/Worker。`alembic upgrade head` 使用相同异步驱动和迁移锁。迁移失败时业务服务保持停止，先解决错误；版本链不提供会丢失任务状态的自动降级，回滚依赖一致备份。

Redis 是生产任务领取、转存、活动播放保护及登录限流的必需服务。连接失败时相关写操作等待重试或明确失败，不降级为跨进程不安全的本地锁。`/health` 仅表示 API 进程可响应，`/ready` 验证数据库与 Redis；两者均不能证明 Worker 或真实视频链路正常。

资源应用现在先返回 HTTP 202 和持久化应用状态，由 Worker 分阶段处理；失败后可重试，目录、Emby 刷新或旧缓存清理未完成时显示“部分完成”。不要在有待恢复应用或待删除缓存时回退到不识别这些状态的旧代码。302 重定向后的外部播放无法由 API 持续观察；没有可用 Emby 播放状态时，已播放的直连缓存会保守保留。

先在备份恢复出的测试实例上验证新版本，再只更新授权范围内的服务。检查启动日志、数据库结构、API 健康、管理员登录、任务状态，并验证真实账号下的转存、播放和跳转。健康接口不能证明媒体链路成功。

回滚应用镜像前确认旧版与新数据库结构兼容；不能确认时，将数据库、应用镜像、配置和必要服务状态恢复到同一备份时点。恢复数据库会丢失该时点之后的写入，应先确定恢复范围并停止写入。不要假定代码回退会自动撤销数据库变更。

## 现有实例升级安全配置

初始化脚本仅用于新配置，不会修改已有私密文件或替换生产密码。升级前逐项检查现有值，安排凭据轮换：

- `SECRET_KEY`：使用独立随机值，更换后旧管理 JWT 失效。
- `PLAY_TOKEN`：更换后重新生成 STRM、刷新媒体服务并验证播放。
- `POSTGRES_PASSWORD`：修改 `.env` 不会改变已初始化数据库的角色密码，须与数据库账号同步更新。
- `ADMIN_PASSWORD`：只影响首次创建；已有账号须通过受控账号维护流程更新并验证。
- `ENCRYPTION_KEY`：保留原值以解密已有凭据。需要轮换时，先设计重新加密或重新录入及回滚流程。

安全校验拒绝旧默认值时应修复配置，不应通过切换为开发模式绕过生产检查。第三方 Cookie、API Token 和 WebDAV 密码分别在对应服务轮换，再同步本项目配置。
