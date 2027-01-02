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


class QuotaDeleteRecorder(DeleteRecorder):
    def __init__(self, *, total_bytes: int, used_bytes: int, fail_storage: bool = False) -> None:
        super().__init__()
        self.total_bytes = total_bytes
        self.used_bytes = used_bytes
        self.fail_storage = fail_storage

    async def get_storage_info(self, ctx=None):
        from adapters.quark.base import StorageInfo

        if self.fail_storage:
            raise RuntimeError("storage api unavailable")
        return StorageInfo(
            total_bytes=self.total_bytes,
            used_bytes=self.used_bytes,
            free_bytes=max(self.total_bytes - self.used_bytes, 0),
            member_type="SUPER_VIP",
        )


async def _sized_copy(
    session,
    *,
    suffix: str,
    size_gb: int,
    created_at: datetime,
    last_played_at: datetime | None = None,
) -> PersonalCopy:
    copy = await _copy(
        session,
        suffix=suffix,
        path=f"/QuarkMediaCache/Movies/{suffix}.mkv",
        created_at=created_at,
        last_played_at=last_played_at,
    )
    copy.file_size = size_gb * (1024 ** 3)
    await session.flush()
    return copy


@pytest.mark.asyncio
async def test_capacity_watermark_free_space_lru_hysteresis_and_protection(session):
    gib = 1024 ** 3
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    # 10 天前播过（最老）250GB，5 天前播过 250GB，2 天前播过 200GB，刚播过 3 小时（受保护）300GB
    c_oldest = await _sized_copy(
        session, suffix="lru-oldest", size_gb=250,
        created_at=now - timedelta(days=20), last_played_at=now - timedelta(days=10),
    )
    c_second = await _sized_copy(
        session, suffix="lru-second", size_gb=250,
        created_at=now - timedelta(days=15), last_played_at=now - timedelta(days=5),
    )
    c_newer = await _sized_copy(
        session, suffix="lru-newer", size_gb=200,
        created_at=now - timedelta(days=8), last_played_at=now - timedelta(days=2),
    )
    c_recent = await _sized_copy(
        session, suffix="lru-recent", size_gb=300,
        created_at=now - timedelta(hours=3), last_played_at=now - timedelta(hours=3),
    )

    # 全盘 2000GB，已用 1600GB，剩余 400GB < min_free_gb(500)，目标剩余 800GB => 需释放 400GB
    adapter = QuotaDeleteRecorder(total_bytes=2000 * gib, used_bytes=1600 * gib)
    cfg = CacheCleanupConfig(
        mode="capacity",
        min_free_gb=500,
        target_free_gb=800,
        max_cache_gb=0,
        target_cache_gb=0,
        protect_recent_hours=24,
    )
    preview = await cleanup_quark_cache(
        session, adapter, cache_root="/QuarkMediaCache", config=cfg, dry_run=True, now=now
    )
    assert preview.triggered_reasons == ["free_below_watermark"]
    assert preview.target_release_bytes == 400 * gib
    assert preview.candidates == 2
    assert [row.quark_file_id for row in preview.candidate_rows] == ["quark-lru-oldest", "quark-lru-second"]
    assert preview.estimated_release_bytes == 500 * gib
    assert preview.skip_reasons.get("watermark_satisfied") == 2

    actual = await cleanup_quark_cache(
        session, adapter, cache_root="/QuarkMediaCache", config=cfg, dry_run=False, now=now
    )
    assert actual.deleted == 2
    assert adapter.deleted == ["quark-lru-oldest", "quark-lru-second"]
    assert c_oldest.status == CopyStatus.missing
    assert c_second.status == CopyStatus.missing
    assert c_newer.status == CopyStatus.ready
    assert c_recent.status == CopyStatus.ready


@pytest.mark.asyncio
async def test_capacity_watermark_cache_cap_and_recent_protection(session):
    gib = 1024 ** 3
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    await _sized_copy(
        session, suffix="cap-old", size_gb=350,
        created_at=now - timedelta(days=5), last_played_at=now - timedelta(days=4),
    )
    await _sized_copy(
        session, suffix="cap-recent", size_gb=350,
        created_at=now - timedelta(hours=2), last_played_at=now - timedelta(hours=2),
    )
    # 全盘剩余充裕（5000GB），但缓存总占用 700GB > max_cache_gb(600)，目标 200GB => 需释放 500GB
    # 但 cap-recent 在 24h 保护期内，所以只删 cap-old
    adapter = QuotaDeleteRecorder(total_bytes=6000 * gib, used_bytes=1000 * gib)
    cfg = CacheCleanupConfig(
        mode="capacity",
        min_free_gb=500,
        target_free_gb=800,
        max_cache_gb=600,
        target_cache_gb=200,
        protect_recent_hours=24,
    )
    res = await cleanup_quark_cache(
        session, adapter, cache_root="/QuarkMediaCache", config=cfg, dry_run=False, now=now
    )
    assert res.triggered_reasons == ["cache_above_limit"]
    assert res.deleted == 1
    assert adapter.deleted == ["quark-cap-old"]
    assert res.skip_reasons.get("within_recent_protection") == 1


