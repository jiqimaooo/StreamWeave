from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from internal.config.settings import get_settings
from internal.db.models import SearchSourceChannel, SearchSourceConfig
from internal.discovery.search_sources import (
    parse_custom_channels,
    parse_pansou_channels,
    sync_pansou_channels,
)
from internal.discovery.supplement import IndependentSearchClient


def test_search_client_has_no_builtin_channels():
    client = IndependentSearchClient(get_settings())
    assert client.channels == []
    assert not client.configured


def test_custom_channel_json_accepts_common_shapes_and_deduplicates():
    rows = parse_custom_channels(
        {
            "channels": [
                "@Quark_Movies",
                {"name": "夸克电影", "channel_id": "Quark_Movies"},
                {"title": "剧集", "url": "https://t.me/series_share", "enabled": False},
            ]
        }
    )
    assert [(row.channel_id, row.name, row.enabled) for row in rows] == [
        ("Quark_Movies", "夸克电影", True),
        ("series_share", "剧集", False),
    ]


def test_pansou_issue_body_is_parsed_without_bundled_seed():
    rows = parse_pansou_channels(
        "TG频道 3个\n```bash\nexport CHANNELS=one,two,three\n```"
    )
    assert [row.channel_id for row in rows] == ["one", "two", "three"]


@pytest.mark.asyncio
async def test_pansou_sync_replaces_provider_channels(session):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "body": "TG频道 2个\n```bash\nexport CHANNELS=movies,tv_shows\n```"
            },
        )

    result = await sync_pansou_channels(
        session, transport=httpx.MockTransport(handler)
    )
    assert result == {"total": 2, "created": 2, "updated": 0, "removed": 0}
    rows = (
        await session.execute(
            select(SearchSourceChannel)
            .where(SearchSourceChannel.provider == "pansou")
            .order_by(SearchSourceChannel.channel_id)
        )
    ).scalars().all()
    assert [row.channel_id for row in rows] == ["movies", "tv_shows"]


@pytest.mark.asyncio
async def test_custom_json_import_replaces_configuration(
    client, auth_headers, session
):
    session.add(
        SearchSourceChannel(
            provider="custom", channel_id="old_channel", name="旧频道"
        )
    )
    await session.commit()
    response = await client.post(
        "/api/v1/search-sources/custom/import",
        headers=auth_headers,
        files={
            "file": (
                "channels.json",
                json.dumps(
                    [
                        {"name": "频道 A", "channel_id": "channel_a"},
                        {"name": "频道 B", "channel_id": "channel_b", "enabled": False},
                    ]
                ),
                "application/json",
            )
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()["sources"]
    assert data["provider"] == "custom"
    assert data["summary"] == {
        "total": 2,
        "enabled": 1,
        "healthy": 0,
        "degraded": 0,
        "unhealthy": 0,
        "unknown": 2,
    }
    rows = (
        await session.execute(
            select(SearchSourceChannel)
            .where(SearchSourceChannel.provider == "custom")
            .order_by(SearchSourceChannel.channel_id)
        )
    ).scalars().all()
    assert [row.channel_id for row in rows] == ["channel_a", "channel_b"]
    config = await session.get(SearchSourceConfig, "default")
    assert config is not None and config.provider == "custom"


@pytest.mark.asyncio
async def test_channels_are_returned_by_health_score(client, auth_headers, session):
    session.add(SearchSourceConfig(id="default", provider="pansou"))
    session.add_all(
        [
            SearchSourceChannel(
                provider="pansou",
                channel_id="low",
                name="低健康度",
                health_score=20,
                health_status="unhealthy",
            ),
            SearchSourceChannel(
                provider="pansou",
                channel_id="high",
                name="高健康度",
                health_score=92,
                health_status="healthy",
            ),
        ]
    )
    await session.commit()
    response = await client.get("/api/v1/search-sources", headers=auth_headers)
    assert response.status_code == 200
    assert [row["channel_id"] for row in response.json()["channels"]] == [
        "high",
        "low",
    ]
