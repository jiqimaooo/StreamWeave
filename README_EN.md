<div align="center">

<img src="apps/web/public/logo-color.svg" width="84" height="84" alt="StreamWeave Logo" />

# StreamWeave

**Self-Hosted STRM Virtual Media Library Orchestrator for Personal Cloud Drives**

*Multi-Source Discovery · 4K Disc/Blu-ray Quality Ranking · On-Demand Resilient Streaming · Auto Emby Setup & Dedup Proxy*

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
  <a href="README.md">简体中文</a> · <b>English</b>
</p>

<p>
  <a href="#about-streamweave">About</a> ·
  <a href="#key-features">Features</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#seed-bundle-cold-start">Seed Bundles</a> ·
  <a href="#online-updates-rollback--uninstall">Updates & Uninstall</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#about--compliance">Compliance</a>
</p>

</div>

---

## About StreamWeave

**StreamWeave** is a self-hosted **zero-local-video-footprint** STRM virtual media library orchestrator for personal cloud storage. It automatically discovers trending movies, TV shows, variety shows, and anime, scores and selects high-bitrate 4K/Blu-ray sources, publishes clean `.strm`, `.nfo`, and artwork trees, and pairs seamlessly with **Emby** (including **SenPlayer**, **Infuse**, and **VidHub**) and **OpenList** for a local-NAS-grade viewing experience.

| Aspect | Traditional Local Downloads / Manual Mounts | StreamWeave Orchestrator |
| :--- | :--- | :--- |
| **Local Disk Usage** | Terabytes of local video storage | Lightweight `.strm`, metadata & artwork only — **no full video downloads** |
| **Initial Setup** | Manual Emby wizard, API keys, libraries & cookie sniffing | **Single-command installer** auto-bootstraps bundled Emby, issues API key & creates 7 libraries |
| **Cold-Start Speed** | Scraping a large catalog from scratch takes days | **Sanitized Seed Bundle** imports & publishes tens of thousands of titles in minutes |
| **Quality & Repair** | Manual 4K hunting and broken-link cleanup | Automated 4K/BDMV/DV ranking, **in-place quality upgrades**, and playback self-healing |
| **Playback History** | Duplicate "Continue Watching" across chart & main libraries | Built-in `sw-emby-proxy` transparently **deduplicates history by TMDB ID** |
| **Upgrades** | SSH login, git pull, manual container rebuilds | **One-click Web Console updates** with health checks and automatic rollback |

> [!NOTE]
> Actual video files are transferred to your personal cloud drive cache folder only on demand at playback time. StreamWeave ships with a complete **Quark Drive** adapter (`mock` / `direct` / `real`) behind a decoupled provider interface ready for future cloud backends.

---

