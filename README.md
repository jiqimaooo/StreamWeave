<div align="center">

<img src="apps/web/public/logo-color.svg" width="84" height="84" alt="StreamWeave Logo" />

# StreamWeave

**面向个人云盘的自建 STRM 虚拟媒体库编排引擎**

*多源榜单自动发现 · 4K 原盘/蓝光智能选优 · 按需转存稳定播 · Emby 自动建库与透明去重反代*

<p>
  <a href="https://github.com/jiqimaooo/StreamWeave/releases"><img src="https://img.shields.io/github/v/release/jiqimaooo/StreamWeave?style=flat-square&label=Release&color=6366F1" alt="GitHub Release"></a>
  <a href="https://github.com/jiqimaooo/StreamWeave/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/jiqimaooo/StreamWeave/ci.yml?branch=main&style=flat-square&label=CI" alt="CI Status"></a>
  <img src="https://img.shields.io/badge/Arch-amd64%20%7C%20arm64-0EA5E9?style=flat-square&logo=docker&logoColor=white" alt="Multi-Arch Docker">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-22C55E?style=flat-square" alt="License: GPL-3.0"></a>
</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/React-Vite-61DAFB?style=flat-square&logo=react&logoColor=black" alt="React + Vite">
  <img src="https://img.shields.io/badge/Emby-4.9%2B-52B54B?style=flat-square&logo=emby&logoColor=white" alt="Emby">
</p>

<p>
  <b>简体中文</b> · <a href="README_EN.md">English</a>
</p>

<p>
  <a href="#关于-streamweave">关于项目</a> ·
  <a href="#核心特性">核心特性</a> ·
  <a href="#界面预览">界面预览</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#种子包极速冷启动">种子包冷启动</a> ·
  <a href="#在线更新回滚与卸载">更新与卸载</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#常见问题">常见问题</a> ·
  <a href="#关于与合规说明">合规说明</a>
</p>

</div>

---

## 关于 StreamWeave

**StreamWeave** 是一套面向个人云盘的 **零本地大文件占用** STRM 虚拟媒体库系统。它负责自动发现热门电影、剧集、综艺与动漫，完成资源真实性与画质筛选，生成规范化的 `.strm`、本地 `.nfo` 与海报/剧照目录，并联动 **Emby**（含 **SenPlayer / Infuse / VidHub** 等播放器）与 **OpenList** 提供接近本地 NAS 的浏览与流畅播放体验。

| 对比维度 | 传统本地下载 / 手动挂盘 | StreamWeave 编排方案 |
| :--- | :--- | :--- |
| **本地硬盘占用** | 动辄数 TB~数十 TB 影片存储 | 本地仅存轻量 `.strm`、元数据与海报，**不下载完整视频** |
| **开箱部署成本** | 手动配 Emby、建库、刮削、抓 Cookie | **单行一键安装**，自动初始化内置 Emby、签发 API Key 并建齐 7 大标准库 |
| **冷启动建库速度** | 从零逐片刮削往往耗时数天 | 支持 **预置目录种子包** 一键导入，几分钟完成全库发布与入库 |
| **画质管理与补源** | 人工找 4K 资源、手动替换失效片源 | 4K/原盘/杜比视界智能评分、**原地无损洗版**、播放失败自动换源 |
| **Emby 播放记录** | 主库与豆瓣榜单库导致客户端出现重复历史 | 内置 `sw-emby-proxy` 透明反代，**按 TMDB 实时去重继续观看记录** |
| **版本升级维护** | SSH 登服务器手工拉代码重编 | Web 后台 **一键在线更新与自动健康检查回滚**，数据库与 Emby 零中断 |

> [!NOTE]
> 真实视频文件仅在你实际播放时按需转存至个人云盘缓存目录中；当前内置首个完整适配器为 **夸克网盘（Quark）**，适配器层完全解耦，便于扩展更多云盘 Provider。

