<div align="center">

# StreamWeave

**Self-Hosted STRM Virtual Media Library Orchestrator for Cloud Drives**

*Multi-Source Discovery · 4K Disc/Blu-ray Quality Ranking · On-Demand Transfer & Resilient Streaming · Transparent Emby Deduplication Proxy*

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue.svg" alt="License: GPL-3.0"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/React-Vite-61DAFB?logo=react&logoColor=black" alt="React + Vite">
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose">
  <img src="https://img.shields.io/badge/Emby-4.9%2B-52B54B?logo=emby&logoColor=white" alt="Emby">
</p>

<p>
  <a href="README.md">简体中文</a> | <b>English</b>
</p>

</div>

---

## Table of Contents

- [Overview](#overview)
- [Screenshots](#screenshots)
- [Key Features](#key-features)
- [Architecture](#architecture)
- [Library Layout](#library-layout)
- [Quick Start](#quick-start)
- [Uninstalling & Signing Out of Quark](#uninstalling--signing-out-of-quark)
- [Configuration](#configuration)
- [Scheduled Jobs & Utilities](#scheduled-jobs--utilities)
- [Project Structure & Development](#project-structure--development)
- [Backup, Security & Legal Notice](#backup-security--legal-notice)
- [Contributing & License](#contributing--license)

---

## Overview

**StreamWeave** is a self-hosted STRM virtual media library platform designed for personal cloud storage. It automatically discovers trending movies, TV series, variety shows, and anime, validates video candidates and media quality, generates clean Emby-friendly `.strm` / `.nfo` / artwork trees, and streams media on demand through **Emby** (including clients like **SenPlayer**, **Infuse**, and **VidHub**) and **OpenList** without downloading full video files to your local disk.

- Actual video files remain in your personal cloud drive cache folder; local storage holds only lightweight `.strm` files, metadata, and cached artwork.
- Ships with a complete **Quark Drive** adapter (`mock` / `direct` / `real`), with a clean adapter boundary ready for additional cloud providers.

---

## Screenshots

> Live screenshots from the StreamWeave Web Console (built with React, TypeScript & Vite, supporting light/dark themes and responsive mobile layout).

### Dashboard — Library Overview & Recent Poster Wall

![StreamWeave Dashboard](docs/screenshots/dashboard.webp)

### Core Workspaces

| Media Center (Poster Wall · Search & Replace · Watchlist) | Tasks & Sources (Schedules · Auto Quality Upgrade) |
| :---: | :---: |
| ![StreamWeave Media Center](docs/screenshots/media-hub.webp) | ![StreamWeave Tasks & Sources](docs/screenshots/automation-hub.webp) |

| Settings (Quark QR Login · Encrypted Credentials) | Messages & Logs (Incidents · Events · Audit Trail) |
| :---: | :---: |
| ![StreamWeave Settings](docs/screenshots/settings.webp) | ![StreamWeave Messages & Logs](docs/screenshots/messages-hub.webp) |

### Login Page

![StreamWeave Login](docs/screenshots/login.webp)

---

## Key Features

### 1. Multi-Source Chart Discovery & Curated Libraries
- **Douban & TMDB Trending**: Automatically syncs **Douban Hot Movies**, **Douban Hot TV**, **Douban Hot Variety Shows**, and **Douban Movie Top 250** (or switches to TMDB Weekly Trending in the admin console).
- **Multi-Season Variety Show Resolution**: Strips Chinese/numeric season suffixes and subtitles (e.g., *Season 4*, *Part 2*) with alias fallback to accurately resolve TMDB IDs, publishing into dedicated `STRM/综艺/` and `STRM/豆瓣热门综艺/` libraries.
- **Strictly Ordered Douban Top 250**: Publishes `Top 001.`–`Top 250.` prefixed `.strm` links alongside dedicated `movie.nfo` files carrying `<title>Top 1. ...</title>` and `<sorttitle>Top 001</sorttitle>`, guaranteeing strict 1 → 250 ordering in Emby and third-party players without altering titles in the primary `STRM/电影/` library.
- **AniList Anime Pipeline**: Tracks seasonal and classic anime from AniList, organizes them under seasonal/classic sections, and automatically maintains the Emby anime library.

### 2. 4K Disc / Blu-ray Quality Ranking & In-Place Upgrades
- **BDMV / Disc Support**: Recognizes `.m2ts` / `.mts` streams with 192-byte BDAV header validation and collapses `BDMV/STREAM/` folders to select the main feature automatically.
- **Rich Quality Scoring**: Prioritizes `2160p/4K`, `REMUX`, full Blu-ray discs, `Dolby Vision`, `HDR`, high frame rates, and lossless audio while guarding against mislabeled low-bitrate files via size sanity checks.
- **Zero-Disruption In-Place Quality Upgrade**: When a higher-quality release is discovered, StreamWeave preserves the existing `MediaFile` ID and STRM path while seamlessly upgrading the underlying source and retiring old low-quality copies. Includes [scripts/upgrade_douban_top250.py](scripts/upgrade_douban_top250.py) for batch quality upgrades.

### 3. Resilient On-Demand Transfer & Streaming Proxy
- **Anonymous Share Validation**: Public share verification never sends your personal cloud cookie; personal credentials are used solely for on-demand transfers and playback.
- **Anti-502 & Rate-Limit Resilience**: Maintains session-level cookie refresh, short-lived download-URL deduplication, controlled Range proxy concurrency with backoff retries, and supports both `proxy` (recommended) and `redirect` playback modes.
- **Self-Healing & Failure Quarantine**: Automatically searches replacement sources on playback failure and isolates unresolved errors under `data/media-library/处理失败` without polluting Emby libraries.

### 4. Transparent Emby Deduplication Proxy (`sw-emby-proxy`)
- Solves the classic cross-library duplicate "Continue Watching / Playback History" issue in clients like **SenPlayer** and **Infuse** when the same title exists in both a primary library and a mirrored Douban chart library.
- Sits transparently on port `8096` (zero client reconfiguration): streams 99.9% of HTTP, artwork, and WebSocket (`/embywebsocket`) traffic untouched, while deduplicating global resume/playback-history JSON responses by `ProviderIds`, always preferring primary-library entries and preserving recency order.

### 5. Modern Web Admin Console & Multi-Channel Alerts
- **4-Step Onboarding Wizard**: Automatically tracks readiness across Quark Drive, TMDB, Emby, and search sources on the dashboard, guiding first-time setup and one-click initial chart sync.
- **Quark App QR Code Login**: Built-in zero-dependency QR login modal lets you scan with the Quark mobile app to capture and encrypt your cookie automatically — no browser DevTools sniffing required.
- **Multi-Channel Alerting & Ingest Digests**: Supports **Telegram, Feishu (Lark), WeCom, and generic Webhooks** with one-click test delivery, instant Quark cookie expiry alerts, and automatic new-title ingest digests.
- Built with React, TypeScript, and Vite: real-time catalog dashboard, per-task cron/interval scheduling, search channel health monitoring, **directed search & single-episode source replacement**, live log drawer, and encrypted credential management.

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
        Worker["APScheduler Worker<br/>Chart Sync / Index Prefetch / Supplement / Publish"]
        DB[("PostgreSQL 16")]
        Redis[("Redis 7")]
        API --- DB
        API --- Redis
        Worker --- DB
        Worker --- Redis
        Worker -->|"Incremental Generation"| Lib
        Worker -->|"Auto Library Setup & Refresh"| Emby
    end

    Client -->|"STRM Playback (/api/v1/play/...)"| API
    API -->|"On-Demand Transfer & Range Proxy"| Quark["Quark Cloud Drive (Direct Adapter)"]
    Worker -->|"Metadata & Charts"| Sources["Douban / TMDB / AniList / Search Channels"]
```

---

## Library Layout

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

---

## Quick Start

### Prerequisites
- Docker 20.10+ & Docker Compose (on Linux, the one-click installer can offer to install Docker automatically if missing)
- No pre-installed `git` required (the one-click installer creates the `StreamWeave` directory and fetches the source automatically)
- TMDB API Key / Read Access Token ([get one here](https://www.themoviedb.org/settings/api))
- Personal Quark Drive account (required only for `direct` mode; supports **one-click QR code login** in both the installer terminal and Web Console, plus optional seed bundle bootstrap, or evaluate with default `mock` mode first)

### 1. Interactive One-Click Installer (Recommended)

The installer supports **single-command self-bootstrapping without `git`**: it automatically creates the `StreamWeave` directory and fetches the source code (falling back to archive download if `git` is not installed), detects or offers to install Docker/Compose, detects your host LAN IP, generates a secure `.env`, checks whether `/dev/dri` exists before enabling hardware transcoding (safe on headless VPS/Mac/ARM hosts), and lets you opt in or out of bundled **Emby** and the **Emby deduplication proxy**:

```bash
(curl -fsSL https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh 2>/dev/null || wget -qO- https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh) | bash
```

> Automatically uses `curl` when available and falls back to `wget` on fresh Ubuntu systems where `curl` is not pre-installed. Set `STREAMWEAVE_DIR=/custom/path` to choose a custom target directory, or clone with `git` if already installed:
> ```bash
> git clone https://github.com/jiqimaooo/StreamWeave.git
> cd StreamWeave
> ./scripts/install.sh
> ```

> You can enable or disable the Emby deduplication proxy at any time with a single command:
>
> ```bash
> ./scripts/toggle-emby-proxy.sh on      # Route :8096 through sw-emby-proxy
> ./scripts/toggle-emby-proxy.sh off     # Expose sw-emby directly on :8096
> ./scripts/toggle-emby-proxy.sh status  # Show active mode and container ports
> ```

### 2. Manual Docker Compose Setup

```bash
# Generate random SECRET_KEY, ENCRYPTION_KEY, PLAY_TOKEN & DB password (never overwrites existing .env)
python3 scripts/init_env.py
```

Edit `.env` (full template in [.env.example](.env.example)):

```dotenv
PUBLIC_API_BASE=http://<YOUR_SERVER_IP>:8080
PLAYBACK_MODE=proxy
QUARK_ADAPTER_MODE=direct
TMDB_API_KEY=<YOUR_TMDB_API_KEY>
```

Launch with the Compose overlays you need:

```bash
# Option A: Core + bundled Emby + transparent deduplication proxy (set EMBY_HOST_BIND=127.0.0.1:18096 in .env)
COMPOSE_PROFILES=bundled-emby docker compose -f docker-compose.yml -f docker-compose.emby-proxy.yml up -d --build

# Option B: Core + bundled Emby without proxy
COMPOSE_PROFILES=bundled-emby docker compose up -d --build

# Option C: Core stack only (connect to an external Emby instance)
docker compose up -d --build

# Add -f docker-compose.hwaccel.yml on Linux hosts with /dev/dri for GPU transcoding
```

> On legacy `docker-compose` v1.29.x, replace `docker compose` with `docker-compose`. Tagged releases also publish multi-arch (`linux/amd64`, `linux/arm64`) container images to GitHub Container Registry (`ghcr.io`).

### 3. Default Ports

| Service | Default Port | Purpose |
| --- | --- | --- |
| **Web Console** (`sw-web`) | `3001` | Admin UI at `http://<SERVER_IP>:3001` |
| **API & Playback Resolver** (`sw-api`) | `8080` | OpenAPI docs at `/docs`, health probes at `/health` & `/ready` |
| **Emby Dedup Proxy** (`sw-emby-proxy`) | `8096` | Primary entry point for Emby Web, SenPlayer, Infuse, and VidHub |
| **Direct Emby Loopback** (`sw-emby`) | `127.0.0.1:18096` | Localhost-only direct Emby port for diagnostics |
| **OpenList / WebDAV** (`sw-openlist`) | `5244` | WebDAV endpoint at `/dav` |

### 4. Initial Setup
1. When using the one-click installer in `direct` mode, you can scan the terminal QR code with the Quark App right after startup to import a pre-built sanitized catalog seed bundle (or defer/skip to scrape from scratch).
2. Sign in at `http://<SERVER_IP>:3001` with default username `admin` and password `admin` (change it in **Settings** after first login), and follow the onboarding wizard to finish Quark QR login, optional seed bootstrap, TMDB credentials, Emby URL (`http://emby:8096` for bundled mode), and Emby API Key.
3. Open **Search Sources** to sync or import your authorized search channels.
4. Trigger **Trending Sync** and **Catalog Supplement** from the **Dashboard**; StreamWeave will discover titles, verify high-quality sources, publish STRM/NFO directories, and create/refresh Emby libraries automatically.

See [docs/deployment.md](docs/deployment.md) for production hardening, HTTPS reverse proxies, and upgrade/rollback procedures.

---

## Uninstalling & Signing Out of Quark

### 1. Sign Out or Switch Quark Account (Without Uninstalling)
- **Web Console**: Open **Settings → Quark Drive** (or the Seed Bootstrap card on the Dashboard) and click **Sign Out** (`退出登录`). StreamWeave clears the local encrypted Quark cookie and sends a best-effort logout request to revoke the web session.
- **CLI**: Run `docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark` from your project directory.
- To verify session revocation on Quark's side, check **Settings → Account & Security → Logged-in Devices** in the Quark mobile app.

### 2. One-Click Uninstaller (Recommended)
Run the uninstaller inside your installation directory (default `./StreamWeave`). It **automatically signs out of Quark and wipes local Quark cookies** before stopping and removing containers/networks:

```bash
cd StreamWeave

# Interactive uninstall (stops/removes containers & networks; keeps .env and data/ by default)
./scripts/uninstall.sh

# Full local purge (also removes locally built images, .env, and data/ after confirmation)
./scripts/uninstall.sh --purge
```

### 3. Manual Uninstall
```bash
cd StreamWeave

# 1) Sign out of Quark and wipe local credentials before stopping containers
docker exec sw-api python -m scripts.seed_bootstrap_cli logout-quark || true

# 2) Stop and remove all containers and networks (including bundled Emby & dedup proxy)
COMPOSE_PROFILES=bundled-emby docker compose \
  -f docker-compose.yml -f docker-compose.emby-proxy.yml -f docker-compose.hwaccel.yml \
  down --remove-orphans

# 3) Optionally remove local config, data, and project directory (irreversible)
cd ..
rm -rf StreamWeave
```

> **Cloud Data Safety**: Uninstalling StreamWeave or signing out of Quark **never deletes** any files or cache folders stored in your personal Quark Drive.

---

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `PUBLIC_API_BASE` | `http://localhost:8080` | Base URL embedded into `.strm` files; must be reachable by Emby and clients |
| `PLAY_TOKEN` | Auto-generated | Dedicated playback token; regenerate STRM files if rotated |
| `PLAYBACK_MODE` | `proxy` | `proxy` (recommended Range streaming proxy) or `redirect` (HTTP 302) |
| `QUARK_ADAPTER_MODE` | `mock` | `mock` (synthetic test media) or `direct` (real personal Quark account) |
| `QUARK_CACHE_ROOT` | `/StreamWeaveCache` | Target folder inside your personal Quark Drive for on-demand transfers |
| `TRENDING_SOURCE` | `douban` | Chart source: `douban` (Movies/TV/Variety/Top250) or `tmdb` |
| `TMDB_MOVIE_RELEASE_DELAY_DAYS` | `60` | Days after theatrical release before searching movies |
| `EMBY_URL` / `EMBY_API_KEY` | Empty | Emby API URL (`http://emby:8096` in bundled mode) and API key |
| `EMBY_UPSTREAM_URL` | `http://emby:8096` | Upstream Emby address used by `sw-emby-proxy` |
| `EMBY_PROXY_LOG_DEDUP` | `true` | Log playback-history deduplication hits |

> All credentials saved in the Web Console are encrypted at rest with `ENCRYPTION_KEY`. Always back up `.env` alongside your database.

---

## Scheduled Jobs & Utilities

### Background Worker Jobs (Configurable per Task in Dashboard)

| Task | Default Schedule (CST) | Description |
| --- | --- | --- |
| Trending Sync (`tmdb_sync`) | Daily 14:00 | Syncs Douban Movies/TV/Variety/Top 250 & AniList Anime, rebuilds charts, refreshes Emby |
| Metadata & Completeness Audit | Daily 12:00 | Hydrates TMDB metadata/artwork and verifies season/episode integrity |
| Orphan Cleanup | Daily 03:30 | Removes stale directories whose sources are permanently gone |
| Search Index Prefetch | Every 6 hours | Incrementally fetches enabled channels by cursor into a local bigram inverted index |
| Catalog Supplement | Every 60 min (or on wake) | Resolves pending targets via local index first, falling back to live search |

### Operational Scripts

```bash
# Batch quality upgrade for Douban Top 250 (supports --dry-run and --limit)
docker exec sw-api python scripts/upgrade_douban_top250.py --dry-run

# Create and verify instance backups
python3 scripts/backup_instance.py
python3 scripts/verify_backup.py
```

---

## Project Structure & Development

```text
StreamWeave/
├── adapters/quark/          # Quark adapters (mock / direct / real) & share rate guard
├── apps/
│   ├── api/                 # FastAPI admin routes & playback streaming resolver
│   ├── emby_proxy/          # Transparent Emby deduplication reverse proxy (HTTP + WS)
│   ├── web/                 # React + TypeScript + Vite admin frontend
│   └── worker/              # APScheduler background worker
├── docs/                    # Deployment, architecture, reliability & release docs
├── internal/
│   ├── catalog/             # Catalog persistence, quality-aware dedup & share expansion
│   ├── discovery/           # Douban / TMDB / AniList discovery, quality scoring & search
│   ├── emby/                # Emby client, library management, ordering & incremental refresh
│   ├── generator/           # Incremental STRM, ranked NFO & artwork generator
│   ├── playback/            # Playback resolution, probing & self-healing repair
│   └── transfer/            # On-demand cloud transfers, locks & cache cleanup
├── migrations/              # Alembic database migrations
├── scripts/                 # Bootstrap, backup/verify & Top 250 upgrade scripts
└── tests/                   # Pytest test suite
```

### Local Development & Testing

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

---

## Backup, Security & Legal Notice

### Backup
Always back up your **PostgreSQL database**, `.env` (especially `ENCRYPTION_KEY`), `data/emby/`, and `data/openlist/`. STRM files can be regenerated from the database, but database state and encryption keys cannot be recovered from STRM files alone.

### Security Highlights
- Admin passwords are stored as bcrypt hashes; admin JWTs and `PLAY_TOKEN` are strictly separated.
- Cookies, API keys, tokens, and passwords are automatically redacted from logs and system events.
- `.env`, `LOCAL_ACCESS.md`, `.claude/`, `.deploy-backups/`, `docker-compose.override.yml`, and runtime data are excluded via `.gitignore` and `.dockerignore`.
- Please report vulnerabilities privately per [SECURITY.md](SECURITY.md); never post real cookies, tokens, or STRM URLs in public issues.

### Known Limitations & Compliance
- `direct` mode relies on undocumented web endpoints of third-party cloud storage providers and may require adapter updates when upstream APIs change.
- StreamWeave is a **personal media orchestration tool** and bundles no copyrighted content or built-in channel lists. Users are solely responsible for complying with applicable copyright laws, local regulations, and cloud provider Terms of Service.

---

## Contributing & License

- Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.
- Third-party dependency notices are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [LICENSE](LICENSE) for full terms.
