from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from adapters.quark.factory import get_quark_adapter
from apps.api.deps import CurrentAdmin, DbSession
from internal.common.logging import get_logger, redact_text
from internal.config.runtime import get_effective_settings
from internal.emby.client import EmbyClient
from internal.openlist.client import OpenListClient

router = APIRouter(prefix="/dashboard", tags=["dashboard"])
logger = get_logger(__name__)

CATEGORY_ORDER = (
    ("movie", "电影", "电影", "movie.nfo"),
    ("series", "剧集", "电视剧", "tvshow.nfo"),
    ("variety", "综艺", "综艺", "tvshow.nfo"),
    ("short_drama", "短剧", "短剧", "tvshow.nfo"),
    ("anime", "动漫", "动漫", "tvshow.nfo"),
    ("documentary", "纪录片", "纪录片", "tvshow.nfo"),
)
CATALOG_CACHE_TTL_SECONDS = 300
CATALOG_CACHE_FILENAME = ".streamweave-dashboard.json"
SERVICE_PROBE_CACHE_TTL_SECONDS = 20
QUARK_STORAGE_CACHE_TTL_SECONDS = 300
_catalog_cache: tuple[float, str, list[dict], int] | None = None
_catalog_refresh_task: asyncio.Task[None] | None = None
_service_probe_cache: tuple[float, tuple[str, ...], dict, dict] | None = None
_service_probe_lock = asyncio.Lock()
_quark_storage_cache: tuple[float, tuple[str, ...], dict] | None = None
_quark_storage_lock = asyncio.Lock()


def invalidate_service_probe_cache() -> None:
    global _service_probe_cache
    _service_probe_cache = None


def invalidate_quark_storage_cache() -> None:
    global _quark_storage_cache
    _quark_storage_cache = None


def invalidate_catalog_cache(media_library_path: Path | None = None) -> None:
    """Clear in-memory and on-disk dashboard catalog stats cache after library rebuilds."""
    global _catalog_cache
    _catalog_cache = None
    if media_library_path is not None:
        cache_file = _cache_path(Path(media_library_path) / "STRM")
        try:
            cache_file.unlink(missing_ok=True)
        except OSError:
            pass


async def _probe_external_services(settings) -> tuple[dict, dict]:
    global _service_probe_cache
    fingerprint = (
        str(settings.openlist_url or ""),
        str(settings.emby_url or ""),
        str(settings.emby_api_key or ""),
    )
    now = time.monotonic()
    cached = _service_probe_cache
    if cached and cached[1] == fingerprint and now - cached[0] < SERVICE_PROBE_CACHE_TTL_SECONDS:
        return cached[2], cached[3]

    async with _service_probe_lock:
        now = time.monotonic()
        cached = _service_probe_cache
        if cached and cached[1] == fingerprint and now - cached[0] < SERVICE_PROBE_CACHE_TTL_SECONDS:
            return cached[2], cached[3]

        openlist_res, emby_res = await asyncio.gather(
            OpenListClient(settings).ping(),
            EmbyClient(settings).test_connection(),
        )
        openlist_dict = {
            "ok": openlist_res.ok,
            "message": openlist_res.message,
            "optional": True,
        }
        emby_dict = {
            "ok": emby_res.ok,
            "message": emby_res.message,
            "server_name": emby_res.server_name,
            "version": emby_res.version,
        }
        _service_probe_cache = (time.monotonic(), fingerprint, openlist_dict, emby_dict)
        return openlist_dict, emby_dict


class CategoryStat(BaseModel):
    key: str
    label: str
    count: int


class DashboardResponse(BaseModel):
    category_count: int
    categories: list[CategoryStat]
    strm_count: int
    openlist: dict
    emby: dict
    webdav_mount: dict
    media_library: dict
    worker: dict


def _scan_catalog(root: Path) -> tuple[list[dict], int]:
    category_titles = {folder: set() for _, _, folder, _ in CATEGORY_ORDER}
    strm_count = 0
    if root.exists():
        for _, _, folder, title_nfo in CATEGORY_ORDER:
            category_root = root / folder
            if not category_root.is_dir():
                continue
            for current, dirs, files in os.walk(category_root):
                dirs[:] = [name for name in dirs if not name.startswith(".")]
                names = [name.lower() for name in files]
                strm_count += sum(1 for name in names if name.endswith(".strm"))
                if title_nfo in names:
                    category_titles[folder].add(
                        Path(current).relative_to(category_root)
                    )
    categories = [
        {"key": key, "label": label, "count": len(category_titles[folder])}
        for key, label, folder, _ in CATEGORY_ORDER
    ]
    return categories, strm_count


