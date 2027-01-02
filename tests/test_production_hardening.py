"""Regression tests for Quark 403 sliding-window breaker, Emby batch notify hardening, and snapshot API."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, select

from adapters.quark import share_guard
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    Incident,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.supplement import (
    _is_transient_network_error,
    _is_transient_rate_limit_error,
    _target_failure,
    reset_catalog_failure_counts,
)
from internal.emby.client import EmbyClient


def _emby_settings():
    return get_settings().model_copy(
        update={
            "emby_url": "http://emby.test",
            "emby_api_key": "test-key",
        }
    )


@pytest.mark.asyncio
async def test_share_guard_sliding_window_opens_circuit_despite_intermittent_success(monkeypatch):
    share_guard.reset_share_guard()
    monkeypatch.setattr(share_guard, "THROTTLE_BACKOFF_SECONDS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(share_guard, "THROTTLE_WINDOW_LIMIT", 5)
    monkeypatch.setattr(share_guard, "CIRCUIT_OPEN_SECONDS", 120.0)
    try:
        # Alternate 403 and post-cooldown success four times: consecutive resets, but window accumulates.
        for _ in range(4):
            assert share_guard.record_share_throttle(403) is False
            assert share_guard.current_request_interval() >= 1.5
            # Simulate cooldown elapsing before the next successful probe.
            share_guard._state()["cooldown_until"] = 0.0
            share_guard.record_share_success()
            assert share_guard.is_share_circuit_open() is False

        # 5th throttle within the 5-minute window MUST open the circuit breaker.
        assert share_guard.record_share_throttle(403) is True
        assert share_guard.is_share_circuit_open() is True
        assert share_guard.share_circuit_remaining_seconds() > 60.0

        # During open circuit, an in-flight success must NOT clear it early.
        share_guard.record_share_success()
        assert share_guard.is_share_circuit_open() is True

        # After cooldown/circuit expires, sustained successes gradually decay adaptive_interval.
        share_guard._state()["circuit_until"] = 0.0
        share_guard._state()["cooldown_until"] = 0.0
        share_guard.record_share_success()
        high_interval = share_guard.current_request_interval()
        assert high_interval > share_guard.REQUEST_INTERVAL
        for _ in range(share_guard.SUCCESS_STREAK_TO_DECAY):
            share_guard.record_share_success()
        assert share_guard.current_request_interval() < high_interval
    finally:
        share_guard.reset_share_guard()


@pytest.mark.asyncio
async def test_target_failure_defers_403_rate_limit_without_marking_skipped(session):
    target = CatalogTarget(
        media_type=MediaType.movie,
        tmdb_id="999001",
        title="限流测试影片",
        year=2025,
        source="douban_hot",
        status=CatalogTargetStatus.pending,
    )
    session.add(target)
    await session.flush()

    assert _is_transient_rate_limit_error(share_guard.QuarkShareThrottled("冷却中"))
    assert _is_transient_rate_limit_error("资源验证暂时失败：HTTP 403 Forbidden")
    assert _is_transient_rate_limit_error(
        "资源验证暂时失败：Client error '403 ' for url 'https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token'"
    )
    assert not _is_transient_rate_limit_error("未找到可验证的夸克视频资源")

    now = datetime.now(timezone.utc)
    # Even repeated 403 errors must NEVER mark target skipped or open catalog_failure incident.
    for _ in range(6):
        await _target_failure(
            session,
            target,
            "夸克分享接口触发风控限流(403/429)，已熔断冷却",
            now,
        )
    assert target.status == CatalogTargetStatus.pending
    assert target.next_search_at is not None and target.next_search_at > now
    incidents = (
        await session.execute(
            select(Incident).where(Incident.dedup_key == f"catalog_failure:{target.id}")
        )
    ).scalars().all()
    assert incidents == []


@pytest.mark.asyncio
async def test_target_failure_defers_transient_network_errors_and_only_alerts_when_stopped(session):
    reset_catalog_failure_counts()
    try:
        assert _is_transient_network_error(httpx.ConnectError("connection refused"))
        assert _is_transient_network_error(TimeoutError("timed out"))
        assert _is_transient_network_error("ConnectError")
        assert _is_transient_network_error("public channel search incomplete: 0/62")
        assert _is_transient_network_error("无法连接到上游服务（网络连接被拒绝或重置），请稍后重试")
        assert not _is_transient_network_error(
            share_guard.QuarkSharePermanentError("分享链接已失效", status_code=403, code=41031)
        )
        assert not _is_transient_network_error("电视剧来源的标题或年份与媒体身份不一致")

        net_target = CatalogTarget(
            media_type=MediaType.tv,
            tmdb_id="999002",
            title="网络抖动测试剧",
            year=2025,
            source="repair",
            status=CatalogTargetStatus.pending,
        )
        biz_target = CatalogTarget(
            media_type=MediaType.tv,
            tmdb_id="999003",
            title="持续失败测试剧",
            year=2025,
            source="douban_hot",
            status=CatalogTargetStatus.pending,
        )
        session.add_all([net_target, biz_target])
        await session.flush()

        now = datetime.now(timezone.utc)
        for _ in range(8):
            await _target_failure(
                session,
                net_target,
                httpx.ConnectError("connection reset by peer"),
                now,
            )
        assert net_target.status == CatalogTargetStatus.pending
        assert net_target.next_search_at is not None
        assert 1700 <= (net_target.next_search_at - now).total_seconds() <= 1900
        net_incidents = (
            await session.execute(
                select(Incident).where(Incident.dedup_key == f"catalog_failure:{net_target.id}")
            )
        ).scalars().all()
        assert net_incidents == []

        # Non-network failures: first 5 attempts stay pending without spamming catalog_failure incidents.
        for attempt in range(1, 6):
            await _target_failure(
                session,
                biz_target,
                "电视剧来源的标题或年份与媒体身份不一致",
                now,
            )
            assert biz_target.status == CatalogTargetStatus.pending
            assert biz_target.next_search_at is not None and biz_target.next_search_at > now
            mid_incidents = (
                await session.execute(
                    select(Incident).where(Incident.dedup_key == f"catalog_failure:{biz_target.id}")
                )
            ).scalars().all()
            assert mid_incidents == [], f"attempt {attempt} should not emit catalog_failure incident"

        # 6th failure reaches MAX_RESOURCE_FAILURES -> mark skipped and emit a single stopped incident.
        await _target_failure(
            session,
            biz_target,
            "电视剧来源的标题或年份与媒体身份不一致",
            now,
        )
        assert biz_target.status == CatalogTargetStatus.skipped
        assert biz_target.next_search_at is None
        stopped_incidents = (
            await session.execute(
                select(Incident).where(Incident.dedup_key == f"catalog_failure:{biz_target.id}")
            )
        ).scalars().all()
        assert len(stopped_incidents) == 1
        assert stopped_incidents[0].title == "自动补源已停止：持续失败测试剧"
        assert stopped_incidents[0].occurrences == 1
    finally:
        reset_catalog_failure_counts()


@pytest.mark.asyncio
async def test_emby_notify_coalesces_large_path_batches_and_tolerates_series_timeout(monkeypatch):
    posted_payloads: list[dict] = []
    series_items_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal series_items_calls
        if request.url.path == "/Library/PhysicalPaths":
            return httpx.Response(
                200,
                json=["/media/STRM/电影/中国", "/media/STRM/电视剧/中国"],
            )
        if request.url.path == "/Library/Media/Updated":
            posted_payloads.append(json.loads(request.content))
            return httpx.Response(204)
        if request.url.path == "/Items":
            series_items_calls += 1
            raise httpx.ReadTimeout("simulated slow emby")
        raise AssertionError(f"unexpected request: {request.url}")

    # 150 paths (>120 threshold) should coalesce to just 2 physical library roots and skip per-series calls.
    many_paths = [f"STRM/电影/中国/电影{i} (2025)" for i in range(80)] + [
        f"STRM/电视剧/中国/剧集{i} (2025)" for i in range(70)
    ]
    result = await EmbyClient(
        _emby_settings(), transport=httpx.MockTransport(handler)
    ).notify_media_updated(many_paths)

    assert result["ok"] is True
    assert result["coalesced"] is True
    assert result["updated"] == 2
    assert series_items_calls == 0
    assert posted_payloads == [
        {
            "Updates": [
                {"Path": "/media/STRM/电影/中国", "UpdateType": "Modified"},
                {"Path": "/media/STRM/电视剧/中国", "UpdateType": "Modified"},
            ]
        }
    ]

    # Small TV update where /Items times out must STILL return ok=True because /Library/Media/Updated succeeded.
    small_res = await EmbyClient(
        _emby_settings(), transport=httpx.MockTransport(handler)
    ).notify_media_updated(["STRM/电视剧/中国/测试剧 (2025)"])
    assert small_res["ok"] is True
    assert small_res["series_refreshed"] == 0
    assert series_items_calls == 1


@pytest.mark.asyncio
async def test_emby_notify_timeout_gracefully_defers_when_scan_running(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr("internal.emby.client.asyncio.sleep", no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Library/PhysicalPaths":
            return httpx.Response(200, json=["/media/STRM/电影/中国"])
        if request.url.path == "/Library/Media/Updated":
            raise httpx.ReadTimeout("emby busy scanning")
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(
                200,
                json=[{"Key": "RefreshLibrary", "Name": "扫描媒体库", "State": "Running"}],
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await EmbyClient(
        _emby_settings(), transport=httpx.MockTransport(handler)
    ).notify_media_updated(["STRM/电影/中国/测试 (2025)"])
    assert result["ok"] is True
    assert result["skipped"] is True
    assert result["reason"] == "scan_running"


@pytest.mark.asyncio
async def test_snapshot_api_export_download_import_and_security_checks(
    client, auth_headers, session, tmp_path: Path, monkeypatch
):
    # Redirect logs_path so snapshots stay inside tmp_path
    from apps.api.routes import snapshot as snapshot_route

    real_get_settings = snapshot_route.get_effective_settings

    async def patched_settings(db):
        s = await real_get_settings(db)
        return s.model_copy(
            update={"logs_path": tmp_path, "media_library_path": tmp_path / "lib"}
        )

    monkeypatch.setattr(snapshot_route, "get_effective_settings", patched_settings)

    # Seed one valid curated movie
    movie = MediaItem(
        title="盗梦空间",
        original_title="Inception",
        year=2010,
        media_type=MediaType.movie,
        tmdb_id="27205",
        poster_path="/edv5CZvWj09upOsy2Y6IwDhK8bt.jpg",
        status=ItemStatus.active,
        extra_meta=json.dumps(
            {"content_kind": "movie", "metadata_hydrated": True},
            ensure_ascii=False,
        ),
    )
    session.add(movie)
    await session.flush()
    mf = MediaFile(
        media_item_id=movie.id,
        filename="Inception.2010.2160p.mkv",
        file_size=40 * 1024**3,
        resolution="2160p / 4K",
        status=ItemStatus.active,
    )
    session.add(mf)
    await session.flush()
    session.add(
        MediaSource(
            media_file_id=mf.id,
            provider="quark",
            share_url="https://pan.quark.cn/s/snaptest12345",
            share_id="snaptest12345",
            share_file_id="fid_snap_1",
            priority=1,
            status=SourceStatus.available,
        )
    )
    session.add(
        CatalogTarget(
            media_type=MediaType.movie,
            tmdb_id="27205",
            title="盗梦空间",
            year=2010,
            source="douban_top250",
            source_rank=9,
            collection_ranks=json.dumps({"douban_top250": 9}),
            status=CatalogTargetStatus.matched,
            matched_media_item_id=movie.id,
        )
    )
    await session.commit()

    # Unauthenticated access must fail
    unauth = await client.get("/api/v1/catalog/snapshots")
    assert unauth.status_code == 401

    # Export curated snapshot
    exp = await client.post(
        "/api/v1/catalog/snapshots/export",
        headers=auth_headers,
        json={"scope": "curated", "include_search_index": True, "include_credits": True},
    )
    assert exp.status_code == 200, exp.text
    exp_body = exp.json()
    assert exp_body["audit_passed"] is True
    assert exp_body["counts"]["media_item"] == 1
    filename = exp_body["filename"]
    assert filename.endswith(".swsnap.gz")

    # List snapshots shows the exported file without leaking absolute server paths
    listed = await client.get("/api/v1/catalog/snapshots", headers=auth_headers)
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["filename"] == filename
    assert str(tmp_path) not in listed.text

    # Download snapshot bytes
    dl = await client.get(
        f"/api/v1/catalog/snapshots/{filename}/download",
        headers=auth_headers,
    )
    assert dl.status_code == 200
    archive_bytes = dl.content
    assert archive_bytes[:2] == b"\x1f\x8b"

    # Path traversal must be rejected
    bad_dl = await client.get(
        "/api/v1/catalog/snapshots/..%2Fsecret.swsnap.gz/download",
        headers=auth_headers,
    )
    assert bad_dl.status_code in {400, 404}

    # Wipe catalog rows and upload-import the snapshot back
    for model in (CatalogTarget, MediaSource, MediaFile, MediaItem):
        await session.execute(delete(model))
    await session.commit()

    imp = await client.post(
        "/api/v1/catalog/snapshots/import",
        headers=auth_headers,
        files={"file": (filename, archive_bytes, "application/gzip")},
        data={"import_search_index": "true", "publish": "true", "publish_sync": "true"},
    )
    assert imp.status_code == 200, imp.text
    assert imp.json()["imported"]["media_item"] == 1
    assert imp.json()["imported"]["media_source"] == 1
    assert imp.json()["published"]["strm_files"] >= 1

    # Delete local snapshot works
    deleted = await client.delete(
        f"/api/v1/catalog/snapshots/{filename}",
        headers=auth_headers,
    )
    assert deleted.status_code == 200
    listed_after = await client.get("/api/v1/catalog/snapshots", headers=auth_headers)
    assert listed_after.json()["items"] == []


def test_companion_clip_filter_and_hot_target_fast_retry():
    from datetime import timedelta
    from internal.discovery.resource_matching import is_companion_video_path
    from internal.discovery.supplement import _retry_at

    assert is_companion_video_path("片头(一).mp4") is True
    assert is_companion_video_path("新聊斋/片尾曲.mkv") is True
    assert is_companion_video_path("01.无片头无水印.4K.mp4") is False
    assert is_companion_video_path("X 亲斤.聊 Z.Z/4K SDR/23.mkv") is False

    now = datetime.now(timezone.utc)
    hot_target = CatalogTarget(
        media_type=MediaType.tv,
        tmdb_id="284200",
        title="新聊斋",
        year=2026,
        source="douban_hot",
        status=CatalogTargetStatus.not_found,
    )
    # Hot targets cap not_found retry backoff at 24h (6h -> 12h -> 24h)
    r1 = _retry_at(1, target=hot_target) - now
    r3 = _retry_at(3, target=hot_target) - now
    r6 = _retry_at(6, target=hot_target) - now
    assert timedelta(hours=5, minutes=50) <= r1 <= timedelta(hours=6, minutes=10)
    assert timedelta(hours=23, minutes=50) <= r3 <= timedelta(hours=24, minutes=10)
    assert timedelta(hours=23, minutes=50) <= r6 <= timedelta(hours=24, minutes=10)

    # Regular archive/repair targets keep exponential multi-day backoff
    cold_target = CatalogTarget(
        media_type=MediaType.movie,
        tmdb_id="10001",
        title="冷门旧片",
        year=1995,
        source="repair",
        status=CatalogTargetStatus.not_found,
    )
    c3 = _retry_at(3, target=cold_target) - now
    assert c3 >= timedelta(days=3, hours=23)

