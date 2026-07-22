"""Real Quark adapter skeleton.

MVP status: interface complete, real HTTP integration not enabled by default.

Why not fully implemented:
- Official Quark Open API is not publicly documented for third-party transfer.
- Community reverse-engineered endpoints change frequently and raise ToS/legal risk.
- Prefer pluggable external service (QUARK_API_BASE) when you operate a licensed
  transfer microservice yourself.

Set QUARK_ADAPTER_MODE=real and QUARK_API_BASE=http://your-transfer-svc to use
an external HTTP transfer service with a stable contract. Without that, use mock.
"""

from __future__ import annotations

from typing import Any

import httpx

from adapters.quark.base import (
    AccountInfo,
    PersonalFile,
    PlaybackURL,
    QuarkTransferAdapter,
    ShareFile,
    Source,
    StorageInfo,
    TransferResult,
    TransferStatus,
)
from internal.common.logging import get_logger
from internal.config.settings import Settings, get_settings

logger = get_logger(__name__)


class RealQuarkAdapter(QuarkTransferAdapter):
    """HTTP client against an external Quark transfer microservice.

    Expected external API (versioned under /v1):
      GET  /v1/account
      GET  /v1/storage
      POST /v1/share/check
      POST /v1/transfer
      GET  /v1/transfer/{id}
      GET  /v1/files/{id}
      GET  /v1/files/{id}/play
      DELETE /v1/files/{id}
    """

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.base = (self.settings.quark_api_base or "").rstrip("/")
        self.cookie = self.settings.quark_cookie  # never log
        if not self.base:
            logger.warning(
                "RealQuarkAdapter initialized without QUARK_API_BASE; "
                "operations will raise until configured"
            )

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.cookie:
            headers["X-Quark-Cookie"] = self.cookie
        return headers

    def _client(self) -> httpx.AsyncClient:
        if not self.base:
            raise RuntimeError(
                "RealQuarkAdapter disabled: set QUARK_API_BASE to a transfer service. "
                "Default MVP mode is mock."
            )
        return httpx.AsyncClient(
            base_url=self.base,
            headers=self._headers(),
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    async def test_account(self, ctx: Any = None) -> None:
        async with self._client() as client:
            r = await client.get("/v1/account")
            r.raise_for_status()

    async def get_account_info(self, ctx: Any = None) -> AccountInfo:
        async with self._client() as client:
            r = await client.get("/v1/account")
            r.raise_for_status()
            data = r.json()
        return AccountInfo(
            nickname=data.get("nickname", "quark"),
            member_type=data.get("member_type", "unknown"),
            mode="real",
            raw={"provider": "external-http"},
        )

    async def get_storage_info(self, ctx: Any = None) -> StorageInfo:
        async with self._client() as client:
            r = await client.get("/v1/storage")
            r.raise_for_status()
            data = r.json()
        return StorageInfo(
            total_bytes=int(data.get("total_bytes", 0)),
            used_bytes=int(data.get("used_bytes", 0)),
            free_bytes=int(data.get("free_bytes", 0)),
        )

    async def check_share_file(self, ctx: Any, source: Source) -> ShareFile:
        payload = {
            "share_url": source.share_url,
            "share_id": source.share_id,
            "share_file_id": source.share_file_id,
            "share_password": source.share_password,
        }
        async with self._client() as client:
            r = await client.post("/v1/share/check", json=payload)
            r.raise_for_status()
            data = r.json()
        return ShareFile(
            file_id=data.get("file_id", source.share_file_id or ""),
            name=data.get("name", source.filename or ""),
            size=data.get("size"),
            available=bool(data.get("available", True)),
            message=data.get("message", ""),
        )

    async def find_personal_copy(self, ctx: Any, fingerprint: str) -> PersonalFile | None:
        async with self._client() as client:
            r = await client.get("/v1/files/find", params={"fingerprint": fingerprint})
            if r.status_code == 404:
                return None
            r.raise_for_status()
            data = r.json()
        if not data:
            return None
        return PersonalFile(
            file_id=data["file_id"],
            name=data.get("name", ""),
            path=data.get("path", ""),
            parent_id=data.get("parent_id"),
            size=data.get("size"),
            exists=True,
        )

    async def transfer(
        self, ctx: Any, source: Source, target_folder: str
    ) -> TransferResult:
        payload = {
            "share_url": source.share_url,
            "share_id": source.share_id,
            "share_file_id": source.share_file_id,
            "share_password": source.share_password,
            "target_folder": target_folder,
            "filename": source.filename,
            "media_file_id": source.media_file_id,
        }
        async with self._client() as client:
            r = await client.post("/v1/transfer", json=payload)
            r.raise_for_status()
            data = r.json()
        return TransferResult(
            transfer_id=data["transfer_id"],
            status=data.get("status", "pending"),
            target_file_id=data.get("target_file_id"),
            target_path=data.get("target_path"),
            message=data.get("message", ""),
        )

    async def get_transfer_status(self, ctx: Any, transfer_id: str) -> TransferStatus:
        async with self._client() as client:
            r = await client.get(f"/v1/transfer/{transfer_id}")
            r.raise_for_status()
            data = r.json()
        return TransferStatus(
            transfer_id=transfer_id,
            status=data.get("status", "unknown"),
            progress=float(data.get("progress", 0)),
            target_file_id=data.get("target_file_id"),
            target_path=data.get("target_path"),
            error_message=data.get("error_message"),
        )

    async def get_personal_file(self, ctx: Any, file_id: str) -> PersonalFile:
        async with self._client() as client:
            r = await client.get(f"/v1/files/{file_id}")
            if r.status_code == 404:
                return PersonalFile(file_id=file_id, name="", path="", exists=False)
            r.raise_for_status()
            data = r.json()
        return PersonalFile(
            file_id=file_id,
            name=data.get("name", ""),
            path=data.get("path", ""),
            parent_id=data.get("parent_id"),
            size=data.get("size"),
            exists=bool(data.get("exists", True)),
        )

    async def get_playback_url(self, ctx: Any, file_id: str) -> PlaybackURL:
        async with self._client() as client:
            r = await client.get(f"/v1/files/{file_id}/play")
            r.raise_for_status()
            data = r.json()
        return PlaybackURL(
            url=data["url"],
            expires_in=int(data.get("expires_in", 300)),
            content_type=data.get("content_type", "video/mp4"),
            headers=data.get("headers") or {},
        )

    async def delete_personal_file(self, ctx: Any, file_id: str) -> None:
        async with self._client() as client:
            r = await client.delete(f"/v1/files/{file_id}")
            if r.status_code not in (200, 204, 404):
                r.raise_for_status()
