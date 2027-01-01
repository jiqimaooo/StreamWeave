from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select

from internal.db.models import (
    CatalogTarget, CatalogTargetStatus, Incident, ItemStatus, MediaFile, MediaItem, MediaSource,
    MediaType, SourceStatus, SystemSetting, TaskState, WatchlistEntry,
)
from internal.incidents import (
    CONFIG_KEY, deliver_notifications, notification_config, record_incident,
    resolve_incident, save_notification_config, sync_incidents, validate_webhook_url,
)
from internal.watchlist import request_search, subscribe, sync_watchlist, unsubscribe, watchlist_payload


async def _subscription(session, tmdb_id="123"):
    return await subscribe(session, tmdb_id=tmdb_id, media_type=MediaType.movie,
                           details={"id": int(tmdb_id), "title": "测试电影", "release_date": "2025-01-01"})


@pytest.mark.asyncio
async def test_subscription_reuses_catalog_retry_history_and_is_idempotent(session):
    target = CatalogTarget(source="tmdb_trending", media_type=MediaType.movie, title="已有电影",
                           tmdb_id="123", search_attempts=7, status=CatalogTargetStatus.not_found)
    session.add(target)
    await session.flush()
    entry, same_target = await _subscription(session)
    again, _ = await _subscription(session)
    assert same_target.id == target.id and again.id == entry.id
    assert target.search_attempts == 7 and target.source == "tmdb_trending"
    assert watchlist_payload(entry, target)["status"] == "waiting"
    await unsubscribe(session, entry, target)
    assert target.status == CatalogTargetStatus.not_found
    assert await session.get(CatalogTarget, target.id) is target


@pytest.mark.asyncio
async def test_unsubscribe_stops_only_watchlist_created_target_without_deletion(session):
    entry, target = await _subscription(session)
    assert target.year == 2025
    await unsubscribe(session, entry, target)
    assert target.status == CatalogTargetStatus.skipped
    assert await session.get(CatalogTarget, target.id) is not None
    entry, target = await _subscription(session)
    assert target.status == CatalogTargetStatus.pending


@pytest.mark.asyncio
async def test_search_now_reuses_supplement_manual_run_even_when_schedule_paused(session):
    entry, target = await _subscription(session)
    entry.paused = True
    task = TaskState(key="catalog_supplement", label="资源补库", paused=True)
    session.add(task)
    await session.flush()
    await request_search(session, entry, target)
    assert not entry.paused and task.run_requested and task.paused
    assert target.next_search_at <= datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_found_subscription_notifies_once_and_keeps_media_on_remove(session):
    item = MediaItem(media_type=MediaType.movie, title="测试电影", tmdb_id="123", status=ItemStatus.active)
    session.add(item)
    await session.flush()
    file = MediaFile(media_item_id=item.id, filename="test.mp4", status=ItemStatus.active)
    session.add(file)
    await session.flush()
    session.add(MediaSource(media_file_id=file.id, status=SourceStatus.available, share_file_id="file-1"))
    await session.flush()
    entry, target = await _subscription(session)
    assert watchlist_payload(entry, target)["status"] == "found"
    assert await sync_watchlist(session) == 1
    assert await sync_watchlist(session) == 0
    assert (await session.execute(select(func.count()).select_from(Incident))).scalar_one() == 1
    with pytest.raises(ValueError, match="已找到资源"):
        await request_search(session, entry, target)
    await unsubscribe(session, entry, target)
    assert await session.get(MediaItem, item.id) is item
    assert target.status == CatalogTargetStatus.matched


@pytest.mark.asyncio
async def test_watchlist_ignores_catalog_item_without_playable_source_and_drives_paused_schedule(session):
    item = MediaItem(media_type=MediaType.movie, title="错误资源已失效", tmdb_id="123", status=ItemStatus.active)
    task = TaskState(key="catalog_supplement", label="资源补库", paused=True)
    session.add_all([item, task])
    await session.flush()
    entry, target = await _subscription(session)
    assert target.status == CatalogTargetStatus.pending
    await sync_watchlist(session)
    assert task.run_requested and task.paused
    task.run_requested = False
    await sync_watchlist(session)
    assert not task.run_requested  # a failing pipeline must not hammer every poll
    entry.last_requested_at = datetime.now(timezone.utc) - timedelta(minutes=16)
    await sync_watchlist(session)
    assert task.run_requested
    entry.paused, task.run_requested = True, False
    entry.last_requested_at = None
    await sync_watchlist(session)
    assert not task.run_requested


