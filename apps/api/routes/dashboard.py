from __future__ import annotations

import time
import os
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.deps import CurrentAdmin, DbSession
from internal.config.runtime import get_effective_settings
from internal.emby.client import EmbyClient
from internal.openlist.client import OpenListClient

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

CATEGORY_ORDER = (
    ("movie", "电影", "电影", "movie.nfo"),
    ("series", "剧集", "电视剧", "tvshow.nfo"),
    ("short_drama", "短剧", "短剧", "tvshow.nfo"),
    ("anime", "动漫", "动漫", "tvshow.nfo"),
    ("documentary", "纪录片", "纪录片", "tvshow.nfo"),
)
_catalog_cache: tuple[float, str, list[dict], int] | None = None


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


def _catalog_stats(root: Path) -> tuple[list[dict], int]:
    global _catalog_cache
    now = time.monotonic()
    root_key = str(root.resolve())
    if _catalog_cache and _catalog_cache[1] == root_key and now - _catalog_cache[0] < 30:
        return _catalog_cache[2], _catalog_cache[3]
    categories, strm_count = _scan_catalog(root)
    _catalog_cache = (now, root_key, categories, strm_count)
    return categories, strm_count


@router.get("", response_model=DashboardResponse)
async def dashboard(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    lib = Path(settings.media_library_path)
    strm_root = lib / "STRM"
    categories, strm_count = _catalog_stats(strm_root)
    openlist = await OpenListClient(settings).ping()
    emby = await EmbyClient(settings).test_connection()
    mount = Path(settings.webdav_mount_path)
    mount_ok = mount.exists() and any(mount.iterdir()) if mount.exists() else False
    return DashboardResponse(
        category_count=sum(1 for category in categories if category["count"] > 0),
        categories=categories,
        strm_count=strm_count,
        openlist={"ok": openlist.ok, "message": openlist.message},
        emby={
            "ok": emby.ok,
            "message": emby.message,
            "server_name": emby.server_name,
            "version": emby.version,
        },
        webdav_mount={"path": str(mount), "exists": mount.exists(), "has_content": mount_ok},
        media_library={"path": str(lib), "exists": lib.exists(), "strm_count": strm_count},
    )
