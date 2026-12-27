"""Emby media-server client."""

from __future__ import annotations

import asyncio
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
    "豆瓣电影Top250",
    "电影",
    "电视剧",
    "综艺",
    "动漫",
    "纪录片",
    "短剧",
)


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
                    by_name.get("豆瓣电影Top250", {}).get("ItemId"),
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
                    preferred = [
                        str(by_name[name]["ItemId"])
                        for name in LIBRARY_ORDER
                        if by_name.get(name, {}).get("ItemId")
                    ]
                    existing = [
                        str(row.get("Id"))
                        for row in (views_response.json().get("Items") or [])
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
            async with httpx.AsyncClient(timeout=60, transport=self.transport) as client:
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
                # Refresh requests are asynchronous. Wait until the old stream
                # information has been cleared before opening the STRM again.
                for _ in range(10):
                    response = await client.get(url + "/Items", headers=self._headers(), params={
                        "Ids": ",".join(item["Id"] for item in entries), "Fields": "MediaStreams",
                    })
                    response.raise_for_status()
                    if all(not item.get("MediaStreams") for item in response.json().get("Items", [])):
                        break
                    await asyncio.sleep(0.5)
                else:
                    return {"ok": False, "message": "Emby stream refresh still pending"}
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
            if str(item.get("Path") or "").rstrip("/") in series_paths
            and item.get("Id")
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
