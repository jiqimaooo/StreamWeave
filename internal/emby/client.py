"""Emby media-server client."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any

import httpx

from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings
from internal.failures.registry import FailureRegistry

logger = get_logger(__name__)
REGION_FOLDERS = {
    "中国", "美国", "日本", "韩国", "英国", "法国", "德国", "印度",
    "泰国", "加拿大", "澳大利亚", "西班牙", "意大利", "俄罗斯", "其他",
}
NOTIFY_COALESCE_THRESHOLD = 120
NOTIFY_BATCH_SIZE = 80
SERIES_REFRESH_MAX_ITEMS = 40
LIBRARY_ORDER = (
    "豆瓣热门电影",
    "豆瓣热门剧集",
    "豆瓣热门综艺",
    "电影",
    "电视剧",
    "综艺",
    "动漫",
    "纪录片",
    "短剧",
)
# (library_name, collection_type, strm_subdir, always_create)
DEFAULT_EMBY_LIBRARIES: tuple[tuple[str, str, str, bool], ...] = (
    ("豆瓣热门电影", "movies", "豆瓣热门电影", True),
    ("豆瓣热门剧集", "tvshows", "豆瓣热门剧集", True),
    ("豆瓣热门综艺", "tvshows", "豆瓣热门综艺", True),
    ("电影", "movies", "电影", True),
    ("电视剧", "tvshows", "电视剧", True),
    ("综艺", "tvshows", "综艺", True),
    ("动漫", "tvshows", "动漫", True),
    ("纪录片", "tvshows", "纪录片", False),
)
FEATURED_CHART_SEGMENTS = (
    "/STRM/豆瓣电影Top250/",
    "/STRM/豆瓣热门电影/",
    "/STRM/豆瓣热门剧集/",
    "/STRM/豆瓣热门综艺/",
)
COLLECTION_BATCH_SIZE = 50
COLLECTIONS_VIEW_NAMES = ("合集", "Collections")
WISH_OWNER_TAG_PREFIX = "sw_wish_owner:"


def normalize_emby_user_id(user_id: str | None) -> str:
    return str(user_id or "").strip().lower()


def wish_owner_tag(emby_user_id: str) -> str:
    uid = normalize_emby_user_id(emby_user_id)
    if not uid:
        return ""
    return f"{WISH_OWNER_TAG_PREFIX}{uid}"


def extract_item_tags(row: dict[str, Any] | None) -> list[str]:
    """Extract normalized tag names from an Emby item payload (Tags and TagItems)."""
    if not isinstance(row, dict):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in row.get("Tags") or []:
        text = str(raw or "").strip()
        lowered = text.lower()
        if text and lowered not in seen:
            seen.add(lowered)
            result.append(text)
    for item in row.get("TagItems") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("Name") or "").strip()
        lowered = text.lower()
        if text and lowered not in seen:
            seen.add(lowered)
            result.append(text)
    return result


def _is_collections_view(row: dict[str, Any]) -> bool:
    collection_type = str(row.get("CollectionType") or "").strip().lower()
    if collection_type == "boxsets":
        return True
    return str(row.get("Name") or "").strip() in COLLECTIONS_VIEW_NAMES


def is_featured_chart_path(path: str | None) -> bool:
    """Return True when an Emby item path lives under a mirrored Douban chart root."""
    if not path:
        return False
    normalized = str(path).replace("\\", "/")
    return any(segment in normalized for segment in FEATURED_CHART_SEGMENTS)


@dataclass
class EmbyStatus:
    ok: bool
    server_name: str | None = None
    version: str | None = None
    message: str = ""
    libraries: list[dict[str, Any]] | None = None


class EmbyClient:
    def __init__(self, settings: Settings | None = None, transport=None):
        self.settings = settings or get_settings()
        self.transport = transport
        self._last_refresh_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.settings.emby_url and self.settings.emby_api_key)

    def _headers(self) -> dict[str, str]:
        return {
            "X-Emby-Token": self.settings.emby_api_key,
            "Accept": "application/json",
        }

    async def test_connection(self) -> EmbyStatus:
        if not self.settings.emby_url:
            return EmbyStatus(ok=False, message="EMBY_URL not configured")
        if not self.settings.emby_api_key:
            return EmbyStatus(ok=False, message="EMBY_API_KEY not configured")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(
                    f"{self.settings.emby_url.rstrip('/')}/System/Info",
                    headers=self._headers(),
                )
                if r.status_code >= 400:
                    return EmbyStatus(ok=False, message=f"HTTP {r.status_code}")
                data = r.json()
                return EmbyStatus(
                    ok=True,
                    server_name=data.get("ServerName"),
                    version=data.get("Version"),
                    message="connected",
                )
        except Exception as exc:  # noqa: BLE001
            return EmbyStatus(ok=False, message=str(exc))

    async def get_libraries(self) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as client:
            r = await client.get(
                f"{self.settings.emby_url.rstrip('/')}/Library/VirtualFolders",
                headers=self._headers(),
            )
            r.raise_for_status()
            return r.json()

    @staticmethod
    def _relative_strm_path(path: str | None) -> str:
        value = str(path or "").replace("\\", "/")
        if "/STRM/" in value:
            return "STRM/" + value.split("/STRM/", 1)[1]
        return value.lstrip("/")

    def _paths_match(self, emby_path: str | None, logical_path: str) -> bool:
        expected_rel = self._relative_strm_path(logical_path)
        actual_rel = self._relative_strm_path(emby_path)
        if actual_rel == expected_rel:
            return True
        root = self.settings.media_library_path.resolve()
        expected = (root / expected_rel).resolve()
        actual = (root / actual_rel).resolve()
        return expected.is_relative_to(root) and actual.is_relative_to(root) and expected == actual

    async def _find_emby_items_by_path(
        self,
        client: httpx.AsyncClient,
        logical_path: str,
        title: str,
        *,
        fields: str,
        include_types: str = "Movie,Episode",
    ) -> list[dict[str, Any]]:
        url = self.settings.emby_url.rstrip("/")
        response = await client.get(
            f"{url}/Items",
            headers=self._headers(),
            params={
                "Recursive": "true",
                "IncludeItemTypes": include_types,
                "SearchTerm": title,
                "Fields": fields,
                "Limit": 200,
            },
        )
        response.raise_for_status()
        matches = [
            row
            for row in (response.json().get("Items") or [])
            if self._paths_match(row.get("Path"), logical_path)
        ]
        if matches or "Episode" not in include_types:
            return matches

        # Emby's Episode SearchTerm matches episode names (e.g. "Episode 1"),
        # not the parent series title. Resolve the Series first, then list its episodes.
        series_resp = await client.get(
            f"{url}/Items",
            headers=self._headers(),
            params={
                "Recursive": "true",
                "IncludeItemTypes": "Series",
                "SearchTerm": title,
                "Fields": "Path",
                "Limit": 50,
            },
        )
        series_resp.raise_for_status()
        for series in series_resp.json().get("Items") or []:
            series_id = series.get("Id")
            if not series_id:
                continue
            ep_resp = await client.get(
                f"{url}/Items",
                headers=self._headers(),
                params={
                    "ParentId": str(series_id),
                    "Recursive": "true",
                    "IncludeItemTypes": "Episode",
                    "Fields": fields,
                    "Limit": 2000,
                },
            )
            ep_resp.raise_for_status()
            for row in ep_resp.json().get("Items") or []:
                if self._paths_match(row.get("Path"), logical_path):
                    matches.append(row)
            if matches:
                break
        return matches

    async def get_media_info(
        self,
        logical_path: str | None,
        title: str,
    ) -> dict[str, Any] | None:
        """Return Emby's already persisted media fields without forcing a probe."""
        if not self.enabled or not logical_path:
            return None
        async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
            matches = await self._find_emby_items_by_path(
                client,
                logical_path,
                title,
                fields="Path,MediaStreams,MediaSources,RunTimeTicks",
            )
            return matches[0] if matches else None

    async def list_sessions(self) -> list[dict[str, Any]]:
        """Return active Emby client sessions (including NowPlayingItem)."""
        if not self.enabled:
            return []
        async with httpx.AsyncClient(timeout=8.0, transport=self.transport) as client:
            response = await client.get(
                f"{self.settings.emby_url.rstrip('/')}/Sessions",
                headers=self._headers(),
            )
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, list) else []

    async def list_activity_log(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent Emby ActivityLog entries (catches brief playback.start events)."""
        if not self.enabled:
            return []
        async with httpx.AsyncClient(timeout=8.0, transport=self.transport) as client:
            response = await client.get(
                f"{self.settings.emby_url.rstrip('/')}/System/ActivityLog/Entries",
                headers=self._headers(),
                params={"Limit": max(1, min(limit, 50))},
            )
            response.raise_for_status()
            data = response.json()
            items = data.get("Items") if isinstance(data, dict) else None
            return items if isinstance(items, list) else []

    async def has_active_playback(self, logical_paths: set[str] | None = None) -> bool:
        """Match known catalog paths; unknown session paths conservatively block work."""
        if not self.enabled:
            return False
        async with httpx.AsyncClient(timeout=10.0, transport=self.transport) as client:
            response = await client.get(
                f"{self.settings.emby_url.rstrip('/')}/Sessions",
                headers=self._headers(),
            )
            response.raise_for_status()
            playing = [session["NowPlayingItem"] for session in response.json() if session.get("NowPlayingItem")]
            if logical_paths is None:
                return bool(playing)

            def relative(path):
                value = str(path or "").replace("\\", "/")
                if "/STRM/" in value:
                    return "STRM/" + value.split("/STRM/", 1)[1]
                return value.lstrip("/")

            root = self.settings.media_library_path.resolve()

            def canonical(path):
                value = relative(path)
                local = (root / value).resolve()
                # Hot-list aliases and ordinary library entries can point to
                # the same stable STRM file. Compare their resolved ownership.
                return str(local) if local.is_relative_to(root) else value

            expected = {canonical(path) for path in logical_paths}
            for item in playing:
                path = item.get("Path")
                if not path and item.get("Id"):
                    details = await client.get(
                        f"{self.settings.emby_url.rstrip('/')}/Items",
                        headers=self._headers(),
                        params={"Ids": item["Id"], "Fields": "Path", "Limit": 1},
                    )
                    details.raise_for_status()
                    rows = details.json().get("Items") or []
                    path = rows[0].get("Path") if rows else None
                if not path or canonical(path) in expected:
                    return True
            return False

    async def sync_region_paths(self) -> dict[str, Any]:
        """Use region folders as paths while keeping one virtual library per type."""
        if not self.enabled:
            return {"ok": False, "ready": False, "message": "Emby not configured"}
        local_roots = {
            "电影": "电影",
            "电视剧": "电视剧",
            "综艺": "综艺",
            "动漫": "动漫",
            "纪录片": "纪录片",
        }
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=30.0, transport=self.transport
            ) as client:
                tasks = await client.get(
                    f"{url}/ScheduledTasks", headers=self._headers()
                )
                tasks.raise_for_status()
                if any(
                    str(task.get("State") or "").lower() == "running"
                    and task.get("Key") == "RefreshLibrary"
                    for task in tasks.json()
                ):
                    return {
                        "ok": True,
                        "ready": False,
                        "message": "library scan is running",
                    }
                libraries = await self.get_libraries()
                added = 0
                removed = 0
                for library in libraries:
                    name = str(library.get("Name") or "")
                    root_name = local_roots.get(name)
                    if not root_name:
                        continue
                    local_root = Path(self.settings.media_library_path) / "STRM" / root_name
                    regions = sorted(
                        child.name
                        for child in local_root.iterdir()
                        if child.name in REGION_FOLDERS
                        and child.is_dir()
                        and any(child.rglob("*.strm"))
                    ) if local_root.is_dir() else []
                    if not regions:
                        continue
                    locations = [str(value) for value in (library.get("Locations") or [])]
                    marker = f"/STRM/{root_name}"
                    base_location = next(
                        (location.split(marker, 1)[0] + marker for location in locations if marker in location),
                        None,
                    )
                    if not base_location:
                        continue
                    desired = {f"{base_location}/{region}" for region in regions}
                    for location in sorted(desired - set(locations)):
                        response = await client.post(
                            f"{url}/Library/VirtualFolders/Paths",
                            headers=self._headers(),
                            params={"refreshLibrary": "false"},
                            json={"Name": name, "Path": location},
                        )
                        response.raise_for_status()
                        added += 1
                    for location in sorted(set(locations) - desired):
                        response = await client.delete(
                            f"{url}/Library/VirtualFolders/Paths",
                            headers=self._headers(),
                            params={
                                "name": name,
                                "path": location,
                                "refreshLibrary": "false",
                            },
                        )
                        response.raise_for_status()
                        removed += 1
                return {
                    "ok": True,
                    "ready": True,
                    "added": added,
                    "removed": removed,
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby region path synchronization failed")
            return {"ok": False, "ready": False, "message": str(exc)}

    async def sync_anime_library_path(self) -> dict[str, Any]:
        """Ensure one TV library named 动漫 points only at <mount_root>/STRM/动漫."""
        if not self.enabled:
            return {"ok": False, "ready": False, "message": "Emby not configured"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                tasks = await client.get(
                    f"{url}/ScheduledTasks", headers=self._headers()
                )
                tasks.raise_for_status()
                if any(
                    str(task.get("State") or "").lower() == "running"
                    and task.get("Key") == "RefreshLibrary"
                    for task in tasks.json()
                ):
                    return {
                        "ok": True,
                        "ready": False,
                        "message": "library scan is running",
                    }
                libraries = await self.get_libraries()
                mount_root = "/media"
                for lib in libraries:
                    for loc in lib.get("Locations") or []:
                        norm = str(loc).replace("\\", "/").rstrip("/")
                        if "/STRM/" in norm:
                            mount_root = norm.split("/STRM/", 1)[0] or "/media"
                            break
                        if norm.endswith("/STRM"):
                            mount_root = norm[: -len("/STRM")] or "/media"
                            break
                    if mount_root != "/media":
                        break
                desired = f"{mount_root.rstrip('/')}/STRM/动漫"
                anime_libraries = [row for row in libraries if row.get("Name") == "动漫"]
                if not anime_libraries:
                    response = await client.post(
                        f"{url}/Library/VirtualFolders",
                        headers=self._headers(),
                        params={
                            "name": "动漫",
                            "collectionType": "tvshows",
                            "paths": desired,
                            "refreshLibrary": "false",
                        },
                    )
                    response.raise_for_status()
                    return {"ok": True, "ready": True, "created": True, "path": desired}
                if len(anime_libraries) > 1:
                    return {
                        "ok": False,
                        "ready": False,
                        "message": "检测到多个同名动漫媒体库，未自动删除",
                        "duplicates": len(anime_libraries),
                    }
                locations = {
                    str(path) for path in (anime_libraries[0].get("Locations") or [])
                }
                added = 0
                removed = 0
                if desired not in locations:
                    response = await client.post(
                        f"{url}/Library/VirtualFolders/Paths",
                        headers=self._headers(),
                        params={"refreshLibrary": "false"},
                        json={"Name": "动漫", "Path": desired},
                    )
                    response.raise_for_status()
                    added = 1
                for path in sorted(locations - {desired}):
                    response = await client.delete(
                        f"{url}/Library/VirtualFolders/Paths",
                        headers=self._headers(),
                        params={
                            "name": "动漫",
                            "path": path,
                            "refreshLibrary": "false",
                        },
                    )
                    response.raise_for_status()
                    removed += 1
                return {
                    "ok": True,
                    "ready": True,
                    "added": added,
                    "removed": removed,
                    "path": desired,
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby anime library path synchronization failed")
            return {"ok": False, "ready": False, "message": str(exc)}

    async def sync_variety_library_paths(self) -> dict[str, Any]:
        """Ensure TV libraries named 综艺 and 豆瓣热门综艺 point at their STRM roots."""
        if not self.enabled:
            return {"ok": False, "ready": False, "message": "Emby not configured"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                tasks = await client.get(
                    f"{url}/ScheduledTasks", headers=self._headers()
                )
                tasks.raise_for_status()
                if any(
                    str(task.get("State") or "").lower() == "running"
                    and task.get("Key") == "RefreshLibrary"
                    for task in tasks.json()
                ):
                    return {
                        "ok": True,
                        "ready": False,
                        "message": "library scan is running",
                    }
                libraries = await self.get_libraries()
                mount_root = "/media"
                for lib in libraries:
                    for loc in lib.get("Locations") or []:
                        norm = str(loc).replace("\\", "/").rstrip("/")
                        if "/STRM/" in norm:
                            mount_root = norm.split("/STRM/", 1)[0] or "/media"
                            break
                        if norm.endswith("/STRM"):
                            mount_root = norm[: -len("/STRM")] or "/media"
                            break
                    if mount_root != "/media":
                        break
                created: list[str] = []
                added = 0
                removed = 0
                targets = (
                    ("综艺", f"{mount_root.rstrip('/')}/STRM/综艺"),
                    ("豆瓣热门综艺", f"{mount_root.rstrip('/')}/STRM/豆瓣热门综艺"),
                )
                for lib_name, desired in targets:
                    matches = [row for row in libraries if row.get("Name") == lib_name]
                    if not matches:
                        response = await client.post(
                            f"{url}/Library/VirtualFolders",
                            headers=self._headers(),
                            params={
                                "name": lib_name,
                                "collectionType": "tvshows",
                                "paths": desired,
                                "refreshLibrary": "false",
                            },
                        )
                        response.raise_for_status()
                        created.append(lib_name)
                        continue
                    if len(matches) > 1:
                        return {
                            "ok": False,
                            "ready": False,
                            "message": f"检测到多个同名{lib_name}媒体库，未自动删除",
                            "duplicates": len(matches),
                        }
                    locations = {
                        str(path) for path in (matches[0].get("Locations") or [])
                    }
                    if desired not in locations:
                        response = await client.post(
                            f"{url}/Library/VirtualFolders/Paths",
                            headers=self._headers(),
                            params={"refreshLibrary": "false"},
                            json={"Name": lib_name, "Path": desired},
                        )
                        response.raise_for_status()
                        added += 1
                    for path in sorted(locations - {desired}):
                        response = await client.delete(
                            f"{url}/Library/VirtualFolders/Paths",
                            headers=self._headers(),
                            params={
                                "name": lib_name,
                                "path": path,
                                "refreshLibrary": "false",
                            },
                        )
                        response.raise_for_status()
                        removed += 1
                return {
                    "ok": True,
                    "ready": True,
                    "created": created,
                    "added": added,
                    "removed": removed,
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby variety library path synchronization failed")
            return {"ok": False, "ready": False, "message": str(exc)}

    async def ensure_default_libraries(
        self,
        *,
        mount_root: str | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Idempotently create missing standard StreamWeave Emby virtual folders.

        Never deletes or overwrites user-created libraries. After creating any
        missing folders, aligns region subpaths (if STRM files already exist),
        excludes mirrored featured libraries from global search, and orders
        views for all active users.
        """
        if not self.enabled:
            return {
                "ok": False,
                "ready": False,
                "created": [],
                "existing": [],
                "refreshed": False,
                "errors": ["Emby not configured"],
                "message": "Emby not configured",
            }
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                libraries = await self.get_libraries()
                resolved_mount = str(mount_root or "").strip().rstrip("/")
                if not resolved_mount:
                    resolved_mount = "/media"
                    for lib in libraries:
                        for loc in lib.get("Locations") or []:
                            norm = str(loc).replace("\\", "/").rstrip("/")
                            if "/STRM/" in norm:
                                resolved_mount = norm.split("/STRM/", 1)[0] or "/media"
                                break
                            if norm.endswith("/STRM"):
                                resolved_mount = norm[: -len("/STRM")] or "/media"
                                break
                        if resolved_mount != "/media":
                            break

                existing_names = {str(row.get("Name") or "").strip() for row in libraries}
                local_strm_root = Path(self.settings.media_library_path) / "STRM"
                created: list[str] = []
                skipped_existing: list[str] = []

                for lib_name, collection_type, subdir, always_create in DEFAULT_EMBY_LIBRARIES:
                    if lib_name in existing_names:
                        skipped_existing.append(lib_name)
                        continue
                    local_dir = local_strm_root / subdir
                    if not always_create:
                        if not (local_dir.is_dir() and any(local_dir.rglob("*.strm"))):
                            continue
                    local_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        local_dir.chmod(0o755)
                    except OSError:
                        pass
                    target_path = f"{resolved_mount}/STRM/{subdir}"
                    resp = await client.post(
                        f"{url}/Library/VirtualFolders",
                        headers=self._headers(),
                        params={
                            "name": lib_name,
                            "collectionType": collection_type,
                            "paths": target_path,
                            "refreshLibrary": "false",
                        },
                        json={
                            "LibraryOptions": {
                                "EnablePhotos": True,
                                "EnableRealtimeMonitor": False,
                                "SaveLocalMetadata": False,
                                "PreferredMetadataLanguage": "zh-CN",
                                "MetadataCountryCode": "CN",
                            }
                        },
                    )
                    if resp.status_code == 400:
                        return {
                            "ok": False,
                            "ready": False,
                            "created": created,
                            "existing": skipped_existing,
                            "refreshed": False,
                            "errors": [
                                f"Emby 端未找到目录 {target_path}（HTTP 400），请确认 Emby 容器已正确挂载 StreamWeave 媒体库目录"
                            ],
                            "message": f"Emby 端未找到目录 {target_path}",
                        }
                    resp.raise_for_status()
                    created.append(lib_name)

            region_res = await self.sync_region_paths()
            visibility_res = await self.exclude_featured_libraries_from_search()
            order_res = await self.order_featured_libraries()
            refresh_res: dict[str, Any] | None = None
            if refresh:
                refresh_res = await self.refresh_library()
            return {
                "ok": True,
                "ready": True,
                "mount_root": resolved_mount,
                "created": created,
                "existing": skipped_existing,
                "refreshed": bool(refresh_res and refresh_res.get("ok")),
                "errors": [],
                "region_sync": region_res,
                "visibility": visibility_res,
                "order": order_res,
                **({"refresh": refresh_res} if refresh_res is not None else {}),
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby default libraries setup failed")
            return {
                "ok": False,
                "ready": False,
                "created": [],
                "existing": [],
                "refreshed": False,
                "errors": [str(exc)],
                "message": str(exc),
            }

    async def order_featured_libraries(self) -> dict[str, Any]:
        """Keep Emby libraries in the product-defined order for every user."""
        if not self.enabled:
            return {"ok": False, "ready": False, "message": "Emby not configured"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=20.0, transport=self.transport
            ) as client:
                tasks_response = await client.get(
                    f"{url}/ScheduledTasks", headers=self._headers()
                )
                tasks_response.raise_for_status()
                if any(
                    str(task.get("State") or "").lower() == "running"
                    and task.get("Key") == "RefreshLibrary"
                    for task in tasks_response.json()
                ):
                    return {
                        "ok": True,
                        "ready": False,
                        "message": "library scan is running",
                    }
                libraries_response = await client.get(
                    f"{url}/Library/VirtualFolders", headers=self._headers()
                )
                libraries_response.raise_for_status()
                libraries = libraries_response.json()
                by_name = {str(row.get("Name")): row for row in libraries}
                featured = [
                    by_name.get("豆瓣热门电影", {}).get("ItemId"),
                    by_name.get("豆瓣热门剧集", {}).get("ItemId"),
                ]
                if not all(featured):
                    return {
                        "ok": True,
                        "ready": False,
                        "message": "featured libraries are waiting for the current scan",
                    }

                users_response = await client.get(
                    f"{url}/Users", headers=self._headers()
                )
                users_response.raise_for_status()
                updated = 0
                for user in users_response.json():
                    if (user.get("Policy") or {}).get("IsDisabled"):
                        continue
                    user_id = str(user.get("Id") or "")
                    if not user_id:
                        continue
                    detail_response = await client.get(
                        f"{url}/Users/{user_id}", headers=self._headers()
                    )
                    views_response = await client.get(
                        f"{url}/Users/{user_id}/Views", headers=self._headers()
                    )
                    detail_response.raise_for_status()
                    views_response.raise_for_status()
                    configuration = detail_response.json().get("Configuration") or {}
                    views_items = views_response.json().get("Items") or []
                    boxset_ids = [
                        str(row.get("Id"))
                        for row in views_items
                        if row.get("Id") and _is_collections_view(row)
                    ]
                    if not boxset_ids:
                        boxset_ids = [
                            str(row.get("ItemId"))
                            for row in libraries
                            if row.get("ItemId") and _is_collections_view(row)
                        ]
                    preferred_raw = [
                        *boxset_ids,
                        *(
                            str(by_name[name]["ItemId"])
                            for name in LIBRARY_ORDER
                            if by_name.get(name, {}).get("ItemId")
                        ),
                    ]
                    preferred = list(dict.fromkeys(preferred_raw))
                    existing = [
                        str(row.get("Id"))
                        for row in views_items
                        if row.get("Id") and str(row.get("Id")) not in preferred
                    ]
                    desired = preferred + existing
                    if configuration.get("OrderedViews") == desired:
                        continue
                    configuration["OrderedViews"] = desired
                    update_response = await client.post(
                        f"{url}/Users/{user_id}/Configuration",
                        headers=self._headers(),
                        json=configuration,
                    )
                    update_response.raise_for_status()
                    updated += 1
                return {"ok": True, "ready": True, "updated_users": updated}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby featured library ordering failed")
            return {"ok": False, "ready": False, "message": str(exc)}

    async def ensure_collections_view_first(self) -> dict[str, Any]:
        """Place the Emby Collections ('boxsets') view first for every active user."""
        if not self.enabled:
            return {"ok": False, "updated_users": 0, "message": "Emby 未配置"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=20.0, transport=self.transport
            ) as client:
                users_response = await client.get(
                    f"{url}/Users", headers=self._headers()
                )
                users_response.raise_for_status()
                updated = 0
                for user in users_response.json() or []:
                    if not isinstance(user, dict):
                        continue
                    policy = user.get("Policy") or {}
                    if policy.get("IsDisabled"):
                        continue
                    user_id = str(user.get("Id") or "").strip()
                    if not user_id:
                        continue
                    views_response = await client.get(
                        f"{url}/Users/{user_id}/Views", headers=self._headers()
                    )
                    views_response.raise_for_status()
                    views_items = views_response.json().get("Items") or []
                    boxset_ids = [
                        str(row.get("Id"))
                        for row in views_items
                        if row.get("Id") and _is_collections_view(row)
                    ]
                    if not boxset_ids:
                        continue
                    detail_response = await client.get(
                        f"{url}/Users/{user_id}", headers=self._headers()
                    )
                    detail_response.raise_for_status()
                    configuration = detail_response.json().get("Configuration") or {}
                    current_ordered = [
                        str(v) for v in (configuration.get("OrderedViews") or []) if v
                    ]
                    view_ids = [str(row.get("Id")) for row in views_items if row.get("Id")]
                    base_order = list(dict.fromkeys(current_ordered + view_ids))
                    desired = list(
                        dict.fromkeys(
                            boxset_ids
                            + [vid for vid in base_order if vid not in boxset_ids]
                        )
                    )
                    if current_ordered == desired:
                        continue
                    configuration["OrderedViews"] = desired
                    update_response = await client.post(
                        f"{url}/Users/{user_id}/Configuration",
                        headers=self._headers(),
                        json=configuration,
                    )
                    update_response.raise_for_status()
                    updated += 1
                return {"ok": True, "updated_users": updated}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby collections view ordering skipped: %s", exc)
            return {"ok": False, "updated_users": 0, "message": str(exc)}

    async def exclude_featured_libraries_from_search(self) -> dict[str, Any]:
        """Keep featured views visible without duplicating items in global search."""
        if not self.enabled:
            return {"ok": False, "updated": 0, "message": "Emby not configured"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=30.0, transport=self.transport
            ) as client:
                libraries = await self.get_libraries()
                updated = 0
                for library in libraries:
                    if library.get("Name") not in {
                        "豆瓣热门电影",
                        "豆瓣热门剧集",
                        "豆瓣热门综艺",
                        "豆瓣电影Top250",
                    }:
                        continue
                    options = dict(library.get("LibraryOptions") or {})
                    guid = str(library.get("Guid") or "")
                    if options.get("ExcludeFromSearch") or not guid:
                        continue
                    options["ExcludeFromSearch"] = True
                    response = await client.post(
                        f"{url}/Library/VirtualFolders/LibraryOptions",
                        headers=self._headers(),
                        json={"Id": guid, "LibraryOptions": options},
                    )
                    response.raise_for_status()
                    updated += 1
                return {
                    "ok": True,
                    "updated": updated,
                    "message": "featured search visibility synchronized",
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby featured search visibility update failed")
            return {"ok": False, "updated": 0, "message": str(exc)}

    async def refresh_library(self, library_id: str | None = None) -> dict[str, Any]:
        """Refresh the library unless Emby is already scanning it."""
        if not self.enabled:
            return {"ok": False, "message": "Emby not configured"}

        now = time.time()
        debounce = self.settings.emby_refresh_debounce_seconds
        if now - self._last_refresh_at < debounce:
            return {
                "ok": True,
                "message": "debounced",
                "skipped": True,
            }
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                tasks = await client.get(
                    f"{url}/ScheduledTasks",
                    headers=self._headers(),
                )
                tasks.raise_for_status()
                scan_running = any(
                    str(task.get("State") or "").lower() == "running"
                    and (
                        task.get("Key") == "RefreshLibrary"
                        or task.get("Name") in {"Scan Media Library", "扫描媒体库"}
                    )
                    for task in tasks.json()
                )
                if scan_running:
                    logger.info("Emby refresh skipped: library scan already running")
                    return {
                        "ok": True,
                        "message": "library scan already running",
                        "skipped": True,
                        "reason": "scan_running",
                    }

                self._last_refresh_at = now
                if library_id:
                    # Item refresh
                    r = await client.post(
                        f"{url}/Items/{library_id}/Refresh",
                        headers=self._headers(),
                        params={
                            "Recursive": "true",
                            "MetadataRefreshMode": "Default",
                            "ImageRefreshMode": "Default",
                            "ReplaceAllMetadata": "false",
                            "ReplaceAllImages": "false",
                        },
                    )
                else:
                    r = await client.post(
                        f"{url}/Library/Refresh",
                        headers=self._headers(),
                    )
                ok = r.status_code < 400
                logger.info("Emby refresh status=%s library_id=%s", r.status_code, library_id or "all")
                return {"ok": ok, "status_code": r.status_code, "message": "refresh triggered"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby refresh failed")
            return {"ok": False, "message": str(exc)}

    async def refresh_all_configured(self) -> dict[str, Any]:
        ids = [
            self.settings.emby_movie_library_id,
            self.settings.emby_tv_library_id,
            self.settings.emby_anime_library_id,
        ]
        ids = [i for i in ids if i]
        if not ids:
            return await self.refresh_library(None)
        results = []
        # one global refresh is enough if specific IDs unknown
        results.append(await self.refresh_library(None))
        return {"ok": all(r.get("ok") for r in results), "results": results}

    async def _is_library_scan_running(self, client: httpx.AsyncClient, url: str) -> bool:
        try:
            tasks = await client.get(
                f"{url}/ScheduledTasks",
                headers=self._headers(),
            )
            tasks.raise_for_status()
            return any(
                str(task.get("State") or "").lower() == "running"
                and (
                    task.get("Key") == "RefreshLibrary"
                    or task.get("Name") in {"Scan Media Library", "扫描媒体库"}
                )
                for task in tasks.json()
            )
        except Exception:  # noqa: BLE001
            return False

    async def notify_media_updated(self, paths: list[str]) -> dict[str, Any]:
        """Notify Emby about changed media folders without a full scan."""
        if not self.enabled:
            return {"ok": False, "message": "Emby not configured"}

        relative_paths = {
            Path(path)
            for path in paths
            if path and not Path(path).is_absolute() and ".." not in Path(path).parts
        }
        if not relative_paths:
            return {"ok": True, "updated": 0, "message": "no changed paths"}

        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=15.0),
                transport=self.transport,
            ) as client:
                roots_response = await client.get(
                    f"{url}/Library/PhysicalPaths",
                    headers=self._headers(),
                )
                roots_response.raise_for_status()
                physical_roots = [Path(str(path)) for path in roots_response.json()]

                mapped: set[str] = set()
                matched_roots: set[str] = set()
                for relative in relative_paths:
                    matches: list[tuple[int, Path, Path]] = []
                    for root in physical_roots:
                        try:
                            marker_index = root.parts.index("STRM")
                        except ValueError:
                            continue
                        suffix = root.parts[marker_index:]
                        if relative.parts[: len(suffix)] != suffix:
                            continue
                        matches.append(
                            (len(suffix), root, root.joinpath(*relative.parts[len(suffix) :]))
                        )
                    if matches:
                        _, best_root, best_path = max(matches, key=lambda value: value[0])
                        mapped.add(str(best_path))
                        matched_roots.add(str(best_root))

                if not mapped:
                    return {
                        "ok": False,
                        "updated": 0,
                        "message": "changed paths do not match Emby libraries",
                    }

                coalesced = False
                if len(mapped) > NOTIFY_COALESCE_THRESHOLD:
                    logger.info(
                        "Coalescing %s changed Emby paths into %s library roots",
                        len(mapped),
                        len(matched_roots),
                    )
                    target_paths = sorted(matched_roots)
                    coalesced = True
                else:
                    target_paths = sorted(mapped)

                updated_count = 0
                for start in range(0, len(target_paths), NOTIFY_BATCH_SIZE):
                    batch = target_paths[start : start + NOTIFY_BATCH_SIZE]
                    payload = {
                        "Updates": [
                            {"Path": path, "UpdateType": "Modified"}
                            for path in batch
                        ]
                    }
                    last_exc: Exception | None = None
                    for attempt in range(2):
                        try:
                            response = await client.post(
                                f"{url}/Library/Media/Updated",
                                headers=self._headers(),
                                json=payload,
                            )
                            if response.status_code >= 500 and attempt == 0:
                                await asyncio.sleep(1.5)
                                continue
                            response.raise_for_status()
                            updated_count += len(batch)
                            last_exc = None
                            break
                        except httpx.TimeoutException as exc:
                            last_exc = exc
                            if attempt == 0:
                                await asyncio.sleep(1.5)
                                continue
                        except Exception as exc:  # noqa: BLE001
                            last_exc = exc
                            break
                    if last_exc is not None:
                        if isinstance(last_exc, httpx.TimeoutException) and await self._is_library_scan_running(client, url):
                            logger.warning(
                                "Emby incremental update timed out while library scan is already running (sent=%s/%s)",
                                updated_count,
                                len(target_paths),
                            )
                            return {
                                "ok": True,
                                "updated": updated_count,
                                "skipped": True,
                                "reason": "scan_running",
                                "message": "library scan already running; incremental notification deferred",
                            }
                        raise last_exc

                series_refresh = None
                if not coalesced:
                    series_refresh = await self._refresh_changed_series(client, mapped)
                logger.info(
                    "Emby incremental update paths=%s coalesced=%s",
                    updated_count,
                    coalesced,
                )
                result: dict[str, Any] = {
                    "ok": True,
                    "updated": updated_count,
                    "message": "incremental update notified",
                }
                if coalesced:
                    result["coalesced"] = True
                if series_refresh is not None:
                    result["series_refreshed"] = series_refresh
                return result
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby incremental update failed")
            return {"ok": False, "updated": 0, "message": str(exc)}

    async def refresh_stream_info(self, logical_path: str, title: str) -> dict[str, Any]:
        """Invalidate stale STRM stream metadata and trigger Emby's own probe."""
        if not self.enabled:
            return {"ok": True, "updated": 0}
        root = self.settings.media_library_path.resolve()
        expected = (root / logical_path).resolve()
        if not expected.is_relative_to(root):
            return {"ok": False, "message": "media path is outside library"}
        try:
            async with httpx.AsyncClient(
                timeout=60,
                follow_redirects=True,
                transport=self.transport,
            ) as client:
                url = self.settings.emby_url.rstrip("/")
                entries = await self._find_emby_items_by_path(
                    client,
                    logical_path,
                    title,
                    fields="Path",
                )
                if not entries:
                    return {"ok": False, "message": "Emby item not indexed yet"}
                for item in entries:
                    response = await client.post(url + "/Items/" + item["Id"] + "/Refresh", headers=self._headers(), params={
                        "Recursive": "false", "MetadataRefreshMode": "FullRefresh", "ImageRefreshMode": "ValidationOnly",
                        "ReplaceAllMetadata": "false", "ReplaceAllImages": "false",
                    })
                    response.raise_for_status()
                # Refresh requests are asynchronous. Briefly poll for MediaStreams
                # invalidation, then proceed to probe the STRM even if Emby already
                # re-populated or kept metadata cached.
                for _ in range(5):
                    response = await client.get(url + "/Items", headers=self._headers(), params={
                        "Ids": ",".join(item["Id"] for item in entries), "Fields": "MediaStreams",
                    })
                    response.raise_for_status()
                    if all(not item.get("MediaStreams") for item in response.json().get("Items", [])):
                        break
                    await asyncio.sleep(0.5)
                for item in entries:
                    async with client.stream("GET", url + "/videos/" + item["Id"] + "/stream.strm",
                                             headers={**self._headers(), "Range": "bytes=0-4095"}, params={"static": "true"}) as response:
                        response.raise_for_status()
                        received = 0
                        async for chunk in response.aiter_bytes():
                            received += len(chunk)
                            if received >= 1024:
                                break
                        if received < 1024:
                            return {"ok": False, "message": "Emby probe returned insufficient video data"}
                return {"ok": True, "updated": len(entries)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": "Emby stream refresh failed: " + type(exc).__name__}

    async def _refresh_changed_series(
        self,
        client: httpx.AsyncClient,
        mapped_paths: set[str],
    ) -> int | None:
        """Reload local episode NFO and stills only for changed series folders."""
        series_paths = {
            path.rstrip("/")
            for path in mapped_paths
            if re.search(r"/STRM/(?:电视剧|综艺|动漫|纪录片)/", path)
        }
        if not series_paths:
            return None
        if len(series_paths) > SERIES_REFRESH_MAX_ITEMS:
            logger.info(
                "Skipping per-series Emby refresh for %s changed series (limit=%s); relying on incremental scan",
                len(series_paths),
                SERIES_REFRESH_MAX_ITEMS,
            )
            return None
        try:
            response = await client.get(
                f"{self.settings.emby_url.rstrip('/')}/Items",
                headers=self._headers(),
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Series",
                    "Fields": "Path",
                    "Limit": 50000,
                },
            )
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby series listing skipped after incremental update: %s", exc)
            return 0
        series_ids = {
            str(item.get("Id") or "")
            for item in (response.json().get("Items") or [])
            if item.get("Id")
            and (series_dir := str(item.get("Path") or "").rstrip("/"))
            and any(
                candidate == series_dir or candidate.startswith(series_dir + "/")
                for candidate in series_paths
            )
        }
        refreshed = 0
        for item_id in series_ids:
            try:
                refresh = await client.post(
                    f"{self.settings.emby_url.rstrip('/')}/Items/{item_id}/Refresh",
                    headers=self._headers(),
                    params={
                        "Recursive": "true",
                        "MetadataRefreshMode": "Default",
                        "ImageRefreshMode": "FullRefresh",
                        "ReplaceAllMetadata": "false",
                        "ReplaceAllImages": "false",
                    },
                )
                refresh.raise_for_status()
                refreshed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("Emby per-series refresh skipped id=%s: %s", item_id, exc)
        return refreshed

    async def refresh_missing_local_metadata(
        self, *, concurrency: int = 6
    ) -> dict[str, Any]:
        """Refresh only Emby items whose already-local NFO/artwork is not loaded."""
        if not self.enabled:
            return {"ok": False, "updated": 0, "message": "Emby not configured"}

        url = self.settings.emby_url.rstrip("/")
        local_root = Path(self.settings.media_library_path).expanduser().resolve()
        try:
            async with httpx.AsyncClient(
                timeout=30.0,
                transport=self.transport,
                limits=httpx.Limits(
                    max_connections=max(2, concurrency * 2),
                    max_keepalive_connections=max(1, concurrency),
                ),
            ) as client:
                items: list[dict[str, Any]] = []
                start_index = 0
                page_limit = 2000
                while True:
                    response = await client.get(
                        f"{url}/Items",
                        headers=self._headers(),
                        params={
                            "Recursive": "true",
                            "IncludeItemTypes": "Movie,Series",
                            "Fields": "Overview,Path,ImageTags",
                            "StartIndex": start_index,
                            "Limit": page_limit,
                        },
                    )
                    response.raise_for_status()
                    payload = response.json()
                    batch = payload.get("Items") or []
                    items.extend(batch)
                    total_count = payload.get("TotalRecordCount")
                    if not batch or len(batch) < page_limit:
                        break
                    start_index += len(batch)
                    if isinstance(total_count, int) and start_index >= total_count:
                        break

                def collect_candidates() -> list[str]:
                    found: list[str] = []
                    for item in items:
                        path = Path(str(item.get("Path") or ""))
                        try:
                            marker_index = path.parts.index("STRM")
                        except ValueError:
                            continue
                        local_media = local_root.joinpath(*path.parts[marker_index:])
                        item_type = str(item.get("Type") or "")
                        if item_type == "Series":
                            folder = local_media if local_media.is_dir() or not local_media.suffix else local_media.parent
                        else:
                            folder = local_media.parent
                        has_local_poster = any(
                            (folder / f"poster{extension}").is_file()
                            for extension in (".jpg", ".jpeg", ".png", ".webp")
                        )
                        nfo_name = (
                            "movie.nfo"
                            if item_type == "Movie"
                            else "tvshow.nfo"
                        )
                        nfo_path = folder / nfo_name
                        has_local_plot = False
                        if nfo_path.is_file():
                            try:
                                has_local_plot = "<plot>" in nfo_path.read_text(
                                    encoding="utf-8"
                                )
                            except (OSError, UnicodeError):
                                pass
                        missing_primary = not (
                            (item.get("ImageTags") or {}).get("Primary")
                        )
                        missing_overview = not str(item.get("Overview") or "").strip()
                        if (
                            (missing_primary and has_local_poster)
                            or (missing_overview and has_local_plot)
                        ):
                            item_id = str(item.get("Id") or "")
                            if item_id:
                                found.append(item_id)
                    return found

                candidates = await asyncio.to_thread(collect_candidates)

                semaphore = asyncio.Semaphore(max(1, concurrency))
                updated = 0
                failed = 0

                async def refresh(item_id: str) -> None:
                    nonlocal updated, failed
                    try:
                        async with semaphore:
                            result = await client.post(
                                f"{url}/Items/{item_id}/Refresh",
                                headers=self._headers(),
                                params={
                                    "Recursive": "false",
                                    "MetadataRefreshMode": "Default",
                                    "ImageRefreshMode": "Default",
                                    "ReplaceAllMetadata": "false",
                                    "ReplaceAllImages": "false",
                                },
                            )
                        result.raise_for_status()
                        updated += 1
                    except Exception:  # noqa: BLE001
                        failed += 1

                await asyncio.gather(*(refresh(item_id) for item_id in candidates))
                logger.info(
                    "Emby local metadata refresh candidates=%s updated=%s failed=%s",
                    len(candidates),
                    updated,
                    failed,
                )
                return {
                    "ok": failed == 0,
                    "candidates": len(candidates),
                    "updated": updated,
                    "failed": failed,
                    "message": "local metadata refresh completed",
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby local metadata refresh failed")
            return {"ok": False, "updated": 0, "message": str(exc)}

    async def audit_metadata(
        self, failures: FailureRegistry | None = None
    ) -> dict[str, Any]:
        """Track TMDB-backed items that Emby still exposes as raw ID folders."""
        if not self.enabled:
            return {"ok": False, "checked": 0, "failed": 0, "message": "Emby not configured"}
        failures = failures or FailureRegistry(self.settings)
        checked = 0
        failed = 0
        start = 0
        page_size = 500
        url = f"{self.settings.emby_url.rstrip('/')}/Items"
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                while True:
                    response = await client.get(
                        url,
                        headers=self._headers(),
                        params={
                            "Recursive": "true",
                            "IncludeItemTypes": "Movie,Series",
                            "Fields": "ProviderIds,Path",
                            "StartIndex": start,
                            "Limit": page_size,
                        },
                    )
                    response.raise_for_status()
                    payload = response.json()
                    rows = payload.get("Items") or []
                    for row in rows:
                        path = str(row.get("Path") or "")
                        match = re.search(r"/\{tmdb-(\d+)\}(?:/|$)", path, re.I)
                        if not match:
                            continue
                        checked += 1
                        tmdb_id = match.group(1)
                        media_type = str(row.get("Type") or "media").lower()
                        stable_key = f"emby:{media_type}:{tmdb_id}"
                        provider_ids = row.get("ProviderIds") or {}
                        provider_tmdb = str(
                            provider_ids.get("Tmdb")
                            or provider_ids.get("TMDB")
                            or provider_ids.get("tmdb")
                            or ""
                        )
                        name = str(row.get("Name") or "")
                        raw_folder_name = bool(
                            re.fullmatch(r"\{tmdb-\d+\}", name.strip(), re.I)
                        )
                        if provider_tmdb == tmdb_id and not raw_folder_name:
                            failures.resolve("emby_metadata", stable_key)
                            continue
                        failed += 1
                        parts = [part for part in path.split("/") if part]
                        title = parts[-2] if len(parts) >= 2 else name or f"TMDB {tmdb_id}"
                        reasons = []
                        if provider_tmdb != tmdb_id:
                            reasons.append("Emby 未识别 TMDB ID")
                        if raw_folder_name:
                            reasons.append("Emby 仍显示 TMDB 标识目录名")
                        failures.record(
                            "emby_metadata",
                            stable_key,
                            title,
                            "；".join(reasons) or "Emby 元数据不完整",
                            detail={
                                "emby_item_id": row.get("Id"),
                                "tmdb_id": tmdb_id,
                                "path": path,
                            },
                        )
                    start += len(rows)
                    total = int(payload.get("TotalRecordCount") or start)
                    if not rows or start >= total:
                        break
            return {"ok": True, "checked": checked, "failed": failed}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby metadata audit failed")
            return {"ok": False, "checked": checked, "failed": failed, "message": str(exc)}

    async def list_users(self) -> list[dict[str, Any]]:
        """Return Emby users for configuration selection and collection lookups."""
        if not self.enabled:
            return []
        url = self.settings.emby_url.rstrip("/")
        async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as client:
            response = await client.get(f"{url}/Users", headers=self._headers())
            response.raise_for_status()
            rows = response.json()
        users: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            uid = str(row.get("Id") or "").strip()
            if not uid:
                continue
            policy = row.get("Policy") or {}
            users.append(
                {
                    "id": uid,
                    "name": str(row.get("Name") or uid),
                    "is_admin": bool(policy.get("IsAdministrator")),
                    "disabled": bool(policy.get("IsDisabled")),
                }
            )
        return users

    async def resolve_target_user(
        self, preferred_user_id: str = ""
    ) -> dict[str, Any] | None:
        """Select the configured Emby user, or fall back to the first enabled admin."""
        users = await self.list_users()
        if not users:
            return None
        preferred = str(preferred_user_id or "").strip()
        if preferred and preferred != "__all__":
            for user in users:
                if user["id"] == preferred:
                    return user
            return None
        for user in users:
            if not user["disabled"] and user["is_admin"]:
                return user
        for user in users:
            if not user["disabled"]:
                return user
        return users[0]

    async def build_primary_item_index(
        self, *, user_id: str | None = None
    ) -> dict[str, dict]:
        """Index primary-library Movie/Series items in Emby, skipping mirrored charts."""
        empty = {"by_streamweave": {}, "by_tmdb": {}, "total_indexed": 0}
        if not self.enabled:
            return empty
        url = self.settings.emby_url.rstrip("/")
        endpoint = f"{url}/Users/{user_id}/Items" if user_id else f"{url}/Items"
        by_sw: dict[str, tuple[int, str]] = {}
        by_tmdb: dict[tuple[str, str], tuple[int, str]] = {}
        start = 0
        page_size = 2000
        total_indexed = 0
        async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
            while True:
                response = await client.get(
                    endpoint,
                    headers=self._headers(),
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": "Movie,Series",
                        "Fields": "ProviderIds,Path",
                        "StartIndex": start,
                        "Limit": page_size,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                rows = payload.get("Items") or []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    item_id = str(row.get("Id") or "").strip()
                    if not item_id:
                        continue
                    item_type = str(row.get("Type") or "").strip().lower()
                    kind = "movie" if item_type == "movie" else ("tv" if item_type == "series" else "")
                    if not kind:
                        continue
                    path = str(row.get("Path") or "")
                    if is_featured_chart_path(path):
                        continue
                    priority = 0 if "/STRM/" in path.replace("\\", "/") else 1
                    total_indexed += 1
                    raw_pids = row.get("ProviderIds") or {}
                    pids = (
                        {str(k).strip().lower(): str(v).strip() for k, v in raw_pids.items() if v}
                        if isinstance(raw_pids, dict)
                        else {}
                    )
                    sw_id = pids.get("streamweave")
                    if sw_id:
                        prev = by_sw.get(sw_id)
                        if prev is None or priority < prev[0]:
                            by_sw[sw_id] = (priority, item_id)
                    tmdb_id = pids.get("tmdb")
                    if tmdb_id:
                        key = (kind, tmdb_id)
                        prev = by_tmdb.get(key)
                        if prev is None or priority < prev[0]:
                            by_tmdb[key] = (priority, item_id)
                start += len(rows)
                total = payload.get("TotalRecordCount")
                if not rows or len(rows) < page_size or (isinstance(total, int) and start >= total):
                    break
        return {
            "by_streamweave": {k: v[1] for k, v in by_sw.items()},
            "by_tmdb": {k: v[1] for k, v in by_tmdb.items()},
            "total_indexed": total_indexed,
        }

    async def _find_collection(
        self,
        client: httpx.AsyncClient,
        *,
        collection_id: str | None = None,
        owner_tag: str | None = None,
        name: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        url = self.settings.emby_url.rstrip("/")
        target_id = str(collection_id or "").strip()
        target_tag = str(owner_tag or "").strip().lower()
        target_name = str(name or "").strip()
        endpoints = (
            [f"{url}/Users/{user_id}/Items", f"{url}/Items"]
            if user_id
            else [f"{url}/Items"]
        )
        for idx, endpoint in enumerate(endpoints):
            response = await client.get(
                endpoint,
                headers=self._headers(),
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "BoxSet",
                    "Fields": "Path,ProviderIds,Tags,TagItems",
                    "Limit": 500,
                },
            )
            if idx > 0 and response.status_code >= 400:
                continue
            response.raise_for_status()
            rows = [
                row
                for row in (response.json().get("Items") or [])
                if isinstance(row, dict) and row.get("Id")
            ]
            if target_id:
                for row in rows:
                    if str(row.get("Id") or "").strip() == target_id:
                        return row
            if target_tag:
                for row in rows:
                    tags_ci = {tag.lower() for tag in extract_item_tags(row)}
                    if target_tag in tags_ci:
                        return row
            if target_name:
                for row in rows:
                    if str(row.get("Name") or "").strip() != target_name:
                        continue
                    if target_tag:
                        # Never hijack a BoxSet explicitly owned by another Emby user.
                        other_owner = any(
                            tag.lower().startswith(WISH_OWNER_TAG_PREFIX)
                            and tag.lower() != target_tag
                            for tag in extract_item_tags(row)
                        )
                        if other_owner:
                            continue
                    return row
        # Emby 4.9.x hides empty (ChildCount == 0) BoxSets from /Items?IncludeItemTypes=BoxSet listings.
        # Fall back to direct item lookup by collection_id so existing empty personal BoxSets are reused.
        if target_id and user_id:
            try:
                detail_resp = await client.get(
                    f"{url}/Users/{user_id}/Items/{target_id}",
                    headers=self._headers(),
                )
                if detail_resp.status_code == 200:
                    detail = detail_resp.json()
                    if (
                        isinstance(detail, dict)
                        and str(detail.get("Id") or "").strip() == target_id
                        and str(detail.get("Type") or "").strip().lower() == "boxset"
                    ):
                        return detail
            except Exception:  # noqa: BLE001
                pass
        return None

    async def _find_collection_by_name(
        self,
        client: httpx.AsyncClient,
        name: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        return await self._find_collection(client, name=name, user_id=user_id)

    async def ensure_item_tag(
        self,
        item_id: str,
        tag: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Ensure an Emby item carries a specific tag via Emby's Tags/Add endpoint."""
        cid = str(item_id or "").strip()
        cleaned_tag = str(tag or "").strip()
        if not self.enabled:
            return {"ok": False, "added": False, "message": "Emby 未配置"}
        if not cid or not cleaned_tag:
            return {"ok": False, "added": False, "message": "缺少条目 ID 或标签名称"}

        url = self.settings.emby_url.rstrip("/")

        async def _apply(http: httpx.AsyncClient) -> dict[str, Any]:
            try:
                info_resp = await http.get(
                    f"{url}/Items",
                    headers=self._headers(),
                    params={"Ids": cid, "Fields": "Tags,TagItems", "Limit": 1},
                )
                if info_resp.status_code == 200:
                    items = info_resp.json().get("Items") or []
                    if items and isinstance(items[0], dict):
                        existing_ci = {t.lower() for t in extract_item_tags(items[0])}
                        if cleaned_tag.lower() in existing_ci:
                            return {
                                "ok": True,
                                "added": False,
                                "item_id": cid,
                                "tag": cleaned_tag,
                            }
            except Exception:  # noqa: BLE001
                pass

            add_resp = await http.post(
                f"{url}/Items/{cid}/Tags/Add",
                headers=self._headers(),
                json={"Tags": [{"Name": cleaned_tag}]},
            )
            if add_resp.status_code >= 400:
                logger.warning(
                    "Emby tag add returned status=%s item_id=%s tag=%s",
                    add_resp.status_code,
                    cid,
                    cleaned_tag,
                )
                return {
                    "ok": False,
                    "added": False,
                    "item_id": cid,
                    "tag": cleaned_tag,
                    "status_code": add_resp.status_code,
                }
            return {"ok": True, "added": True, "item_id": cid, "tag": cleaned_tag}

        try:
            if client is not None:
                return await _apply(client)
            async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as http:
                return await _apply(http)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby ensure_item_tag failed item_id=%s tag=%s: %s", cid, cleaned_tag, exc)
            return {"ok": False, "added": False, "item_id": cid, "tag": cleaned_tag, "message": str(exc)}

    async def rename_collection(
        self,
        item_id: str,
        new_name: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Rename an existing Emby BoxSet while preserving its metadata fields."""
        cid = str(item_id or "").strip()
        target_name = str(new_name or "").strip()
        if not self.enabled:
            return {"ok": False, "renamed": False, "message": "Emby 未配置"}
        if not cid or not target_name:
            return {"ok": False, "renamed": False, "message": "缺少合集 ID 或新名称"}

        url = self.settings.emby_url.rstrip("/")
        try:
            uid = str(user_id or "").strip()
            if not uid:
                target_user = await self.resolve_target_user("")
                uid = str((target_user or {}).get("id") or "").strip()
            if not uid:
                return {"ok": False, "renamed": False, "message": "未找到可用 Emby 用户"}
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                detail_resp = await client.get(
                    f"{url}/Users/{uid}/Items/{cid}",
                    headers=self._headers(),
                )
                detail_resp.raise_for_status()
                dto = detail_resp.json()
                if not isinstance(dto, dict):
                    return {"ok": False, "renamed": False, "message": "Emby 返回无效合集详情"}
                if str(dto.get("Name") or "").strip() == target_name:
                    return {"ok": True, "renamed": False, "item_id": cid, "name": target_name}
                dto["Name"] = target_name
                dto["SortName"] = target_name
                dto["ForcedSortName"] = target_name
                update_resp = await client.post(
                    f"{url}/Items/{cid}",
                    headers=self._headers(),
                    json=dto,
                )
                update_resp.raise_for_status()
                return {"ok": True, "renamed": True, "item_id": cid, "name": target_name}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby rename_collection failed item_id=%s new_name=%s: %s", cid, target_name, exc)
            return {"ok": False, "renamed": False, "item_id": cid, "message": str(exc)}

    async def sync_wish_blocked_tags(
        self,
        owner_tags_by_user: dict[str, str],
    ) -> dict[str, Any]:
        """Keep non-admin Emby users' BlockedTags isolated from other users' Wish collections."""
        if not self.enabled:
            return {"ok": False, "updated_users": 0, "message": "Emby 未配置"}
        normalized_map = {
            normalize_emby_user_id(uid): str(tag).strip()
            for uid, tag in (owner_tags_by_user or {}).items()
            if normalize_emby_user_id(uid) and str(tag or "").strip()
        }
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                users_resp = await client.get(f"{url}/Users", headers=self._headers())
                users_resp.raise_for_status()
                updated = 0
                for user in users_resp.json() or []:
                    if not isinstance(user, dict):
                        continue
                    policy = dict(user.get("Policy") or {})
                    if policy.get("IsDisabled") or policy.get("IsAdministrator"):
                        continue
                    raw_uid = str(user.get("Id") or "").strip()
                    uid_norm = normalize_emby_user_id(raw_uid)
                    if not uid_norm:
                        continue
                    existing_blocked = [
                        str(t).strip()
                        for t in (policy.get("BlockedTags") or [])
                        if str(t or "").strip()
                    ]
                    custom_tags = [
                        t
                        for t in existing_blocked
                        if not t.lower().startswith(WISH_OWNER_TAG_PREFIX)
                    ]
                    other_wish_tags = sorted(
                        {
                            tag
                            for other_uid, tag in normalized_map.items()
                            if other_uid != uid_norm
                        }
                    )
                    desired = custom_tags + other_wish_tags
                    if existing_blocked == desired:
                        continue
                    policy["BlockedTags"] = desired
                    resp = await client.post(
                        f"{url}/Users/{raw_uid}/Policy",
                        headers=self._headers(),
                        json=policy,
                    )
                    resp.raise_for_status()
                    updated += 1
                return {"ok": True, "updated_users": updated}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby sync_wish_blocked_tags skipped: %s", exc)
            return {"ok": False, "updated_users": 0, "message": str(exc)}

    async def _list_collection_item_ids(
        self,
        client: httpx.AsyncClient,
        collection_id: str,
        *,
        user_id: str | None = None,
    ) -> set[str]:
        url = self.settings.emby_url.rstrip("/")
        endpoint = f"{url}/Users/{user_id}/Items" if user_id else f"{url}/Items"
        found: set[str] = set()
        start = 0
        page_size = 2000
        while True:
            response = await client.get(
                endpoint,
                headers=self._headers(),
                params={
                    "ParentId": collection_id,
                    "StartIndex": start,
                    "Limit": page_size,
                },
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("Items") or []
            for row in rows:
                item_id = str(row.get("Id") or "").strip()
                if item_id:
                    found.add(item_id)
            start += len(rows)
            total = payload.get("TotalRecordCount")
            if not rows or len(rows) < page_size or (isinstance(total, int) and start >= total):
                break
        return found

    async def sync_collection_items(
        self,
        *,
        collection_name: str,
        desired_item_ids: list[str],
        remove_candidate_ids: set[str],
        preferred_user_id: str = "",
        prune_unlisted: bool = False,
        collection_id: str | None = None,
        owner_tag: str | None = None,
        allow_empty: bool = False,
        bootstrap_item_id: str | None = None,
    ) -> dict[str, Any]:
        """Create/update a named Emby BoxSet collection by diffing managed item IDs."""
        if not self.enabled:
            return {"ok": False, "message": "Emby 未配置"}
        name = str(collection_name or "").strip() or "豆瓣想看"
        desired_unique = list(dict.fromkeys(str(i).strip() for i in desired_item_ids if str(i or "").strip()))
        desired_set = set(desired_unique)
        remove_candidates = {str(i).strip() for i in remove_candidate_ids if str(i or "").strip()}
        cleaned_owner_tag = str(owner_tag or "").strip() or None
        cleaned_collection_id = str(collection_id or "").strip() or None
        cleaned_bootstrap_id = str(bootstrap_item_id or "").strip() or None

        url = self.settings.emby_url.rstrip("/")
        try:
            target_user = await self.resolve_target_user(preferred_user_id)
            if preferred_user_id and preferred_user_id != "__all__" and target_user is None:
                return {"ok": False, "message": f"指定的 Emby 用户不存在：{preferred_user_id}"}
            user_id = target_user["id"] if target_user else None
            user_name = target_user["name"] if target_user else None

            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                existing = await self._find_collection(
                    client,
                    collection_id=cleaned_collection_id,
                    owner_tag=cleaned_owner_tag,
                    name=name,
                    user_id=user_id,
                )
                created = False
                added = 0
                removed = 0

                if existing is None:
                    if not desired_unique and not allow_empty:
                        return {
                            "ok": True,
                            "created": False,
                            "waiting_first_item": True,
                            "collection_id": None,
                            "collection_name": name,
                            "user_id": user_id,
                            "user_name": user_name,
                            "added": 0,
                            "removed": 0,
                            "total": 0,
                            "active_item_ids": [],
                            "message": "暂无已入库影片，待首部想看上架后自动创建 Emby 合集",
                        }
                    if desired_unique:
                        first_batch = desired_unique[:COLLECTION_BATCH_SIZE]
                        create_resp = await client.post(
                            f"{url}/Collections",
                            headers=self._headers(),
                            params={
                                "Name": name,
                                "Ids": ",".join(first_batch),
                                "IsLocked": "false",
                            },
                        )
                        if create_resp.status_code >= 500 and not cleaned_bootstrap_id:
                            logger.info(
                                "Emby deferred empty collection creation name=%s (HTTP %s; no libraries/items yet)",
                                name,
                                create_resp.status_code,
                            )
                            return {
                                "ok": False,
                                "skipped": True,
                                "message": "Emby 尚未建立媒体库或暂无可关联影片，暂缓创建空合集",
                            }
                        create_resp.raise_for_status()
                        created_payload = create_resp.json() if create_resp.content else {}
                        resolved_col_id = str(created_payload.get("Id") or "").strip()
                        if not resolved_col_id:
                            refetched = await self._find_collection(
                                client,
                                owner_tag=cleaned_owner_tag,
                                name=name,
                                user_id=user_id,
                            )
                            resolved_col_id = str((refetched or {}).get("Id") or "").strip()
                        if not resolved_col_id:
                            return {"ok": False, "message": "Emby 创建合集后未返回有效合集 ID"}
                        created = True
                        added += len(first_batch)
                        for offset in range(COLLECTION_BATCH_SIZE, len(desired_unique), COLLECTION_BATCH_SIZE):
                            batch = desired_unique[offset : offset + COLLECTION_BATCH_SIZE]
                            add_resp = await client.post(
                                f"{url}/Collections/{resolved_col_id}/Items",
                                headers=self._headers(),
                                params={"Ids": ",".join(batch)},
                            )
                            add_resp.raise_for_status()
                            added += len(batch)
                        current_after = set(desired_unique)
                    else:
                        # Empty BoxSet creation (Emby 4.9+ accepts POST /Collections without Ids;
                        # fall back to temporary bootstrap item unlink on older Emby builds).
                        create_resp = await client.post(
                            f"{url}/Collections",
                            headers=self._headers(),
                            params={"Name": name, "IsLocked": "false"},
                        )
                        used_bootstrap = False
                        if create_resp.status_code >= 400 and cleaned_bootstrap_id:
                            create_resp = await client.post(
                                f"{url}/Collections",
                                headers=self._headers(),
                                params={
                                    "Name": name,
                                    "Ids": cleaned_bootstrap_id,
                                    "IsLocked": "false",
                                },
                            )
                            used_bootstrap = True
                        if create_resp.status_code >= 500 and not cleaned_bootstrap_id:
                            logger.info(
                                "Emby deferred empty collection creation name=%s (HTTP %s; no libraries/items yet)",
                                name,
                                create_resp.status_code,
                            )
                            return {
                                "ok": False,
                                "skipped": True,
                                "message": "Emby 尚未建立媒体库或暂无可关联影片，暂缓创建空合集",
                            }
                        create_resp.raise_for_status()
                        created_payload = create_resp.json() if create_resp.content else {}
                        resolved_col_id = str(created_payload.get("Id") or "").strip()
                        if not resolved_col_id:
                            refetched = await self._find_collection(
                                client,
                                owner_tag=cleaned_owner_tag,
                                name=name,
                                user_id=user_id,
                            )
                            resolved_col_id = str((refetched or {}).get("Id") or "").strip()
                        if not resolved_col_id:
                            return {"ok": False, "message": "Emby 创建空合集后未返回有效合集 ID"}
                        if used_bootstrap and cleaned_bootstrap_id:
                            unlink_resp = await client.delete(
                                f"{url}/Collections/{resolved_col_id}/Items",
                                headers=self._headers(),
                                params={"Ids": cleaned_bootstrap_id},
                            )
                            if unlink_resp.status_code >= 400 and unlink_resp.status_code != 404:
                                unlink_resp.raise_for_status()
                        created = True
                        current_after = set()
                else:
                    resolved_col_id = str(existing["Id"])
                    current_ids = await self._list_collection_item_ids(
                        client, resolved_col_id, user_id=user_id
                    )
                    to_add = [item_id for item_id in desired_unique if item_id not in current_ids]
                    to_remove = (
                        sorted(current_ids - desired_set)
                        if prune_unlisted
                        else sorted((current_ids & remove_candidates) - desired_set)
                    )
                    for offset in range(0, len(to_add), COLLECTION_BATCH_SIZE):
                        batch = to_add[offset : offset + COLLECTION_BATCH_SIZE]
                        add_resp = await client.post(
                            f"{url}/Collections/{resolved_col_id}/Items",
                            headers=self._headers(),
                            params={"Ids": ",".join(batch)},
                        )
                        add_resp.raise_for_status()
                        added += len(batch)
                    for offset in range(0, len(to_remove), COLLECTION_BATCH_SIZE):
                        batch = to_remove[offset : offset + COLLECTION_BATCH_SIZE]
                        del_resp = await client.delete(
                            f"{url}/Collections/{resolved_col_id}/Items",
                            headers=self._headers(),
                            params={"Ids": ",".join(batch)},
                        )
                        del_resp.raise_for_status()
                        removed += len(batch)
                    current_after = (current_ids | set(to_add)) - set(to_remove)

                if cleaned_owner_tag and resolved_col_id:
                    await self.ensure_item_tag(resolved_col_id, cleaned_owner_tag, client=client)

                collections_view_visible: bool | None = None
                if user_id:
                    try:
                        views_resp = await client.get(
                            f"{url}/Users/{user_id}/Views",
                            headers=self._headers(),
                        )
                        views_resp.raise_for_status()
                        views = views_resp.json().get("Items") or []
                        collections_view_visible = any(
                            str(v.get("CollectionType") or "").lower() == "boxsets"
                            for v in views
                        )
                    except Exception:  # noqa: BLE001
                        collections_view_visible = None

                return {
                    "ok": True,
                    "created": created,
                    "waiting_first_item": False,
                    "collection_id": resolved_col_id,
                    "collection_name": name,
                    "owner_tag": cleaned_owner_tag,
                    "user_id": user_id,
                    "user_name": user_name,
                    "added": added,
                    "removed": removed,
                    "total": len(current_after),
                    "active_item_ids": sorted(current_after & desired_set),
                    "collections_view_visible": collections_view_visible,
                    "message": (
                        (
                            f"已创建合集「{name}」并加入 {added} 部影片"
                            if added > 0
                            else f"已创建空合集「{name}」"
                        )
                        if created
                        else f"合集「{name}」同步完成（新增 {added}，移出 {removed}，当前共 {len(current_after)} 部）"
                    ),
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby collection sync failed name=%s", name)
            return {
                "ok": False,
                "collection_name": name,
                "message": f"Emby 合集同步失败：{exc}",
            }

    async def refresh_native_collection_poster(
        self,
        *,
        collection_id: str,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Trigger Emby's native lazy collage poster generation without overwriting custom posters."""
        if not self.enabled:
            return {"ok": False, "refreshed": False, "message": "Emby 未配置"}
        col_id = str(collection_id or "").strip()
        if not col_id:
            return {"ok": False, "refreshed": False, "message": "缺少合集 ID"}

        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=20.0, transport=self.transport
            ) as client:
                info_resp = await client.get(
                    f"{url}/Items/{col_id}/Images",
                    headers=self._headers(),
                )
                primary_row: dict[str, Any] | None = None
                if info_resp.status_code == 200:
                    for row in info_resp.json() or []:
                        if str(row.get("ImageType") or "").lower() == "primary":
                            primary_row = row
                            break

                path = str((primary_row or {}).get("Path") or "").strip()
                filename = str((primary_row or {}).get("Filename") or "").strip()
                if not filename and path:
                    filename = path.rsplit("/", 1)[-1]

                is_missing = primary_row is None or not path
                is_virtual = path.lower().startswith("emby://")
                is_auto_poster = filename.lower().startswith("auto_poster_")

                # Respect user-uploaded custom posters (e.g. poster.jpg / folder.jpg).
                if not is_missing and not is_virtual and not is_auto_poster:
                    return {
                        "ok": True,
                        "refreshed": False,
                        "message": "保留用户自定义合集封面",
                    }

                if not force_refresh and is_auto_poster:
                    return {
                        "ok": True,
                        "refreshed": False,
                        "message": "Emby 原生合集封面已就绪",
                    }

                if is_auto_poster and force_refresh:
                    del_resp = await client.delete(
                        f"{url}/Items/{col_id}/Images/Primary",
                        headers=self._headers(),
                    )
                    if del_resp.status_code >= 400 and del_resp.status_code != 404:
                        del_resp.raise_for_status()

                if is_missing or force_refresh:
                    ref_resp = await client.post(
                        f"{url}/Items/{col_id}/Refresh",
                        headers=self._headers(),
                        params={
                            "MetadataRefreshMode": "Default",
                            "ImageRefreshMode": "FullRefresh",
                            "ReplaceAllImages": "true",
                            "ReplaceAllMetadata": "false",
                        },
                    )
                    ref_resp.raise_for_status()

                # Requesting Primary materializes Emby's lazy emby://playlistcollage onto disk.
                for attempt in range(4):
                    probe_resp = await client.get(
                        f"{url}/Items/{col_id}/Images/Primary",
                        headers=self._headers(),
                    )
                    if probe_resp.status_code == 200:
                        break
                    if attempt < 3:
                        await asyncio.sleep(0.8)
                return {
                    "ok": True,
                    "refreshed": True,
                    "message": "已触发 Emby 原生合集封面刷新",
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Emby native collection poster refresh skipped id=%s: %s",
                col_id,
                exc,
            )
            return {
                "ok": False,
                "refreshed": False,
                "message": f"Emby 原生合集封面刷新跳过：{exc}",
            }

    async def get_collections_view_id(self) -> str:
        """Return the ItemId of the top-level Emby Collections ('boxsets') library view."""
        if not self.enabled:
            return ""
        try:
            libraries = await self.get_libraries()
            return next(
                (
                    str(row.get("ItemId") or "").strip()
                    for row in libraries
                    if str(row.get("ItemId") or "").strip() and _is_collections_view(row)
                ),
                "",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to resolve Emby collections view id: %s", exc)
            return ""

    async def list_collections(
        self,
        *,
        preferred_user_id: str = "",
    ) -> list[dict[str, Any]]:
        """List existing Emby BoxSet collections."""
        if not self.enabled:
            return []
        url = self.settings.emby_url.rstrip("/")
        try:
            target_user = await self.resolve_target_user(preferred_user_id)
            user_id = target_user["id"] if target_user else None
            endpoints = (
                [f"{url}/Users/{user_id}/Items", f"{url}/Items"]
                if user_id
                else [f"{url}/Items"]
            )
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                for idx, endpoint in enumerate(endpoints):
                    response = await client.get(
                        endpoint,
                        headers=self._headers(),
                        params={
                            "Recursive": "true",
                            "IncludeItemTypes": "BoxSet",
                            "Fields": "Path,ProviderIds,Tags,TagItems",
                            "Limit": 500,
                        },
                    )
                    if idx > 0 and response.status_code >= 400:
                        continue
                    response.raise_for_status()
                    result: list[dict[str, Any]] = []
                    for row in response.json().get("Items") or []:
                        col_id = str(row.get("Id") or "").strip()
                        name = str(row.get("Name") or "").strip()
                        if col_id and name:
                            result.append(
                                {
                                    "id": col_id,
                                    "name": name,
                                    "tags": extract_item_tags(row),
                                }
                            )
                    return result
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to list Emby collections: %s", exc)
        return []

    async def delete_collection(
        self,
        *,
        collection_name: str,
        preferred_user_id: str = "",
    ) -> dict[str, Any]:
        """Safely remove a named Emby BoxSet without ever deleting underlying media items."""
        if not self.enabled:
            return {"ok": False, "deleted": False, "message": "Emby 未配置"}
        name = str(collection_name or "").strip()
        if not name:
            return {"ok": False, "deleted": False, "message": "缺少合集名称"}

        url = self.settings.emby_url.rstrip("/")
        try:
            target_user = await self.resolve_target_user(preferred_user_id)
            user_id = target_user["id"] if target_user else None
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                existing = await self._find_collection_by_name(client, name, user_id=user_id)
                if existing is None:
                    return {
                        "ok": True,
                        "deleted": False,
                        "not_found": True,
                        "collection_id": None,
                        "collection_name": name,
                        "cleared_items": 0,
                        "message": f"合集「{name}」不存在，无需移除",
                    }
                col_id = str(existing.get("Id") or "").strip()
                if not col_id:
                    return {"ok": False, "deleted": False, "message": f"合集「{name}」缺少有效 ID"}

                # Safety guard 1: verify the target item is strictly a BoxSet before deleting.
                verified_type = str(existing.get("Type") or "").strip()
                detail_endpoint = (
                    f"{url}/Users/{user_id}/Items/{col_id}"
                    if user_id
                    else f"{url}/Items"
                )
                detail_params = None if user_id else {"Ids": col_id}
                detail_resp = await client.get(
                    detail_endpoint,
                    headers=self._headers(),
                    params=detail_params,
                )
                if detail_resp.status_code == 200:
                    detail_payload = detail_resp.json()
                    if isinstance(detail_payload, dict) and isinstance(detail_payload.get("Items"), list):
                        first_row = (detail_payload.get("Items") or [{}])[0]
                        if isinstance(first_row, dict) and first_row.get("Type"):
                            verified_type = str(first_row.get("Type") or "").strip()
                    elif isinstance(detail_payload, dict) and detail_payload.get("Type"):
                        verified_type = str(detail_payload.get("Type") or "").strip()
                if verified_type and verified_type.lower() != "boxset":
                    return {
                        "ok": False,
                        "deleted": False,
                        "collection_id": col_id,
                        "collection_name": name,
                        "message": f"拒绝删除非合集条目（Type={verified_type}）",
                    }

                # Safety guard 2: unlink all member items first so primary library items stay untouched.
                member_ids = sorted(
                    await self._list_collection_item_ids(client, col_id, user_id=user_id)
                )
                for offset in range(0, len(member_ids), COLLECTION_BATCH_SIZE):
                    batch = member_ids[offset : offset + COLLECTION_BATCH_SIZE]
                    unlink_resp = await client.delete(
                        f"{url}/Collections/{col_id}/Items",
                        headers=self._headers(),
                        params={"Ids": ",".join(batch)},
                    )
                    if unlink_resp.status_code >= 400 and unlink_resp.status_code != 404:
                        unlink_resp.raise_for_status()

                # Delete the now-empty BoxSet shell itself.
                del_resp = await client.delete(
                    f"{url}/Items/{col_id}",
                    headers=self._headers(),
                )
                if del_resp.status_code >= 400 and del_resp.status_code != 404:
                    del_resp.raise_for_status()

                return {
                    "ok": True,
                    "deleted": True,
                    "collection_id": col_id,
                    "collection_name": name,
                    "cleared_items": len(member_ids),
                    "message": f"已安全移除合集「{name}」（保留全部主库原片）",
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Emby collection deletion failed name=%s", name)
            return {
                "ok": False,
                "deleted": False,
                "collection_name": name,
                "message": f"移除 Emby 合集失败：{exc}",
            }

    async def has_primary_image(self, item_id: str) -> bool:
        """Check whether an Emby item currently has a Primary image."""
        if not self.enabled or not str(item_id or "").strip():
            return False
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as client:
                resp = await client.get(
                    f"{url}/Items/{str(item_id).strip()}/Images",
                    headers=self._headers(),
                )
                if resp.status_code != 200:
                    return False
                payload = resp.json()
                images = payload if isinstance(payload, list) else []
                return any(
                    str(img.get("ImageType") or "").lower() == "primary"
                    for img in images
                    if isinstance(img, dict)
                )
        except Exception:  # noqa: BLE001
            return False

    async def get_item_primary_image_bytes(
        self,
        item_id: str,
        *,
        max_width: int = 480,
        quality: int = 90,
    ) -> bytes | None:
        """Download an Emby item's Primary poster image over the internal network."""
        cid = str(item_id or "").strip()
        if not self.enabled or not cid:
            return None
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as client:
                resp = await client.get(
                    f"{url}/Items/{cid}/Images/Primary",
                    headers=self._headers(),
                    params={"maxWidth": max(120, int(max_width)), "quality": max(60, min(100, int(quality)))},
                )
                if resp.status_code == 200 and resp.content:
                    return resp.content
        except Exception:  # noqa: BLE001
            logger.debug("Emby primary image download skipped item_id=%s", cid)
        return None

    async def upload_item_primary_image(
        self,
        item_id: str,
        image_bytes: bytes,
        *,
        content_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        """Upload a custom Primary poster to an Emby item (Base64 body per Emby API spec)."""
        cid = str(item_id or "").strip()
        if not self.enabled:
            return {"ok": False, "uploaded": False, "message": "Emby 未配置"}
        if not cid or not image_bytes:
            return {"ok": False, "uploaded": False, "message": "缺少条目 ID 或图片数据"}
        url = self.settings.emby_url.rstrip("/")
        encoded = base64.b64encode(image_bytes)
        headers = {**self._headers(), "Content-Type": content_type}
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self.transport) as client:
                resp = await client.post(
                    f"{url}/Items/{cid}/Images/Primary",
                    headers=headers,
                    content=encoded,
                )
                resp.raise_for_status()
            return {"ok": True, "uploaded": True, "item_id": cid}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby primary image upload failed item_id=%s: %s", cid, exc)
            return {"ok": False, "uploaded": False, "item_id": cid, "message": str(exc)}

    async def delete_item_primary_image(self, item_id: str) -> dict[str, Any]:
        """Delete a custom Primary image from an Emby item (404 treated as already absent)."""
        cid = str(item_id or "").strip()
        if not self.enabled:
            return {"ok": False, "deleted": False, "message": "Emby 未配置"}
        if not cid:
            return {"ok": False, "deleted": False, "message": "缺少条目 ID"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                resp = await client.delete(
                    f"{url}/Items/{cid}/Images/Primary",
                    headers=self._headers(),
                )
                if resp.status_code == 404:
                    return {"ok": True, "deleted": False, "item_id": cid}
                resp.raise_for_status()
            return {"ok": True, "deleted": True, "item_id": cid}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby primary image delete failed item_id=%s: %s", cid, exc)
            return {"ok": False, "deleted": False, "item_id": cid, "message": str(exc)}

    async def refresh_collections_view_poster(
        self,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Ensure the top-level Emby Collections ('boxsets') library view has a native collage poster."""
        if not self.enabled:
            return {"ok": False, "refreshed": False, "message": "Emby 未配置"}
        try:
            boxset_view_id = await self.get_collections_view_id()
            if not boxset_view_id:
                return {"ok": True, "refreshed": False, "message": "未找到 Emby 合集视图"}
            return await self.refresh_native_collection_poster(
                collection_id=boxset_view_id,
                force_refresh=force_refresh,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Emby collections view poster refresh skipped: %s", exc)
            return {"ok": False, "refreshed": False, "message": str(exc)}