@pytest.mark.asyncio
async def test_incident_dedup_resolution_and_new_evidence_reopens(session):
    kwargs = dict(kind="task_failure", dedup_key="task:one", title="失败", message="password=secret",
                  action_path="//external.invalid", context={"token": "top-secret"})
    row = await record_incident(session, **kwargs, fingerprint="run-1")
    assert row.notification_status == "disabled" and row.action_path is None
    assert "secret" not in row.message and "top-secret" not in row.context
    await resolve_incident(session, row.dedup_key)
    again = await record_incident(session, **kwargs, fingerprint="run-1")
    assert again.status == "resolved" and again.occurrences == 1
    again = await record_incident(session, **kwargs, fingerprint="run-2")
    assert again.status == "open" and again.occurrences == 2


@pytest.mark.asyncio
async def test_task_and_playback_incidents_reconcile_when_recovered(session):
    task = TaskState(key="test_task", label="测试任务", status="failed", phase="第三方连接超时", last_finished_at=datetime.now(timezone.utc))
    item = MediaItem(media_type=MediaType.movie, title="测试电影")
    session.add_all([task, item])
    await session.flush()
    file = MediaFile(media_item_id=item.id, filename="test.mp4", health_status="warning",
                     health_detail=json.dumps({"summary": "视频时间戳异常"}), health_checked_at=datetime.now(timezone.utc))
    session.add(file)
    await session.flush()
    assert await sync_incidents(session) == 2
    await sync_incidents(session)
    rows = (await session.execute(select(Incident))).scalars().all()
    assert len(rows) == 2 and all(row.occurrences == 1 for row in rows)
    assert any("视频时间戳异常" in row.message for row in rows)
    task.status, file.health_status = "success", "healthy"
    await sync_incidents(session)
    assert all(row.status == "resolved" for row in rows)


@pytest.mark.asyncio
async def test_health_incidents_scan_past_page_boundary_and_reconcile(session):
    item = MediaItem(media_type=MediaType.tv, title="多集健康检查")
    session.add(item)
    await session.flush()
    session.add_all([
        MediaFile(id=f"health-page-{index:04d}", media_item_id=item.id,
                  filename=f"episode-{index}.mkv", health_status="warning")
        for index in range(1001)
    ])
    await session.commit()

    assert await sync_incidents(session) == 1001
    await session.commit()
    assert await sync_incidents(session) == 1001
    rows = (await session.scalars(select(Incident))).all()
    assert len(rows) == 1001 and all(row.occurrences == 1 for row in rows)
    last = await session.scalar(select(Incident).where(
        Incident.dedup_key == "playback:health-page-1000",
    ))
    assert last is not None and last.status == "open"
    file = await session.get(MediaFile, "health-page-1000")
    file.health_status = "healthy"
    await sync_incidents(session)
    assert last.status == "resolved"
    file.health_status = "warning"
    file.health_checked_at = datetime.now(timezone.utc)
    await sync_incidents(session)
    assert last.status == "open" and last.occurrences == 2


@pytest.mark.asyncio
async def test_catalog_lock_does_not_block_incident_collection_or_delivery(session, monkeypatch):
    from apps.worker import main as worker
    import internal.catalog.coordination as coordination
    import internal.incidents as incidents
    import internal.watchlist as watchlist

    session.add(TaskState(key="blocked-workflow-test", label="测试失败", status="failed"))
    await session.commit()
    watchlist_ran, delivered = asyncio.Event(), asyncio.Event()

    async def no_redis():
        return None

    async def sync_list(_session):
        watchlist_ran.set()
        await asyncio.Event().wait()

    async def deliver(db):
        row = await db.scalar(select(Incident).where(
            Incident.dedup_key == "task:blocked-workflow-test",
        ))
        assert row is not None and row.status == "open"
        delivered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(coordination, "get_redis_client", no_redis)
    monkeypatch.setattr(watchlist, "sync_watchlist", sync_list)
    monkeypatch.setattr(incidents, "deliver_notifications", deliver)
    tasks = []
    try:
        async with coordination.catalog_write():
            tasks = [
                asyncio.create_task(worker.watchlist_maintenance_loop()),
                asyncio.create_task(worker.workflow_maintenance_loop()),
            ]
            await asyncio.wait_for(delivered.wait(), timeout=2)
            assert not watchlist_ran.is_set()
        await asyncio.wait_for(watchlist_ran.wait(), timeout=2)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(task.cancelled() for task in tasks)