def _cache_path(root: Path) -> Path:
    return root.parent / CATALOG_CACHE_FILENAME


def _read_catalog_cache_file(root: Path) -> tuple[float, str, list[dict], int] | None:
    root_key = str(root.resolve())
    try:
        payload = json.loads(_cache_path(root).read_text(encoding="utf-8"))
        categories = payload["categories"]
        strm_count = int(payload["strm_count"])
        scanned_at = float(payload["scanned_at"])
        if payload["root"] != root_key or not isinstance(categories, list):
            return None
    except (FileNotFoundError, KeyError, TypeError, ValueError, json.JSONDecodeError, OSError):
        return None
    return (scanned_at, root_key, categories, strm_count)


async def _load_catalog_cache(root: Path) -> tuple[float, str, list[dict], int] | None:
    global _catalog_cache
    root_key = str(root.resolve())
    if _catalog_cache and _catalog_cache[1] == root_key:
        return _catalog_cache
    loaded = await asyncio.to_thread(_read_catalog_cache_file, root)
    if loaded is None:
        return None
    _catalog_cache = loaded
    return _catalog_cache


def _refresh_catalog_cache(root: Path) -> tuple[list[dict], int]:
    global _catalog_cache
    root_key = str(root.resolve())
    categories, strm_count = _scan_catalog(root)
    scanned_at = time.time()
    _catalog_cache = (scanned_at, root_key, categories, strm_count)
    payload = {
        "root": root_key,
        "scanned_at": scanned_at,
        "categories": categories,
        "strm_count": strm_count,
    }
    cache_path = _cache_path(root)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = cache_path.with_name(
        f"{cache_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    try:
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary_path.replace(cache_path)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        logger.warning("Failed to write dashboard catalog cache file", exc_info=True)
    return categories, strm_count


async def _refresh_catalog_cache_in_background(root: Path) -> None:
    global _catalog_refresh_task
    try:
        await asyncio.to_thread(_refresh_catalog_cache, root)
    except Exception:  # noqa: BLE001
        logger.exception("Dashboard catalog cache refresh failed")
    finally:
        _catalog_refresh_task = None


async def _catalog_stats(root: Path) -> tuple[list[dict], int]:
    global _catalog_refresh_task
    cached = await _load_catalog_cache(root)
    if cached:
        if (
            time.time() - cached[0] >= CATALOG_CACHE_TTL_SECONDS
            and _catalog_refresh_task is None
        ):
            _catalog_refresh_task = asyncio.create_task(
                _refresh_catalog_cache_in_background(root)
            )
        return cached[2], cached[3]
    return await asyncio.to_thread(_refresh_catalog_cache, root)


def _inspect_paths(lib: Path, mount: Path) -> tuple[bool, bool, bool]:
    try:
        lib_exists = lib.exists()
    except OSError:
        lib_exists = False
    try:
        mount_exists = mount.exists()
        mount_ok = any(mount.iterdir()) if mount_exists else False
    except OSError:
        mount_exists = False
        mount_ok = False
    return lib_exists, mount_exists, mount_ok


@router.get("", response_model=DashboardResponse)
async def dashboard(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    lib = Path(settings.media_library_path)
    strm_root = lib / "STRM"
    mount = Path(settings.webdav_mount_path)
    from internal.worker_health import worker_status
    (categories, strm_count), (openlist, emby), worker, (lib_exists, mount_exists, mount_ok) = await asyncio.gather(
        _catalog_stats(strm_root),
        _probe_external_services(settings),
        worker_status(),
        asyncio.to_thread(_inspect_paths, lib, mount),
    )
    return DashboardResponse(
        category_count=sum(1 for category in categories if category["count"] > 0),
        categories=categories,
        strm_count=strm_count,
        worker=worker,
        openlist=openlist,
        emby=emby,
        webdav_mount={"path": str(mount), "exists": mount_exists, "has_content": mount_ok},
        media_library={"path": str(lib), "exists": lib_exists, "strm_count": strm_count},
    )


@router.get("/summary")
async def global_summary(db: DbSession, admin: CurrentAdmin):
    """Lightweight global status for sidebar badges and topbar health indicator."""
    from sqlalchemy import func, select
    from internal.catalog.seed_bootstrap import (
        ensure_seed_bootstrap_state,
        is_seed_cold_start_hold_active,
        seed_bootstrap_manager,
    )
    from internal.db.models import (
        CatalogTarget,
        CatalogTargetStatus,
        Incident,
        ItemStatus,
        MediaItem,
        TaskState,
        WatchlistEntry,
    )
    from internal.monitoring import SCHEDULED_TASK_KEYS, MANUAL_TASK_KEY
    from internal.updater import update_service
    from internal.worker_health import worker_status

    settings = await get_effective_settings(db)
    seed_state = await ensure_seed_bootstrap_state(db)
    cold_start_hold = await is_seed_cold_start_hold_active(db)
    await db.commit()
    media_items_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(MediaItem)
                .where(MediaItem.status == ItemStatus.active, MediaItem.demo_data.is_(False))
            )
        ).scalar()
        or 0
    )
    seed_busy = await seed_bootstrap_manager.is_busy()
    seed_phase = seed_state.get("phase") or ""
    if seed_busy:
        live_prog = await seed_bootstrap_manager.read_live_progress()
        if isinstance(live_prog, dict) and live_prog.get("phase"):
            seed_phase = str(live_prog["phase"])
    open_incidents = int(
        (
            await db.execute(
                select(func.count()).select_from(Incident).where(Incident.status == "open")
            )
        ).scalar()
        or 0
    )
    quark_auth_open = bool(
        (
            await db.execute(
                select(Incident.id)
                .where(Incident.dedup_key == "quark:cookie_expired", Incident.status != "resolved")
                .limit(1)
            )
        ).scalar_one_or_none()
    )
    watchlist_waiting = int(
        (
            await db.execute(
                select(func.count())
                .select_from(WatchlistEntry)
                .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                .where(
                    WatchlistEntry.paused.is_(False),
                    CatalogTarget.status.notin_([CatalogTargetStatus.matched, CatalogTargetStatus.skipped]),
                )
            )
        ).scalar()
        or 0
    )
    tracked_keys = [*SCHEDULED_TASK_KEYS, MANUAL_TASK_KEY]
    active_rows = (
        await db.execute(
            select(TaskState).where(
                TaskState.key.in_(tracked_keys),
                TaskState.status.in_(["queued", "running"]),
            )
        )
    ).scalars().all()
    active_tasks = [
        {
            "key": row.key,
            "label": row.label,
            "status": row.status,
            "phase": row.phase,
            "completed": row.completed,
            "total": row.total,
        }
        for row in active_rows
    ]
    worker = await worker_status()
    return {
        "open_incidents_count": open_incidents,
        "quark_cookie_expired": quark_auth_open,
        "watchlist_waiting_count": watchlist_waiting,
        "active_tasks": active_tasks,
        "worker": worker,
        "quark_adapter_mode": settings.quark_adapter_mode,
        "media_items_count": media_items_count,
        "seed_bootstrap": {
            "decision": seed_state.get("decision", "pending"),
            "cold_start_hold": cold_start_hold,
            "busy": seed_busy,
            "phase": seed_phase,
            "metadata_imported": bool(seed_state.get("metadata_imported")),
            "artwork_imported": bool(seed_state.get("artwork_imported")),
        },
        "update_status": update_service.get_cached_summary(settings),
    }


