import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from apps.api.routes import dashboard
from apps.api.routes.dashboard import _scan_catalog
from internal.config.runtime import SECRET_KEYS
from internal.config.settings import Settings
from internal.db.models import SystemEvent, SystemSetting, TaskState
from internal.monitoring import recover_interrupted_tasks


def test_dashboard_catalog_counts_titles_not_episodes(tmp_path: Path):
    root = tmp_path / "STRM"
    paths = [
        root / "电影" / "电影甲 (2024)" / "{tmdb-1}" / "电影甲.strm",
        root / "电影" / "中国" / "电影乙 (2025)" / "电影乙.strm",
        root / "电视剧" / "长剧甲 (2025)" / "{tmdb-2}" / "Season 1" / "S01E01.strm",
        root / "电视剧" / "长剧甲 (2025)" / "{tmdb-2}" / "Season 1" / "S01E02.strm",
        root / "电视剧" / "韩国" / "长剧乙 (2026)" / "Season 1" / "S01E01.strm",
        root / "短剧" / "短剧甲" / "Season 1" / "S01E01.strm",
        root / "动漫" / "动漫甲" / "Season 1" / "S01E01.strm",
        root / "纪录片" / "纪录片甲" / "Season 1" / "S01E01.strm",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("https://example.invalid/video", encoding="utf-8")
    nfos = [
        root / "电影" / "电影甲 (2024)" / "movie.nfo",
        root / "电影" / "中国" / "电影乙 (2025)" / "movie.nfo",
        root / "电视剧" / "长剧甲 (2025)" / "tvshow.nfo",
        root / "电视剧" / "韩国" / "长剧乙 (2026)" / "tvshow.nfo",
        root / "短剧" / "短剧甲" / "tvshow.nfo",
        root / "动漫" / "动漫甲" / "tvshow.nfo",
        root / "纪录片" / "纪录片甲" / "tvshow.nfo",
    ]
    for path in nfos:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("<media />", encoding="utf-8")
    (root / "电视剧" / "空目录").mkdir(parents=True)

    categories, strm_count = _scan_catalog(root)
    assert strm_count == 8
    assert {row["key"]: row["count"] for row in categories} == {
        "movie": 2,
        "series": 2,
        "short_drama": 1,
        "anime": 1,
        "documentary": 1,
    }


@pytest.mark.asyncio
async def test_dashboard_uses_stale_snapshot_while_refreshing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "media-library" / "STRM"
    root.mkdir(parents=True)
    cached_categories = [
        {"key": "movie", "label": "电影", "count": 12},
        {"key": "series", "label": "剧集", "count": 8},
    ]
    (root.parent / dashboard.CATALOG_CACHE_FILENAME).write_text(
        json.dumps(
            {
                "root": str(root.resolve()),
                "scanned_at": time.time() - dashboard.CATALOG_CACHE_TTL_SECONDS - 1,
                "categories": cached_categories,
                "strm_count": 120,
            }
        ),
        encoding="utf-8",
    )
    refresh_started = threading.Event()
    allow_refresh = threading.Event()

    def slow_refresh(_root: Path):
        refresh_started.set()
        while not allow_refresh.is_set():
            time.sleep(0.001)
        return cached_categories, 120

    monkeypatch.setattr(dashboard, "_catalog_cache", None)
    monkeypatch.setattr(dashboard, "_catalog_refresh_task", None)
    monkeypatch.setattr(dashboard, "_refresh_catalog_cache", slow_refresh)

    started = time.perf_counter()
    categories, strm_count = await dashboard._catalog_stats(root)

    assert time.perf_counter() - started < 0.1
    assert categories == cached_categories
    assert strm_count == 120
    assert await asyncio.to_thread(refresh_started.wait, 1)
    allow_refresh.set()
    assert dashboard._catalog_refresh_task is not None
    await dashboard._catalog_refresh_task


@pytest.mark.asyncio
async def test_worker_restart_marks_stale_running_tasks_as_interrupted(session):
    state = TaskState(
        key="interrupted-test",
        label="测试任务",
        status="running",
        run_requested=True,
        retry_requested=True,
    )
    session.add(state)
    await session.commit()

    assert await recover_interrupted_tasks(session) == 1
    await session.commit()
    await session.refresh(state)

    assert state.status == "interrupted"
    assert state.phase == "任务所有权过期，等待下次运行"
    assert state.last_error == "Worker 未能续约，任务已中断"
    assert state.last_finished_at is not None
    assert state.run_requested is True
    assert state.retry_requested is True


@pytest.mark.asyncio
async def test_tasks_api_translates_legacy_worker_restart_error(
    client, auth_headers, session
):
    listed = await client.get("/api/v1/tasks", headers=auth_headers)
    assert listed.status_code == 200
    state = await session.get(TaskState, "catalog_metadata")
    assert state is not None
    state.last_error = "worker restarted before the task completed"
    await session.commit()

    listed = await client.get("/api/v1/tasks", headers=auth_headers)
    metadata = next(
        row for row in listed.json() if row["key"] == "catalog_metadata"
    )
    assert metadata["last_error"] == "Worker 重启前任务尚未完成"


@pytest.mark.asyncio
async def test_settings_secrets_are_encrypted_and_not_returned(
    client, auth_headers, session
):
    response = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={"values": {"quark_cookie": "secret-cookie", "play_url_cache_ttl": 123}},
    )
    assert response.status_code == 200, response.text
    quark = response.json()["groups"]["quark"]
    assert quark["quark_cookie"] == {
        "value": None,
        "configured": True,
        "secret": True,
    }
    assert quark["play_url_cache_ttl"]["value"] == 123
    row = await session.get(SystemSetting, "quark_cookie")
    assert row is not None and row.value != "secret-cookie" and row.is_secret
    assert (await session.execute(select(SystemEvent))).scalars().first() is not None

    revealed = await client.get("/api/v1/settings/quark/secrets", headers=auth_headers)
    assert revealed.status_code == 200
    assert revealed.json() == {"values": {"quark_cookie": "secret-cookie"}}
    assert revealed.headers["cache-control"] == "no-store, private"
    assert revealed.headers["pragma"] == "no-cache"


