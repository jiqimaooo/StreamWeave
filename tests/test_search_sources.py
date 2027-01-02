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


@pytest.mark.asyncio
async def test_hybrid_provider_merges_dedups_and_skips_noise_in_prefetch(session):
    from internal.discovery.search_sources import enabled_search_channels

    settings = get_settings().model_copy(update={"search_index_prefetch_concurrency": 1})
    session.add(SearchSourceConfig(id="default", provider="hybrid"))
    session.add_all(
        [
            SearchSourceChannel(
                provider="pansou", channel_id="Quark_Movies", name="盘搜夸克电影",
                health_score=85, health_status="healthy",
            ),
            SearchSourceChannel(
                provider="pansou", channel_id="kduanju", name="热门短剧每日更新",
                health_score=87, health_status="healthy",
            ),
            SearchSourceChannel(
                provider="pansou", channel_id="dead_zero", name="零产出频道",
                fetch_count=5, quark_links_found=0, health_score=40, health_status="unhealthy",
            ),
            SearchSourceChannel(
                provider="custom", channel_id="Quark_Movies", name="精选夸克电影",
                health_score=85, health_status="healthy",
            ),
            SearchSourceChannel(
                provider="custom", channel_id="Kfc4KFilm", name="肯德基4K",
                health_score=90, health_status="healthy",
            ),
        ]
    )
    await session.flush()

    media_channels = await enabled_search_channels(session, media_only=True)
    assert [c["channel_id"] for c in media_channels] == ["Kfc4KFilm", "Quark_Movies"]
    # 同名 channel_id 在 hybrid 下优先展示 custom 名称
    assert media_channels[1]["name"] == "精选夸克电影"

    fetched_channels: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cid = request.url.path.rsplit("/", 1)[-1]
        fetched_channels.append(cid)
        return httpx.Response(
            200,
            text=_telegram_page(cid, (501, f"4K 电影 https://pan.quark.cn/s/{cid}501")),
        )

    all_channels = await enabled_search_channels(session, media_only=False)
    seen, inserted = await prefetch_search_index(
        session,
        settings,
        IndependentSearchClient(settings, httpx.MockTransport(handler), channels=all_channels),
    )
    assert set(fetched_channels) == {"Kfc4KFilm", "Quark_Movies"}
    assert "kduanju" not in fetched_channels
    assert "dead_zero" not in fetched_channels
    assert seen == 2 and inserted == 2

    # 两池中的同名频道健康度均同步刷新
    rows = (
        await session.execute(
            select(SearchSourceChannel).where(SearchSourceChannel.channel_id == "Quark_Movies")
        )
    ).scalars().all()
    assert len(rows) == 2
    assert all(r.last_message_id == 501 and r.quark_links_found == 1 for r in rows)


