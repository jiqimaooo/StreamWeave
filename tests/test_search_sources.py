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
from internal.discovery.supplement import IndependentSearchClient, prefetch_search_index


def _telegram_page(channel_id: str, *messages: tuple[int, str]) -> str:
    return "".join(
        (
            '<div class="tgme_widget_message_wrap">'
            f'<div data-post="{channel_id}/{message_id}">'
            f'<div class="tgme_widget_message_text">{text}</div>'
            "</div></div>"
        )
        for message_id, text in messages
    )


def test_search_client_has_no_builtin_channels():
    client = IndependentSearchClient(get_settings())
    assert client.channels == []
    assert not client.configured


@pytest.mark.asyncio
async def test_prefetch_first_run_reads_latest_page_only():
    settings = get_settings()
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.params.get("before"))
        return httpx.Response(
            200,
            text=_telegram_page(
                "fresh",
                (301, "新资源 https://pan.quark.cn/s/fresh301"),
            ),
        )

    batch = await IndependentSearchClient(
        settings,
        httpx.MockTransport(handler),
        channels=[{"name": "新频道", "channel_id": "fresh"}],
    ).prefetch({"fresh": None}, pages_per_channel=3, concurrency=1)

    assert requests == [None]
    assert [row.message_id for row in batch.candidates] == [301]
    assert batch.probes[0].ok
    assert batch.probes[0].last_message_id == 301


@pytest.mark.asyncio
async def test_prefetch_filters_old_messages_and_stops_at_cursor():
    settings = get_settings()
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.params.get("before"))
        return httpx.Response(
            200,
            text=_telegram_page(
                "incremental",
                (99, "旧资源 https://pan.quark.cn/s/old99"),
                (101, "新资源 https://pan.quark.cn/s/new101"),
            ),
        )

    batch = await IndependentSearchClient(
        settings,
        httpx.MockTransport(handler),
        channels=[{"name": "增量频道", "channel_id": "incremental"}],
    ).prefetch({"incremental": 100}, pages_per_channel=3, concurrency=1)

    assert requests == [None]
    assert [row.message_id for row in batch.candidates] == [101]
    assert batch.probes[0].last_message_id == 101


@pytest.mark.asyncio
async def test_prefetch_burst_is_limited_to_three_pages():
    settings = get_settings()
    requests: list[str | None] = []
    pages = {
        None: _telegram_page(
            "burst",
            (140, "资源 140 https://pan.quark.cn/s/burst140"),
            (141, "资源 141 https://pan.quark.cn/s/burst141"),
        ),
        "140": _telegram_page(
            "burst",
            (120, "资源 120 https://pan.quark.cn/s/burst120"),
            (121, "资源 121 https://pan.quark.cn/s/burst121"),
        ),
        "120": _telegram_page(
            "burst",
            (101, "资源 101 https://pan.quark.cn/s/burst101"),
            (102, "资源 102 https://pan.quark.cn/s/burst102"),
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        before = request.url.params.get("before")
        requests.append(before)
        return httpx.Response(200, text=pages[before])

    batch = await IndependentSearchClient(
        settings,
        httpx.MockTransport(handler),
        channels=[{"name": "突增频道", "channel_id": "burst"}],
    ).prefetch({"burst": 100}, pages_per_channel=10, concurrency=1)

    assert requests == [None, "140", "120"]
    assert {row.message_id for row in batch.candidates} == {
        101,
        102,
        120,
        121,
        140,
        141,
    }
    assert batch.probes[0].last_message_id == 141


@pytest.mark.asyncio
async def test_failed_incremental_page_discards_batch_and_preserves_cursor(
    session,
):
    settings = get_settings().model_copy(
        update={"search_index_prefetch_concurrency": 1}
    )
    session.add(SearchSourceConfig(id="default", provider="pansou"))
    source = SearchSourceChannel(
        provider="pansou",
        channel_id="failure",
        name="失败频道",
        last_message_id=100,
    )
    session.add(source)
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("before"):
            return httpx.Response(500)
        return httpx.Response(
            200,
            text=_telegram_page(
                "failure",
                (140, "新资源 https://pan.quark.cn/s/failure140"),
            ),
        )

    seen, inserted = await prefetch_search_index(
        session,
        settings,
        IndependentSearchClient(
            settings,
            httpx.MockTransport(handler),
            channels=[{"name": "失败频道", "channel_id": "failure"}],
        ),
    )

    assert (seen, inserted) == (0, 0)
    await session.refresh(source)
    assert source.last_message_id == 100
    assert source.success_count == 0
    assert source.consecutive_failures == 1


@pytest.mark.asyncio
async def test_prefetch_advances_cursor_when_latest_page_has_no_share_links(
    session,
):
    settings = get_settings().model_copy(
        update={"search_index_prefetch_concurrency": 1}
    )
    session.add(SearchSourceConfig(id="default", provider="pansou"))
    source = SearchSourceChannel(
        provider="pansou", channel_id="quiet", name="无链接频道"
    )
    session.add(source)
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("before") is None
        return httpx.Response(
            200,
            text=_telegram_page("quiet", (225, "这是一条没有网盘链接的更新")),
        )

    seen, inserted = await prefetch_search_index(
        session,
        settings,
        IndependentSearchClient(
            settings,
            httpx.MockTransport(handler),
            channels=[{"name": "无链接频道", "channel_id": "quiet"}],
        ),
    )

    assert (seen, inserted) == (0, 0)
    await session.refresh(source)
    assert source.last_message_id == 225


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