---

## 核心特性

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>多源热门榜单与专属分区</h3>
      <ul>
        <li>自动同步 <b>豆瓣热门电影 / 剧集 / 综艺</b>、<b>豆瓣电影 Top 250</b>（亦可切换 TMDB 本周热门）与 <b>AniList 新番/经典动漫</b>。</li>
        <li>多季综艺自动剥离季号与副标题精准匹配 TMDB，独立归类至 <code>STRM/综艺/</code> 与 <code>STRM/豆瓣热门综艺/</code>。</li>
        <li>豆瓣 Top 250 生成带 <code>Top 001.</code>–<code>Top 250.</code> 排序标签的独立 <code>movie.nfo</code>，严格按 1→250 排列且不污染主电影库原名。</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>4K 原盘 / 蓝光选优与无损洗版</h3>
      <ul>
        <li>支持 <code>.m2ts</code> / <code>.mts</code> 原盘识别与 BDAV 192 字节包头验证，自动折叠 <code>BDMV/STREAM/</code> 提取最大主正片。</li>
        <li>精细画质评分：优先 <code>2160p/4K</code>、<code>REMUX</code>、原盘蓝光、<code>Dolby Vision</code>、<code>HDR</code> 与无损音轨，附防标题党体积校验。</li>
        <li>发现更高画质时<b>原地保留 MediaFile ID 与 STRM 路径</b>平滑替换底层源，不丢失 Emby 观看进度。</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>按需转存代理与故障自愈</h3>
      <ul>
        <li>公开分享校验全程匿名不发送个人 Cookie，仅在实际播放时按需转存至个人网盘缓存目录。</li>
        <li>会话级 Cookie 自动刷新、短期直链去重、Range 并发控流与退避重试，支持 <code>proxy</code>（推荐）与 <code>redirect</code> 双模式。</li>
        <li>播放失败自动触发坏源修复与替换，异常条目隔离至 <code>处理失败/</code> 目录不污染正式影库。</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>Emby 自动对接与透明去重反代</h3>
      <ul>
        <li>安装内置 Emby 时自动完成首次初始化向导（默认 <code>admin / admin</code>）、签发永久 API Key 并自动创建 7 大标准媒体库。</li>
        <li>对接外部 Emby 亦支持在 Web 后台输入 Emby 账号密码<b>一键自动获取永久 API Key</b>，绝不保存明文密码。</li>
        <li>内置 <code>sw-emby-proxy</code> 前置接管 <code>8096</code> 端口，透传常规流量与 WebSocket，根治 SenPlayer / Infuse 跨库重复播放记录。</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>预置目录种子包极速冷启动</h3>
      <ul>
        <li>支持 <b>夸克公开分享链接</b> 与 <b>HTTP/HTTPS 直链目录</b>，自动识别 <code>v1.0</code> / <code>1.1</code> 等多版本子目录并选取最新版。</li>
        <li>支持断点续传、本机磁盘空间前置校验、仅导元数据包零外网极速发布，空间不足时自动告警降级不致空库。</li>
        <li>提供可展开的导入「详细信息」实时进度面板，冷启动期间自动暂缓后台重型刮削任务避免偷跑流量。</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>现代 Web 控制台与一键在线更新</h3>
      <ul>
        <li>React + TypeScript + Vite 构建，支持浅色/深色主题、移动端适配、开箱 4 步引导与<b>夸克 App 扫码登录</b>。</li>
        <li>支持 <b>Telegram / 飞书 / 企业微信 / Webhook</b> 四渠道告警（Cookie 过期提醒与新片入库摘要）及定向搜片换源。</li>
        <li>内网隔离更新器 <code>sw-updater</code> 支持 Web 后台一键在线升级、数据库迁移、健康检查与异常自动回滚。</li>
      </ul>
    </td>
  </tr>
</table>

---

## 界面预览