@pytest.mark.asyncio
async def test_capacity_watermark_safe_level_and_fail_closed(session):
    gib = 1024 ** 3
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    await _sized_copy(
        session, suffix="safe-1", size_gb=100,
        created_at=now - timedelta(days=10),
    )
    cfg = CacheCleanupConfig(
        mode="capacity",
        min_free_gb=500,
        target_free_gb=800,
        max_cache_gb=1000,
        target_cache_gb=700,
    )
    # 1. 容量安全 -> 0 候选，不删除
    ok_adapter = QuotaDeleteRecorder(total_bytes=6000 * gib, used_bytes=2000 * gib)
    safe_res = await cleanup_quark_cache(
        session, ok_adapter, cache_root="/QuarkMediaCache", config=cfg, dry_run=False, now=now
    )
    assert safe_res.candidates == 0 and safe_res.deleted == 0 and ok_adapter.deleted == []

    # 2. 启用全盘水位但容量 API 报错 -> fail-closed 安全中止，绝不乱删
    broken_adapter = QuotaDeleteRecorder(total_bytes=0, used_bytes=0, fail_storage=True)
    fail_res = await cleanup_quark_cache(
        session, broken_adapter, cache_root="/QuarkMediaCache", config=cfg, dry_run=False, now=now
    )
    assert fail_res.deleted == 0
    assert fail_res.failure_reasons.get("storage_info_unavailable") == 1


@pytest.mark.asyncio
async def test_transfer_emergency_reclaim_retries_on_insufficient_space(session):
    from adapters.quark.base import MediaValidation, TransferResult, TransferStatus
    from internal.config.settings import get_settings
    from internal.db.models import MediaSource, SourceStatus
    from internal.transfer.service import TransferService

    gib = 1024 ** 3
    now = datetime.now(timezone.utc)
    old_copy = await _sized_copy(
        session, suffix="evict-me", size_gb=60,
        created_at=now - timedelta(days=5), last_played_at=now - timedelta(days=4),
    )

    target_item = MediaItem(
        id="item-new-space", media_type=MediaType.movie, title="新影片", status=ItemStatus.active
    )
    target_file = MediaFile(
        id="file-new-space", media_item_id=target_item.id, filename="New.4K.mkv",
        file_size=20 * gib, status=ItemStatus.active,
    )
    target_source = MediaSource(
        id="src-new-space", media_file_id=target_file.id, provider="quark",
        share_url="https://pan.quark.cn/s/newspace", share_file_id="sf-1",
        priority=1, status=SourceStatus.available,
    )
    session.add_all([target_item, target_file, target_source])
    await session.commit()

    class SpaceShortageAdapter:
        def __init__(self) -> None:
            self.transfer_calls = 0
            self.deleted: list[str] = []

        async def transfer(self, ctx, source, target_folder):
            self.transfer_calls += 1
            if self.transfer_calls == 1:
                raise RuntimeError("Quark API error code=31001 个人网盘空间不足")
            return TransferResult(transfer_id="tx-ok", status="pending")

        async def get_transfer_status(self, ctx, transfer_id):
            return TransferStatus(
                transfer_id=transfer_id, status="success", progress=1.0,
                target_file_id="quark-new-ok", target_path="/QuarkMediaCache/Movies/New.4K.mkv",
            )

        async def validate_personal_file(self, ctx, file_id, filename=None):
            return MediaValidation(status="valid", message="ok")

        async def delete_personal_file(self, ctx, file_id: str) -> None:
            self.deleted.append(file_id)

        async def get_personal_file(self, ctx, file_id: str):
            from adapters.quark.base import PersonalFile
            return PersonalFile(
                file_id=file_id,
                name="New.4K.mkv",
                path="/QuarkMediaCache/Movies/New.4K.mkv",
                size=20 * gib,
                exists=True,
            )

        async def get_storage_info(self, ctx=None):
            from adapters.quark.base import StorageInfo
            return StorageInfo(total_bytes=100 * gib, used_bytes=95 * gib, free_bytes=5 * gib)

    adapter = SpaceShortageAdapter()
    settings = get_settings().model_copy(
        update={"app_env": "test", "quark_cache_root": "/QuarkMediaCache", "transfer_poll_interval": 0.05}
    )
    svc = TransferService(session, redis=None, adapter=adapter, settings=settings)
    copy, job, err = await svc.ensure_transferred(target_file.id)
    assert err is None
    assert copy is not None and copy.quark_file_id == "quark-new-ok"
    assert job is not None and job.status == JobStatus.success
    assert adapter.transfer_calls == 2
    assert adapter.deleted == [old_copy.quark_file_id]


@pytest.mark.asyncio
async def test_capacity_config_and_quark_storage_dashboard_api(client, auth_headers):
    bad = await client.patch(
        "/api/v1/tasks/quark_cache_cleanup/cache-cleanup/config",
        headers=auth_headers,
        json={
            "mode": "capacity",
            "retention_hours": 72,
            "playback_grace_hours": 2,
            "min_free_gb": 800,
            "target_free_gb": 500,
            "max_cache_gb": 2000,
            "target_cache_gb": 1500,
            "protect_recent_hours": 24,
        },
    )
    assert bad.status_code == 422

    ok = await client.patch(
        "/api/v1/tasks/quark_cache_cleanup/cache-cleanup/config",
        headers=auth_headers,
        json={
            "mode": "capacity",
            "retention_hours": 72,
            "playback_grace_hours": 2,
            "min_free_gb": 500,
            "target_free_gb": 800,
            "max_cache_gb": 2500,
            "target_cache_gb": 2000,
            "protect_recent_hours": 24,
        },
    )
    assert ok.status_code == 200, ok.text
    cfg = ok.json()["cache_cleanup"]["config"]
    assert cfg["mode"] == "capacity"
    assert cfg["min_free_gb"] == 500
    assert cfg["target_free_gb"] == 800
    assert cfg["max_cache_gb"] == 2500
    assert cfg["target_cache_gb"] == 2000

    storage = await client.get("/api/v1/dashboard/quark-storage?refresh=true", headers=auth_headers)
    assert storage.status_code == 200, storage.text
    body = storage.json()
    assert "total_bytes" in body and "free_bytes" in body and "cache_bytes" in body