@pytest.mark.asyncio
async def test_settings_secret_reveal_is_scoped_and_requires_admin(
    client, auth_headers
):
    unknown = await client.get(
        "/api/v1/settings/unknown/secrets", headers=auth_headers
    )
    assert unknown.status_code == 404

    unauthenticated = await client.get("/api/v1/settings/quark/secrets")
    assert unauthenticated.status_code == 401


def test_editable_secret_defaults_are_empty():
    for key in SECRET_KEYS:
        assert Settings.model_fields[key].default == ""


@pytest.mark.asyncio
async def test_playback_chunk_settings_support_auto_and_manual_modes(
    client, auth_headers, session
):
    automatic = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={
            "values": {
                "playback_proxy_chunk_mode": "auto",
                "playback_proxy_chunk_size_mb": "256",
            }
        },
    )
    assert automatic.status_code == 200, automatic.text
    playback = automatic.json()["groups"]["playback"]
    assert playback["playback_proxy_chunk_mode"]["value"] == "auto"
    assert playback["playback_proxy_chunk_size_mb"]["value"] == 256

    mode_row = await session.get(SystemSetting, "playback_proxy_chunk_mode")
    size_row = await session.get(SystemSetting, "playback_proxy_chunk_size_mb")
    assert mode_row is not None and mode_row.value == "auto"
    assert size_row is not None and size_row.value == "256"

    invalid = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={
            "values": {
                "playback_proxy_chunk_mode": "adaptive",
                "playback_proxy_chunk_size_mb": 128,
            }
        },
    )
    assert invalid.status_code == 422
    await session.refresh(mode_row)
    await session.refresh(size_row)
    assert mode_row.value == "auto"
    assert size_row.value == "256"

    too_large = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={"values": {"playback_proxy_chunk_size_mb": 513}},
    )
    assert too_large.status_code == 422
    await session.refresh(size_row)
    assert size_row.value == "256"

    too_small = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={"values": {"playback_proxy_chunk_size_mb": 7}},
    )
    assert too_small.status_code == 422

    manual = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={
            "values": {
                "playback_proxy_chunk_mode": "manual",
                "playback_proxy_chunk_size_mb": 512,
            }
        },
    )
    assert manual.status_code == 200, manual.text
    playback = manual.json()["groups"]["playback"]
    assert playback["playback_proxy_chunk_mode"]["value"] == "manual"
    assert playback["playback_proxy_chunk_size_mb"]["value"] == 512


@pytest.mark.asyncio
async def test_existing_chunk_size_defaults_to_manual_mode(
    client, auth_headers, session
):
    session.add(
        SystemSetting(
            key="playback_proxy_chunk_size_mb",
            value="256",
            is_secret=False,
        )
    )
    await session.commit()

    response = await client.get("/api/v1/settings", headers=auth_headers)
    assert response.status_code == 200
    playback = response.json()["groups"]["playback"]
    assert playback["playback_proxy_chunk_mode"]["value"] == "manual"
    assert playback["playback_proxy_chunk_size_mb"]["value"] == 256