@router.get("/quark-storage")
async def quark_storage_status(
    db: DbSession,
    admin: CurrentAdmin,
    refresh: bool = False,
):
    """Return live Quark total/used/free storage alongside StreamWeave cache footprint."""
    global _quark_storage_cache
    from sqlalchemy import select
    from internal.db.models import CopyStatus, PersonalCopy
    from internal.transfer.cache_cleanup import _inside_cache_root

    settings = await get_effective_settings(db)
    cache_root = settings.quark_cache_root

    rows = (
        await db.execute(
            select(
                PersonalCopy.quark_file_id,
                PersonalCopy.quark_path,
                PersonalCopy.file_size,
            ).where(PersonalCopy.status == CopyStatus.ready)
        )
    ).all()
    seen_fids: set[str] = set()
    cache_bytes = 0
    cache_files = 0
    for fid, path, size in rows:
        if _inside_cache_root(cache_root, path):
            cache_files += 1
            if fid not in seen_fids:
                seen_fids.add(fid)
                cache_bytes += max(0, int(size or 0))

    if settings.quark_adapter_mode == "direct" and not settings.quark_cookie:
        return {
            "available": False,
            "adapter_mode": settings.quark_adapter_mode,
            "member_type": None,
            "cache_root": cache_root,
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "other_used_bytes": 0,
            "cache_bytes": cache_bytes,
            "cache_files": cache_files,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "error": "尚未配置夸克网盘凭据",
        }

    fingerprint = (
        str(settings.quark_adapter_mode or ""),
        str(settings.quark_cookie or ""),
        str(settings.quark_api_base or ""),
    )
    now = time.monotonic()
    remote: dict | None = None
    if (
        not refresh
        and _quark_storage_cache is not None
        and _quark_storage_cache[1] == fingerprint
        and now - _quark_storage_cache[0] < QUARK_STORAGE_CACHE_TTL_SECONDS
    ):
        remote = _quark_storage_cache[2]

    if remote is None:
        async with _quark_storage_lock:
            now = time.monotonic()
            if (
                not refresh
                and _quark_storage_cache is not None
                and _quark_storage_cache[1] == fingerprint
                and now - _quark_storage_cache[0] < QUARK_STORAGE_CACHE_TTL_SECONDS
            ):
                remote = _quark_storage_cache[2]
            else:
                adapter = get_quark_adapter(settings)
                try:
                    info = await adapter.get_storage_info(None)
                    total = max(0, int(info.total_bytes or 0))
                    used = max(0, int(info.used_bytes or 0))
                    free = max(0, int(info.free_bytes or 0))
                    remote = {
                        "available": total > 0,
                        "member_type": info.member_type,
                        "total_bytes": total,
                        "used_bytes": used,
                        "free_bytes": free,
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                        "error": None if total > 0 else "夸克容量接口返回为空",
                    }
                    if total > 0:
                        _quark_storage_cache = (time.monotonic(), fingerprint, remote)
                except Exception as exc:  # noqa: BLE001
                    remote = {
                        "available": False,
                        "member_type": None,
                        "total_bytes": 0,
                        "used_bytes": 0,
                        "free_bytes": 0,
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                        "error": redact_text(str(exc) or type(exc).__name__),
                    }

    used_bytes = int(remote["used_bytes"])
    other_used_bytes = max(used_bytes - cache_bytes, 0) if remote["available"] else 0
    return {
        **remote,
        "adapter_mode": settings.quark_adapter_mode,
        "cache_root": cache_root,
        "other_used_bytes": other_used_bytes,
        "cache_bytes": cache_bytes,
        "cache_files": cache_files,
    }