## Key Features

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>Multi-Source Chart Discovery</h3>
      <ul>
        <li>Automatically syncs <b>Douban Hot Movies / TV / Variety Shows</b>, <b>Douban Movie Top 250</b> (or TMDB Weekly Trending), and <b>AniList Seasonal & Classic Anime</b>.</li>
        <li>Smart multi-season variety show resolution strips season suffixes and subtitles for accurate TMDB matching into dedicated libraries.</li>
        <li>Publishes strictly ordered <code>Top 001.</code>–<code>Top 250.</code> NFO files without altering original titles in your primary movie library.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>4K Disc / Blu-ray Ranking & Upgrades</h3>
      <ul>
        <li>Recognizes <code>.m2ts</code> / <code>.mts</code> streams with 192-byte BDAV header validation and collapses <code>BDMV/STREAM/</code> folders to select the main feature.</li>
        <li>Scores <code>2160p/4K</code>, <code>REMUX</code>, full Blu-ray discs, <code>Dolby Vision</code>, <code>HDR</code>, high frame rates, and lossless audio with anti-fake-4K size sanity checks.</li>
        <li><b>Zero-disruption in-place upgrades</b> preserve existing <code>MediaFile</code> IDs and STRM paths so Emby watch history stays intact.</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>On-Demand Proxy & Self-Healing</h3>
      <ul>
        <li>Public share verification runs anonymously without sending your personal cloud cookie; credentials are used solely during on-demand playback transfers.</li>
        <li>Session-level cookie refresh, short-lived link deduplication, controlled Range proxy concurrency, and backoff retries in both <code>proxy</code> and <code>redirect</code> modes.</li>
        <li>Automatic replacement search on playback errors with isolated failure tracking outside formal media libraries.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>Auto Emby Bootstrap & Dedup Proxy</h3>
      <ul>
        <li>Automatically completes the bundled Emby startup wizard (<code>admin / admin</code>), issues a dedicated permanent API key, encrypts it in PostgreSQL, and creates 7 standard libraries.</li>
        <li>Connecting an external Emby server? Use the Web Console's <b>one-click Emby credential auto-configure</b> to obtain a permanent API key without storing your password.</li>
        <li><code>sw-emby-proxy</code> fronts port <code>8096</code> transparently, streaming regular HTTP & WebSocket traffic while deduplicating cross-library resume history.</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>Seed Bundle Fast Cold Start</h3>
      <ul>
        <li>Supports both <b>public Quark share folders</b> and <b>HTTP/HTTPS direct mirrors</b>, auto-selecting the newest versioned subfolder (<code>v1.0</code>, <code>1.1</code>, etc.).</li>
        <li>Built-in resume support, local disk space preflight checks, fast offline-artwork publishing, and automatic metadata-only fallback if disk space is tight.</li>
        <li>Expandable live import details panel and automatic cold-start hold on heavy background scrapers until you decide how to initialize your library.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>Modern Console & One-Click Updates</h3>
      <ul>
        <li>React + TypeScript + Vite Web Console with light/dark themes, mobile layout, 4-step onboarding wizard, and <b>Quark App QR code login</b>.</li>
        <li>Multi-channel alerting for <b>Telegram, Feishu (Lark), WeCom, and generic Webhooks</b>, plus directed search and single-episode source replacement.</li>
        <li>Isolated <code>sw-updater</code> sidecar provides one-click Web Console upgrades, automatic Alembic migrations, health verification, and instant rollback.</li>
      </ul>
    </td>
  </tr>
</table>

---

## Screenshots

> Live screenshots from the StreamWeave Web Console (React + TypeScript + Vite, with light/dark themes and responsive mobile support).

### Dashboard — Library Overview & Recent Poster Wall

![StreamWeave Dashboard](docs/screenshots/dashboard.webp)

### Core Workspaces

| Media Center (Poster Wall · Search & Replace · Watchlist) | Tasks & Sources (Schedules · Auto Quality Upgrade) |
| :---: | :---: |
| ![StreamWeave Media Center](docs/screenshots/media-hub.webp) | ![StreamWeave Tasks & Sources](docs/screenshots/automation-hub.webp) |

| Settings (Quark QR Login · Auto Emby · Online Updates) | Messages & Logs (Incidents · Events · Audit Trail) |
| :---: | :---: |
| ![StreamWeave Settings](docs/screenshots/settings.webp) | ![StreamWeave Messages & Logs](docs/screenshots/messages-hub.webp) |

<details>
<summary>Show login page screenshot</summary>

<br />

![StreamWeave Login](docs/screenshots/login.webp)

</details>

---

## Quick Start

### Prerequisites