@pytest.mark.asyncio
async def test_task_commands_are_persistent(client, auth_headers, session):
    listed = await client.get("/api/v1/tasks", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 6
    assert [row["key"] for row in listed.json()] == [
        "tmdb_sync",
        "catalog_supplement",
        "catalog_metadata",
        "search_index_prefetch",
        "catalog_cleanup",
        "quark_cache_cleanup",
    ]
    assert all(row["key"] != "quark_share_expand" for row in listed.json())
    assert all(row["key"] != "emby_refresh" for row in listed.json())
    cleanup = next(row for row in listed.json() if row["key"] == "catalog_cleanup")
    assert cleanup["label"] == "全库孤儿清理"
    assert cleanup["description"]
    assert cleanup["enabled"] is True
    assert cleanup["status"] == "idle"
    assert cleanup["schedule_type"] == "daily"
    assert cleanup["schedule_start_at"] is not None
    assert cleanup["cron_expression"] is None
    assert cleanup["timezone"] == "Asia/Shanghai"
    supplement = next(row for row in listed.json() if row["key"] == "catalog_supplement")
    assert supplement["schedule_type"] == "cron"
    assert supplement["cron_expression"] == "0 * * * *"
    assert supplement["catalog"] == {
        "total": 0,
        "matched": 0,
        "pending": 0,
        "not_found": 0,
        "processed": 0,
        "ready": 0,
        "unresolved_shares": 0,
        "waiting_retry": 0,
    }
    cache_cleanup = next(
        row for row in listed.json() if row["key"] == "quark_cache_cleanup"
    )
    assert cache_cleanup["enabled"] is False
    assert cache_cleanup["cron_expression"] == "0 * * * *"
    assert cache_cleanup["cache_cleanup"]["config"] == {
        "mode": "time",
        "retention_hours": 72,
        "playback_grace_hours": 2,
    }
    paused = await client.post(
        "/api/v1/tasks/catalog_supplement/pause", headers=auth_headers
    )
    assert paused.status_code == 200
    assert paused.json()["status"] == "idle"
    assert paused.json()["enabled"] is False
    assert paused.json()["next_run_at"] is None
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None and state.paused


@pytest.mark.asyncio
async def test_cache_cleanup_requires_confirmation_and_manual_run_is_dry_run(
    client, auth_headers, session
):
    rejected = await client.patch(
        "/api/v1/tasks/quark_cache_cleanup/schedule",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert rejected.status_code == 422
    enabled = await client.patch(
        "/api/v1/tasks/quark_cache_cleanup/schedule",
        headers=auth_headers,
        json={"enabled": True, "confirm_destructive": True},
    )
    assert enabled.status_code == 200
    assert enabled.json()["enabled"] is True

    configured = await client.patch(
        "/api/v1/tasks/quark_cache_cleanup/cache-cleanup/config",
        headers=auth_headers,
        json={
            "mode": "after_playback",
            "retention_hours": 72,
            "playback_grace_hours": 3,
        },
    )
    assert configured.status_code == 200
    assert configured.json()["cache_cleanup"]["config"]["playback_grace_hours"] == 3

    queued = await client.post(
        "/api/v1/tasks/quark_cache_cleanup/run", headers=auth_headers
    )
    assert queued.status_code == 200
    assert queued.json()["status"] == "queued"
    session.expire_all()
    state = await session.get(TaskState, "quark_cache_cleanup")
    assert state is not None
    assert '"dry_run":true' in (state.run_payload or "")

    missing_preview = await client.post(
        "/api/v1/tasks/quark_cache_cleanup/cache-cleanup/confirm",
        headers=auth_headers,
        json={"preview_token": "missing"},
    )
    assert missing_preview.status_code == 409


@pytest.mark.asyncio
async def test_cleanup_exposes_linked_supplement_progress(
    client,
    auth_headers,
    session,
):
    listed = await client.get("/api/v1/tasks", headers=auth_headers)
    assert listed.status_code == 200
    cleanup = await session.get(TaskState, "catalog_cleanup")
    supplement = await session.get(TaskState, "catalog_supplement")
    assert cleanup is not None and supplement is not None
    cleanup.status = "running"
    cleanup.phase = "正在启动"
    cleanup.completed = 0
    cleanup.total = 0
    supplement.status = "running"
    supplement.phase = "正在验证本批资源 55/100"
    supplement.completed = 55
    supplement.total = 100
    supplement.rate_per_hour = 600
    supplement.eta_seconds = 5106
    await session.commit()

    listed = await client.get("/api/v1/tasks", headers=auth_headers)

    assert listed.status_code == 200
    cleanup_payload = next(
        row for row in listed.json() if row["key"] == "catalog_cleanup"
    )
    assert cleanup_payload["phase"] == (
        "正在补搜失效资源 · 正在验证本批资源 55/100"
    )
    assert cleanup_payload["completed"] == 55
    assert cleanup_payload["total"] == 100
    assert cleanup_payload["rate_per_hour"] == 600
    assert cleanup_payload["eta_seconds"] == 5106


@pytest.mark.asyncio
async def test_removed_management_endpoints_return_404(client, auth_headers):
    assert (await client.get("/api/v1/media", headers=auth_headers)).status_code == 404
    assert (await client.get("/api/v1/transfers", headers=auth_headers)).status_code == 404
