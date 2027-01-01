"""OpenList (AList fork) API client for health and configuration helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings

logger = get_logger(__name__)


@dataclass
class OpenListStatus:
    ok: bool
    message: str = ""
    version: str | None = None


class OpenListClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    async def ping(self) -> OpenListStatus:
        url = self.settings.openlist_url.rstrip("/")
        if not url:
            return OpenListStatus(ok=False, message="未配置 OpenList 地址")
        try:
            async with httpx.AsyncClient(timeout=3.5) as client:
                # Public ping endpoints vary; try a few
                for path in ("/ping", "/api/public/settings", "/"):
                    try:
                        r = await client.get(f"{url}{path}")
                        if not (200 <= r.status_code < 400):
                            continue
                        if path == "/api/public/settings":
                            try:
                                body = r.json()
                            except ValueError:
                                continue
                            if isinstance(body, dict) and body.get("code") not in (None, 200):
                                continue
                        return OpenListStatus(ok=True, message=f"reachable ({path})")
                    except Exception:  # noqa: BLE001
                        continue
            return OpenListStatus(ok=False, message="unreachable")
        except Exception as exc:  # noqa: BLE001
            return OpenListStatus(ok=False, message=str(exc))

    async def login(self) -> str | None:
        """Return admin token if login succeeds. Token is not logged."""
        url = self.settings.openlist_url.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    f"{url}/api/auth/login",
                    json={
                        "username": self.settings.openlist_username,
                        "password": self.settings.openlist_password,
                    },
                )
                if r.status_code >= 400:
                    return None
                data = r.json()
                token = (data.get("data") or {}).get("token")
                return token
        except Exception:  # noqa: BLE001
            logger.exception("OpenList login failed")
            return None

    async def list_storages(self) -> list[dict[str, Any]]:
        token = await self.login()
        if not token:
            return []
        url = self.settings.openlist_url.rstrip("/")
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(
                f"{url}/api/admin/storage/list",
                headers={"Authorization": token},
            )
            if r.status_code >= 400:
                return []
            data = r.json()
            return (data.get("data") or {}).get("content") or []
