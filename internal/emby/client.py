"""Jellyfin client using its Emby-compatible API."""

from __future__ import annotations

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

    async def sync_region_paths(self) -> dict[str, Any]:
        """Use region folders as paths while keeping one virtual library per type."""
        if not self.enabled:
            return {"ok": False, "ready": False, "message": "Jellyfin not configured"}
        local_roots = {
            "电影": "电影",
            "剧集": "电视剧",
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
            logger.exception("Jellyfin region path synchronization failed")
            return {"ok": False, "ready": False, "message": str(exc)}

    async def order_featured_libraries(self) -> dict[str, Any]:
        """Put the two Douban views first once Jellyfin has assigned their IDs."""
        if not self.enabled:
            return {"ok": False, "ready": False, "message": "Jellyfin not configured"}
        url = self.settings.emby_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=20.0, transport=self.transport
            ) as client:
                libraries_response = await client.get(
                    f"{url}/Library/VirtualFolders", headers=self._headers()
                )
                libraries_response.raise_for_status()
                libraries = libraries_response.json()
                by_name = {str(row.get("Name")): row for row in libraries}
                featured = [
                    by_name.get("豆瓣热门剧集", {}).get("ItemId"),
                    by_name.get("豆瓣热门电影", {}).get("ItemId"),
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
                    existing = [
                        str(row.get("Id"))
                        for row in (views_response.json().get("Items") or [])
                        if row.get("Id") and row.get("Id") not in featured
                    ]
                    desired = [str(item_id) for item_id in featured] + existing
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
            logger.exception("Jellyfin featured library ordering failed")
            return {"ok": False, "ready": False, "message": str(exc)}

    async def refresh_library(self, library_id: str | None = None) -> dict[str, Any]:
        """Refresh the library unless Jellyfin is already scanning it."""
        if not self.enabled:
            return {"ok": False, "message": "Jellyfin not configured"}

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
                    logger.info("Jellyfin refresh skipped: library scan already running")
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
                logger.info("Jellyfin refresh status=%s library_id=%s", r.status_code, library_id or "all")
                return {"ok": ok, "status_code": r.status_code, "message": "refresh triggered"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Jellyfin refresh failed")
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

    async def audit_metadata(
        self, failures: FailureRegistry | None = None
    ) -> dict[str, Any]:
        """Track TMDB-backed items that Jellyfin still exposes as raw ID folders."""
        if not self.enabled:
            return {"ok": False, "checked": 0, "failed": 0, "message": "Jellyfin not configured"}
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
                            reasons.append("Jellyfin 未识别 TMDB ID")
                        if raw_folder_name:
                            reasons.append("Jellyfin 仍显示 TMDB 标识目录名")
                        failures.record(
                            "emby_metadata",
                            stable_key,
                            title,
                            "；".join(reasons) or "Jellyfin 元数据不完整",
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
            logger.exception("Jellyfin metadata audit failed")
            return {"ok": False, "checked": checked, "failed": failed, "message": str(exc)}