@pytest.mark.asyncio
async def test_webhook_secret_is_encrypted_and_disabled_never_sends(session):
    url = "https://notify.example/hook/private-token"
    await save_notification_config(session, enabled=False, webhook_url=url)
    stored = await session.get(SystemSetting, CONFIG_KEY)
    assert stored.is_secret and url not in stored.value
    assert (await notification_config(session))["webhook_url"] == url
    await record_incident(session, kind="test", dedup_key="test", title="测试", message="测试", fingerprint="1")
    def fail(request):
        raise AssertionError("Disabled notifications must not send")
    assert (await deliver_notifications(session, transport=httpx.MockTransport(fail)))["sent"] == 0


@pytest.mark.asyncio
async def test_webhook_retries_without_secret_leak_then_delivers_once(session):
    await save_notification_config(session, enabled=True, webhook_url="https://notify.example/private-token")
    row = await record_incident(session, kind="test", dedup_key="test", title="测试", message="测试", fingerprint="1")
    requests = []
    def unavailable(request):
        requests.append(request)
        return httpx.Response(503)
    result = await deliver_notifications(session, transport=httpx.MockTransport(unavailable))
    assert result["failed"] == 1 and row.notification_status == "retry"
    assert "private-token" not in row.notification_error
    assert (await deliver_notifications(session, transport=httpx.MockTransport(unavailable)))["failed"] == 0
    row.next_notification_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    def ok(request):
        requests.append(request)
        return httpx.Response(204)
    assert (await deliver_notifications(session, transport=httpx.MockTransport(ok)))["sent"] == 1
    assert (await deliver_notifications(session, transport=httpx.MockTransport(ok)))["sent"] == 0
    assert len(requests) == 2 and requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]


@pytest.mark.asyncio
async def test_webhook_does_not_follow_redirects_and_stops_after_five_attempts(session):
    await save_notification_config(session, enabled=True, webhook_url="https://notify.example/hook")
    row = await record_incident(session, kind="test", dedup_key="test", title="测试", message="测试", fingerprint="1")
    calls = []
    def redirect(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "http://other.example"})
    for _ in range(5):
        row.next_notification_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await deliver_notifications(session, transport=httpx.MockTransport(redirect))
    assert len(calls) == 5 and row.notification_status == "failed"


@pytest.mark.parametrize("url", ["file:///tmp/hook", "https://user:pass@example.com", "https://example.com/#fragment", "https://example.com:bad/hook"])
def test_invalid_webhook_configuration(url):
    with pytest.raises(ValueError):
        validate_webhook_url(url)


@pytest.mark.asyncio
async def test_inbox_routes_require_auth_and_hide_webhook_url(client, auth_headers):
    assert (await client.get("/api/v1/incidents")).status_code == 401
    response = await client.put("/api/v1/incidents/notifications", headers=auth_headers,
                                json={"enabled": True, "webhook_url": "https://notify.example/private-token"})
    assert response.status_code == 200
    assert "private-token" not in response.text
    result = await client.get("/api/v1/incidents/notifications", headers=auth_headers)
    assert result.json()["enabled"] and result.json()["url_configured"]
    assert "private-token" not in result.text


@pytest.mark.asyncio
async def test_watchlist_routes_pause_resume_and_keep_target(client, auth_headers, session):
    entry, target = await _subscription(session)
    await session.commit()
    url = f"/api/v1/watchlist/{entry.id}"
    paused = await client.post(url + "/pause", headers=auth_headers)
    assert paused.status_code == 200 and paused.json()["status"] == "paused"
    resumed = await client.post(url + "/resume", headers=auth_headers)
    assert resumed.status_code == 200 and resumed.json()["status"] == "waiting"
    assert (await client.delete(url, headers=auth_headers)).status_code == 200
    target_id = target.id
    session.expire_all()
    assert await session.get(CatalogTarget, target_id) is not None


