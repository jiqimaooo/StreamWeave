"""Tests for admin console security, observability, batch operations, and API enhancements."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from internal.db.models import (
    AuditLog,
    Incident,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SearchSourceChannel,
    SourceStatus,
    SystemEvent,
)
from internal.incidents import record_incident, save_notification_config, send_test_notification


@pytest.mark.asyncio
async def test_logout_revokes_current_token_and_records_audit(client, auth_headers, session):
    me_before = await client.get("/api/v1/auth/me", headers=auth_headers)
    assert me_before.status_code == 200

    logged_out = await client.post("/api/v1/auth/logout", headers=auth_headers)
    assert logged_out.status_code == 200
    assert logged_out.json() == {"ok": True}

    me_after = await client.get("/api/v1/auth/me", headers=auth_headers)
    assert me_after.status_code == 401

    audits = (await session.execute(select(AuditLog).where(AuditLog.action == "auth.logout"))).scalars().all()
    assert len(audits) == 1
    assert audits[0].actor == "admin"


@pytest.mark.asyncio
async def test_change_password_invalidates_old_tokens_and_issues_fresh_token(client, auth_headers, session):
    resp = await client.post(
        "/api/v1/auth/change-password",
        headers=auth_headers,
        json={
            "current_password": "test-admin-password-1234",
            "new_password": "BrandNewSecurePassword!2026",
        },
    )
    if resp.status_code == 400:
        # In test fixtures default admin password may be "admin123"
        resp = await client.post(
            "/api/v1/auth/change-password",
            headers=auth_headers,
            json={
                "current_password": "admin123",
                "new_password": "BrandNewSecurePassword!2026",
            },
        )
    assert resp.status_code == 200, resp.text
    new_token = resp.json()["access_token"]

    old_me = await client.get("/api/v1/auth/me", headers=auth_headers)
    assert old_me.status_code == 401

    new_me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_token}"})
    assert new_me.status_code == 200
    assert new_me.json()["username"] == "admin"


@pytest.mark.asyncio
async def test_sliding_access_token_renews_and_shares_session_revocation(client, session):
    import time
    from internal.security.auth import (
        REFRESHED_TOKEN_HEADER,
        create_access_token,
        decode_access_token,
    )

    now = int(time.time())
    # 模拟 2 小时前签发、剩余约 28 天的旧令牌（超过 1 小时续期间隔）
    aging_token = create_access_token(
        "admin",
        extra={
            "iat": now - 7200,
            "exp": now + 28 * 86400,
        },
    )
    aging_payload = decode_access_token(aging_token)

    me_resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {aging_token}"})
    assert me_resp.status_code == 200
    refreshed = me_resp.headers.get(REFRESHED_TOKEN_HEADER)
    assert refreshed, "Expected sliding token renewal header"

    refreshed_payload = decode_access_token(refreshed)
    assert refreshed_payload["sub"] == "admin"
    assert refreshed_payload["jti"] == aging_payload["jti"]
    assert refreshed_payload["exp"] > aging_payload["exp"] + 86400

    # 使用刚续签的令牌立即再次请求，未满续期间隔不应重复重签
    second_resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {refreshed}"})
    assert second_resp.status_code == 200
    assert second_resp.headers.get(REFRESHED_TOKEN_HEADER) is None

    # 登出后，同会话的新旧令牌应一并失效
    logout_resp = await client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {refreshed}"})
    assert logout_resp.status_code == 200
    assert logout_resp.headers.get(REFRESHED_TOKEN_HEADER) is None

    after_old = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {aging_token}"})
    after_new = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {refreshed}"})
    assert after_old.status_code == 401
    assert after_new.status_code == 401


@pytest.mark.asyncio
async def test_dashboard_summary_and_settings_runtime_metadata(client, auth_headers, session):
    await record_incident(
        session,
        kind="quark_auth",
        dedup_key="quark:cookie_expired",
        title="夸克过期",
        message="cookie expired",
        fingerprint="test-fp-1",
    )
    await session.commit()

    summary = await client.get("/api/v1/dashboard/summary", headers=auth_headers)
    assert summary.status_code == 200
    payload = summary.json()
    assert payload["open_incidents_count"] >= 1
    assert payload["quark_cookie_expired"] is True
    assert "worker" in payload
    assert "active_tasks" in payload

    settings_resp = await client.get("/api/v1/settings", headers=auth_headers)
    assert settings_resp.status_code == 200
    assert "runtime" in settings_resp.json()
    assert "quark_adapter_mode" in settings_resp.json()["runtime"]


@pytest.mark.asyncio
async def test_incidents_filtering_batch_and_draft_test_notification(client, auth_headers, session):
    inc1 = await record_incident(
        session, kind="task_failure", dedup_key="batch:1", title="失败1", message="m1", fingerprint="1", severity="error"
    )
    inc2 = await record_incident(
        session, kind="playback_health", dedup_key="batch:2", title="警告2", message="m2", fingerprint="2", severity="warning"
    )
    await session.commit()

    filtered = await client.get("/api/v1/incidents?status=open&kind=playback_health&severity=warning", headers=auth_headers)
    assert filtered.status_code == 200
    assert [row["id"] for row in filtered.json()["items"]] == [inc2.id]

    batch = await client.post(
        "/api/v1/incidents/batch",
        headers=auth_headers,
        json={"action": "resolve", "ids": [inc1.id, inc2.id]},
    )
    assert batch.status_code == 200
    assert batch.json()["updated"] == 2

    await save_notification_config(session, enabled=False, webhook_url="https://old.example/hook")
    await session.commit()
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    res = await send_test_notification(
        session,
        override_config={"channel_type": "webhook", "webhook_url": "https://draft.example/hook"},
        transport=httpx.MockTransport(handler),
    )
    assert res["ok"] is True
    assert captured == ["https://draft.example/hook"]


@pytest.mark.asyncio
async def test_system_event_facets_and_media_type_health_filters(client, auth_headers, session):
    session.add(
        SystemEvent(level="info", module="custom_mod", event_type="demo.ev", task_key="tmdb_sync", message="hello_world 100%")
    )
    item = MediaItem(id="filter-item-1", title="测试动漫", media_type=MediaType.anime, status=ItemStatus.active)
    mf = MediaFile(id="filter-file-1", media_item_id=item.id, filename="ep01.mkv", status=ItemStatus.active, health_status="warning", resolution="2160p")
    ms = MediaSource(id="filter-src-1", media_file_id=mf.id, share_url="https://pan.quark.cn/s/demo1", share_file_id="fid1", status=SourceStatus.available)
    session.add_all([item, mf, ms])
    await session.commit()

    facets = await client.get("/api/v1/system/events/facets", headers=auth_headers)
    assert facets.status_code == 200
    assert "custom_mod" in facets.json()["modules"]
    assert any(t["key"] == "tmdb_sync" for t in facets.json()["tasks"])

    media = await client.get("/api/v1/media/items?media_type=anime&health=warning", headers=auth_headers)
    assert media.status_code == 200
    assert media.json()["total"] == 1
    assert media.json()["items"][0]["warning_file_count"] == 1
    assert media.json()["items"][0]["resolution"] == "2160p"


@pytest.mark.asyncio
async def test_search_sources_batch_custom_crud_and_export(client, auth_headers, session):
    add_resp = await client.post(
        "/api/v1/search-sources/custom/channels",
        headers=auth_headers,
        json={"channel_id": "@demo_custom_ch", "name": "自建频道"},
    )
    assert add_resp.status_code == 200
    channels = add_resp.json()["channels"]
    assert len(channels) == 1
    ch_id = channels[0]["id"]

    row = await session.get(SearchSourceChannel, ch_id)
    assert row is not None
    row.health_status = "unhealthy"
    await session.commit()

    batch = await client.patch(
        "/api/v1/search-sources/channels/batch",
        headers=auth_headers,
        json={"provider": "custom", "enabled": False, "health_status": "unhealthy"},
    )
    assert batch.status_code == 200
    assert batch.json()["updated"] == 1

    exported = await client.get("/api/v1/search-sources/export?provider=custom", headers=auth_headers)
    assert exported.status_code == 200
    assert "demo_custom_ch" in exported.text

    deleted = await client.delete(f"/api/v1/search-sources/custom/channels/{ch_id}", headers=auth_headers)
    assert deleted.status_code == 200
    assert deleted.json()["channels"] == []


@pytest.mark.asyncio
async def test_local_first_poster_endpoint_and_signature_guard(client, auth_headers, session):
    from internal.config.settings import get_settings
    from internal.generator.catalog_generator import CatalogGenerator

    settings = get_settings()
    item = MediaItem(
        id="item-local-poster-1",
        media_type=MediaType.movie,
        title="本地海报测试电影",
        year=2025,
        tmdb_id="889900",
        poster_path="https://image.tmdb.org/t/p/original/demo.jpg",
        status=ItemStatus.active,
        extra_meta='{"region":"华语","artwork_cached":true}',
    )
    session.add(item)
    await session.commit()

    # 在本地 STRM 影片目录放置 poster.jpg，验证接口优先读本地不走外网
    import shutil

    folder = CatalogGenerator(session, settings)._artwork_folder(item)
    folder.mkdir(parents=True, exist_ok=True)
    tiny_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    try:
        (folder / "poster.jpg").write_bytes(tiny_jpeg)

        listing = await client.get("/api/v1/media/items?query=本地海报测试电影", headers=auth_headers)
        assert listing.status_code == 200
        poster_url = listing.json()["items"][0]["poster_url"]
        assert poster_url and poster_url.startswith("/api/v1/media/items/item-local-poster-1/poster?")

        # 无签名且无鉴权头时拒绝访问
        unauth = await client.get(f"/api/v1/media/items/{item.id}/poster")
        assert unauth.status_code == 401

        # 凭列表返回的签名 URL 直接命中本地 STRM poster.jpg
        served = await client.get(poster_url)
        assert served.status_code == 200
        assert served.headers.get("x-poster-source") == "local-strm"
        assert served.content == tiny_jpeg
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.asyncio
async def test_directory_conflicts_multi_strategy_and_batch_resolve(client, auth_headers, session):
    from internal.config.settings import get_settings
    from internal.db.models import ResourceRejection
    from internal.failures.registry import FailureRegistry
    from internal.generator.catalog_generator import CatalogGenerator

    settings = get_settings()
    owner = MediaItem(
        id="conflict-owner-1",
        media_type=MediaType.movie,
        title="破冰测试",
        year=2023,
        tmdb_id="1216756",
        status=ItemStatus.active,
        extra_meta='{"metadata_hydrated":true,"region":"其他"}',
    )
    owner_file = MediaFile(
        id="conflict-owner-file-1",
        media_item_id=owner.id,
        filename="聊天万能开场白教程.mp4",
        status=ItemStatus.active,
    )
    owner_src = MediaSource(
        id="conflict-owner-src-1",
        media_file_id=owner_file.id,
        share_url="https://pan.quark.cn/s/junk-owner",
        share_file_id="fid-junk-owner",
        status=SourceStatus.available,
    )
    newcomer = MediaItem(
        id="conflict-new-1",
        media_type=MediaType.movie,
        title="破冰测试",
        year=2023,
        tmdb_id="965642",
        status=ItemStatus.active,
        extra_meta='{"metadata_hydrated":true,"region":"其他"}',
    )
    new_file = MediaFile(
        id="conflict-new-file-1",
        media_item_id=newcomer.id,
        filename="DAY1：解风情聊天课程.mp4",
        status=ItemStatus.active,
    )
    new_src = MediaSource(
        id="conflict-new-src-1",
        media_file_id=new_file.id,
        share_url="https://pan.quark.cn/s/junk-new",
        share_file_id="fid-junk-new",
        status=SourceStatus.available,
    )
    session.add_all([owner, owner_file, owner_src, newcomer, new_file, new_src])
    await session.commit()

    # 先发布原占用者，再登记新条目的生成冲突记录
    gen = CatalogGenerator(session, settings)
    await gen.generate_all(item_ids={owner.id}, fetch_episode_metadata=False)
    FailureRegistry(settings).record(
        "generate",
        f"media_item:{newcomer.id}",
        newcomer.title,
        "发布目录已属于其他媒体条目",
        detail={"media_item_id": newcomer.id},
    )

    resp = await client.get("/api/v1/media/conflicts", headers=auth_headers)
    assert resp.status_code == 200
    rows = resp.json()["items"]
    assert len(rows) == 1
    assert rows[0]["recommended_action"] == "delete_both"
    assert rows[0]["conflict_item"]["filenames"] == ["DAY1：解风情聊天课程.mp4"]
    assert rows[0]["existing_owner"]["filenames"] == ["聊天万能开场白教程.mp4"]

    batch = await client.post(
        "/api/v1/media/conflicts/resolve-batch",
        headers=auth_headers,
        json={"decisions": [{"media_item_id": newcomer.id, "action": "delete_both"}]},
    )
    assert batch.status_code == 200
    assert batch.json()["succeeded"] == 1

    await session.refresh(owner)
    await session.refresh(newcomer)
    assert owner.status == ItemStatus.invalid
    assert newcomer.status == ItemStatus.invalid
    rejections = (await session.execute(select(ResourceRejection))).scalars().all()
    assert {"https://pan.quark.cn/s/junk-owner", "https://pan.quark.cn/s/junk-new"}.issubset(
        {r.share_url for r in rejections}
    )

    after = await client.get("/api/v1/media/conflicts", headers=auth_headers)
    assert after.status_code == 200
    assert after.json()["items"] == []


@pytest.mark.asyncio
async def test_quark_share_guard_403_backoff_and_circuit_breaker(monkeypatch):
    from adapters.quark import share_guard

    share_guard.reset_share_guard()
    monkeypatch.setattr(share_guard, "THROTTLE_BACKOFF_SECONDS", (0.01, 0.01))
    monkeypatch.setattr(share_guard, "CIRCUIT_OPEN_SECONDS", 60.0)
    try:
        assert share_guard.record_share_throttle(403) is False
        assert share_guard.record_share_throttle(403) is False
        assert share_guard.is_share_circuit_open() is False
        assert share_guard.record_share_throttle(403) is True
        assert share_guard.is_share_circuit_open() is True
        with pytest.raises(share_guard.QuarkShareThrottled):
            async with share_guard.share_request():
                pass
        # An in-flight success during an active circuit breaker must NOT prematurely close it.
        share_guard.record_share_success()
        assert share_guard.is_share_circuit_open() is True
        # Once the circuit deadline has elapsed, a real success closes and resets throttle state.
        share_guard._state()["circuit_until"] = 0.0
        share_guard._state()["cooldown_until"] = 0.0
        share_guard.record_share_success()
        assert share_guard.is_share_circuit_open() is False
    finally:
        share_guard.reset_share_guard()


@pytest.mark.asyncio
async def test_tmdb_sync_continues_publication_when_supplement_fails(session):
    from unittest.mock import AsyncMock
    from internal.library_maintenance import _run_workflow
    from internal.monitoring import ensure_task_states

    await ensure_task_states(session)
    await session.commit()
    sync_op = AsyncMock(return_value={"completed": 10, "total": 10, "success": 10})
    supp_op = AsyncMock(return_value={"status": "failed", "failed": 10, "phase": "夸克 403 限流"})
    pub_op = AsyncMock(return_value={"success": 5, "failed": 0, "paths": []})
    ref_op = AsyncMock(return_value={"success": 1})

    outcome = await _run_workflow(
        "tmdb_sync",
        {"synchronize": sync_op, "supplement": supp_op, "publication": pub_op, "refresh": ref_op},
        continue_on_partial_stages={"supplement"},
    )
    assert outcome["status"] == "partial"
    pub_op.assert_awaited_once()
    ref_op.assert_awaited_once()