@router.get("/onboarding")
async def onboarding_status(db: DbSession, admin: CurrentAdmin):
    from sqlalchemy import func, select
    from internal.db.models import SearchSourceChannel

    settings = await get_effective_settings(db)
    enabled_channels = int(
        (
            await db.execute(
                select(func.count())
                .select_from(SearchSourceChannel)
                .where(SearchSourceChannel.enabled.is_(True))
            )
        ).scalar()
        or 0
    )
    quark_ready = settings.quark_adapter_mode == "mock" or bool(settings.quark_cookie)
    tmdb_ready = bool(settings.tmdb_read_access_token or settings.tmdb_api_key)
    emby_ready = bool(settings.emby_url and settings.emby_api_key)
    sources_ready = enabled_channels > 0

    steps = [
        {
            "key": "quark",
            "title": "连接夸克网盘",
            "desc": (
                "当前为沙盒 mock 模式"
                if settings.quark_adapter_mode == "mock"
                else ("夸克账号凭据已配置" if quark_ready else "扫码登录夸克 App 自动获取并加密保存 Cookie")
            ),
            "ready": quark_ready,
            "action_path": "/settings?section=quark",
        },
        {
            "key": "tmdb",
            "title": "配置 TMDB 凭据",
            "desc": "用于统一影片 ID、中文元数据与上映校验" if not tmdb_ready else "TMDB 凭据已配置",
            "ready": tmdb_ready,
            "action_path": "/settings?section=tmdb",
        },
        {
            "key": "emby",
            "title": "连接 Emby 服务器",
            "desc": (
                "输入 Emby 管理员账号密码即可一键自动获取 API Key 并建库"
                if not emby_ready
                else "Emby API 连接已配置"
            ),
            "ready": emby_ready,
            "action_path": "/settings?section=emby",
        },
        {
            "key": "search_sources",
            "title": "启用搜索来源",
            "desc": (
                f"已启用 {enabled_channels} 个搜索频道"
                if sources_ready
                else "前往搜索来源同步或导入可用频道，开启自动抓源"
            ),
            "ready": sources_ready,
            "action_path": "/search-sources",
        },
    ]
    completed = sum(1 for s in steps if s["ready"])
    from internal.catalog.seed_bootstrap import seed_bootstrap_manager

    seed_status = await seed_bootstrap_manager.get_status(db, include_quark_profile=False)
    return {
        "steps": steps,
        "completed": completed,
        "total": len(steps),
        "all_ready": completed == len(steps),
        "quark_adapter_mode": settings.quark_adapter_mode,
        "seed_bootstrap": {
            "decision": seed_status["decision"],
            "cold_start_hold": seed_status["cold_start_hold"],
            "show_onboarding_panel": seed_status["show_onboarding_panel"],
            "metadata_imported": seed_status["metadata_imported"],
            "artwork_imported": seed_status["artwork_imported"],
            "needs_artwork": seed_status["needs_artwork"],
            "busy": seed_status["busy"],
        },
    }
