from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from internal.db.models import (
    CopyStatus,
    ItemStatus,
    JobStatus,
    MediaFile,
    MediaItem,
    MediaType,
    PersonalCopy,
    TransferJob,
)
from internal.transfer.cache_cleanup import (
    CacheCleanupConfig,
    cleanup_quark_cache,
)


class DeleteRecorder:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_personal_file(self, ctx, file_id: str) -> None:
        self.deleted.append(file_id)


async def _copy(
    session,
    *,
    suffix: str,
    path: str,
    created_at: datetime,
    last_played_at: datetime | None = None,
) -> PersonalCopy:
    item = MediaItem(
        id=f"item-{suffix}",
        media_type=MediaType.movie,
        title=f"影片 {suffix}",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id=f"file-{suffix}",
        media_item_id=item.id,
        filename=f"{suffix}.mkv",
        status=ItemStatus.active,
    )
    copy = PersonalCopy(
        id=f"copy-{suffix}",
        media_file_id=media_file.id,
        quark_file_id=f"quark-{suffix}",
        quark_path=path,
        file_size=1024,
        status=CopyStatus.ready,
        created_at=created_at,
        last_played_at=last_played_at,
    )
    session.add_all([item, media_file, copy])
    await session.flush()
    return copy


@pytest.mark.asyncio
async def test_time_cleanup_dry_run_and_actual_delete(session):
    now = datetime(2026, 8, 1, 4, 0, tzinfo=timezone.utc)
    copy = await _copy(
        session,
        suffix="old",
        path="/QuarkMediaCache/old.mkv",
        created_at=now - timedelta(hours=80),
    )
    adapter = DeleteRecorder()
    preview = await cleanup_quark_cache(
        session,
        adapter,
        cache_root="/QuarkMediaCache",
        config=CacheCleanupConfig(),
        dry_run=True,
        now=now,
    )
    assert preview.scanned == 1
    assert preview.candidates == 1
    assert preview.estimated_release_bytes == 1024
    assert adapter.deleted == []
    assert copy.status == CopyStatus.ready

    actual = await cleanup_quark_cache(
        session,
        adapter,
        cache_root="/QuarkMediaCache",
        config=CacheCleanupConfig(),
        dry_run=False,
        candidate_copy_ids={copy.id},
        now=now,
    )
    assert actual.deleted == 1
    assert actual.actual_release_bytes == 1024
    assert adapter.deleted == ["quark-old"]
    assert copy.status == CopyStatus.missing


@pytest.mark.asyncio
async def test_cleanup_skips_outside_root_active_transfer_and_playback_grace(session):
    now = datetime(2026, 8, 1, 4, 0, tzinfo=timezone.utc)
    outside = await _copy(
        session,
        suffix="outside",
        path="/QuarkMediaCache2/outside.mkv",
        created_at=now - timedelta(days=10),
    )
    active = await _copy(
        session,
        suffix="active",
        path="/QuarkMediaCache/active.mkv",
        created_at=now - timedelta(days=10),
    )
    recent = await _copy(
        session,
        suffix="recent",
        path="/QuarkMediaCache/recent.mkv",
        created_at=now - timedelta(days=10),
        last_played_at=now - timedelta(minutes=30),
    )
    never = await _copy(
        session,
        suffix="never",
        path="/QuarkMediaCache/never.mkv",
        created_at=now - timedelta(days=10),
    )
    session.add(
        TransferJob(
            media_file_id=active.media_file_id,
            status=JobStatus.running,
        )
    )
    await session.flush()
    adapter = DeleteRecorder()
    result = await cleanup_quark_cache(
        session,
        adapter,
        cache_root="/QuarkMediaCache",
        config=CacheCleanupConfig(mode="after_playback", playback_grace_hours=2),
        dry_run=True,
        now=now,
    )
    assert result.candidates == 0
    assert result.skip_reasons == {
        "outside_configured_root": 1,
        "active_transfer": 1,
        "within_retention": 1,
        "never_played": 1,
    }
    assert all(row.status == CopyStatus.ready for row in [outside, active, recent, never])


@pytest.mark.asyncio
async def test_after_playback_cleanup_selects_elapsed_copy(session):
    now = datetime(2026, 8, 1, 4, 0, tzinfo=timezone.utc)
    await _copy(
        session,
        suffix="played",
        path="/QuarkMediaCache/played.mkv",
        created_at=now - timedelta(days=1),
        last_played_at=now - timedelta(hours=3),
    )
    result = await cleanup_quark_cache(
        session,
        DeleteRecorder(),
        cache_root="/QuarkMediaCache",
        config=CacheCleanupConfig(mode="after_playback", playback_grace_hours=2),
        dry_run=True,
        now=now,
    )
    assert result.candidates == 1


