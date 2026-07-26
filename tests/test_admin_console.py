from pathlib import Path

import pytest
from sqlalchemy import select

from apps.api.routes.dashboard import _scan_catalog
from internal.db.models import SystemEvent, SystemSetting, TaskState


def test_dashboard_catalog_counts_titles_not_episodes(tmp_path: Path):
    root = tmp_path / "STRM"
    paths = [
        root / "电影" / "电影甲 (2024)" / "{tmdb-1}" / "电影甲.strm",
        root / "电视剧" / "长剧甲 (2025)" / "{tmdb-2}" / "Season 1" / "S01E01.strm",
        root / "电视剧" / "长剧甲 (2025)" / "{tmdb-2}" / "Season 1" / "S01E02.strm",
        root / "短剧" / "短剧甲" / "Season 1" / "S01E01.strm",
        root / "动漫" / "动漫甲" / "Season 1" / "S01E01.strm",
        root / "纪录片" / "纪录片甲" / "Season 1" / "S01E01.strm",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("https://example.invalid/video", encoding="utf-8")
    (root / "电视剧" / "空目录").mkdir(parents=True)

    categories, strm_count = _scan_catalog(root)
    assert strm_count == 6
    assert {row["key"]: row["count"] for row in categories} == {
        "movie": 1,
        "series": 1,
        "short_drama": 1,
        "anime": 1,
        "documentary": 1,
    }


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


@pytest.mark.asyncio
async def test_task_commands_are_persistent(client, auth_headers, session):
    listed = await client.get("/api/v1/tasks", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 7
    assert all(row["key"] != "quark_share_expand" for row in listed.json())
    cleanup = next(row for row in listed.json() if row["key"] == "catalog_cleanup")
    assert cleanup["label"] == "全库孤儿清理"
    supplement = next(row for row in listed.json() if row["key"] == "catalog_supplement")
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
    paused = await client.post(
        "/api/v1/tasks/catalog_supplement/pause", headers=auth_headers
    )
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None and state.paused


@pytest.mark.asyncio
async def test_removed_management_endpoints_return_404(client, auth_headers):
    assert (await client.get("/api/v1/media", headers=auth_headers)).status_code == 404
    assert (await client.get("/api/v1/transfers", headers=auth_headers)).status_code == 404