@pytest.mark.asyncio
async def test_curated_import_and_noise_cleanup_endpoints(client, auth_headers, session):
    from datetime import datetime, timedelta, timezone

    session.add(SearchSourceConfig(id="default", provider="pansou"))
    session.add_all(
        [
            SearchSourceChannel(provider="custom", channel_id="my_private_4k", name="我的自选4K"),
            SearchSourceChannel(
                provider="pansou", channel_id="Quark_Movies", name="夸克云盘影视资源频道",
                fetch_count=10, quark_links_found=500, health_score=87, health_status="healthy",
                last_post_at=datetime.now(timezone.utc) - timedelta(days=1),
            ),
            SearchSourceChannel(
                provider="pansou", channel_id="kduanju", name="热门短剧每日更新",
                fetch_count=10, quark_links_found=500, health_score=87, health_status="healthy",
            ),
            SearchSourceChannel(
                provider="pansou", channel_id="Lsp115", name="115网盘资源分享频道",
                fetch_count=10, quark_links_found=0, health_score=40, health_status="unhealthy",
            ),
            SearchSourceChannel(
                provider="pansou", channel_id="gokuapan", name="夸克老频道",
                fetch_count=10, quark_links_found=100, health_score=80, health_status="healthy",
                last_post_at=datetime.now(timezone.utc) - timedelta(days=365),
            ),
        ]
    )
    await session.commit()

    resp = await client.post(
        "/api/v1/search-sources/curated/import",
        headers=auth_headers,
        json={"activate_hybrid": True, "cleanup_noise": True},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["result"]["provider"] == "hybrid"
    assert payload["result"]["created"] >= 10
    assert payload["result"]["noise_disabled"] == 3  # kduanju, Lsp115, gokuapan
    assert payload["sources"]["provider"] == "hybrid"
    assert payload["sources"]["noise_enabled_count"] == 0

    # 用户原有自定义频道未被覆盖丢失
    custom_ids = {
        row.channel_id
        for row in (
            await session.execute(
                select(SearchSourceChannel).where(SearchSourceChannel.provider == "custom")
            )
        ).scalars().all()
    }
    assert "my_private_4k" in custom_ids
    assert "Kfc4KFilm" in custom_ids
    assert "Quark_TV" in custom_ids
    assert "aliyungaoqingshipin" in custom_ids


@pytest.mark.asyncio
async def test_four_tier_sorting_and_cleanup_mute_with_mixed_quark_protection(
    client, auth_headers, session
):
    from datetime import datetime, timedelta, timezone

    from internal.db.models import SearchIndexEntry
    from internal.discovery.search_sources import (
        enabled_search_channels,
        replace_provider_channels,
        ChannelDefinition,
    )

    session.add(SearchSourceConfig(id="default", provider="hybrid"))
    session.add_all(
        [
            # 1. 已开启 · 正常（应排最前）
            SearchSourceChannel(
                provider="pansou",
                channel_id="good_open",
                name="夸克优质电影",
                enabled=True,
                health_status="healthy",
                health_score=88,
            ),
            # 2. 已开启 · 高产混发旧名源（应受实测保护，不被当非夸克清理）
            SearchSourceChannel(
                provider="pansou",
                channel_id="peccxinpd",
                name="迅雷云盘资源",
                enabled=True,
                health_status="degraded",
                health_score=55,
                fetch_count=10,
                quark_links_found=200,
            ),
            # 3. 已开启 · 异常失效（排第 2 段：已开启-异常）
            SearchSourceChannel(
                provider="pansou",
                channel_id="dead_open",
                name="Telegram: Contact @dead_open",
                enabled=True,
                health_status="unhealthy",
                health_score=40,
            ),
            # 4. 已关闭 · 正常（排第 3 段：已关闭-正常，即使分数高达 95 也在已开启之后）
            SearchSourceChannel(
                provider="pansou",
                channel_id="normal_closed",
                name="手动暂关影视源",
                enabled=False,
                health_status="healthy",
                health_score=95,
            ),
            # 5. 已关闭 · 异常且非夸克（排第 4 段：已关闭-异常）
            SearchSourceChannel(
                provider="pansou",
                channel_id="pure_115",
                name="115网盘资源分享",
                enabled=False,
                health_status="unhealthy",
                health_score=42,
                fetch_count=10,
                quark_links_found=0,
            ),
            # 6. 已关闭 · 停更超 180 天
            SearchSourceChannel(
                provider="pansou",
                channel_id="stale_old",
                name="老夸克影视站",
                enabled=False,
                health_status="healthy",
                health_score=80,
                fetch_count=5,
                quark_links_found=100,
                last_post_at=datetime.now(timezone.utc) - timedelta(days=260),
            ),
            # 7. 已开启 · 短剧噪声
            SearchSourceChannel(
                provider="pansou",
                channel_id="kduanju",
                name="热门短剧每日更新",
                enabled=True,
                health_status="healthy",
                health_score=90,
            ),
        ]
    )
    # 为 peccxinpd 写入 105 条真实夸克索引记录触发高产混发保护
    for idx in range(105):
        session.add(
            SearchIndexEntry(
                share_url=f"https://pan.quark.cn/s/pecc{idx:04d}",
                raw_title=f"4K Movie {idx}",
                normalized_text=f"4k movie {idx}",
                source_channel="peccxinpd",
            )
        )
    await session.commit()

    # 验证四段排序：已开启正常(90,88,55) -> 已开启异常(40) -> 已关闭正常(95,80) -> 已关闭异常(42)
    initial = await client.get("/api/v1/search-sources?provider=hybrid", headers=auth_headers)
    assert initial.status_code == 200
    body = initial.json()
    assert [c["channel_id"] for c in body["channels"]] == [
        "kduanju",
        "good_open",
        "peccxinpd",
        "dead_open",
        "normal_closed",
        "stale_old",
        "pure_115",
    ]
    assert body["cleanup_summary"] == {
        "total": 4,
        "unhealthy": 1,   # dead_open
        "non_quark": 1,   # pure_115 (peccxinpd 被高产索引保护!)
        "stale": 1,       # stale_old
        "non_media": 1,   # kduanju
    }

    # 执行一键清理并屏蔽
    cleaned = await client.post(
        "/api/v1/search-sources/cleanup-mute",
        headers=auth_headers,
        json={"provider": "hybrid"},
    )
    assert cleaned.status_code == 200, cleaned.text
    res = cleaned.json()
    assert res["result"]["muted"] == 4
    visible_ids = [c["channel_id"] for c in res["sources"]["channels"]]
    assert visible_ids == ["good_open", "peccxinpd", "normal_closed"]
    assert res["sources"]["muted_count"] == 4
    assert {m["channel_id"] for m in res["sources"]["muted_channels"]} == {
        "dead_open",
        "pure_115",
        "stale_old",
        "kduanju",
    }

    # 验证后台抓取绝对跳过所有已屏蔽频道
    active = await enabled_search_channels(session, media_only=False)
    assert [c["channel_id"] for c in active] == ["good_open", "peccxinpd"]

    # 验证后续盘搜同步：已屏蔽的不复活 + 新增噪声频道自动拦截进屏蔽区
    await replace_provider_channels(
        session,
        "pansou",
        [
            ChannelDefinition("good_open", "夸克优质电影"),
            ChannelDefinition("peccxinpd", "迅雷云盘资源"),
            ChannelDefinition("normal_closed", "手动暂关影视源"),
            ChannelDefinition("pure_115", "115网盘资源分享"),
            ChannelDefinition("new_duanju", "全网热门短剧每日更新"),
        ],
    )
    await session.commit()

    after_sync = (
        await client.get("/api/v1/search-sources?provider=hybrid", headers=auth_headers)
    ).json()
    assert [c["channel_id"] for c in after_sync["channels"]] == [
        "good_open",
        "peccxinpd",
        "normal_closed",
    ]
    assert "new_duanju" in {m["channel_id"] for m in after_sync["muted_channels"]}
    assert "pure_115" in {m["channel_id"] for m in after_sync["muted_channels"]}

    # 验证手动单条屏蔽与一键恢复
    muted_one = await client.post(
        "/api/v1/search-sources/channels/mute",
        headers=auth_headers,
        json={"provider": "hybrid", "channel_ids": ["normal_closed"], "reason": "手动屏蔽"},
    )
    assert muted_one.status_code == 200
    assert [c["channel_id"] for c in muted_one.json()["sources"]["channels"]] == [
        "good_open",
        "peccxinpd",
    ]

    restored = await client.post(
        "/api/v1/search-sources/channels/unmute",
        headers=auth_headers,
        json={"provider": "hybrid", "channel_ids": ["normal_closed"], "enable": True},
    )
    assert restored.status_code == 200
    restored_channels = restored.json()["sources"]["channels"]
    assert restored_channels[0]["channel_id"] == "normal_closed"
    assert restored_channels[0]["enabled"] is True