> 基于 React + TypeScript + Vite 构建，支持浅色 / 深色双主题与移动端响应式布局。

### 首页总览 — 影音库看板与最近入库海报墙

![StreamWeave 首页总览](docs/screenshots/dashboard.webp)

### 核心工作台

| 影视中心（海报墙 · 搜片换源 · 追更） | 任务与源（定时调度 · 自动洗版） |
| :---: | :---: |
| ![StreamWeave 影视中心](docs/screenshots/media-hub.webp) | ![StreamWeave 任务与源](docs/screenshots/automation-hub.webp) |

| 系统设置（夸克扫码 · Emby 自动对接 · 在线更新） | 消息与日志（异常处理 · 系统日志 · 审计） |
| :---: | :---: |
| ![StreamWeave 系统设置](docs/screenshots/settings.webp) | ![StreamWeave 消息与日志](docs/screenshots/messages-hub.webp) |

<details>
<summary>点击查看登录页截图</summary>

<br />

![StreamWeave 登录页](docs/screenshots/login.webp)

</details>

---

## 快速开始

### 前置要求

- **Docker 20.10+ & Docker Compose**（Linux 下使用一键脚本时，如未安装 Docker 会自动提示引导安装；**无需预先安装 `git`**）
- **TMDB API Key / Read Access Token**（用于自动刮削元数据与海报，[点此免费申请](https://www.themoviedb.org/settings/api)）
- **个人夸克网盘账号**（`direct` 模式所需，安装后可直接用 **手机夸克 App 扫码登录**；也可先使用默认 `mock` 模式零凭据体验）

### 第 1 步：单行一键安装（推荐）

执行以下命令即可启动交互式安装向导（自动建目录、无 `git` 自动下载源码包、识别宿主机 IP 与 `/dev/dri` 核显，并支持自由勾选内置 Emby、去重反代与后台在线更新器）：

```bash
(curl -fsSL https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh 2>/dev/null || wget -qO- https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh) | bash
```

> [!TIP]
> - **双安装模式二选一**：向导第 1 步支持 **GitHub 预构建多架构镜像极速安装（推荐，约 1~2 分钟启动，免本地编译）** 或 **本地源码构建**。若希望跳过提问直接指定模式或版本，可在末尾追加参数：
>   - 预构建最新构建：`... | bash -s -- --mode prebuilt`
>   - 预构建指定正式版：`... | bash -s -- --mode prebuilt --tag v1.0.0`
>   - 本地源码构建：`... | bash -s -- --mode source`
> - **内置 Emby 全自动对接**：勾选内置 Emby 后，脚本会在 Emby 启动就绪后自动完成首次初始化向导（默认账号 `admin` / 密码 `admin`）、签发专属永久 API Key 并加密入库，同时自动创建 7 大标准媒体库，无需手动进入 Emby 后台复制密钥。
> - **自动容错与自定义路径**：全新系统无 `curl` 会自动回退 `wget`；若 `ghcr.io` 网络受限可一键回退本地构建；如需自定义安装路径，前置传入 `STREAMWEAVE_DIR=/你的路径`。

### 第 2 步：默认服务端口

| 服务 | 默认端口 | 用途说明 |
| :--- | :---: | :--- |
| **Web 管理后台** (`sw-web`) | `3001` | 浏览器访问 `http://<服务器IP>:3001` 登录管理后台 |
| **后端 API 与播放代理** (`sw-api`) | `8080` | 播放解析与管理接口，OpenAPI 文档 `/docs`，健康检查 `/health` |
| **Emby 统一入口** (`sw-emby-proxy`) | `8096` | Emby 网页端及 **SenPlayer / Infuse / VidHub** 直接连接此端口 |
| **Emby 本机直连口** (`sw-emby`) | `127.0.0.1:18096` | 仅监听本机回环地址，便于调试对比或排障 |
| **OpenList / WebDAV** (`sw-openlist`) | `5244` | 可选 WebDAV 挂载服务，挂载路径 `/dav` |

### 第 3 步：首次登录与开箱配置

1. 打开 `http://<服务器IP>:3001`，使用默认管理员账号 **`admin`** / 密码 **`admin`** 登录（建议登录后在右上角或设置页及时修改密码）；
2. 跟随首页 **4 步开箱引导** 完成配置：
   - **夸克网盘**：使用手机夸克 App 扫一扫即完成 Cookie 捕获并加密保存；
   - **目录冷启动（可选）**：可直接导入预置脱敏目录种子包快速建库，或点击「不下载，自行刮削」；
   - **TMDB 凭据**：填入你申请的 TMDB Read Access Token 或 API Key；
   - **Emby 服务**：内置 Emby 安装时已自动对接完成；若对接已有外部 Emby，可在 **系统设置 → Emby 服务** 中直接输入外部 Emby 地址与管理员账号密码，点击「自动获取 API Key」并一键补全媒体库；
3. 在 **任务与源 → 搜索来源** 添加你合法使用的公开搜索频道，回到 **首页总览** 触发一次同步即可开始观影。

<details>
<summary>进阶：手动 Docker Compose 部署与切换 Emby 去重反代</summary>

#### 手动 Docker Compose 部署

```bash
# 1) 克隆仓库并生成随机 SECRET_KEY / ENCRYPTION_KEY / PLAY_TOKEN / 数据库密码（不覆盖已有 .env）
git clone https://github.com/jiqimaooo/StreamWeave.git && cd StreamWeave
python3 scripts/init_env.py
```

编辑 `.env`（完整模板见 [.env.example](.env.example)）：

```dotenv
# Emby 与播放客户端必须能访问此地址（替换为你的服务器局域网/公网 IP）
PUBLIC_API_BASE=http://<你的服务器IP>:8080
PLAYBACK_MODE=proxy
QUARK_ADAPTER_MODE=direct
TMDB_API_KEY=<你的TMDB_API_KEY>
```

按需组合 Compose 叠加文件启动：

```bash
# 方式 A：使用 GitHub 预构建镜像极速启动（核心 + 内置 Emby + 去重反代）
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.prebuilt.yml -f docker-compose.emby-proxy.yml pull
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.prebuilt.yml -f docker-compose.emby-proxy.yml up -d --no-build

# 方式 B：本地源码构建（核心 + 内置 Emby + 去重反代；先在 .env 设置 EMBY_HOST_BIND=127.0.0.1:18096）
COMPOSE_PROFILES=bundled-emby docker compose -f docker-compose.yml -f docker-compose.emby-proxy.yml up -d --build

# 方式 C：仅核心服务（对接已有外部 Emby）
docker compose up -d --build

# 附加选项：
# -f docker-compose.updater.yml  启用 Web 后台一键在线更新（需在 .env 配置 STREAMWEAVE_HOST_DIR 与 UPDATER_SECRET）
# -f docker-compose.hwaccel.yml  Linux 宿主机具备 Intel/AMD 核显 (/dev/dri) 时开启硬件转码
```

#### 随时一键开关 Emby 透明去重反代

```bash
./scripts/toggle-emby-proxy.sh on      # 开启去重反代（8096 自动切至 sw-emby-proxy）
./scripts/toggle-emby-proxy.sh off     # 关闭去重反代（8096 恢复直连 sw-emby）
./scripts/toggle-emby-proxy.sh status  # 查看当前代理状态与端口映射
```

更详细的生产部署、HTTPS 反代与调优指南请参阅 [docs/deployment.md](docs/deployment.md)。

</details>

---

## 种子包极速冷启动

对于全新部署的实例，StreamWeave 内置**脱敏目录种子包冷启动**能力，支持在不包含任何个人凭据的前提下，几分钟内完成数万级影视目录与预缓存海报导入：

- **双源自动识别**：同时支持 **夸克公开分享文件夹链接**（`https://pan.quark.cn/s/...`）与 **HTTP/HTTPS 直链目录**（自建镜像或局域网高速传输）；
- **多版本目录自动选新**：目录内按 `v1.0` / `1.0` / `1.1` / `1.2` 组织版本子目录时，系统自动识别并优先选用最新语义版本；
- **智能空间预检与降级保护**：开始前自动检测夸克临时空间与本机磁盘剩余空间，支持断点续传；若本机空间不足以容纳全量图片包，前端会提前告警并默认仅勾元数据包，即便图片阶段异常也会继续完成 STRM/NFO 发布与 Emby 建库刷新，确保绝不出现空库；
- **零外网极速发布与详情面板**：种子包导入发布自动复用本地已有海报、不发起慢速外网图片下载；点击进度条旁的 **「详细信息」** 可随时展开查看当前步骤、处理目录与实时百分比。

| 导入模式 | 包含内容 | 推荐场景 |
| :--- | :--- | :--- |
| **仅导入元数据包** | 脱敏影视目录、分集映射与搜索索引（体积小、秒级下载） | 磁盘空间紧张、夸克非会员或追求最快冷启动 |
| **完整导入（元数据 + 预缓存图片包）** | 元数据包 + 海报/背景图/剧照打包归档（支持断点续传） | 夸克会员或局域网/直链镜像，希望即刻拥有完整本地海报墙 |
| **跳过，自行刮削** | 解除冷启动暂缓标记，由后台调度器按需逐步抓取 | 希望完全从零自行定制片库范围 |

---

## 在线更新、回滚与卸载

每次推送至 `main` 分支或发布 `v*` 正式标签后，GitHub Actions 会自动构建 `linux/amd64` + `linux/arm64` 多架构容器镜像推送至 `ghcr.io`，并同步更新 **GitHub Releases** 与 `RELEASE_MANIFEST.json`。

### 1. Web 管理后台一键在线更新（推荐）

启用 `sw-updater` 后，后续更新全程无需 SSH 登录服务器：

1. 检测到新版本时，管理后台顶栏会自动亮起 **「有新版本」** 徽章；
2. 进入 **系统设置 → 系统更新**，可对比当前版本与 GitHub 最新构建，自由切换 **「最新构建 (`main`)」** 或 **「正式版 (`v*`)」** 通道；
3. 点击 **立即在线更新**，隔离更新器会自动执行：**保存回滚快照 → 拉取新镜像（或同步重编） → 执行 Alembic 迁移 → 滚动重启 Worker / API / Web → 健康检查**；
4. 升级期间 **PostgreSQL、Redis、Emby 与 OpenList 保持运行不中断**；如启动异常自动回滚，亦支持随时手动点击 **回滚至上一版本**。

> [!NOTE]
> **安全隔离设计**：`sw-updater` 不暴露任何宿主机端口，仅在 Docker 内网通过 32 字节随机密钥（`UPDATER_SECRET`）鉴权并仅受理白名单升级/回滚指令，绝不将 `/var/run/docker.sock` 暴露给对外服务的 `sw-api`。

### 2. 宿主机命令行更新与回滚

```bash
cd StreamWeave

./scripts/update.sh --check              # 检查当前版本与 GitHub 最新构建差异
./scripts/update.sh                      # 按当前安装模式（预构建/源码）一键更新
./scripts/update.sh --tag v1.0.0         # 升级或切换至指定 Release 正式标签
./scripts/update.sh --mode prebuilt      # 将本地源码构建平滑切换为 GHCR 预构建模式
./scripts/update.sh --include-updater    # 连同 sw-updater 隔离更新器自身一并更新
./scripts/update.sh --rollback           # 一键回滚至上一次升级前保存的版本快照
```

> [!IMPORTANT]
> **仓库维护者首次发布提醒**：首次触发 GitHub Actions 推送镜像到 GHCR 后，请前往 GitHub 个人/组织主页 **Packages**，将 `streamweave-api`、`streamweave-worker`、`streamweave-web`、`streamweave-updater` 四个镜像包的可见性设为 **Public**，用户即可免登录直接拉取。

### 3. 安全卸载与退出夸克账号

- **仅切换或退出夸克账号**：在 **系统设置 → 夸克网盘** 点击 **退出登录**（或执行 `docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark`），系统会立即清除本机加密 Cookie 并尝试通知服务端注销会话。
- **一键卸载脚本（推荐）**：停机前自动执行夸克登出并清理本地 Cookie，随后停止并移除容器与网络：

```bash
cd StreamWeave

./scripts/uninstall.sh          # 交互式卸载（默认保留 .env 与 data/ 便于重装或备份）
./scripts/uninstall.sh --purge  # 彻底卸载（二次确认后清理镜像、.env 与 data/ 本地数据）
```

<details>
<summary>查看手动卸载步骤</summary>

```bash
cd StreamWeave

# 1) 卸载前先退出夸克账号并清除数据库中的登录凭据
docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark || true

# 2) 停止并移除所有容器与网络（含内置 Emby、去重反代与更新器）
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.emby-proxy.yml \
  -f docker-compose.updater.yml -f docker-compose.hwaccel.yml \
  down --remove-orphans

# 3) 如需彻底删除全部本地配置、数据与目录（不可恢复，请先备份）
cd .. && rm -rf StreamWeave
```

</details>

> **云盘数据安全承诺**：卸载服务或退出夸克账号 **绝不会删除** 你夸克个人网盘中的任何文件或 `/StreamWeaveCache` 目录。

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
        API -.->|"内网密钥鉴权"| Updater["sw-updater<br/>隔离在线更新器"]
        Worker["APScheduler Worker<br/>榜单同步 / 索引预抓 / 补源 / 发布"]
        DB[("PostgreSQL 16")]
        Redis[("Redis 7")]
        API --- DB
        API --- Redis
        Worker --- DB
        Worker --- Redis
        Worker -->|"增量生成"| Lib
        Worker -->|"自动初始化 / 建库 / 排序 / 刷新"| Emby
    end

    Client -->|"STRM 播放请求 (/api/v1/play/...)"| API
    API -->|"按需转存 & Range 代理"| Quark["夸克网盘 (Direct Adapter)"]
    Worker -->|"元数据 & 榜单"| Sources["豆瓣 / TMDB / AniList / 公开搜索源"]
```

<details>
<summary>查看 STRM 媒体库目录结构</summary>

```text
data/media-library/
├── .strm-links/                      # 内部规范化 STRM 链接池（保持路径与 mtime 稳定）
├── 处理失败/                          # 独立失败隔离区（不进入媒体库扫描）
└── STRM/
    ├── 电影/<地区>/<片名 (年份)>/
    │   ├── <片名>.<年份>.strm
    │   ├── movie.nfo
    │   └── poster.jpg & fanart.jpg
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

</details>

---

## 进阶参考与本地开发

<details>
<summary>核心环境变量配置参考</summary>

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PUBLIC_API_BASE` | `http://localhost:8080` | 写入 `.strm` 的播放代理基础地址，必须对 Emby 与播放器可达 |
| `PLAY_TOKEN` | 自动生成 | 独立播放签名令牌，修改后需重新生成 STRM |
| `PLAYBACK_MODE` | `proxy` | `proxy`（推荐，流式代理与 Range 处理）或 `redirect`（302 重定向） |
| `QUARK_ADAPTER_MODE` | `mock` | `mock`（本地合成测试文件）或 `direct`（直连个人夸克网盘） |
| `QUARK_CACHE_ROOT` | `/StreamWeaveCache` | 个人夸克网盘内的按需转存缓存目录 |
| `TRENDING_SOURCE` | `douban` | 热门榜单数据源：`douban`（电影/剧集/综艺/Top250）或 `tmdb` |
| `TMDB_MOVIE_RELEASE_DELAY_DAYS` | `60` | 电影院线上映后延迟搜索天数，避免反复搜索尚无高清源的新片 |
| `EMBY_URL` / `EMBY_API_KEY` | 自动配置 / 空 | Emby 管理接口地址（内置填 `http://emby:8096`）与永久 API Key |
| `EMBY_UPSTREAM_URL` | `http://emby:8096` | `sw-emby-proxy` 指向的上游真实 Emby 地址 |
| `EMBY_PROXY_LOG_DEDUP` | `true` | 是否在代理日志记录播放记录去重命中统计 |
| `STREAMWEAVE_INSTALL_MODE` | `prebuilt` / `source` | 安装与更新模式（GHCR 预构建镜像或本地源码构建） |

> 管理后台中保存的所有 Cookie、API Key、Token 与密码均使用 `.env` 中的 `ENCRYPTION_KEY` 加密落库。请务必妥善备份 `.env` 与 `ENCRYPTION_KEY`。

</details>

<details>
<summary>后台自动调度任务与常用运维脚本</summary>

#### 自动调度任务（支持在仪表盘独立启停与调整时刻）

| 任务 | 默认调度（北京时间） | 说明 |
| :--- | :--- | :--- |
| 热门影视同步 (`tmdb_sync`) | 每日 14:00 | 同步豆瓣热门电影/剧集/综艺、豆瓣 Top 250 与 AniList 动漫，重建精选目录并刷新 Emby |
| 元数据与剧集校验 | 每日 12:00 | 补全 TMDB 元数据、海报与分集完整性校验 |
| 全库孤儿清理 | 每日 03:30 | 安全清理已失效源的孤儿目录与死链 |
| 搜索索引预抓取 | 每 6 小时 | 按消息游标增量预抓取已启用频道，写入本地 bigram 倒排索引 |
| 资源自动补库 | 空闲每 60 分钟 | 新榜单目标自动唤醒，优先命中本地索引、实时搜索兜底 |

#### 常用运维脚本

```bash
# 1) 豆瓣 Top 250 全量画质洗版（支持 --dry-run 预演、--limit 分批执行）
docker exec sw-api python scripts/upgrade_douban_top250.py --dry-run

# 2) 数据库与关键配置备份 / 备份校验
python3 scripts/backup_instance.py
python3 scripts/verify_backup.py

# 3) 手动导出 / 导入脱敏目录快照或自动对接 Emby
docker exec sw-api python -m scripts.emby_bootstrap_cli auto --ensure-libraries
```

</details>

<details>
<summary>项目目录结构与本地开发测试</summary>

```text
StreamWeave/
├── adapters/quark/          # 夸克网盘适配器（mock / direct / real）与并发保护
├── apps/
│   ├── api/                 # FastAPI 管理接口与播放代理路由
│   ├── emby_proxy/          # Emby 透明去重反代服务（HTTP 流式 + WebSocket）
│   ├── updater/             # 内网隔离在线更新与自动回滚服务（sw-updater）
│   ├── web/                 # React + TypeScript + Vite 管理后台
│   └── worker/              # APScheduler 后台调度与持续补库进程
├── docs/                    # 部署指南、架构说明、截图与发布清单
├── internal/
│   ├── catalog/             # 媒体目录管理、去重原地升级、种子包与快照引擎
│   ├── discovery/           # 豆瓣 / TMDB / AniList 发现、画质评分、补源与定向搜索
│   ├── emby/                # Emby 自动初始化、API Key 签发、自动建库与视图排序
│   ├── generator/           # STRM / 排序 NFO / 海报增量生成器
│   ├── playback/            # 播放解析、健康检测与故障自愈
│   ├── transfer/            # 按需转存、分布式锁与网盘缓存清理
│   └── updater/             # GitHub Release 检查与更新器客户端
├── migrations/              # Alembic 数据库版本化迁移
├── scripts/                 # 安装、更新、卸载、备份校验与洗版运维脚本
└── tests/                   # Pytest 自动化测试套件
```

```bash
# 后端单元测试（Python 3.12）
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
PYTHONPATH=. python -m pytest -q

# 前端类型检查与构建（Node 22）
cd apps/web
npm ci
npm run build
```

</details>

---

## 常见问题

- **Q：需要手动进入 Emby 复制 API Key 和一个个建媒体库吗？**
  - 不需要。勾选内置 Emby 时，安装脚本会自动完成初始化（默认 `admin` / `admin`）、签发永久 API Key 并自动创建 7 大标准媒体库；若对接已有外部 Emby，也能在 **系统设置 → Emby 服务** 中直接输入 Emby 账号密码一键自动获取 Key 并补全媒体库。
- **Q：本地磁盘空间不大，能导入预置目录种子包吗？**
  - 可以。选择「仅导入元数据包」通常只需几十 MB 即可完成全库 STRM/NFO 极速发布；即便选择了含图片包的完整模式，系统也会先预检剩余空间并在不足时提示或自动降级保留元数据发布。
- **Q：导入或更新后会清空我已有的数据和观影记录吗？**
  - 不会。在线更新仅滚动重启无状态业务容器并执行增量数据库迁移，PostgreSQL、Redis、Emby、OpenList 与你的个人云盘数据均不受影响。
- **Q：如何备份整套 StreamWeave 实例？**
  - 请定期备份 **PostgreSQL 数据库**、`.env`（特别是 `ENCRYPTION_KEY`）、`data/emby/` 与 `data/openlist/`。`.strm` 目录随时可由数据库重建，但数据库与加密密钥不可替代。

---

## 关于与合规说明

### 安全机制

- 管理员密码采用 `bcrypt` 哈希存储，后台 JWT 与 STRM `PLAY_TOKEN` 严格隔离；
- Cookie、API Key、Token 与密码在日志与系统事件中自动脱敏，并在数据库内使用 `ENCRYPTION_KEY` 加密存储；
- `.env`、`LOCAL_ACCESS.md`、`.claude/`、`.deploy-backups/`、`docker-compose.override.yml` 与运行数据均已纳入 `.gitignore` 与 `.dockerignore`；
- 如发现安全漏洞，请遵循 [SECURITY.md](SECURITY.md) 私密上报，切勿在公开 Issue 中粘贴真实 Cookie、Token 或完整 STRM 链接。

> [!CAUTION]
> **合规与免责声明**
> - 本项目仅作为 **个人合法拥有资源的自建媒体库编排与学习研究工具**，代码仓库本身不内置、不存储、也不分发任何影视版权内容或搜索频道数据；
> - `direct` 模式依赖第三方云盘网页端接口，上游接口变更时可能需要同步适配；
> - 部署者须严格遵守所在地法律法规、版权规范与云盘服务条款，严禁用于传播侵权内容或商业用途。

### 贡献与开源协议

- 欢迎通过 [Issues](https://github.com/jiqimaooo/StreamWeave/issues) 与 [Pull Requests](https://github.com/jiqimaooo/StreamWeave/pulls) 参与共建，开发与提交流程请参阅 [CONTRIBUTING.md](CONTRIBUTING.md)；
- 第三方依赖许可与声明详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)；
- 本项目基于 **GNU General Public License v3.0 (GPL-3.0)** 协议开源，完整条款见 [LICENSE](LICENSE)。

<div align="center">
  <br />
  <sub>如果 StreamWeave 对你有帮助，欢迎点亮一颗 Star 支持项目持续迭代 · <a href="#streamweave">回到顶部 ↑</a></sub>
</div>