- **Docker 20.10+ & Docker Compose** (on Linux, the one-click installer offers to install Docker automatically; **no pre-installed `git` required**)
- **TMDB API Key / Read Access Token** ([get a free key here](https://www.themoviedb.org/settings/api))
- **Personal Quark Drive Account** (required for `direct` mode; supports **one-click QR code login** with the Quark mobile app, or evaluate first in default `mock` mode)

### Step 1: Single-Command Interactive Installer (Recommended)

Run the command below to launch the interactive setup wizard (creates the project directory, downloads files without requiring `git`, detects LAN IP & `/dev/dri` GPU, and lets you enable bundled Emby, the dedup proxy, and one-click updates):

```bash
(curl -fsSL https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh 2>/dev/null || wget -qO- https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh) | bash
```

> [!TIP]
> - **Two Install Modes**: Choose **GitHub Prebuilt Multi-Arch Images (recommended, starts in ~1–2 min)** or **Local Source Build**. Skip prompts directly with flags:
>   - Prebuilt rolling build: `... | bash -s -- --mode prebuilt`
>   - Prebuilt pinned release: `... | bash -s -- --mode prebuilt --tag v1.0.0`
>   - Local source build: `... | bash -s -- --mode source`
> - **Zero-Touch Bundled Emby**: When bundled Emby is enabled, the installer automatically runs Emby's startup wizard (default `admin` / `admin`), issues a permanent API key encrypted in PostgreSQL, and creates all 7 standard libraries automatically.
> - **Resilient & Customizable**: Automatically falls back to `wget` if `curl` is missing, offers a local build fallback if `ghcr.io` is unreachable, and honors `STREAMWEAVE_DIR=/custom/path`.

### Step 2: Default Service Ports

| Service | Default Port | Purpose |
| :--- | :---: | :--- |
| **Web Console** (`sw-web`) | `3001` | Admin UI at `http://<SERVER_IP>:3001` |
| **API & Playback Proxy** (`sw-api`) | `8080` | Management API & playback resolver (`/docs`, `/health`, `/ready`) |
| **Emby Unified Entry** (`sw-emby-proxy`) | `8096` | Primary port for Emby Web, **SenPlayer**, **Infuse**, and **VidHub** |
| **Direct Emby Loopback** (`sw-emby`) | `127.0.0.1:18096` | Localhost-only direct Emby port for diagnostics |
| **OpenList / WebDAV** (`sw-openlist`) | `5244` | Optional WebDAV endpoint at `/dav` |

### Step 3: First Login & Onboarding

1. Open `http://<SERVER_IP>:3001` and sign in with default username **`admin`** and password **`admin`** (change your password after signing in);
2. Follow the **4-Step Onboarding Wizard** on the Dashboard:
   - **Quark Drive**: Scan the QR code in the Quark mobile app to capture and encrypt your cookie automatically;
   - **Seed Bundle (Optional)**: Import a pre-built sanitized catalog seed bundle for instant library population, or choose to scrape from scratch;
   - **TMDB Credentials**: Save your TMDB Read Access Token or API Key;
   - **Emby Service**: Bundled Emby is already configured automatically; for an external Emby server, enter its URL and admin credentials under **Settings → Emby** to issue a permanent API key and create libraries in one click;
3. Add your authorized search channels under **Tasks & Sources → Search Sources**, then trigger a sync from the **Dashboard**.

<details>
<summary>Advanced: Manual Docker Compose Setup & Toggling Emby Dedup Proxy</summary>

#### Manual Docker Compose Setup

```bash
git clone https://github.com/jiqimaooo/StreamWeave.git && cd StreamWeave
python3 scripts/init_env.py
```

Edit `.env` (see [.env.example](.env.example)):

```dotenv
PUBLIC_API_BASE=http://<YOUR_SERVER_IP>:8080
PLAYBACK_MODE=proxy
QUARK_ADAPTER_MODE=direct
TMDB_API_KEY=<YOUR_TMDB_API_KEY>
```

Launch with your preferred Compose overlays:

```bash
# Option A: GitHub prebuilt multi-arch images (Core + bundled Emby + dedup proxy)
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.prebuilt.yml -f docker-compose.emby-proxy.yml pull
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.prebuilt.yml -f docker-compose.emby-proxy.yml up -d --no-build

# Option B: Local source build (set EMBY_HOST_BIND=127.0.0.1:18096 in .env first)
COMPOSE_PROFILES=bundled-emby docker compose -f docker-compose.yml -f docker-compose.emby-proxy.yml up -d --build

# Option C: Core services only (external Emby)
docker compose up -d --build

# Optional overlays:
# -f docker-compose.updater.yml  Enable Web Console one-click updates (requires STREAMWEAVE_HOST_DIR & UPDATER_SECRET)
# -f docker-compose.hwaccel.yml  Enable /dev/dri GPU transcoding on Linux hosts
```

#### Toggle Emby Deduplication Proxy Anytime

```bash
./scripts/toggle-emby-proxy.sh on      # Route :8096 through sw-emby-proxy
./scripts/toggle-emby-proxy.sh off     # Expose sw-emby directly on :8096
./scripts/toggle-emby-proxy.sh status  # Inspect current proxy state
```

See [docs/deployment.md](docs/deployment.md) for HTTPS reverse proxies and production hardening.

</details>

---

## Seed Bundle Cold Start

For brand-new instances, StreamWeave provides **sanitized catalog seed bundle bootstrapping** to populate a complete multi-category library in minutes without embedding any personal credentials:

- **Dual Source Support**: Works with both **public Quark share folders** (`https://pan.quark.cn/s/...`) and **HTTP/HTTPS directory mirrors**;
- **Auto Version Selection**: When versioned subfolders such as `v1.0`, `1.0`, `1.1`, or `1.2` exist, StreamWeave automatically selects the latest semantic version;
- **Disk Preflight & Graceful Fallback**: Checks both temporary cloud space and local free disk space ahead of time, supports resumable downloads, warns when space is insufficient for the artwork archive, and still publishes STRM/NFO files and refreshes Emby even if artwork extraction is skipped or fails;
- **Zero-Network Fast Publishing & Detailed Progress**: Reuses existing local artwork without blocking on slow remote image downloads; click **Details** beside the progress bar to inspect live stages, target directories, and percentages.

| Import Mode | Contents | Best For |
| :--- | :--- | :--- |
| **Metadata Only** | Sanitized catalog, episode mappings & search index (small & fast) | Tight local disk space, non-VIP cloud accounts, or fastest setup |
| **Full (Metadata + Artwork Pack)** | Metadata + pre-cached posters, backdrops & episode thumbs (resumable) | VIP accounts or LAN/HTTP mirrors wanting instant complete artwork |
| **Skip & Scrape Fresh** | Releases the cold-start scraper hold and builds gradually from charts | Custom curated libraries built from scratch |

---

## Online Updates, Rollback & Uninstall

Every push to `main` and every `v*` release tag triggers GitHub Actions to publish multi-arch (`linux/amd64`, `linux/arm64`) images to `ghcr.io` and update/create a **GitHub Release** with a lightweight deployment bundle and `RELEASE_MANIFEST.json`.

### 1. One-Click Web Console Updates (Recommended)

When `sw-updater` is enabled during setup, updates require no SSH access:

1. A subtle **"Update Available"** badge appears in the top bar whenever a newer build or release is published;
2. Open **Settings → System Updates** to inspect version diffs, release notes, and switch between rolling `main` (`latest`) and `stable` (`v*`) channels;
3. Click **Update Now** to execute automatically: **save rollback snapshot → pull images (or sync & rebuild) → run Alembic migrations → rolling-restart Worker / API / Web → verify health**;
4. **PostgreSQL, Redis, Emby, and OpenList stay untouched**, and unhealthy startups roll back automatically to the previous image snapshot.

> [!NOTE]
> **Security Isolation**: `sw-updater` exposes no host ports, authenticates whitelisted update/rollback calls over the internal Docker network with a 32-byte `UPDATER_SECRET`, and never exposes `/var/run/docker.sock` to the externally reachable `sw-api` container.

### 2. Host CLI Updates & Rollback

```bash
cd StreamWeave

./scripts/update.sh --check              # Compare running build against GitHub latest
./scripts/update.sh                      # Upgrade using the active mode in .env
./scripts/update.sh --tag v1.0.0         # Upgrade or switch to a specific release tag
./scripts/update.sh --mode prebuilt      # Switch a local source build to GHCR prebuilt images
./scripts/update.sh --include-updater    # Also upgrade the sw-updater sidecar itself
./scripts/update.sh --rollback           # Roll back to the snapshot saved before the last update
```

> [!IMPORTANT]
> **First-Time GHCR Maintainer Note**: After the first workflow run pushes images to GHCR, set package visibility to **Public** under GitHub **Packages** for `streamweave-api`, `streamweave-worker`, `streamweave-web`, and `streamweave-updater` so users can pull without authentication.

### 3. Safe Uninstall & Quark Sign-Out

- **Sign out or switch Quark account only**: Click **Sign Out** under **Settings → Quark Drive** (or run `docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark`) to wipe the local encrypted cookie and revoke the web session.
- **One-click uninstaller (Recommended)**: Automatically signs out of Quark and wipes local cookies before removing containers and networks:

```bash
cd StreamWeave

./scripts/uninstall.sh          # Interactive uninstall (keeps .env and data/ by default)
./scripts/uninstall.sh --purge  # Full local purge (removes images, .env, and data/ after confirmation)
```

<details>
<summary>Show manual uninstall commands</summary>

```bash
cd StreamWeave

# 1) Sign out of Quark and wipe local credentials before stopping containers
docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark || true

# 2) Stop and remove all containers and networks
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.emby-proxy.yml \
  -f docker-compose.updater.yml -f docker-compose.hwaccel.yml \
  down --remove-orphans

# 3) Optionally delete all local config, data, and project files (irreversible)
cd .. && rm -rf StreamWeave
```

</details>

> **Cloud Data Safety**: Uninstalling StreamWeave or signing out of Quark **never deletes** any files or cache folders in your personal Quark Drive.

---

## Architecture

```mermaid
flowchart LR
    Client["Emby / SenPlayer / Infuse / VidHub"] -->|"HTTP & WebSocket (:8096)"| Proxy["sw-emby-proxy<br/>Transparent Dedup Proxy"]
    Proxy -->|"Streaming Passthrough & History Dedup"| Emby["Emby Server<br/>(emby:8096)"]
    Emby -->|"Read-Only STRM / NFO / Artwork"| Lib["data/media-library/STRM"]
    Emby -.->|"Optional WebDAV"| OpenList["OpenList (:5244)"]

    subgraph Core["StreamWeave Core"]
        Web["Web Console (:3001)"] --> API["FastAPI Server (:8080)<br/>Admin API & Playback Proxy"]
        API -.->|"Internal Secret Auth"| Updater["sw-updater<br/>Isolated Online Updater"]
        Worker["APScheduler Worker<br/>Chart Sync / Index Prefetch / Supplement / Publish"]
        DB[("PostgreSQL 16")]
        Redis[("Redis 7")]
        API --- DB
        API --- Redis
        Worker --- DB
        Worker --- Redis
        Worker -->|"Incremental Generation"| Lib
        Worker -->|"Auto Bootstrap / Libraries / Refresh"| Emby
    end

    Client -->|"STRM Playback (/api/v1/play/...)"| API
    API -->|"On-Demand Transfer & Range Proxy"| Quark["Quark Cloud Drive (Direct Adapter)"]
    Worker -->|"Metadata & Charts"| Sources["Douban / TMDB / AniList / Search Channels"]
```

<details>
<summary>Show STRM library directory layout</summary>

```text
data/media-library/
├── .strm-links/                      # Canonical STRM symlink pool (stable paths & mtimes)
├── 处理失败/                          # Isolated failure markers (excluded from media scans)
└── STRM/
    ├── 电影/<Region>/<Title (Year)>/
    │   ├── <Title>.<Year>.strm
    │   ├── movie.nfo
    │   └── poster.jpg & fanart.jpg
    ├── 电视剧/<Region>/<Show (Year)>/Season 1/...
    ├── 综艺/<Region>/<Variety (Year)>/Season 1/...
    ├── 动漫/<新番|经典>/<Anime (Year)>/Season 1/...
    ├── 纪录片/<Region>/<Doc (Year)>/...
    ├── 豆瓣电影Top250/
    │   └── 001. 肖申克的救赎 (1994)/
    │       ├── Top 001. 肖申克的救赎.1994.strm
    │       └── movie.nfo             # Contains <title>Top 1. ...</title> & <sorttitle>Top 001</sorttitle>
    ├── 豆瓣热门电影/001. ...
    ├── 豆瓣热门剧集/001. ...
    └── 豆瓣热门综艺/001. ...
```

</details>

---

## Reference & Development

<details>
<summary>Key Environment Variables</summary>

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PUBLIC_API_BASE` | `http://localhost:8080` | Base URL written into `.strm` files; must be reachable by Emby and clients |
| `PLAY_TOKEN` | Auto-generated | Dedicated playback signature token; regenerate STRM files if rotated |
| `PLAYBACK_MODE` | `proxy` | `proxy` (recommended Range streaming proxy) or `redirect` (HTTP 302) |
| `QUARK_ADAPTER_MODE` | `mock` | `mock` (synthetic test media) or `direct` (real personal Quark account) |
| `QUARK_CACHE_ROOT` | `/StreamWeaveCache` | Target folder inside your personal Quark Drive for on-demand transfers |
| `TRENDING_SOURCE` | `douban` | Chart source: `douban` (Movies/TV/Variety/Top250) or `tmdb` |
| `TMDB_MOVIE_RELEASE_DELAY_DAYS` | `60` | Days after theatrical release before searching movies |
| `EMBY_URL` / `EMBY_API_KEY` | Auto / Empty | Emby API URL (`http://emby:8096` in bundled mode) and permanent API key |
| `EMBY_UPSTREAM_URL` | `http://emby:8096` | Upstream Emby address used by `sw-emby-proxy` |
| `EMBY_PROXY_LOG_DEDUP` | `true` | Log playback-history deduplication hits |
| `STREAMWEAVE_INSTALL_MODE` | `prebuilt` / `source` | Active install/update mode (`prebuilt` GHCR images or `source` builds) |

> All credentials saved in the Web Console are encrypted at rest with `ENCRYPTION_KEY`. Always back up `.env` alongside your database.

</details>

<details>
<summary>Scheduled Background Jobs & Operational Scripts</summary>

#### Background Worker Jobs (Configurable per Task in Dashboard)

| Task | Default Schedule (CST) | Description |
| :--- | :--- | :--- |
| Trending Sync (`tmdb_sync`) | Daily 14:00 | Syncs Douban Movies/TV/Variety/Top 250 & AniList Anime, rebuilds charts, refreshes Emby |
| Metadata & Completeness Audit | Daily 12:00 | Hydrates TMDB metadata/artwork and verifies season/episode integrity |
| Orphan Cleanup | Daily 03:30 | Removes stale directories whose sources are permanently gone |
| Search Index Prefetch | Every 6 hours | Incrementally fetches enabled channels by cursor into a local bigram inverted index |
| Catalog Supplement | Every 60 min (or on wake) | Resolves pending targets via local index first, falling back to live search |

#### Operational Scripts

```bash
# Batch quality upgrade for Douban Top 250 (supports --dry-run and --limit)
docker exec sw-api python scripts/upgrade_douban_top250.py --dry-run

# Create and verify instance backups
python3 scripts/backup_instance.py
python3 scripts/verify_backup.py

# Auto-bootstrap Emby API key & default libraries via CLI
docker exec sw-api python -m scripts.emby_bootstrap_cli auto --ensure-libraries
```

</details>

<details>
<summary>Project Structure & Local Development</summary>

```text
StreamWeave/
├── adapters/quark/          # Quark adapters (mock / direct / real) & share rate guard
├── apps/
│   ├── api/                 # FastAPI admin routes & playback streaming resolver
│   ├── emby_proxy/          # Transparent Emby deduplication reverse proxy (HTTP + WS)
│   ├── updater/             # Isolated internal online updater & rollback sidecar
│   ├── web/                 # React + TypeScript + Vite admin frontend
│   └── worker/              # APScheduler background worker
├── docs/                    # Deployment, architecture, screenshots & release docs
├── internal/
│   ├── catalog/             # Catalog persistence, quality dedup, seed bundles & snapshots
│   ├── discovery/           # Douban / TMDB / AniList discovery, quality scoring & search
│   ├── emby/                # Emby auto-bootstrap, API key issuance, libraries & ordering
│   ├── generator/           # Incremental STRM, ranked NFO & artwork generator
│   ├── playback/            # Playback resolution, probing & self-healing repair
│   ├── transfer/            # On-demand cloud transfers, locks & cache cleanup
│   └── updater/             # GitHub Release checker & updater client
├── migrations/              # Alembic database migrations
├── scripts/                 # Install, update, uninstall, backup & Top 250 upgrade scripts
└── tests/                   # Pytest test suite
```

```bash
# Backend tests (Python 3.12)
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
PYTHONPATH=. python -m pytest -q

# Frontend type-check & production build (Node 22)
cd apps/web
npm ci
npm run build
```

</details>

---

## FAQ

- **Do I need to manually open Emby, copy an API Key, and create every library?**
  - No. With bundled Emby enabled, the installer completes the startup wizard (`admin` / `admin`), issues a permanent API key, and creates all 7 standard libraries automatically. For an external Emby server, use **Settings → Emby** to auto-configure with your Emby credentials in one click.
- **Can I import a seed bundle on a machine with limited disk space?**
  - Yes. Choosing **Metadata Only** requires minimal disk space and publishes STRM/NFO directories rapidly without remote artwork fetches. Full mode also runs a disk preflight check and gracefully falls back to publishing metadata if space is tight.
- **Will online updates erase my library or watch history?**
  - No. Updates only rolling-restart stateless StreamWeave services and apply incremental migrations; PostgreSQL, Redis, Emby, OpenList, and your cloud drive stay untouched.
- **What should I back up regularly?**
  - Always back up your **PostgreSQL database**, `.env` (especially `ENCRYPTION_KEY`), `data/emby/`, and `data/openlist/`. STRM files can be regenerated from the database at any time.

---

## About & Compliance

### Security Highlights

- Admin passwords are stored as `bcrypt` hashes; admin JWTs and STRM `PLAY_TOKEN` are strictly separated;
- Cookies, API keys, tokens, and passwords are automatically redacted from logs/events and encrypted at rest using `ENCRYPTION_KEY`;
- `.env`, `LOCAL_ACCESS.md`, `.claude/`, `.deploy-backups/`, `docker-compose.override.yml`, and runtime data are excluded via `.gitignore` and `.dockerignore`;
- Report security issues privately per [SECURITY.md](SECURITY.md) — never post real cookies, tokens, or STRM URLs in public issues.

> [!CAUTION]
> **Compliance & Disclaimer**
> - StreamWeave is a **personal media library orchestration tool** for legally owned or authorized resources; this repository bundles no copyrighted content or built-in search channel lists;
> - `direct` mode relies on undocumented web endpoints of third-party cloud providers and may require adapter maintenance when upstream APIs change;
> - Users are solely responsible for complying with applicable copyright laws, local regulations, and cloud provider Terms of Service.

### Contributing & License

- Contributions are welcome via [Issues](https://github.com/jiqimaooo/StreamWeave/issues) and [Pull Requests](https://github.com/jiqimaooo/StreamWeave/pulls) — see [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines;
- Third-party dependency notices are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md);
- Licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [LICENSE](LICENSE) for full terms.

<div align="center">
  <br />
  <sub>If you find StreamWeave useful, consider starring the repository · <a href="#streamweave">Back to Top ↑</a></sub>
</div>