@pytest.mark.asyncio
async def test_active_stream_lease_prevents_deleting_old_copy(session):
    from internal.common.leases import ActivityLease
    now = datetime.now(timezone.utc)
    copy = await _copy(session, suffix="streaming", path="/QuarkMediaCache/streaming.mkv",
                       created_at=now - timedelta(hours=80))
    activity = ActivityLease(None, f"playback:active:{copy.media_file_id}", allow_local=True)
    await activity.acquire()
    adapter = DeleteRecorder()
    try:
        result = await cleanup_quark_cache(session, adapter, cache_root="/QuarkMediaCache",
                                           config=CacheCleanupConfig(), dry_run=False, now=now)
        assert result.deleted == 0
        assert result.skip_reasons == {"active_playback": 1}
        assert adapter.deleted == []
        assert copy.status == CopyStatus.ready
    finally:
        await activity.release()


@pytest.mark.asyncio
async def test_cleanup_rechecks_retention_after_external_session_check(session, monkeypatch):
    from internal.emby.client import EmbyClient
    now = datetime.now(timezone.utc)
    copy = await _copy(session, suffix="recheck", path="/QuarkMediaCache/recheck.mkv",
                       created_at=now - timedelta(hours=80))
    async def playback_started(_self, logical_paths=None):
        copy.last_played_at = now
        await session.commit()
        return False
    monkeypatch.setattr(EmbyClient, "has_active_playback", playback_started)
    adapter = DeleteRecorder()
    result = await cleanup_quark_cache(session, adapter, cache_root="/QuarkMediaCache",
                                       config=CacheCleanupConfig(), dry_run=False, now=now)
    assert result.deleted == 0
    assert result.skip_reasons == {"within_retention": 1}
    assert adapter.deleted == []


@pytest.mark.asyncio
async def test_cleanup_does_not_delete_shared_quark_object(session):
    now = datetime.now(timezone.utc)
    first = await _copy(session, suffix="shared-old", path="/QuarkMediaCache/shared.mkv",
                        created_at=now - timedelta(hours=80))
    second = await _copy(session, suffix="shared-current", path="/QuarkMediaCache/shared.mkv",
                         created_at=now)
    second.quark_file_id = first.quark_file_id
    await session.commit()
    adapter = DeleteRecorder()
    result = await cleanup_quark_cache(session, adapter, cache_root="/QuarkMediaCache",
                                       config=CacheCleanupConfig(), dry_run=False, now=now)
    assert result.deleted == 0
    assert result.skip_reasons["shared_copy"] == 1
    assert adapter.deleted == []


@pytest.mark.asyncio
async def test_failed_cleanup_is_durable_and_retried_without_republishing_copy(session):
    now = datetime.now(timezone.utc)
    copy = await _copy(session, suffix="retry-delete", path="/QuarkMediaCache/retry.mkv",
                       created_at=now - timedelta(hours=80))
    copy_id = copy.id
    class FailsOnce(DeleteRecorder):
        async def delete_personal_file(self, ctx, file_id):
            assert not session.in_transaction()
            raise TimeoutError("provider response lost")
    first = await cleanup_quark_cache(session, FailsOnce(), cache_root="/QuarkMediaCache",
                                      config=CacheCleanupConfig(), dry_run=False, now=now)
    assert first.deleted == 0 and first.failed == 1
    await session.refresh(copy)
    assert copy.status == CopyStatus.missing and copy.cleanup_pending
    # Retry works after restart with a fresh session and a tighter policy. A
    # committed delete request remains actionable without republishing the URL.
    from internal.db.base import get_session_factory
    async with get_session_factory()() as retry_session:
        adapter = DeleteRecorder()
        second = await cleanup_quark_cache(retry_session, adapter, cache_root="/QuarkMediaCache",
                                            config=CacheCleanupConfig(retention_hours=720),
                                            dry_run=False, now=now)
        assert second.deleted == 1 and adapter.deleted == ["quark-retry-delete"]
        row = await retry_session.get(PersonalCopy, copy_id)
        assert row.status == CopyStatus.missing and not row.cleanup_pending


@pytest.mark.asyncio
async def test_cleanup_recovers_abandoned_transfer_only_when_lease_is_free(session):
    from internal.transfer.locks import TransferLock
    now = datetime.now(timezone.utc)
    copy = await _copy(session, suffix="crashed-transfer", path="/QuarkMediaCache/crashed.mkv",
                       created_at=now - timedelta(hours=80))
    job = TransferJob(media_file_id=copy.media_file_id, status=JobStatus.running,
                       started_at=now - timedelta(hours=4))
    session.add(job)
    await session.commit()
    live_lock = TransferLock(None)
    assert await live_lock.acquire(copy.media_file_id)
    adapter = DeleteRecorder()
    try:
        first = await cleanup_quark_cache(session, adapter, cache_root="/QuarkMediaCache",
                                          config=CacheCleanupConfig(), dry_run=False, now=now)
        assert first.deleted == 0
        assert job.status == JobStatus.running
    finally:
        await live_lock.release(copy.media_file_id)
    second = await cleanup_quark_cache(session, adapter, cache_root="/QuarkMediaCache",
                                       config=CacheCleanupConfig(), dry_run=False, now=now)
    assert second.deleted == 1
    assert job.status == JobStatus.failed and job.error_code == "lease_expired"
