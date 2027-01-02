"""Quark transfer adapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AccountInfo:
    nickname: str
    member_type: str = "unknown"
    mode: str = "mock"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class StorageInfo:
    total_bytes: int
    used_bytes: int
    free_bytes: int
    member_type: str | None = None


@dataclass
class Source:
    share_url: str | None = None
    share_id: str | None = None
    share_file_id: str | None = None
    share_parent_id: str | None = None
    share_password: str | None = None
    provider: str = "quark"
    media_file_id: str | None = None
    filename: str | None = None
    fingerprint: str | None = None


@dataclass
class ShareFile:
    file_id: str
    name: str
    size: int | None = None
    available: bool = True
    message: str = ""


@dataclass
class PersonalFile:
    file_id: str
    name: str
    path: str
    parent_id: str | None = None
    size: int | None = None
    exists: bool = True


@dataclass
class TransferResult:
    transfer_id: str
    status: str  # pending | running | success | failed
    target_file_id: str | None = None
    target_path: str | None = None
    message: str = ""


@dataclass
class TransferStatus:
    transfer_id: str
    status: str
    progress: float = 0.0
    target_file_id: str | None = None
    target_path: str | None = None
    error_message: str | None = None


@dataclass
class PlaybackURL:
    url: str
    expires_in: int = 300
    content_type: str = "video/mp4"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MediaValidation:
    """Result of a bounded media-container probe.

    ``unknown`` is intentionally different from ``invalid``: a transient
    network/API failure must not make a good source disappear, while a
    confirmed wrong container must never be exposed to a player.
    """

    status: str  # valid | invalid | unknown
    message: str = ""
    prefix_bytes: int = 0


class QuarkTransferAdapter(ABC):
    @abstractmethod
    async def test_account(self, ctx: Any = None) -> None: ...

    @abstractmethod
    async def get_account_info(self, ctx: Any = None) -> AccountInfo: ...

    @abstractmethod
    async def get_storage_info(self, ctx: Any = None) -> StorageInfo: ...

    @abstractmethod
    async def check_share_file(self, ctx: Any, source: Source) -> ShareFile: ...

    @abstractmethod
    async def find_personal_copy(self, ctx: Any, fingerprint: str) -> PersonalFile | None: ...

    @abstractmethod
    async def transfer(
        self, ctx: Any, source: Source, target_folder: str
    ) -> TransferResult: ...

    @abstractmethod
    async def get_transfer_status(self, ctx: Any, transfer_id: str) -> TransferStatus: ...

    @abstractmethod
    async def get_personal_file(self, ctx: Any, file_id: str) -> PersonalFile: ...

    @abstractmethod
    async def get_playback_url(self, ctx: Any, file_id: str) -> PlaybackURL: ...

    async def validate_personal_file(
        self,
        ctx: Any,
        file_id: str,
        filename: str | None = None,
    ) -> MediaValidation:
        """Optionally validate a small prefix of a personal media file.

        External adapters may not expose a byte-range probe.  They remain
        usable, but report ``unknown`` so callers never mistake an unverified
        file for a confirmed-valid one.
        """

        return MediaValidation("unknown", "适配器未提供文件头校验")

    @abstractmethod
    async def delete_personal_file(self, ctx: Any, file_id: str) -> None: ...
