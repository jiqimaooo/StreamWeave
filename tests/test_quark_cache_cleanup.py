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
