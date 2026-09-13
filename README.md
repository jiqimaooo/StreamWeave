# StreamWeave

面向云盘的自建 STRM 媒体库：独立发现影视资源、验证分享内容、按需保存到个人云盘，并通过 OpenList 与 Emby 浏览和播放。当前首个完整适配器是夸克网盘，架构允许后续增加其他云盘 provider。

## 项目状态

项目正在按开源项目的规范整理，是否公开以及采用哪种许可证尚未决定。本仓库目前未授予开源许可；发布前的必要检查见[发布清单](docs/release-checklist.md)。

项目目前处于可运行的早期版本，核心闭环已经实现：

- 豆瓣或 TMDB 热门榜单与本地目标库驱动的电影、剧集发现；
- 内置公开源搜索与本地搜索索引；
- 本地倒排索引优先、实时搜索兜底的混合搜索；
- 夸克分享目录递归检查及真实视频过滤；
- 优先选择 4K、1080P、HDR、Dolby Vision、Remux 候选；
- 按 Emby 友好的规则生成纯 STRM 目录；
- 播放时按需转存到个人夸克网盘；
- Emby Range 代理播放、失败换源与索引修复；
- 后台持续补库、搜索源预抓取和 Emby 刷新。

当前实现依赖夸克网页端非公开接口与公开页面结构，接口变化时可能需要维护适配器。请先阅读[已知限制](#已知限制)。

## 工作原理

```text
豆瓣/TMDB 热门且已上映条目 ─┐
已配置的自有分享 ──────┴─> CatalogTarget
                              │
                              v
              本地搜索索引（优先）
                    │ 未命中
                    v
              公开源实时搜索（兜底）
                    │ 结果回写索引
                    v
              匿名验证夸克分享内容
                    │ 只接受真实视频
                    v
        Catalog + 规范化增量 STRM 目录
                    │
                    v
             OpenList / Emby 扫描
                    │ 用户播放
                    v
     Playback Resolver 检查个人夸克副本
          ├─ 已存在：取得临时下载地址
          └─ 不存在：从有效分享按需转存后取得地址
                    │
                    v
           Range 代理或 302 重定向播放
```

### 本地保存什么

本地服务器保存：

- PostgreSQL 中的目标、媒体、来源、搜索索引、任务状态、系统事件和播放记录；
- 很小的 `.strm` 文本文件及其软链接；
- OpenList、Emby、Redis 等服务配置和运行数据；
- 测试模式使用的合成媒体文件。

真实影视文件在当前 `direct` provider 下保存在用户个人夸克网盘的缓存目录。项目不会把完整影片下载到本地硬盘，也不会将个人云盘缓存目录暴露给 OpenList。

## 核心功能

### 独立资源发现

- 默认读取豆瓣“豆瓣热门”电影和“热播新剧”的完整榜单；接口按其 `total` 分页读取，不使用固定 Top 20 截断；
- 管理后台可把热门信息源切换为 TMDB 本周热门；无论选择哪个榜单，TMDB 都用于统一影视 ID、年份和上映状态，不直接提供资源；
- 豆瓣原始名次会被持久化，决定补库优先级；热门发布目录以 `001.`、`002.` 等前缀保留原榜单顺序；
- 默认对电影应用上映延迟，避免持续搜索院线中、通常尚无可用资源的条目；
- 搜索源在管理后台选择“盘搜”动态同步，或通过 JSON 文件导入自定义频道；项目不内置频道兜底数据；
- 每个频道记录抓取成功率、夸克链接产出、响应时间和连续失败次数，并按健康度排序；
- Worker 分页预抓取公开页面，将候选写入字符 bigram 倒排索引；
- 补库先查询本地索引，未找到可用候选时才实时搜索，并把新结果回写本地索引。

### 视频验证与质量优先级

候选分享必须经过夸克公开分享接口验证。系统会：

- 递归进入目录，只接受常见视频扩展名；
- 忽略目录、图片、文档、广告、预告片、样片及过小文件；
- 优先排序 2160P/4K，其次 1080P、720P；
- 对 HDR、Dolby Vision、Remux 给予额外优先级；
- 将确认失效的索引候选标为无效，并在全部来源失败后重新进入补库流程。

验证公开分享时不会发送用户的个人夸克 Cookie。Cookie 只用于个人网盘账号操作和按需转存。

### STRM 命名与目录

公开目录只保留 STRM 文件，电影、长剧、短剧、动漫和纪录片分开：

```text
data/media-library/
├── .strm-links/
│   └── qmf_<id>.strm
└── STRM/
    ├── 豆瓣热门电影/       # 例如 001. 电影名 (年份)/...
    ├── 豆瓣热门剧集/       # 例如 001. 剧名 (年份)/...
    ├── 电影/
    │   └── 电影名 (年份)/
    │       └── {tmdb-12345}/
    │           └── 电影名.年份.strm
    ├── 电视剧/
    │   └── 剧名 (年份)/
    │       └── {tmdb-12345}/
    │           └── Season 1/
    │               └── 剧名.年份.S01E01.strm
    ├── 短剧/
    ├── 动漫/
    └── 纪录片/
```

`{tmdb-ID}` 子目录便于 Emby 稳定识别和刮削。两个豆瓣热门目录是动态精选视图，只收录完整榜单中已经搜索成功并生成 STRM 的资源；一级目录的三位序号保留豆瓣原始名次。它们复用 `.strm-links` 正本，不复制视频或重复转存。榜单退出的项目会从热门目录移除，但仍保留在原分类库中。STRM 内容包含 Playback Resolver 地址和播放令牌，不包含 Cookie、分享密码或云盘临时直链。持有 STRM 即可能获得播放权限，应限制 OpenList/WebDAV 的访问并避免分享文件内容。`.strm-links` 是内部链接池，必须保留；OpenList 的 Local 存储默认关闭“显示隐藏文件”，因此普通目录列表不会展示它。

生成器采用增量更新：内容和路径未变化时不会重写文件或修改 mtime，从而避免 Emby 反复全库扫描。失效资源换源时只更新底层来源，规范化 STRM 路径保持不变；公开目录中的图片、NFO、广告索引和其他非预期文件会被清理。

### 按需转存与播放

播放流程如下：

1. Emby 读取 STRM 中的 `/api/v1/play/{media_file_id}`；
2. Resolver 校验独立播放 Token；
3. 检查个人夸克网盘是否已有可用副本；
4. 没有副本时选择有效来源并保存到当前 provider 的个人缓存目录；
5. 获取临时下载地址，以 `proxy` 或 `redirect` 模式返回；
6. 后续播放复用个人副本，不重复转存。

代理模式针对夸克 CDN 做了额外处理：

- 无 Range、开放式 Range 和超大显式 Range 会转换为可配置的有界分段；
- 默认使用 256 MiB 手动分段，也可按影片体积和时长自动选择 64/128/256/512 MiB；
- 不复用不稳定的 CDN Keep-Alive 连接；
- 流式传输前提交数据库事务，允许 Emby 并发读取文件头、尾部和播放区间；
- 透传 `Content-Range`、`Content-Length`、`ETag` 等播放所需响应头。

## 服务组成

| Compose 服务 | 默认容器 | 默认端口 | 作用 |
| --- | --- | --- | --- |
| `streamweave-api` | `sw-api` | `8080` | 管理 API、认证、Playback Resolver |
| `streamweave-worker` | `sw-worker` | 无 | 补库、搜索预抓取、目录生成 |
| `streamweave-web` | `sw-web` | `3001` | React 管理后台 |
| `postgres` | `sw-postgres` | 容器网络内 `5432` | Catalog、索引和任务数据，不默认发布宿主机端口 |
| `redis` | `sw-redis` | 容器网络内 `6379` | 转存锁和短期缓存，不默认发布宿主机端口 |
| `openlist` | `sw-openlist` | `5244` | STRM 目录及 WebDAV，需自行配置访问权限 |
| `emby` | `sw-emby` | `8096` | 可选的官方 Emby Server，需启用 `bundled-emby` profile |

## 环境要求

- Docker Engine 24+；
- Docker Compose v2；旧版 Compose 不在推荐部署路径内；
- Python 3.12+，用于首次生成本地配置；
- 至少 2 GB 可用内存；
- 一个有效的 TMDB API Read Access Token；
- 一个可用的个人夸克网盘账号；
- `direct` 模式需要夸克网页端 Cookie；
- 可选：现有 Emby，或 Compose 中的 `bundled-emby` profile。

## 快速开始

### 1. 获取代码和配置

```bash
git clone https://github.com/jiqimaooo/StreamWeave.git
cd StreamWeave
python3.12 scripts/init_env.py
```

仓库未公开时，克隆需要已有访问权限。初始化脚本从 `.env.example` 创建 `.env`，为管理员密码、JWT、加密、播放令牌和数据库密码生成独立随机值；已有 `.env` 时拒绝覆盖。用本地编辑器查看初始登录信息并完成服务配置，不要把 `.env` 内容粘贴到日志、Issue 或聊天中。

接入真实服务时，按需编辑以下变量；默认 `mock` 模式不使用真实网盘账号：

```dotenv
PUBLIC_API_BASE=http://局域网IP或域名:8080

QUARK_ADAPTER_MODE=direct
QUARK_COOKIE=个人夸克网页Cookie
TMDB_READ_ACCESS_TOKEN=TMDB_API_Read_Access_Token
TRENDING_SOURCE=douban

PLAYBACK_MODE=proxy
PLAYBACK_PROXY_CHUNK_MODE=manual
PLAYBACK_PROXY_CHUNK_SIZE_MB=256
```

完整变量和默认值见 [`.env.example`](.env.example)。

### 2. 启动服务

首次在 Linux 部署时，先按[数据目录权限说明](docs/deployment.md#首次安装的数据目录权限)准备 API/Worker 的可写目录。健康检查通过不代表目录具有写入权限。

使用已有 Emby：

```bash
docker compose config -q
docker compose up -d --build
```

同时启动内置 Emby：

```bash
docker compose --profile bundled-emby up -d --build
```

检查状态：

```bash
docker compose ps
curl http://127.0.0.1:8080/health
```

默认入口：

- 管理后台：<http://localhost:3001>
- API 文档：<http://localhost:8080/docs>
- OpenList：<http://localhost:5244>
- Emby：<http://localhost:8096>

使用 `.env` 中的 `ADMIN_USERNAME` 和生成的 `ADMIN_PASSWORD` 登录。该密码只在首次创建管理员时使用，修改环境变量不会自动重置已存在的数据库账号。网络访问、升级与凭据轮换见[部署说明](docs/deployment.md)。

### 3. 配置 OpenList

Compose 已将 `./data/media-library` 只读映射到 OpenList 容器的 `/srv/media-library`。在 OpenList 后台添加 Local 存储：

| 字段 | 值 |
| --- | --- |
| 挂载路径 | `/Media` |
| 根文件夹路径 | `/srv/media-library` |
| WebDAV 地址 | `http://<host>:5244/dav/` |

只向获授权的媒体客户端提供 `/Media/STRM`。不要把夸克个人缓存或包含 Cookie 的配置目录挂载到 OpenList。

### 4. 配置 Emby

直接挂载 Compose 媒体目录时，内置 Emby 可使用，建议按下列顺序创建媒体库：

| 类型 | 路径 |
| --- | --- |
| 豆瓣热门电影 | `/media/STRM/豆瓣热门电影` |
| 豆瓣热门剧集 | `/media/STRM/豆瓣热门剧集` |
| 电影 | `/media/STRM/电影` |
| 电视剧 | `/media/STRM/电视剧` |
| 动漫 | `/media/STRM/动漫` |
| 纪录片 | `/media/STRM/纪录片` |
| 短剧 | `/media/STRM/短剧` |

Worker 会在 Emby 为媒体库分配 ID 后，将全部媒体库按上表顺序写入每个用户的首页配置。

创建 Emby API Key 后配置：

```dotenv
EMBY_URL=http://emby:8096
EMBY_API_KEY=<api-key>
```

建议把 Emby 的全局和各媒体库元数据语言设为简体中文、国家/地区设为中国，并使用内置 TheMovieDB 提供器。StreamWeave 负责生成稳定目录和触发刷新，具体元数据由 Emby 获取。

### 5. 验证播放链路

确认 `.env` 中的 `PUBLIC_API_BASE` 对 Emby 可达，再通过 Emby 播放一条已入库资源，检查开始播放、跳转进度和继续播放是否正常。健康接口返回成功只说明 API 已响应，不代表真实转存与播放成功。

STRM URL 包含播放令牌。诊断时不要直接输出 STRM 内容，也不要把完整播放 URL 放入命令行、截图或问题报告。若播放失败，参见[故障排查](#故障排查)。

## 运行模式

### 夸克适配器

| `QUARK_ADAPTER_MODE` | 用途 |
| --- | --- |
| `mock` | 默认开发/测试模式，使用本地合成文件，不访问真实账号 |
| `direct` | 直接调用夸克网页端接口，验证分享、转存并获取临时下载地址 |
| `real` | 兼容旧的外部 HTTP 转存服务，不是当前推荐方案 |

### 播放模式

| `PLAYBACK_MODE` | 说明 |
| --- | --- |
| `proxy` | 推荐。API 代理媒体数据，隐藏 Cookie 和临时下载地址，并处理 Range |
| `redirect` | 将客户端 302 到临时地址，服务端开销较低，但地址和兼容性更难控制 |

## Worker 后台任务

管理后台仪表盘以独立卡片展示 5 个用户任务。每张卡片可单独开关自动调度、保存执行时刻或间隔，并保留立即运行与失败重试：

| 任务 | 默认调度（北京时间） | 说明 |
| --- | --- | --- |
| 热门影视同步 | 每日 14:00 | 读取豆瓣完整榜单或 TMDB 本周热门，统一 TMDB ID 后更新待搜索目标与榜单名次 |
| 元数据与剧集完整性校验 | 每日 12:00 | 补齐元数据并校验剧集季数、集数和文件完整性 |
| 全库孤儿清理 | 每日 03:30 | 清理已失去有效媒体来源的孤儿文件和目录 |
| 搜索索引预抓取 | 每 6 小时 | 首次只抓频道最新页，之后按消息游标增量抓取；突增最多补 3 页，不回溯历史 |
| 资源补库 | 空闲时每 60 分钟 | 新目标会立即唤醒；有任务时连续搜索、验证并入库，直到当前队列为空 |

资源批次入库后会自动通知 Emby 刷新。心跳、精选库排序、事件清理和命令轮询属于内部任务，不显示卡片或用户开关。

并发和批量参数在系统设置中调整，自动调度在仪表盘按任务设置。数据库连接、Redis、加密密钥、文件路径和初始管理员凭据仍只允许通过 `.env` 配置。

资源变更触发刷新前会先检查 Emby 的“扫描媒体库”任务；已有扫描运行时，本次刷新会被跳过，避免取消并重新开始尚未完成的全库扫描。

## 失败隔离区

运行时会在 `data/media-library/处理失败` 维护独立的失败清单，与正式的 `STRM` 发布目录同级，不会被当作媒体库播放内容。目录按资源获取、分享拆分、目录生成和 Emby 刮削分类；每个 JSON 标记包含失败原因、首次/最近失败时间和累计尝试次数。

- 对应资源后续验证成功、分享拆分成功、目录生成成功或 Emby 刮削恢复后，标记自动删除；
- 持续失败的条目保留，方便通过 OpenList 或服务器文件系统集中检查；
- 超过 3 分钟仍无法展开的超大聚合分享会作为拆分失败隔离，避免单个资源库根目录阻塞整批补库或误收无关视频。

## 重要配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PUBLIC_API_BASE` | `http://localhost:8080` | 写入 STRM 的 API 地址，必须能被 Emby 访问 |
| `PLAY_TOKEN` | 无部署默认值 | 初始化脚本生成的独立播放令牌；更换后需重新生成 STRM |
| `PLAYBACK_MODE` | `redirect` | 推荐生产环境显式设为 `proxy` |
| `PLAYBACK_PROXY_CHUNK_MODE` | `manual` | `manual` 使用指定大小；`auto` 按码率自动选择 64/128/256/512 MB |
| `PLAYBACK_PROXY_CHUNK_SIZE_MB` | `256` | 手动代理分段大小；自动模式下作为元数据缺失时的安全兜底 |
| `QUARK_ADAPTER_MODE` | `mock` | `mock`、`direct` 或 `real` |
| `QUARK_COOKIE` | 空 | `direct` 模式个人账号 Cookie |
| `QUARK_CACHE_ROOT` | `/StreamWeaveCache` | 当前夸克 provider 的个人网盘转存目录 |
| `QUARK_MIN_VIDEO_SIZE_MB` | `20` | 视频最小体积过滤阈值 |
| `TMDB_READ_ACCESS_TOKEN` | 空 | TMDB API Read Access Token |
| `TMDB_LANGUAGE` | `zh-CN` | 元数据首选语言 |
| `TRENDING_SOURCE` | `douban` | 热门信息源：`douban`（默认）或 `tmdb` |
| `TMDB_MOVIE_RELEASE_DELAY_DAYS` | `60` | 电影上映后等待天数 |
| `SEARCH_INDEX_PREFETCH_CONCURRENCY` | `16` | 索引增量抓取并发；开关和执行间隔在仪表盘按任务设置 |
| `CATALOG_SUPPLEMENT_BATCH_SIZE` | `200` | 每轮补库目标数 |
| `EMBY_URL` / `EMBY_API_KEY` | 空 | Emby API 连接与刷新凭据 |

管理后台保存的 Cookie、Token 和密码使用项目加密密钥加密。常规设置接口只返回“已配置”状态；打开编辑弹窗时，后台才按当前分组读取已加密保存的凭据，且响应禁止缓存。数据库、Redis、加密密钥等基础配置应放入未跟踪的 `.env` 或外部 Secret 管理器。

## 管理后台

后台默认通过 `http://服务器地址:3001` 访问，侧栏包含以下入口：

- **仪表盘**：按实际 STRM 目录统计电影、剧集、短剧、动漫和纪录片的剧目数量，并显示服务健康状态与计划任务进度；
- **搜索来源**：导入或同步频道、选择启用来源并查看健康度；
- **定向搜索**：搜索指定影视、查看候选覆盖情况、检测或替换单集资源，并保留搜索历史；
- **系统设置**：配置夸克、TMDB、Emby、OpenList、播放链路和后台任务参数；

顶栏日志按钮打开实时日志面板，`/logs` 保留完整日志页面。普通事件保留 30 天，警告与错误保留 90 天。

## 管理 API

除健康检查和带播放令牌的播放接口外，管理 API 使用 `/api/v1/auth/login` 返回的 Bearer Token。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/auth/login` | 管理员登录 |
| `GET` | `/api/v1/dashboard` | STRM 分类、剧目数量和服务状态 |
| `GET` | `/api/v1/catalog/items` | Catalog 条目 |
| `POST` | `/api/v1/catalog/expand-quark-shares` | 展开并验证自有夸克目录分享 |
| `POST` | `/api/v1/catalog/regenerate` | 增量生成 STRM 并刷新 Emby |
| `GET` | `/api/v1/catalog/discover/tmdb/trending` | 预览 TMDB 热门条目 |
| `POST` | `/api/v1/catalog/discover/tmdb/match` | 匹配热门目标并生成目录 |
| `GET` | `/api/v1/tasks` | 计划任务状态、进度、速度和 ETA |
| `PATCH` | `/api/v1/tasks/{key}/schedule` | 独立保存任务自动开关与执行时刻或间隔 |
| `POST` | `/api/v1/tasks/{key}/{run\|pause\|resume\|retry}` | 控制计划任务 |
| `GET/PATCH` | `/api/v1/settings` | 读取或更新运行配置 |
| `POST` | `/api/v1/settings/validate` | 测试外部服务配置 |
| `GET` | `/api/v1/system/events` | 筛选和分页查询系统事件 |
| `GET` | `/api/v1/system/status` | OpenList、Emby、媒体库状态 |
| `POST` | `/api/v1/system/emby/refresh` | 触发 Emby 刷新 |
| `GET/HEAD` | `/api/v1/play/{media_file_id}?token=...` | STRM 播放入口 |

完整 OpenAPI 文档位于 `/docs`。

## 目录结构

```text
StreamWeave/
├── adapters/quark/          # Mock、Direct、Real 夸克适配器
├── apps/api/                # FastAPI 应用和路由
├── apps/web/                # React/Vite 管理后台
├── apps/worker/             # 调度器与持续补库进程
├── docs/                    # 部署、备份与发布说明
├── internal/catalog/        # 媒体目标和目录分享展开
├── internal/discovery/      # TMDB、混合搜索、索引和补库
├── internal/generator/      # STRM 命名与增量生成
├── internal/playback/       # 播放解析
├── internal/transfer/       # 转存、锁和副本复用
├── migrations/              # 版本化迁移、旧库兼容与串行升级
├── scripts/                 # 运维和可选数据工具
├── seed/                    # 搜索源和自动化测试数据
├── tests/                   # 自动化测试
├── .github/                 # CI 与问题/贡献模板
├── pyproject.toml           # Python 依赖声明
├── requirements.lock        # 锁定的生产依赖
├── requirements-dev.lock    # 锁定的开发依赖
├── docker-compose.yml
└── .env.example
```

## 本地开发

后端测试（Python 3.12）：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
PYTHONPATH=. python -m pytest -q
```

前端：

```bash
cd apps/web
npm ci
npm run dev
npm run build
```

项目当前测试覆盖媒体目录生成、路径清洗、短剧分类、TMDB 过滤、搜索索引、本地优先/实时兜底、候选失效、夸克转存、并发锁、Range 代理、STRM mtime 稳定和日志脱敏等关键路径。

完整开发环境、依赖更新与贡献流程见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 数据与备份

建议至少备份：

- PostgreSQL 数据库；
- `data/openlist/`；
- `data/emby/`（使用内置 Emby 时）；
- 媒体目录、Redis 持久化数据和其他实际启用的服务状态；
- `.env` 与外部 Secret；
- 通过管理后台导出的自定义频道 JSON（如有）。

STRM 可以由数据库重新生成，但数据库和个人副本映射不能只靠 STRM 恢复。

必须保留与数据库配套的 `ENCRYPTION_KEY`；丢失或直接替换它会导致后台已保存凭据无法解密。当前数据库升级使用建表和幂等 SQL，尚无通用自动降级路径。升级前的备份与恢复步骤见[部署说明](docs/deployment.md#备份升级与回滚)。

## 故障排查

### Emby 能看到影片但不能播放

1. 检查 STRM 中的 `PUBLIC_API_BASE` 是否能从 Emby 容器访问；
2. 在 Emby 中重试播放，记录失败时间、媒体 ID 和已脱敏的状态码；
3. 查看 `docker logs sw-api` 中是否返回 `206 Partial Content`；
4. 查看系统日志中的播放失败、超时或切源事件；
5. 确认 `PLAYBACK_MODE=proxy` 和代理块大小配置已生效；
6. 检查个人夸克 Cookie 是否有效。

### Emby 持续重新刮削

确认运行的是增量生成版本。未变化 STRM 的 mtime 应保持不变：

```bash
stat 'data/media-library/STRM/.../example.strm'
```

### 搜索很慢或没有结果

- 查看 Worker 日志中的 `search index prefetch` 与 `catalog supplement`；
- 在“搜索来源”页面确认已选择来源，并至少启用了一个可访问频道；
- 查看频道健康度、最近错误和连续失败次数；
- 本地索引首次回填需要时间；
- 已上映不代表公开源一定有资源，未找到的目标会按退避策略重试；
- 降低并发可避免被公开源限流。

## 安全

- 管理密码使用哈希存储；
- 管理 JWT 与播放 Token 相互独立；
- 常规配置接口隐藏秘密值；已认证管理员的凭据编辑接口会返回对应明文，响应禁止缓存；
- 日志对 Cookie、Token、密码等常见字段脱敏；
- 生成路径有越界检查；
- OpenList 只读挂载媒体目录；
- `.env`、运行数据和本地访问凭据必须被 Git 忽略。

如果凭据曾出现在公开提交、Issue 或截图中，应立即轮换，而不是仅删除文本。

漏洞报告、日志和浏览器凭据的注意事项见 [SECURITY.md](SECURITY.md)。

## 已知限制

1. 夸克 `direct` 模式依赖网页端接口，接口升级可能导致适配失效；
2. 公开搜索页面结构和访问策略可能变化；
3. 当前默认按单个个人夸克账号设计；
4. 搜索源质量取决于部署者合法配置的公开来源；
5. 数据库升级必须先备份并执行版本化迁移，自动降级会丢失恢复状态，因此回滚使用一致备份；
6. 管理后台仍属于早期版本，部分高级调度参数需通过 `.env` 修改；
7. 项目不会保证任意目标都能找到可用资源；
8. 单集资源应用会同步等待转存、目录生成和刷新，可能耗时或超时；有 Emby 播放会话时会阻止替换；
9. 媒体健康检测仅覆盖当前规则，不能代替实际播放，也不能保证发现所有局部时间戳异常。

## 合规说明

本项目只应用于用户有权访问、转存和播放的内容。部署者需要自行遵守内容版权、夸克网盘服务条款、公开来源规则及所在地法律。请勿使用本项目传播侵权内容、绕过访问控制或公开个人账号凭据。

## 贡献

已有仓库访问权限的协作者可按 [CONTRIBUTING.md](CONTRIBUTING.md) 报告问题和提交改动。安全问题请遵循 [SECURITY.md](SECURITY.md)，不要在公共 Issue 中提供利用细节或真实凭据。

## 许可证

许可证由项目所有者决定，当前尚未添加 `LICENSE`，也未授予开源使用许可。第三方依赖和独立服务各自保留其许可及使用条款，见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。公开仓库或分发制品前必须完成[发布清单](docs/release-checklist.md)。
