<div align="center">

# StreamWeave

**面向个人云盘的自建 STRM 虚拟媒体库编排引擎**

*多源热门榜单发现 · 4K 原盘/蓝光智能选优 · 按需转存与稳定代理播放 · Emby 透明去重反代*

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue.svg" alt="License: GPL-3.0"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/React-Vite-61DAFB?logo=react&logoColor=black" alt="React + Vite">
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose">
  <img src="https://img.shields.io/badge/Emby-4.9%2B-52B54B?logo=emby&logoColor=white" alt="Emby">
</p>

<p>
  <b>简体中文</b> | <a href="README_EN.md">English</a>
</p>

</div>

---

## 目录

- [项目简介](#项目简介)
- [界面预览](#界面预览)
- [核心特性](#核心特性)
- [系统架构](#系统架构)
- [媒体库目录结构](#媒体库目录结构)
- [快速开始](#快速开始)
- [卸载与退出夸克账号](#卸载与退出夸克账号)
- [核心配置说明](#核心配置说明)
- [后台任务与运维工具](#后台任务与运维工具)
- [目录结构与本地开发](#目录结构与本地开发)
- [数据备份、安全与合规说明](#数据备份安全与合规说明)
- [贡献与开源协议](#贡献与开源协议)

---

## 项目简介

**StreamWeave** 是一套基于个人云盘的零本地大文件占用 STRM 媒体库系统。它负责自动发现热门影视、动漫与综艺，校验分享内容真实性与画质，生成规范化的 `.strm`、本地 NFO 与海报/背景图目录，配合 **OpenList** 与 **Emby**（含 **SenPlayer / Infuse / VidHub** 等客户端）实现接近本地 NAS 的浏览与流畅播放体验。

- 真实视频文件始终保存在用户个人云盘缓存目录中，**不向本地硬盘下载完整视频**；
- 当前内置首个完整云盘适配器为 **夸克网盘（Quark）**，适配器层抽象解耦，便于扩展其他云盘 Provider。

---

## 界面预览

> 以下为实际运行环境中的 Web 管理后台截图（基于 React + TypeScript + Vite，支持浅色 / 深色主题与移动端自适应）。

### 首页总览 — 影音库看板与最近入库海报墙

![StreamWeave 首页总览](docs/screenshots/dashboard.webp)

### 核心工作台

| 影视中心（海报墙 · 搜片换源 · 追更） | 任务与源（定时调度 · 画质自动洗版） |
| :---: | :---: |
| ![StreamWeave 影视中心](docs/screenshots/media-hub.webp) | ![StreamWeave 任务与源](docs/screenshots/automation-hub.webp) |

| 系统设置（夸克扫码登录 · 加密凭据管理） | 消息与日志（异常处理 · 系统日志 · 审计） |
| :---: | :---: |
| ![StreamWeave 系统设置](docs/screenshots/settings.webp) | ![StreamWeave 消息与日志](docs/screenshots/messages-hub.webp) |

### 登录页

![StreamWeave 登录页](docs/screenshots/login.webp)

---

## 核心特性

### 1. 多源热门榜单与独立分区编排
- **豆瓣全量榜单驱动**：自动抓取 **豆瓣热门电影**、**豆瓣热门剧集**、**豆瓣热门综艺** 与 **豆瓣电影 Top 250**（也支持在后台切换为 TMDB 本周热门）；
- **多季综艺精准匹配**：针对豆瓣按单季建条目（如《现在就出发 第四季》《花儿与少年 第八季》《恋爱兄妹2》）的场景，自动剥离季号/副标题并结合别名回退匹配 TMDB，独立归类至 `STRM/综艺/` 与 `STRM/豆瓣热门综艺/`；
- **豆瓣 Top 250 严格有序**：在 `STRM/豆瓣电影Top250/` 下自动生成 `Top 001.`–`Top 250.` 命名的 `.strm` 及带 `<title>Top 1. ...</title>` + `<sorttitle>Top 001</sorttitle>` 的独立 `movie.nfo`，确保 Emby 及第三方播放器严格按 1 → 250 排列，同时保持 `STRM/电影/` 主库原始片名干净不变；
- **AniList 动漫专线**：自动同步 AniList 当季新番与经典动漫，按「新番 / 经典」归档并自动维护 Emby 动漫媒体库。

### 2. 4K 原盘 / 蓝光智能选优与自动洗版
- **完整原盘识别**：支持 `.m2ts` / `.mts` 及 BDAV 192 字节包头验证，自动折叠 `BDMV/STREAM/` 目录提取最大主正片；
- **精细画质评分**：优先筛选 `2160p/4K`、`REMUX`、原盘、蓝光（含中文“蓝光”/`4K60帧`）、`Dolby Vision`、`HDR` 与无损音轨，附防标题党体积校验；
- **原地无损洗版**：多版本合并与补源发现更高画质时，原地保留已发布 `MediaFile` ID 与 STRM 路径稳定不变，后台平滑替换底层源并清理旧低画质副本；内置 [upgrade_douban_top250.py](scripts/upgrade_douban_top250.py) 支持一键全量洗版。

### 3. 高可用播放代理与故障自愈
- **按需转存播放**：公开分享校验全程匿名不发送个人 Cookie；仅在用户实际播放时按需转存到个人网盘并拉流；
- **防 502 / 抗限流设计**：会话级 Cookie 累积与强刷、15 秒短期下载链接去重、Range 并发控流与指数退避重试，支持 `proxy`（推荐，隐藏凭据与直链）和 `redirect` 两种播放模式；
- **自动坏源修复与失败隔离**：播放失败自动触发补源替换，并在 `data/media-library/处理失败` 维护独立失败清单，不污染正式媒体库。

### 4. Emby 透明去重反代（`sw-emby-proxy`）
- 解决主库（`电影 / 电视剧 / 综艺`）与精选镜像库（`豆瓣电影Top250 / 豆瓣热门*`）共享 TMDB 播放进度导致 **SenPlayer / Infuse 等客户端出现两条重复播放记录** 的痛点；
- 前置接管 `8096` 端口（客户端无需修改地址），99.9% 的常规 HTTP、图片与 WebSocket（`/embywebsocket`）流量原样流式透传，仅对全局播放记录/继续观看 JSON 接口按 `ProviderIds` 实时去重，优先保留主库条目并保持最近观看顺序。

### 5. 现代化 Web 管理后台与多渠道通知
- **首次开箱 4 步向导**：仪表盘自动检测夸克网盘、TMDB、Emby 与搜索来源就绪状态，引导新用户按步完成配置并一键触发首次榜单同步；
- **夸克 App 扫码登录**：内置零依赖二维码登录弹窗，手机夸克 App 扫一扫即自动捕获并加密保存 Cookie，彻底告别手动抓包；
- **多渠道告警与入库推送**：支持 **Telegram / 飞书 / 企业微信 / 通用 Webhook** 四种通知渠道与一键测试推送，支持夸克 Cookie 过期自动告警及自动补库新片摘要推送；
- 基于 React + TypeScript + Vite 构建，提供仪表盘分类统计、后台定时任务可视化调度与进度追踪、搜索源频道健康度监控、**定向搜索与单集资源替换**、实时日志抽屉及加密系统设置管理。

---

## 系统架构

```mermaid
flowchart LR
    Client["Emby / SenPlayer / Infuse / VidHub"] -->|"HTTP & WebSocket (:8096)"| Proxy["sw-emby-proxy<br/>透明去重反代"]
    Proxy -->|"流式透传 & 播放记录去重"| Emby["Emby Server<br/>(emby:8096)"]
    Emby -->|"只读扫描 STRM / NFO / 海报"| Lib["data/media-library/STRM"]
    Emby -.->|"可选 WebDAV"| OpenList["OpenList (:5244)"]

    subgraph Core["StreamWeave 核心服务"]
        Web["Web 管理后台 (:3001)"] --> API["FastAPI 服务 (:8080)<br/>管理接口 & 播放解析代理"]
        Worker["APScheduler Worker<br/>榜单同步 / 索引预抓 / 补源 / 发布"]
        DB[("PostgreSQL 16")]
        Redis[("Redis 7")]
        API --- DB
        API --- Redis
        Worker --- DB
        Worker --- Redis
        Worker -->|"增量生成"| Lib
        Worker -->|"建库 / 排序 / 增量刷新"| Emby
    end

    Client -->|"STRM 播放请求 (/api/v1/play/...)"| API
    API -->|"按需转存 & Range 代理"| Quark["夸克网盘 (Direct Adapter)"]
    Worker -->|"元数据 & 榜单"| Sources["豆瓣 / TMDB / AniList / 公开搜索源"]
```

---

## 媒体库目录结构

```text
data/media-library/
├── .strm-links/                      # 内部规范化 STRM 链接池（保持路径与 mtime 稳定）
├── 处理失败/                          # 独立失败隔离区（不进入媒体库扫描）
└── STRM/
    ├── 电影/<地区>/<片名 (年份)>/
    │   ├── <片名>.<年份>.strm
    │   ├── movie.nfo
    │   ├── poster.jpg & fanart.jpg
    ├── 电视剧/<地区>/<剧名 (年份)>/Season 1/...
    ├── 综艺/<地区>/<节目名 (年份)>/Season 1/...
    ├── 动漫/<新番|经典>/<番名 (年份)>/Season 1/...
    ├── 纪录片/<地区>/<片名 (年份)>/...
    ├── 豆瓣电影Top250/
    │   └── 001. 肖申克的救赎 (1994)/
    │       ├── Top 001. 肖申克的救赎.1994.strm
    │       └── movie.nfo             # 含 <title>Top 1. 肖申克的救赎</title> 与 <sorttitle>Top 001</sorttitle>
    ├── 豆瓣热门电影/001. ...
    ├── 豆瓣热门剧集/001. ...
    └── 豆瓣热门综艺/001. ...
```

---

## 快速开始

### 前置要求
- Docker 20.10+ 与 Docker Compose（Linux 环境使用一键脚本时，如未安装 Docker 会自动提示引导安装）
- 无需预先安装 `git`（一键脚本会自动创建 `StreamWeave` 目录并拉取源码）
- TMDB API Read Access Token / API Key（[申请地址](https://www.themoviedb.org/settings/api)）
- 个人夸克网盘账号（仅 `direct` 模式需要，支持在安装终端或 Web 后台通过 **夸克 App 扫码一键登录** 自动保存 Cookie，并可一键导入预置目录种子包；也可先用默认 `mock` 模式零凭据体验）

### 1. 一键交互式安装（推荐）

脚本支持**免 `git` 单行一键安装**：会自动创建 `StreamWeave` 目录并拉取源码（若系统未装 `git` 自动改用压缩包下载解压），随后自动检测/引导安装 Docker 与 Compose、识别宿主机局域网 IP、生成安全 `.env`、自动判断是否启用 `/dev/dri` 硬件转码（无核显 VPS / Mac / ARM 机器零报错），并支持自由勾选是否安装内置 **Emby** 与 **Emby 透明去重反代**：

```bash
(curl -fsSL https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh 2>/dev/null || wget -qO- https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh) | bash
```

> 上述命令会自动兼容 `curl` 与 `wget`（全新 Ubuntu 默认无 `curl` 会自动改用 `wget`）。如需自定义安装目录，可附加 `STREAMWEAVE_DIR=/你的路径`（例如 `... | STREAMWEAVE_DIR=/opt/StreamWeave bash`）。若本机已安装 `git`，也可以先克隆再运行：
> ```bash
> git clone https://github.com/jiqimaooo/StreamWeave.git
> cd StreamWeave
> ./scripts/install.sh
> ```

> 安装完成后，你可以随时使用以下命令**一键开启或取消 Emby 透明去重反代**（无需手改配置）：
>
> ```bash
> ./scripts/toggle-emby-proxy.sh on      # 开启去重反代（8096 自动切至 sw-emby-proxy）
> ./scripts/toggle-emby-proxy.sh off     # 取消去重反代（8096 恢复直连 sw-emby）
> ./scripts/toggle-emby-proxy.sh status  # 查看当前状态
> ```

### 2. 手动 Docker Compose 部署

如希望手动配置，可按以下步骤执行：

```bash
# 1) 生成随机 SECRET_KEY、ENCRYPTION_KEY、PLAY_TOKEN 与数据库密码（不覆盖已有 .env）
python3 scripts/init_env.py
```

编辑生成的 `.env`（完整模板见 [.env.example](.env.example)）：

```dotenv
# Emby 与播放客户端必须能访问此地址（替换为你的服务器局域网/公网 IP）
PUBLIC_API_BASE=http://<你的服务器IP>:8080
PLAYBACK_MODE=proxy
QUARK_ADAPTER_MODE=direct
TMDB_API_KEY=<你的TMDB_API_KEY>
```

按需组合 Compose 叠加文件启动：

```bash
# 方式 A：核心服务 + 内置 Emby + Emby 透明去重反代（推荐；先在 .env 设 EMBY_HOST_BIND=127.0.0.1:18096）
COMPOSE_PROFILES=bundled-emby docker compose -f docker-compose.yml -f docker-compose.emby-proxy.yml up -d --build

# 方式 B：核心服务 + 原生内置 Emby（不启用去重反代）
COMPOSE_PROFILES=bundled-emby docker compose up -d --build

# 方式 C：仅核心服务（对接已有外部 Emby）
docker compose up -d --build

# 如 Linux 宿主机具备 Intel/AMD 核显 (/dev/dri)，可额外追加 -f docker-compose.hwaccel.yml
```

> 使用老版本 `docker-compose`（如 1.29.x）时，将 `docker compose` 替换为 `docker-compose` 即可。数据库迁移由 `streamweave-migrate` 容器在启动前自动串行执行。发布 Tag 后亦支持从 GitHub Container Registry (`ghcr.io`) 拉取多架构（`amd64`/`arm64`）预构建镜像。

### 3. 默认服务端口

| 服务 | 默认端口 | 说明 |
| --- | --- | --- |
| **Web 管理后台** (`sw-web`) | `3001` | 浏览器打开 `http://<服务器IP>:3001` 登录管理 |
| **后端 API 与播放代理** (`sw-api`) | `8080` | OpenAPI 文档位于 `/docs`，健康检查 `/health`、`/ready` |
| **Emby 透明去重入口** (`sw-emby-proxy`) | `8096` | Emby 网页端及 SenPlayer / Infuse 直接连接此端口 |
| **Emby 本机直连口** (`sw-emby`) | `127.0.0.1:18096` | 仅监听本机回环地址，便于调试对比或排障 |
| **OpenList / WebDAV** (`sw-openlist`) | `5244` | WebDAV 挂载地址 `/dav` |

### 4. 首次初始化配置

1. 若使用一键安装脚本并选择了 `direct` 模式，服务启动后可直接在终端通过 **夸克 App 扫码登录** 并按需导入预置脱敏目录种子包（会员支持高速下载，非会员可选择仅下元数据小包、断点续传下载或自行刮削）；
2. 打开 `http://<服务器IP>:3001`，使用默认账号 `admin` / 密码 `admin` 登录（首次登录后建议在「系统设置」中修改密码），按首页开箱向导完成夸克扫码、预置包导入（或跳过自行刮削）、TMDB Token、Emby URL（内置模式填 `http://emby:8096`）与 Emby API Key 配置；
3. 进入 **搜索来源**，同步或导入你合法使用的公开搜索频道；
4. 进入 **仪表盘**，触发一次 **热门影视同步** 与 **资源补库**，系统会自动抓取榜单、搜刮高清源、生成 STRM 目录并在 Emby 中自动创建与刷新媒体库。

更详细的生产部署、HTTPS 反代与升级回滚步骤请参阅 [docs/deployment.md](docs/deployment.md)。

---

## 卸载与退出夸克账号

### 1. 仅退出或切换夸克网盘账号（不卸载服务）
- **Web 后台**：进入 **系统设置 → 夸克网盘**（或首页开箱向导的预置数据包卡片），点击 **退出登录**，系统会立即清除本机数据库内加密保存的夸克 Cookie 并尝试通知夸克服务端注销当前网页会话；
- **命令行**：在项目目录执行 `docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark`。
- 如需在云端二次确认设备下线，可在手机夸克 App「**设置 → 账号与安全 → 登录设备管理**」中查看并下线对应网页登录记录。

### 2. 一键卸载脚本（推荐）
在项目目录（默认 `./StreamWeave`）中运行卸载脚本。脚本会**在停机前自动执行夸克登出并清空本地夸克 Cookie**，再停止并移除全部容器与网络：

```bash
cd StreamWeave

# 交互式卸载（默认仅停机并删除容器/网络，保留 .env 与 data/ 便于重装或备份）
./scripts/uninstall.sh

# 彻底卸载（额外清理本地构建镜像、.env 与 data/ 数据库/Emby/STRM，运行前会二次确认）
./scripts/uninstall.sh --purge
```

### 3. 手动卸载命令
如需手动卸载，可按顺序执行：

```bash
cd StreamWeave

# 1) 卸载前先退出夸克账号并清除数据库中的登录凭据（可选但推荐）
docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark || true

# 2) 停止并移除所有 StreamWeave 容器与网络（含内置 Emby 与去重反代）
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.emby-proxy.yml -f docker-compose.hwaccel.yml \
  down --remove-orphans

# 3) 如需彻底删除本地数据、配置与源码目录（不可恢复，请先备份）
cd ..
rm -rf StreamWeave
```

> **数据安全说明**：卸载操作与夸克退出登录**绝不会删除**你夸克个人网盘中的任何文件或 `/StreamWeaveCache` 目录；所有本地凭据在彻底删除 `data/` 与 `.env` 后即完全从本机清除。

---

## 核心配置说明

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PUBLIC_API_BASE` | `http://localhost:8080` | 写入 `.strm` 的播放代理基础地址，必须对 Emby 与播放器可达 |
| `PLAY_TOKEN` | 自动生成 | 独立播放签名令牌，修改后需重新生成 STRM |
| `PLAYBACK_MODE` | `proxy` | `proxy`（推荐，流式代理与 Range 处理）或 `redirect`（302 重定向） |
| `QUARK_ADAPTER_MODE` | `mock` | `mock`（本地合成测试文件）或 `direct`（直连个人夸克网盘） |
| `QUARK_CACHE_ROOT` | `/StreamWeaveCache` | 个人夸克网盘内的按需转存缓存目录 |
| `TRENDING_SOURCE` | `douban` | 热门榜单数据源：`douban`（电影/剧集/综艺/Top250）或 `tmdb` |
| `TMDB_MOVIE_RELEASE_DELAY_DAYS` | `60` | 电影院线上映后延迟搜索天数，避免反复搜索尚无高清源的新片 |
| `EMBY_URL` / `EMBY_API_KEY` | 空 | Emby 管理接口地址（内置组合填 `http://emby:8096`）与 API Key |
| `EMBY_UPSTREAM_URL` | `http://emby:8096` | `sw-emby-proxy` 指向的上游真实 Emby 地址 |
| `EMBY_PROXY_LOG_DEDUP` | `true` | 是否在代理日志记录播放记录去重命中统计 |

> 管理后台中保存的所有 Cookie、Token 与密码均使用 `.env` 中的 `ENCRYPTION_KEY` 加密落库。**请务必妥善备份 `.env` 与 `ENCRYPTION_KEY`**，切勿随意更换导致已加密凭据无法解密。

---

## 后台任务与运维工具

### 自动调度任务（支持在仪表盘独立启停与调整时刻）

| 任务 | 默认调度（北京时间） | 说明 |
| --- | --- | --- |
| 热门影视同步 (`tmdb_sync`) | 每日 14:00 | 同步豆瓣热门电影/剧集/综艺、豆瓣 Top 250 与 AniList 动漫，重建精选目录并刷新 Emby |
| 元数据与剧集校验 | 每日 12:00 | 补全 TMDB 元数据、海报与分集完整性校验 |
| 全库孤儿清理 | 每日 03:30 | 安全清理已失效源的孤儿目录与死链 |
| 搜索索引预抓取 | 每 6 小时 | 按消息游标增量预抓取已启用频道，写入本地 bigram 倒排索引 |
| 资源自动补库 | 空闲每 60 分钟 | 新榜单目标自动唤醒，优先命中本地索引、实时搜索兜底 |

### 常用运维脚本

```bash
# 1. 豆瓣 Top 250 全量画质洗版（支持 --dry-run 预演、--limit 分批执行）
docker exec sw-api python scripts/upgrade_douban_top250.py --dry-run

# 2. 数据库与关键配置备份 / 备份校验
python3 scripts/backup_instance.py
python3 scripts/verify_backup.py
```

---

## 目录结构与本地开发

```text
StreamWeave/
├── adapters/quark/          # 夸克网盘适配器（mock / direct / real）与并发保护
├── apps/
│   ├── api/                 # FastAPI 管理接口与播放代理路由
│   ├── emby_proxy/          # Emby 透明去重反代服务（HTTP 流式 + WebSocket）
│   ├── web/                 # React + TypeScript + Vite 管理后台
│   └── worker/              # APScheduler 后台调度与持续补库进程
├── docs/                    # 部署指南、可靠性工作流说明与发布清单
├── internal/
│   ├── catalog/             # 媒体目录管理、去重原地升级与夸克分享展开
│   ├── discovery/           # 豆瓣 / TMDB / AniList 发现、画质评分、补源与定向搜索
│   ├── emby/                # Emby 客户端、自动建库、视图排序与增量刷新
│   ├── generator/           # STRM / 排序 NFO / 海报增量生成器
│   ├── playback/            # 播放解析、健康检测与故障自愈
│   └── transfer/            # 按需转存、分布式锁与网盘缓存清理
├── migrations/              # Alembic 数据库版本化迁移
├── scripts/                 # 初始化、备份校验与 Top 250 洗版等运维脚本
└── tests/                   # Pytest 自动化测试套件
```

### 本地开发与测试

```bash
# 后端单元测试（Python 3.12）
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
PYTHONPATH=. python -m pytest -q

# 前端构建与类型检查（Node 22）
cd apps/web
npm ci
npm run build
```

---

## 数据备份、安全与合规说明

### 备份建议
请定期备份：**PostgreSQL 数据库**、`.env`（特别是 `ENCRYPTION_KEY`）、`data/emby/` 与 `data/openlist/`。`.strm` 目录可随时由数据库重新生成，但数据库与加密密钥不可替代。

### 安全机制
- 管理员密码采用 bcrypt 哈希存储，后台 JWT 与 STRM `PLAY_TOKEN` 严格隔离；
- 敏感字段（Cookie、API Key、Token、密码）在日志与事件记录中自动脱敏；
- `.env`、`LOCAL_ACCESS.md`、`.claude/`、`.deploy-backups/`、`docker-compose.override.yml` 与运行数据均已纳入 `.gitignore` 与 `.dockerignore`；
- 发现安全漏洞请遵循 [SECURITY.md](SECURITY.md) 私密上报，切勿在公开 Issue 中粘贴真实 Cookie、Token 或完整 STRM 链接。

### 已知限制与合规声明
- `direct` 模式依赖第三方云盘网页端接口，接口变更时可能需要同步维护适配器；
- 本项目仅作为**个人合法拥有资源的自建媒体库编排工具**，不内置任何影视资源或搜索频道数据。部署者须严格遵守所在地法律法规、版权规范与云盘服务条款，禁止用于传播侵权内容或泄露账号凭据。

---

## 贡献与开源协议

- 欢迎通过 Issue 和 Pull Request 参与共建，提交规范与开发指南请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)；
- 第三方依赖许可与声明详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)；
- 本项目基于 **GNU General Public License v3.0 (GPL-3.0)** 协议开源，完整条款见 [LICENSE](LICENSE)。
