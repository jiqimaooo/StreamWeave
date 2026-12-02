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