@pytest.mark.asyncio
async def test_subscription_api_uses_tmdb_identity_instead_of_client_title(client, auth_headers, monkeypatch):
    from internal.discovery.tmdb import TMDBClient

    monkeypatch.setattr(TMDBClient, "configured", property(lambda self: True))
    async def details(self, media_type, tmdb_id):
        return {"id": int(tmdb_id), "title": "TMDB 真实标题", "release_date": "2025-01-01"}
    monkeypatch.setattr(TMDBClient, "details", details)
    response = await client.post("/api/v1/watchlist", headers=auth_headers,
                                 json={"tmdb_id": "123", "media_type": "movie", "title": "用户输入不是身份"})
    assert response.status_code == 200 and response.json()["title"] == "TMDB 真实标题"
    assert (await client.post("/api/v1/watchlist", headers=auth_headers,
                              json={"tmdb_id": "../../other", "media_type": "movie"})).status_code == 422


@pytest.mark.asyncio
async def test_incident_acknowledge_and_resolve_stop_pending_delivery(client, auth_headers, session):
    await save_notification_config(session, enabled=True, webhook_url="https://notify.example/hook")
    row = await record_incident(session, kind="test", dedup_key="test", title="测试", message="检查资源", fingerprint="1")
    await session.commit()
    base = f"/api/v1/incidents/{row.id}"
    response = await client.post(base + "/acknowledge", headers=auth_headers)
    assert response.status_code == 200 and response.json()["notification_status"] == "cancelled"
    response = await client.post(base + "/resolve", headers=auth_headers)
    assert response.status_code == 200 and response.json()["status"] == "resolved"
    assert (await client.get("/api/v1/incidents", headers=auth_headers)).json()["open_count"] == 0
    assert (await client.post(base + "/retry-notification", headers=auth_headers)).status_code == 409


@pytest.mark.asyncio
async def test_sync_incidents_resolves_completed_repair_and_matched_catalog_incidents(session):
    from internal.db.models import PlaybackRepairJob
    from internal.incidents import incident_payload

    item = MediaItem(media_type=MediaType.tv, title="自愈测试剧")
    session.add(item)
    await session.flush()
    f_done = MediaFile(media_item_id=item.id, filename="e01.mkv", status=ItemStatus.active)
    f_stop = MediaFile(media_item_id=item.id, filename="e02.mkv", status=ItemStatus.active)
    session.add_all([f_done, f_stop])
    await session.flush()
    now = datetime.now(timezone.utc)
    session.add_all([
        PlaybackRepairJob(media_file_id=f_done.id, status="success", next_retry_at=now),
        PlaybackRepairJob(media_file_id=f_stop.id, status="stopped", next_retry_at=now),
    ])
    t_matched = CatalogTarget(source="douban_hot", media_type=MediaType.tv, title="已补齐剧", tmdb_id="1001", status=CatalogTargetStatus.matched)
    t_pending = CatalogTarget(source="douban_hot", media_type=MediaType.tv, title="待补源剧", tmdb_id="1002", status=CatalogTargetStatus.pending)
    session.add_all([t_matched, t_pending])
    await session.flush()

    inc_done = await record_incident(
        session, kind="playback_repair", dedup_key=f"playback_repair:{f_done.id}",
        title="播放自动修复等待重试", message="TimeoutError", fingerprint="done-1",
        context={"media_file_id": f_done.id},
    )
    inc_stop = await record_incident(
        session, kind="playback_repair", dedup_key=f"playback_repair:{f_stop.id}",
        title="自动修复失败已停止", message="尚未找到可用资源", fingerprint="stop-1",
        context={"media_file_id": f_stop.id},
    )
    inc_cat_ok = await record_incident(
        session, kind="catalog_failure", dedup_key=f"catalog_failure:{t_matched.id}",
        title="自动补源等待重试：已补齐剧", message="上游验证暂不可用。ConnectError", fingerprint="cat-1",
        context={"target_id": t_matched.id},
    )
    inc_cat_wait = await record_incident(
        session, kind="catalog_failure", dedup_key=f"catalog_failure:{t_pending.id}",
        title="自动补源等待重试：待补源剧", message="上游验证暂不可用。ConnectError", fingerprint="cat-2",
        context={"target_id": t_pending.id},
    )
    await session.flush()

    payload_zh = incident_payload(inc_cat_wait)
    assert "ConnectError" not in payload_zh["message"]
    assert "上游验证暂不可用" in payload_zh["message"]

    await sync_incidents(session)
    assert inc_done.status == "resolved"
    assert inc_stop.status == "open"
    assert inc_cat_ok.status == "resolved"
    assert inc_cat_wait.status == "open"
