"""Safe cleanup of StreamWeave-owned Quark personal cache copies."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.base import QuarkTransferAdapter
from internal.db.models import CopyStatus, JobStatus, PersonalCopy, TransferJob, MediaFile
from internal.common.leases import ActivityLease, LeaseUnavailable
from internal.config.runtime import get_effective_settings
from internal.emby.client import EmbyClient
from internal.transfer.locks import TransferLock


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
    settings = await get_effective_settings(session)
    lock = TransferLock(redis, allow_local=settings.app_env in {"development", "test"})
    current = _aware(now or datetime.now(timezone.utc))
    result = CacheCleanupResult(
        dry_run=dry_run,
        cache_root=cache_root,
        generated_at=current.isoformat(),
    )
    active_jobs = list((await session.execute(select(TransferJob).where(
        TransferJob.status.in_([JobStatus.pending, JobStatus.running]),
    ))).scalars())
    active_file_ids = {job.media_file_id for job in active_jobs}
    # A killed worker cannot finalize its job. Recover only old, timestamped
    # records while holding the same live lease that protects a real transfer.
    if not dry_run:
        for job in active_jobs:
            reference_at = job.started_at or job.created_at
            if reference_at is None or (current - _aware(reference_at)).total_seconds() <= max(120, settings.transfer_wait_timeout):
                continue
            media_id = job.media_file_id
            acquired = False
            try:
                await session.commit()
                acquired = await lock.acquire(media_id)
                if not acquired:
                    continue
                async with lock.keepalive(media_id):
                    await session.refresh(job)
                    if job.status in {JobStatus.pending, JobStatus.running}:
                        job.status = JobStatus.failed
                        job.error_code = "lease_expired"
                        job.error_message = "Transfer worker lease expired; retry required"
                        job.completed_at = current
                        await session.commit()
                if not any(other.media_file_id == media_id and other.status in {JobStatus.pending, JobStatus.running}
                           for other in active_jobs):
                    active_file_ids.discard(media_id)
            except LeaseUnavailable:
                _fail(result, "LeaseUnavailable")
            finally:
                if acquired:
                    with suppress(LeaseUnavailable):
                        await lock.release(media_id)
    copies = list(
        (
            await session.execute(
                select(PersonalCopy)
                .where(or_(PersonalCopy.status == CopyStatus.ready, PersonalCopy.cleanup_pending.is_(True)))
                .order_by(PersonalCopy.created_at, PersonalCopy.id)
            )
        ).scalars()
    )
    result.scanned = len(copies)
    # Build plain-data snapshots and shared-file counters upfront so preview and
    # pre-filtering require zero per-row DB round-trips and remain immune to
    # session.rollback() expiring ORM instances mid-loop.
    ready_counts = Counter(
        copy.quark_file_id for copy in copies if copy.status == CopyStatus.ready
    )
    snapshots = [
        SimpleNamespace(
            id=copy.id,
            media_file_id=copy.media_file_id,
            quark_file_id=copy.quark_file_id,
            quark_path=copy.quark_path,
            file_size=copy.file_size,
            created_at=copy.created_at,
            last_played_at=copy.last_played_at,
            last_verified_at=copy.last_verified_at,
            status=copy.status,
            cleanup_pending=bool(copy.cleanup_pending),
        )
        for copy in copies
    ]
    for snap in snapshots:
        if candidate_copy_ids is not None and snap.id not in candidate_copy_ids:
            continue
        if snap.media_file_id in active_file_ids:
            _skip(result, "active_transfer")
            continue
        if not _inside_cache_root(cache_root, snap.quark_path):
            if not dry_run and snap.cleanup_pending and snap.status != CopyStatus.ready:
                row = await session.get(PersonalCopy, snap.id, populate_existing=True)
                if row is not None and row.cleanup_pending and row.status != CopyStatus.ready:
                    row.cleanup_pending = False
                    await session.commit()
            _skip(result, "outside_configured_root")
            continue
        eligible, reason = _eligible(snap, config, current)
        if not eligible and not snap.cleanup_pending:
            _skip(result, reason or "not_eligible")
            continue
        other_ready = ready_counts.get(snap.quark_file_id, 0) - (
            1 if snap.status == CopyStatus.ready else 0
        )
        if other_ready > 0:
            if not dry_run and snap.cleanup_pending and snap.status != CopyStatus.ready:
                row = await session.get(PersonalCopy, snap.id, populate_existing=True)
                if row is not None and row.cleanup_pending and row.status != CopyStatus.ready:
                    row.cleanup_pending = False
                    await session.commit()
            _skip(result, "shared_copy")
            continue
        size = max(0, int(snap.file_size or 0))
        candidate = CleanupCandidate(
            copy_id=snap.id,
            media_file_id=snap.media_file_id,
            quark_file_id=snap.quark_file_id,
            quark_path=str(snap.quark_path),
            file_size=size,
            created_at=_aware(snap.created_at).isoformat(),
            last_played_at=(
                _aware(snap.last_played_at).isoformat()
                if snap.last_played_at
                else None
            ),
            last_verified_at=(
                _aware(snap.last_verified_at).isoformat()
                if snap.last_verified_at
                else None
            ),
        )
        result.candidates += 1
        result.estimated_release_bytes += size
        result.candidate_rows.append(candidate)
        if dry_run:
            continue
        acquired = False
        try:
            await session.commit()
            acquired = await lock.acquire(snap.media_file_id)
            if not acquired:
                _skip(result, "resource_busy")
                continue
            async with lock.keepalive(snap.media_file_id):
                activity = ActivityLease(await lock.backend(), f"playback:active:{snap.media_file_id}",
                                         allow_local=lock.allow_local)
                if await activity.is_locked():
                    _skip(result, "active_playback")
                    continue
                copy = await session.get(PersonalCopy, snap.id, populate_existing=True)
                if copy is None:
                    _skip(result, "copy_changed")
                    continue
                # Direct 302 streams cannot emit heartbeats. Require an observable
                # Emby session source before deleting previously played direct copies.
                emby = EmbyClient(settings)
                if (settings.playback_mode == "redirect" and settings.quark_adapter_mode == "direct"
                        and not emby.enabled and copy.last_played_at is not None):
                    _skip(result, "unobservable_redirect_playback")
                    continue
                media_file = await session.get(MediaFile, copy.media_file_id)
                logical_path = media_file.logical_path if media_file else None
                await session.commit()
                if await emby.has_active_playback({logical_path} if logical_path else None):
                    _skip(result, "active_playback")
                    continue
                await session.refresh(copy)
                eligible, reason = _eligible(copy, config, current)
                if ((copy.status != CopyStatus.ready and not copy.cleanup_pending)
                        or (not eligible and not copy.cleanup_pending)
                        or not _inside_cache_root(cache_root, copy.quark_path)):
                    _skip(result, reason or "copy_changed")
                    continue
                active = await session.scalar(select(TransferJob.id).where(
                    TransferJob.media_file_id == copy.media_file_id,
                    TransferJob.status.in_([JobStatus.pending, JobStatus.running]),
                ).limit(1))
                shared = await session.scalar(select(PersonalCopy.id).where(
                    PersonalCopy.quark_file_id == copy.quark_file_id,
                    PersonalCopy.id != copy.id, PersonalCopy.status == CopyStatus.ready,
                ).limit(1))
                if active or shared:
                    if shared and copy.cleanup_pending and copy.status != CopyStatus.ready:
                        copy.cleanup_pending = False
                        await session.commit()
                    _skip(result, "active_transfer" if active else "shared_copy")
                    continue
                other_media_ids = list((await session.scalars(select(PersonalCopy.media_file_id).where(
                    PersonalCopy.quark_file_id == copy.quark_file_id,
                    PersonalCopy.media_file_id != copy.media_file_id,
                ))).all())
                other_active = False
                for other_media_id in set(other_media_ids):
                    other_lease = ActivityLease(
                        await lock.backend(),
                        f"playback:active:{other_media_id}",
                        allow_local=lock.allow_local,
                    )
                    if await other_lease.is_locked():
                        other_active = True
                        break
                if other_active:
                    _skip(result, "active_playback")
                    continue
                await session.commit()
                # Playback starts acquire the same resource lock; no new stream
                # can appear between this final check and remote deletion.
                if await activity.is_locked():
                    _skip(result, "active_playback")
                    continue
                await lock.assert_owned(copy.media_file_id)
                copy.status = CopyStatus.missing
                copy.cleanup_pending = True
                copy.last_verified_at = current
                await session.commit()
                await adapter.delete_personal_file(None, copy.quark_file_id)
                await lock.assert_owned(copy.media_file_id)
                copy.cleanup_pending = False
                await session.commit()
                result.deleted += 1
                result.actual_release_bytes += size
                if snap.status == CopyStatus.ready and ready_counts.get(snap.quark_file_id, 0) > 0:
                    ready_counts[snap.quark_file_id] -= 1
                if await lock.backend() is not None:
                    # The missing DB state invalidates versioned cache entries
                    # even when this advisory eviction cannot reach Redis.
                    with suppress(Exception):
                        await lock.redis.delete(f"playurl:{copy.media_file_id}")
        except Exception as exc:  # noqa: BLE001
            await session.rollback()
            _fail(result, type(exc).__name__)
        finally:
            if acquired:
                with suppress(LeaseUnavailable):
                    await lock.release(candidate.media_file_id)
    return result
