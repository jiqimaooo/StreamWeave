"""Safe cleanup of StreamWeave-owned Quark personal cache copies."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.base import QuarkTransferAdapter
from internal.db.models import CopyStatus, JobStatus, PersonalCopy, TransferJob


CleanupMode = Literal["time", "after_playback"]
RETENTION_HOURS = {24, 72, 168, 720}


@dataclass(frozen=True)
class CacheCleanupConfig:
    mode: CleanupMode = "time"
    retention_hours: int = 72
    playback_grace_hours: int = 2

    def validate(self) -> None:
        if self.mode not in {"time", "after_playback"}:
            raise ValueError("清理模式必须是按时间或播放后清理")
        if self.retention_hours not in RETENTION_HOURS:
            raise ValueError("保留时间仅支持 24、72、168 或 720 小时")
        if not 1 <= self.playback_grace_hours <= 168:
            raise ValueError("播放宽限时间必须在 1 到 168 小时之间")


@dataclass(frozen=True)
class CleanupCandidate:
    copy_id: str
    media_file_id: str
    quark_file_id: str
    quark_path: str
    file_size: int
    created_at: str
    last_played_at: str | None
    last_verified_at: str | None


@dataclass
class CacheCleanupResult:
    dry_run: bool
    scanned: int = 0
    candidates: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)
    failure_reasons: dict[str, int] = field(default_factory=dict)
    estimated_release_bytes: int = 0
    actual_release_bytes: int = 0
    cache_root: str = ""
    generated_at: str = ""
    candidate_rows: list[CleanupCandidate] = field(default_factory=list)

    def public_dict(self) -> dict:
        payload = asdict(self)
        payload.pop("candidate_rows", None)
        return payload


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _inside_cache_root(root_value: str, path_value: str | None) -> bool:
    if not path_value:
        return False
    root = PurePosixPath(root_value)
    path = PurePosixPath(path_value)
    if (
        not root.is_absolute()
        or str(root) == "/"
        or not path.is_absolute()
        or ".." in root.parts
        or ".." in path.parts
        or path == root
    ):
        return False
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _skip(result: CacheCleanupResult, reason: str) -> None:
    result.skipped += 1
    result.skip_reasons[reason] = result.skip_reasons.get(reason, 0) + 1


def _fail(result: CacheCleanupResult, reason: str) -> None:
    result.failed += 1
    result.failure_reasons[reason] = result.failure_reasons.get(reason, 0) + 1


def _eligible(
    copy: PersonalCopy,
    config: CacheCleanupConfig,
    now: datetime,
) -> tuple[bool, str | None]:
    if config.mode == "after_playback":
        if copy.last_played_at is None:
            return False, "never_played"
        reference = _aware(copy.last_played_at)
        threshold = timedelta(hours=config.playback_grace_hours)
    else:
        reference = _aware(copy.last_played_at or copy.created_at)
        threshold = timedelta(hours=config.retention_hours)
    if now - reference < threshold:
        return False, "within_retention"
    return True, None


async def cleanup_quark_cache(
    session: AsyncSession,
    adapter: QuarkTransferAdapter,
    *,
    cache_root: str,
    config: CacheCleanupConfig,
    dry_run: bool,
    candidate_copy_ids: set[str] | None = None,
    redis=None,
    now: datetime | None = None,
) -> CacheCleanupResult:
    """Scan or delete eligible copies without touching catalog or sidecar data."""
    config.validate()
    current = _aware(now or datetime.now(timezone.utc))
    result = CacheCleanupResult(
        dry_run=dry_run,
        cache_root=cache_root,
        generated_at=current.isoformat(),
    )
    active_file_ids = set(
        (
            await session.execute(
                select(TransferJob.media_file_id).where(
                    TransferJob.status.in_([JobStatus.pending, JobStatus.running])
                )
            )
        ).scalars()
    )
    copies = list(
        (
            await session.execute(
                select(PersonalCopy)
                .where(PersonalCopy.status == CopyStatus.ready)
                .order_by(PersonalCopy.created_at, PersonalCopy.id)
            )
        ).scalars()
    )
    result.scanned = len(copies)
    for copy in copies:
        if candidate_copy_ids is not None and copy.id not in candidate_copy_ids:
            continue
        if copy.media_file_id in active_file_ids:
            _skip(result, "active_transfer")
            continue
        if not _inside_cache_root(cache_root, copy.quark_path):
            _skip(result, "outside_configured_root")
            continue
        eligible, reason = _eligible(copy, config, current)
        if not eligible:
            _skip(result, reason or "not_eligible")
            continue
        size = max(0, int(copy.file_size or 0))
        candidate = CleanupCandidate(
            copy_id=copy.id,
            media_file_id=copy.media_file_id,
            quark_file_id=copy.quark_file_id,
            quark_path=str(copy.quark_path),
            file_size=size,
            created_at=_aware(copy.created_at).isoformat(),
            last_played_at=(
                _aware(copy.last_played_at).isoformat()
                if copy.last_played_at
                else None
            ),
            last_verified_at=(
                _aware(copy.last_verified_at).isoformat()
                if copy.last_verified_at
                else None
            ),
        )
        result.candidates += 1
        result.estimated_release_bytes += size
        result.candidate_rows.append(candidate)
        if dry_run:
            continue
        try:
            await adapter.delete_personal_file(None, copy.quark_file_id)
        except Exception as exc:  # noqa: BLE001
            _fail(result, type(exc).__name__)
            continue
        copy.status = CopyStatus.missing
        copy.last_verified_at = current
        await session.commit()
        if redis is not None:
            try:
                await redis.delete(f"playurl:{copy.media_file_id}")
            except Exception:  # noqa: BLE001
                pass
        result.deleted += 1
        result.actual_release_bytes += size
    return result
