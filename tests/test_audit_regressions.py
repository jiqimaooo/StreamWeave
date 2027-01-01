"""Regression tests covering critical security, stability, and recall fixes from the full code audit."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from internal.common.paths import ensure_within, sanitize_name
from internal.db.models import (
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaType,
    TaskState,
)


def test_ensure_within_rejects_sibling_prefix_escape(tmp_path: Path):
    base = tmp_path / "media"
    evil = tmp_path / "media_evil" / "secret.mkv"
    good = base / "movies" / "demo.mkv"
    base.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError):
        ensure_within(base, evil)
    assert ensure_within(base, good) == good.resolve()


def test_sanitize_name_strips_control_characters():
    cleaned = sanitize_name("电影\x00\x07\x1f测试\x7f名")
    assert "\x00" not in cleaned
    assert "\x07" not in cleaned
    assert "\x1f" not in cleaned
    assert "\x7f" not in cleaned
    assert "电影" in cleaned and "测试" in cleaned


@pytest.mark.asyncio
async def test_mock_quark_route_returns_404_when_not_in_mock_mode(client, monkeypatch):
    from internal.config.settings import get_settings

    monkeypatch.setenv("QUARK_ADAPTER_MODE", "direct")
    get_settings.cache_clear()
    try:
        resp = await client.get("/api/v1/mock-quark/stream/test-file")
        assert resp.status_code == 404
    finally:
        monkeypatch.delenv("QUARK_ADAPTER_MODE", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_maintenance_repair_rejects_empty_finding_ids(client, auth_headers):
    resp = await client.post(
        "/api/v1/maintenance/resource-match-audit/repair",
        headers=auth_headers,
        json={"finding_ids": [], "confirm": True},
    )
    assert resp.status_code == 422


def test_dedup_media_content_key_preserves_episodic_documentary():
    from internal.catalog.dedup import media_content_key

    item = MediaItem(id="doc-1", media_type=MediaType.documentary, title="地球脉动")
    ep1 = MediaEpisode(id="ep-1", media_item_id="doc-1", season_number=1, episode_number=1)
    ep2 = MediaEpisode(id="ep-2", media_item_id="doc-1", season_number=1, episode_number=2)
    f1 = MediaFile(id="f-1", media_item_id="doc-1", episode_id="ep-1", filename="S01E01.mkv")
    f1.episode = ep1
    f2 = MediaFile(id="f-2", media_item_id="doc-1", episode_id="ep-2", filename="S01E02.mkv")
    f2.episode = ep2
    assert media_content_key(f1, item) == "S01E001"
    assert media_content_key(f2, item) == "S01E002"
    assert media_content_key(f1, item) != media_content_key(f2, item)


def test_unix_cron_day_of_week_maps_sunday_zero_and_seven():
    from internal.monitoring import task_next_run_at

    # 2026-08-01 is Saturday; next Sunday 08:00 CST (00:00 UTC) is 2026-08-02.
    now = datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)
    for expr in ("0 8 * * 0", "0 8 * * 7"):
        state = TaskState(
            key="tmdb_sync",
            label="测试",
            schedule_type="cron",
            schedule_start_at=now,
            cron_expression=expr,
        )
        nxt = task_next_run_at(state, now=now)
        assert nxt.weekday() == 6  # Sunday in UTC/CST (2026-08-02 00:00Z == 08:00+08)
        assert nxt == datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_update_task_progress_clamps_int4_and_truncates_phase(session):
    from internal.monitoring import ensure_task_states, update_task_progress

    await ensure_task_states(session)
    await session.commit()
    huge_phase = "很长的阶段说明" * 100
    await update_task_progress(
        session,
        "tmdb_sync",
        phase=huge_phase,
        completed=9_999_999_999,
        total=9_999_999_999,
        success_count=9_999_999_999,
        failure_count=9_999_999_999,
        duration_seconds=0.001,
    )
    await session.commit()
    state = await session.get(TaskState, "tmdb_sync")
    assert state is not None
    assert len(state.phase) <= 256
    assert state.completed == 2_147_483_647
    assert state.total == 2_147_483_647
    assert state.success_count == 2_147_483_647
    assert state.failure_count == 2_147_483_647
    assert state.rate_per_hour == 2_147_483_647


def test_media_quality_guards_against_collection_remux_inflation_and_ts_false_positive():
    from internal.discovery.media_quality import is_degraded_release, parse_specs

    # Small 10GB file inside a "4K原盘REMUX" post must NOT be inflated to 4K REMUX.
    specs = parse_specs(
        "Movie.2024.1080p.WEB-DL.mkv",
        "",
        10 * 1024**3,
        context="电影合集 4K原盘REMUX 收藏版",
    )
    assert specs["resolution"] == "1080p"
    assert specs["source"] != "REMUX"

    # .ts extension and Traditional Chinese subtitle tag must NOT be treated as Telesync camrip.
    assert is_degraded_release("Concert.2024.1080p.BluRay.ts") is False
    assert is_degraded_release("Movie.2024.1080p.SC&TC.mkv") is False
    assert is_degraded_release("Movie.2024.HDCAM.mp4") is True
    assert is_degraded_release("Movie.2024.抢先版.mp4") is True


def test_media_validation_allows_bdav_m2ts_starting_with_bm_bytes():
    from internal.media_validation import validate_video_header

    # First 4 bytes are arrival timestamp (b"BM\x00\x01"), 5th byte is 0x47 MPEG-TS sync byte.
    bdav_header = b"BM\x00\x01\x47\x40\x00\x10" + b"\x00" * 56
    status, _ = validate_video_header("00001.m2ts", bdav_header)
    assert status == "valid"

    # Genuine BMP image header with reserved bytes 6..10 == 0 must still be rejected for MKV.
    real_bmp = b"BM\x36\x00\x00\x00\x00\x00\x00\x00\x36\x00\x00\x00" + b"\x00" * 50
    bmp_status, _ = validate_video_header("fake.mkv", real_bmp)
    assert bmp_status == "invalid"


def test_resource_matching_short_dotted_english_cjk_suffix_and_novelist():
    from internal.discovery.resource_matching import (
        candidate_has_excluded_content,
        resource_text_contains_alias,
    )

    assert resource_text_contains_alias("E.T. the Extra-Terrestrial (1982) 4K", "E.T.") is True
    assert resource_text_contains_alias("A.I. Artificial Intelligence 2001", "A.I.") is True
    assert resource_text_contains_alias("Planet Earth 2006", "E.T.") is False
    assert resource_text_contains_alias("狂飙全集 4K 国语中字", "狂飙") is True
    assert resource_text_contains_alias("狂飙突进的历史故事", "狂飙") is False
    assert candidate_has_excluded_content("《刺杀小说家》2021 4K HDR 蓝光原盘") is False
    assert candidate_has_excluded_content("《三体》全集有声小说 MP3") is True


@pytest.mark.asyncio
async def test_incidents_auth_error_precision_wecom_utf8_and_business_error(session):
    from internal.incidents import (
        build_channel_request,
        deliver_notifications,
        is_quark_auth_error,
        record_incident,
        save_notification_config,
    )

    assert is_quark_auth_error("share id 31001abc failed with timeout") is False
    assert is_quark_auth_error('Quark error {"code": 31001, "message": "need login"}') is True

    _, wecom_payload, _ = build_channel_request(
        {"channel_type": "wecom", "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"},
        event="test",
        title="中文告警标题",
        message="中文内容" * 1500,
    )
    assert len(wecom_payload["markdown"]["content"].encode("utf-8")) <= 4000

    await save_notification_config(
        session,
        enabled=True,
        channel_type="feishu",
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-key",
    )
    row = await record_incident(
        session,
        kind="system",
        dedup_key="test:feishu_biz_err",
        title="测试业务错误",
        message="内容",
        fingerprint="fp-biz-1",
    )

    def biz_fail(request: httpx.Request) -> httpx.Response:
        # HTTP 200 with non-zero business code must be marked failed/retry.
        return httpx.Response(200, json={"code": 19021, "msg": "sign match fail"})

    res = await deliver_notifications(session, transport=httpx.MockTransport(biz_fail))
    assert res["sent"] == 0
    assert res["failed"] == 1
    assert row.notification_status == "retry"
    assert "19021" in (row.notification_error or "")


@pytest.mark.asyncio
async def test_emby_proxy_safe_streaming_response_always_closes_upstream():
    from apps.emby_proxy.main import _SafeStreamingResponse

    closed = False

    class _FakeUpstream:
        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def _failing_gen():
        yield b"chunk1"
        raise ConnectionResetError("client disconnected")

    resp = _SafeStreamingResponse(_failing_gen(), upstream_resp=_FakeUpstream(), status_code=200)

    async def _receive():
        await asyncio.Future()
        return {"type": "http.disconnect"}

    async def _send(message):
        pass

    with pytest.raises((ConnectionResetError, BaseExceptionGroup)):
        await resp({"type": "http"}, _receive, _send)
    assert closed is True


@pytest.mark.asyncio
async def test_directed_partial_publish_registers_catalog_target_with_matched_media_item_id(session):
    from sqlalchemy import select
    from internal.db.models import CatalogTarget, CatalogTargetStatus, MediaSource, SourceStatus
    from internal.discovery.directed_application import _refresh_publishable_state

    item = MediaItem(
        id="anime-wdqk-1",
        media_type=MediaType.anime,
        title="武动乾坤",
        year=2019,
        tmdb_id="88001",
        status=ItemStatus.active,
        extra_meta=json.dumps({"expected_episode_count": 2}),
    )
    ep1 = MediaEpisode(id="ep-wdqk-1", media_item_id=item.id, season_number=1, episode_number=1)
    f1 = MediaFile(id="f-wdqk-1", media_item_id=item.id, episode_id=ep1.id, filename="S01E01.mkv", status=ItemStatus.active)
    s1 = MediaSource(
        id="s-wdqk-1",
        media_file_id=f1.id,
        share_url="https://pan.quark.cn/s/demo123",
        share_file_id="fid-1",
        status=SourceStatus.available,
    )
    session.add_all([item, ep1, f1, s1])
    await session.flush()

    await _refresh_publishable_state(session, item, allow_partial=True)
    await session.commit()

    target = await session.scalar(
        select(CatalogTarget).where(CatalogTarget.media_type == MediaType.anime, CatalogTarget.tmdb_id == "88001")
    )
    assert target is not None
    assert target.matched_media_item_id == item.id
    assert target.status == CatalogTargetStatus.pending
    assert target.source == "directed_partial"
