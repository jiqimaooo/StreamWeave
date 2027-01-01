"""Tests for curated Douban chart collections, Emby sync, safe deletion, and API."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import create_async_engine

from internal.config.settings import Settings
from internal.db.migrate import upgrade_database
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DoubanChartEntry,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.douban import DoubanClient
from internal.discovery.douban_collections import (
    DOUBAN_COLLECTION_CATALOG,
    RECOMMENDED_COLLECTION_KEYS,
    _ensure_chart_targets_queued,
    parse_enabled_collections,
    reconcile_all_douban_collections,
    sync_douban_collection_data,
)
from internal.discovery.tmdb import TMDBClient
from internal.emby.client import EmbyClient
from internal.emby.collection_order import (
    COLLECTION_ORDERS_REDIS_KEY,
    load_all_collection_orders,
)


class _FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.kv: dict[str, str] = {}

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def hdel(self, key: str, *fields: str) -> int:
        bucket = self.hashes.get(key, {})
        removed = 0
        for field in fields:
            if field in bucket:
                del bucket[field]
                removed += 1
        return removed

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)


def _test_settings(**overrides) -> Settings:
    base = {
        "app_env": "test",
        "tmdb_api_key": "tmdb-test-key",
        "emby_url": "http://emby.test:8096",
        "emby_api_key": "emby-test-key",
        "douban_enabled_collections": '["douban_top250"]',
        "douban_collections_show_rank_prefix": True,
        "douban_collections_auto_supplement": False,
    }
    base.update(overrides)
    return Settings(**base)


async def _create_playable_item(
    session,
    *,
    item_id: str,
    title: str,
    media_type: MediaType,
    tmdb_id: str,
    year: int = 2020,
) -> MediaItem:
    item = MediaItem(
        id=item_id,
        media_type=media_type,
        title=title,
        year=year,
        tmdb_id=tmdb_id,
        status=ItemStatus.active,
    )
    mf = MediaFile(
        id=f"mf_{item_id}",
        media_item_id=item_id,
        filename=f"{title}.mkv",
        logical_path=f"STRM/电影/美国/{title} ({year})/{title}.{year}.strm",
        status=ItemStatus.active,
    )
    src = MediaSource(
        id=f"ms_{item_id}",
        media_file_id=mf.id,
        provider="quark",
        share_url=f"https://pan.quark.cn/s/{item_id}",
        share_file_id=f"sf_{item_id}",
        status=SourceStatus.available,
    )
    session.add_all([item, mf, src])
    await session.flush()
    return item


def test_catalog_registry_and_enabled_parser():
    assert len(DOUBAN_COLLECTION_CATALOG) == 28
    assert "douban_movie_horror" in RECOMMENDED_COLLECTION_KEYS
    parsed = parse_enabled_collections('["douban_movie_horror", "unknown_key", "douban_top250"]')
    assert parsed == ["douban_top250", "douban_movie_horror"]
    assert parse_enabled_collections("") == []


@pytest.mark.asyncio
async def test_migration_0008_creates_douban_chart_entries_table(tmp_path):
    db_file = tmp_path / "collections_mig.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    try:
        await upgrade_database(engine)
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
            columns = await conn.run_sync(
                lambda sync_conn: {col["name"] for col in inspect(sync_conn).get_columns("douban_chart_entries")}
            )
        assert "douban_chart_entries" in tables
        assert {"chart_key", "rank", "douban_id", "title", "media_type", "tmdb_id", "media_item_id"}.issubset(columns)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_douban_client_subject_collection_and_recommend_high_score():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rexxar/api/v2/subject_collection/film_genre_34/items":
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "subject_collection_items": [
                        {
                            "id": "1417598",
                            "title": "电锯惊魂",
                            "type": "movie",
                            "card_subtitle": "2004 / 美国 / 悬疑 惊悚 恐怖",
                            "rating": {"value": 8.7},
                            "rank": 1,
                            "pic": {"large": "https://img.test/saw.jpg"},
                        },
                        {
                            "id": "1293181",
                            "title": "惊魂记",
                            "type": "movie",
                            "card_subtitle": "1960 / 美国 / 悬疑 惊悚 恐怖",
                            "rating": {"value": 9.0},
                            "rank": 2,
                            "cover_url": "https://img.test/psycho.jpg",
                        },
                    ],
                },
            )
        if request.url.path == "/rexxar/api/v2/tv/recommend":
            return httpx.Response(
                200,
                json={
                    "total": 3,
                    "items": [
                        {"id": "playlist_1", "title": "高分剧集片单", "type": "playlist"},
                        {
                            "id": "33404425",
                            "title": "隐秘的角落",
                            "type": "tv",
                            "year": "2020",
                            "rating": {"value": 8.8},
                            "pic": {"large": "https://img.test/badkids.jpg"},
                        },
                        {
                            "id": "25931446",
                            "title": "神探夏洛克 第一季",
                            "type": "tv",
                            "year": "2010",
                            "rating": {"value": 9.5},
                            "pic": {"large": "https://img.test/sherlock.jpg"},
                        },
                    ],
                },
            )
        return httpx.Response(404)

    client = DoubanClient(_test_settings(), transport=httpx.MockTransport(handler))
    horror = await client.subject_collection("film_genre_34", media_type="movie", limit=20)
    assert [row["title"] for row in horror] == ["电锯惊魂", "惊魂记"]
    assert horror[0]["year"] == 2004
    assert horror[0]["rating"] == 8.7

    tv_rows = await client.recommend_high_score(
        "tv",
        selected_categories={"类型": "电视剧", "形式": "悬疑"},
        tags="电视剧,悬疑",
        limit=10,
    )
    assert [row["title"] for row in tv_rows] == ["隐秘的角落", "神探夏洛克 第一季"]
    assert tv_rows[0]["media_type"] == "tv"


@pytest.mark.asyncio
async def test_sync_chart_data_dedups_tv_seasons_and_respects_auto_supplement(session):
    db_session = session
    await _create_playable_item(
        db_session,
        item_id="mi_saw",
        title="电锯惊魂",
        media_type=MediaType.movie,
        tmdb_id="176",
        year=2004,
    )
    await _create_playable_item(
        db_session,
        item_id="mi_sherlock",
        title="神探夏洛克",
        media_type=MediaType.tv,
        tmdb_id="19885",
        year=2010,
    )

    def douban_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rexxar/api/v2/subject_collection/film_genre_34/items":
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "subject_collection_items": [
                        {
                            "id": "1417598",
                            "title": "电锯惊魂",
                            "card_subtitle": "2004 / 美国 / 恐怖",
                            "rating": {"value": 8.7},
                            "rank": 1,
                        },
                        {
                            "id": "1293181",
                            "title": "惊魂记",
                            "card_subtitle": "1960 / 美国 / 恐怖",
                            "rating": {"value": 9.0},
                            "rank": 2,
                        },
                    ],
                },
            )
        if request.url.path == "/rexxar/api/v2/tv/recommend":
            return httpx.Response(
                200,
                json={
                    "total": 3,
                    "items": [
                        {
                            "id": "1001",
                            "title": "神探夏洛克 第一季",
                            "year": "2010",
                            "rating": {"value": 9.5},
                        },
                        {
                            "id": "1002",
                            "title": "神探夏洛克 第二季",
                            "year": "2012",
                            "rating": {"value": 9.6},
                        },
                        {
                            "id": "1003",
                            "title": "隐秘的角落",
                            "year": "2020",
                            "rating": {"value": 8.8},
                        },
                    ],
                },
            )
        return httpx.Response(404)

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(request.url.query.decode())
        query = (qs.get("query") or [""])[0]
        if "惊魂记" in query:
            return httpx.Response(
                200,
                json={"results": [{"id": 539, "title": "惊魂记", "release_date": "1960-06-16", "popularity": 90}]},
            )
        if "神探夏洛克" in query:
            return httpx.Response(
                200,
                json={"results": [{"id": 19885, "name": "神探夏洛克", "first_air_date": "2010-07-25", "popularity": 95}]},
            )
        if "隐秘的角落" in query:
            return httpx.Response(
                200,
                json={"results": [{"id": 104443, "name": "隐秘的角落", "first_air_date": "2020-06-16", "popularity": 85}]},
            )
        return httpx.Response(200, json={"results": []})

    settings = _test_settings(
        douban_enabled_collections='["douban_movie_horror","douban_tv_suspense"]',
        douban_collections_auto_supplement=False,
    )
    douban = DoubanClient(settings, transport=httpx.MockTransport(douban_handler))
    tmdb = TMDBClient(settings, transport=httpx.MockTransport(tmdb_handler))

    res = await sync_douban_collection_data(db_session, settings, douban=douban, tmdb=tmdb)
    assert res["synced_charts"] == 2

    horror_entries = list(
        (
            await db_session.execute(
                select(DoubanChartEntry)
                .where(DoubanChartEntry.chart_key == "douban_movie_horror")
                .order_by(DoubanChartEntry.rank.asc())
            )
        ).scalars().all()
    )
    assert [(e.rank, e.title, e.media_item_id, e.tmdb_id) for e in horror_entries] == [
        (1, "电锯惊魂", "mi_saw", "176"),
        (2, "惊魂记", None, "539"),
    ]

    tv_entries = list(
        (
            await db_session.execute(
                select(DoubanChartEntry)
                .where(DoubanChartEntry.chart_key == "douban_tv_suspense")
                .order_by(DoubanChartEntry.rank.asc())
            )
        ).scalars().all()
    )
    # Multi-season Sherlock entries collapse into a single whole-series rank 1 item.
    assert [(e.rank, e.title, e.media_item_id, e.tmdb_id) for e in tv_entries] == [
        (1, "神探夏洛克 第一季", "mi_sherlock", "19885"),
        (2, "隐秘的角落", None, "104443"),
    ]
    # auto_supplement=False must not enqueue missing chart titles into CatalogTarget.
    targets = list((await db_session.execute(select(CatalogTarget))).scalars().all())
    assert targets == []

    # Enabling auto_supplement queues missing titles with tmdb_id once.
    settings_auto = _test_settings(
        douban_enabled_collections='["douban_movie_horror"]',
        douban_collections_auto_supplement=True,
    )
    await sync_douban_collection_data(
        db_session, settings_auto, chart_keys=["douban_movie_horror"], douban=douban, tmdb=tmdb
    )
    targets = list((await db_session.execute(select(CatalogTarget))).scalars().all())
    assert len(targets) == 1
    assert targets[0].tmdb_id == "539"
    assert targets[0].source == "douban_chart:douban_movie_horror"


@pytest.mark.asyncio
async def test_emby_delete_collection_safety_guards():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "GET" and path == "/Users":
            return httpx.Response(
                200,
                json=[{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}}],
            )
        if request.method == "GET" and path == "/Users/u1/Items":
            qs = parse_qs(request.url.query.decode())
            if qs.get("ParentId") == ["box_1"]:
                return httpx.Response(200, json={"Items": [{"Id": "m1"}, {"Id": "m2"}], "TotalRecordCount": 2})
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {"Id": "box_1", "Name": "豆瓣高分恐怖电影", "Type": "BoxSet"},
                        {"Id": "not_box", "Name": "误判电影", "Type": "Movie"},
                    ]
                },
            )
        if request.method == "GET" and path == "/Users/u1/Items/box_1":
            return httpx.Response(200, json={"Id": "box_1", "Name": "豆瓣高分恐怖电影", "Type": "BoxSet"})
        if request.method == "GET" and path == "/Users/u1/Items/not_box":
            return httpx.Response(200, json={"Id": "not_box", "Name": "误判电影", "Type": "Movie"})
        if request.method == "DELETE" and path == "/Collections/box_1/Items":
            return httpx.Response(204)
        if request.method == "DELETE" and path == "/Items/box_1":
            return httpx.Response(204)
        return httpx.Response(404)

    emby = EmbyClient(_test_settings(), transport=httpx.MockTransport(handler))

    # Must refuse to delete non-BoxSet items.
    refused = await emby.delete_collection(collection_name="误判电影")
    assert refused["ok"] is False
    assert ("DELETE", "/Items/not_box") not in calls

    # Must unlink member items before deleting the empty BoxSet shell.
    deleted = await emby.delete_collection(collection_name="豆瓣高分恐怖电影")
    assert deleted["ok"] is True
    assert deleted["deleted"] is True
    assert deleted["cleared_items"] == 2
    unlink_idx = calls.index(("DELETE", "/Collections/box_1/Items"))
    delete_idx = calls.index(("DELETE", "/Items/box_1"))
    assert unlink_idx < delete_idx


@pytest.mark.asyncio
async def test_reconcile_collections_enable_disable_and_boxsets_root_order(session):
    db_session = session
    await _create_playable_item(
        db_session,
        item_id="mi_saw",
        title="电锯惊魂",
        media_type=MediaType.movie,
        tmdb_id="176",
        year=2004,
    )
    await _create_playable_item(
        db_session,
        item_id="mi_psycho",
        title="惊魂记",
        media_type=MediaType.movie,
        tmdb_id="539",
        year=1960,
    )
    db_session.add_all(
        [
            DoubanChartEntry(
                chart_key="douban_movie_horror",
                rank=1,
                douban_id="1417598",
                title="电锯惊魂",
                year=2004,
                rating=8.7,
                media_type=MediaType.movie,
                tmdb_id="176",
                media_item_id="mi_saw",
            ),
            DoubanChartEntry(
                chart_key="douban_movie_horror",
                rank=2,
                douban_id="1293181",
                title="惊魂记",
                year=1960,
                rating=9.0,
                media_type=MediaType.movie,
                tmdb_id="539",
                media_item_id="mi_psycho",
            ),
        ]
    )
    await db_session.flush()

    boxsets: dict[str, dict] = {
        "box_wish": {"Id": "box_wish", "Name": "豆瓣想看", "Type": "BoxSet", "members": ["emby_saw"]},
    }
    next_id = 100

    def emby_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_id
        path = request.url.path
        qs = parse_qs(request.url.query.decode())

        if request.method == "GET" and path == "/Users":
            return httpx.Response(
                200,
                json=[{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}}],
            )
        if request.method == "GET" and path == "/Users/u1":
            return httpx.Response(200, json={"Id": "u1", "Configuration": {"OrderedViews": ["view_boxsets"]}})
        if request.method == "GET" and path == "/Users/u1/Views":
            return httpx.Response(
                200,
                json={"Items": [{"Id": "view_boxsets", "Name": "合集", "CollectionType": "boxsets"}]},
            )
        if request.method == "GET" and path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[{"ItemId": "view_boxsets", "Name": "合集", "CollectionType": "boxsets"}],
            )
        if request.method == "GET" and path == "/Users/u1/Items":
            include_types = (qs.get("IncludeItemTypes") or [""])[0]
            parent_id = (qs.get("ParentId") or [""])[0]
            if parent_id:
                members = boxsets.get(parent_id, {}).get("members", [])
                return httpx.Response(
                    200,
                    json={"Items": [{"Id": mid} for mid in members], "TotalRecordCount": len(members)},
                )
            if include_types == "BoxSet":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {"Id": bid, "Name": meta["Name"], "Type": "BoxSet"}
                            for bid, meta in boxsets.items()
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "emby_saw",
                            "Type": "Movie",
                            "Path": "/media/STRM/电影/美国/电锯惊魂 (2004)/电锯惊魂.strm",
                            "ProviderIds": {"StreamWeave": "mi_saw", "Tmdb": "176"},
                        },
                        {
                            "Id": "emby_psycho",
                            "Type": "Movie",
                            "Path": "/media/STRM/电影/美国/惊魂记 (1960)/惊魂记.strm",
                            "ProviderIds": {"StreamWeave": "mi_psycho", "Tmdb": "539"},
                        },
                    ],
                    "TotalRecordCount": 2,
                },
            )
        if request.method == "POST" and path == "/Collections":
            name = (qs.get("Name") or [""])[0]
            ids = [x for x in (qs.get("Ids") or [""])[0].split(",") if x]
            next_id += 1
            bid = f"box_{next_id}"
            boxsets[bid] = {"Id": bid, "Name": name, "Type": "BoxSet", "members": ids}
            return httpx.Response(200, json={"Id": bid})
        if request.method == "GET" and path.startswith("/Users/u1/Items/box_"):
            bid = path.rsplit("/", 1)[-1]
            meta = boxsets.get(bid)
            return httpx.Response(200, json={"Id": bid, "Name": meta["Name"], "Type": "BoxSet"}) if meta else httpx.Response(404)
        if request.method == "DELETE" and path.startswith("/Collections/") and path.endswith("/Items"):
            bid = path.split("/")[2]
            remove_ids = set((qs.get("Ids") or [""])[0].split(","))
            if bid in boxsets:
                boxsets[bid]["members"] = [m for m in boxsets[bid]["members"] if m not in remove_ids]
            return httpx.Response(204)
        if request.method == "DELETE" and path.startswith("/Items/box_"):
            bid = path.rsplit("/", 1)[-1]
            boxsets.pop(bid, None)
            return httpx.Response(204)
        if path.endswith("/Images") or path.endswith("/Images/Primary") or path.endswith("/Refresh"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    fake_redis = _FakeRedis()
    settings_on = _test_settings(
        douban_enabled_collections='["douban_movie_horror"]',
        douban_collections_show_rank_prefix=True,
    )
    emby = EmbyClient(settings_on, transport=httpx.MockTransport(emby_handler))

    # Enable horror chart -> creates BoxSet + publishes rank rule + publishes boxsets root order.
    res_on = await reconcile_all_douban_collections(
        db_session,
        settings_on,
        emby=emby,
        redis=fake_redis,
        refresh_source=False,
        only_keys=["douban_movie_horror"],
    )
    assert res_on["ok"] is True
    assert res_on["synced"] == 1
    assert any(meta["Name"] == "豆瓣高分恐怖电影" for meta in boxsets.values())

    rules = await load_all_collection_orders(redis=fake_redis)
    horror_rule = next(r for r in rules.values() if r.kind == "douban_chart:douban_movie_horror")
    assert horror_rule.title_prefix_template == "Top {rank}. "
    assert horror_rule.ranks == {"emby_saw": 1, "emby_psycho": 2}
    root_rule = rules["view_boxsets"]
    assert root_rule.ranks["box_wish"] == 1
    assert root_rule.ranks[horror_rule.collection_id] > 1

    # Disable horror chart -> safely deletes BoxSet + clears Redis rule.
    settings_off = _test_settings(douban_enabled_collections="[]")
    res_off = await reconcile_all_douban_collections(
        db_session,
        settings_off,
        emby=emby,
        redis=fake_redis,
        refresh_source=False,
        only_keys=["douban_movie_horror"],
    )
    assert res_off["ok"] is True
    assert res_off["removed"] == 1
    assert all(meta["Name"] != "豆瓣高分恐怖电影" for meta in boxsets.values())
    rules_after = await load_all_collection_orders(redis=fake_redis)
    assert not any(r.kind == "douban_chart:douban_movie_horror" for r in rules_after.values())
    assert COLLECTION_ORDERS_REDIS_KEY in fake_redis.hashes


@pytest.mark.asyncio
async def test_douban_collections_api_routes(client, auth_headers, session):
    resp = await client.get("/api/v1/douban-collections", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["items"]) == 28
    assert data["enabled_keys"] == ["douban_top250"]
    assert data["show_rank_prefix"] is True
    assert data["auto_supplement"] is False
    assert data["poster_style"] == "douban_list"
    assert len(data["poster_style_options"]) == 4

    # Reject unknown chart keys and invalid poster styles.
    bad = await client.patch(
        "/api/v1/douban-collections/config",
        headers=auth_headers,
        json={"toggle": {"key": "does_not_exist", "enabled": True}},
    )
    assert bad.status_code == 422

    bad_style = await client.patch(
        "/api/v1/douban-collections/config",
        headers=auth_headers,
        json={"poster_style": "not_a_style"},
    )
    assert bad_style.status_code == 422

    # Switch poster style to douban_stack and back.
    style_resp = await client.patch(
        "/api/v1/douban-collections/config",
        headers=auth_headers,
        json={"poster_style": "douban_stack"},
    )
    assert style_resp.status_code == 200
    assert style_resp.json()["poster_style"] == "douban_stack"
    assert "douban_top250" in style_resp.json()["affected_keys"]

    # Toggle horror chart ON and toggle rank prefix OFF.
    patch_resp = await client.patch(
        "/api/v1/douban-collections/config",
        headers=auth_headers,
        json={
            "toggle": {"key": "douban_movie_horror", "enabled": True},
            "show_rank_prefix": False,
        },
    )
    assert patch_resp.status_code == 200
    updated = patch_resp.json()
    assert "douban_movie_horror" in updated["enabled_keys"]
    assert "douban_top250" in updated["enabled_keys"]
    assert updated["show_rank_prefix"] is False
    assert "douban_movie_horror" in updated["affected_keys"]

    # Toggle horror chart OFF.
    off_resp = await client.patch(
        "/api/v1/douban-collections/config",
        headers=auth_headers,
        json={"toggle": {"key": "douban_movie_horror", "enabled": False}},
    )
    assert off_resp.status_code == 200
    assert "douban_movie_horror" not in off_resp.json()["enabled_keys"]
    assert "douban_movie_horror" in off_resp.json()["affected_keys"]

    # Inspect items for an existing chart and 404 for unknown chart.
    items_resp = await client.get(
        "/api/v1/douban-collections/douban_movie_horror/items",
        headers=auth_headers,
    )
    assert items_resp.status_code == 200
    assert items_resp.json()["chart"]["name"] == "豆瓣高分恐怖电影"

    missing_resp = await client.get(
        "/api/v1/douban-collections/unknown_chart/items",
        headers=auth_headers,
    )
    assert missing_resp.status_code == 404

    # Manual sync endpoint accepts valid keys (including force_posters) and rejects invalid ones.
    sync_resp = await client.post(
        "/api/v1/douban-collections/sync",
        headers=auth_headers,
        json={"keys": ["douban_top250"], "refresh_source": False, "force_posters": True},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["ok"] is True
    assert sync_resp.json()["queued"] is True

    bad_sync = await client.post(
        "/api/v1/douban-collections/sync",
        headers=auth_headers,
        json={"keys": ["bad_key"]},
    )
    assert bad_sync.status_code == 422


def _make_sample_jpeg(color: tuple[int, int, int]) -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (200, 300), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_douban_poster_renderer_all_styles_and_fallbacks():
    import io
    from PIL import Image
    from internal.discovery.douban_poster import (
        DOUBAN_POSTER_THEMES,
        PosterEntry,
        compute_poster_fingerprint,
        render_collection_poster,
    )

    # Every catalog chart must have a dedicated visual theme.
    for spec in DOUBAN_COLLECTION_CATALOG:
        assert spec.key in DOUBAN_POSTER_THEMES, f"missing poster theme for {spec.key}"

    sample_entries = [
        PosterEntry(1, "肖申克的救赎", 9.7, 1994, _make_sample_jpeg((180, 90, 40)), "e1"),
        PosterEntry(2, "霸王别姬", 9.6, 1993, None, "e2"),  # tests missing-image placeholder
        PosterEntry(3, "孤单又灿烂的神：鬼怪超长测试片名自动省略", 8.9, 2016, _make_sample_jpeg((40, 80, 140)), "e3"),
        PosterEntry(4, "泰坦尼克号", 9.5, 1997, _make_sample_jpeg((30, 50, 90)), "e4"),
    ]

    for style in ("douban_list", "douban_stack", "douban_minimal"):
        for subset in ([], sample_entries[:1], sample_entries[:2], sample_entries):
            raw = render_collection_poster(
                chart_key="douban_top250",
                chart_name="豆瓣电影Top250",
                style=style,
                entries=subset,
            )
            assert raw[:2] == b"\xff\xd8"  # valid JPEG SOI
            with Image.open(io.BytesIO(raw)) as img:
                assert img.size == (600, 900)

    fp_a = compute_poster_fingerprint(chart_key="douban_top250", style="douban_list", entries=sample_entries)
    fp_b = compute_poster_fingerprint(chart_key="douban_top250", style="douban_stack", entries=sample_entries)
    assert fp_a != fp_b


@pytest.mark.asyncio
async def test_emby_poster_upload_idempotency_and_switch_to_native(session):
    import base64
    from internal.discovery.douban_collections import DOUBAN_COLLECTION_MAP, sync_collection_poster

    await _create_playable_item(
        session,
        item_id="mi_saw_p",
        title="电锯惊魂",
        media_type=MediaType.movie,
        tmdb_id="176",
        year=2004,
    )
    session.add(
        DoubanChartEntry(
            chart_key="douban_movie_horror",
            rank=1,
            douban_id="1417598",
            title="电锯惊魂",
            year=2004,
            rating=8.7,
            media_type=MediaType.movie,
            tmdb_id="176",
            media_item_id="mi_saw_p",
        )
    )
    await session.flush()

    sample_jpg = _make_sample_jpeg((140, 30, 30))
    uploaded_payloads: list[bytes] = []
    deleted_primaries: list[str] = []
    has_primary = {"box_h": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/Items/emby_saw/Images/Primary":
            return httpx.Response(200, content=sample_jpg, headers={"Content-Type": "image/jpeg"})
        if request.method == "GET" and path == "/Items/box_h/Images":
            items = [{"ImageType": "Primary", "Path": "/tmp/custom.jpg"}] if has_primary["box_h"] else []
            return httpx.Response(200, json=items)
        if request.method == "POST" and path == "/Items/box_h/Images/Primary":
            decoded = base64.b64decode(request.content)
            uploaded_payloads.append(decoded)
            has_primary["box_h"] = True
            return httpx.Response(204)
        if request.method == "DELETE" and path == "/Items/box_h/Images/Primary":
            deleted_primaries.append("box_h")
            has_primary["box_h"] = False
            return httpx.Response(204)
        if request.method == "POST" and path == "/Items/box_h/Refresh":
            has_primary["box_h"] = True
            return httpx.Response(204)
        if request.method == "GET" and path == "/Items/box_h/Images/Primary":
            return httpx.Response(200, content=sample_jpg)
        return httpx.Response(404)

    fake_redis = _FakeRedis()
    spec = DOUBAN_COLLECTION_MAP["douban_movie_horror"]
    primary_index = {"by_streamweave": {"mi_saw_p": "emby_saw"}, "by_tmdb": {("movie", "176"): "emby_saw"}}

    # 1. First sync uploads Douban-styled JPEG via Base64 POST.
    settings_list = _test_settings(douban_collections_poster_style="douban_list")
    emby = EmbyClient(settings_list, transport=httpx.MockTransport(handler))
    res1 = await sync_collection_poster(
        session,
        settings_list,
        chart_key="douban_movie_horror",
        spec=spec,
        collection_id="box_h",
        emby=emby,
        primary_index=primary_index,
        redis=fake_redis,
    )
    assert res1["ok"] is True and res1["updated"] is True
    assert len(uploaded_payloads) == 1
    assert uploaded_payloads[0][:2] == b"\xff\xd8"

    # 2. Second sync with identical fingerprint skips re-upload cleanly.
    res2 = await sync_collection_poster(
        session,
        settings_list,
        chart_key="douban_movie_horror",
        spec=spec,
        collection_id="box_h",
        emby=emby,
        primary_index=primary_index,
        redis=fake_redis,
    )
    assert res2["ok"] is True and res2["skipped"] is True
    assert len(uploaded_payloads) == 1

    # 3. Switching style to douban_stack triggers a new upload.
    settings_stack = _test_settings(douban_collections_poster_style="douban_stack")
    res3 = await sync_collection_poster(
        session,
        settings_stack,
        chart_key="douban_movie_horror",
        spec=spec,
        collection_id="box_h",
        emby=emby,
        primary_index=primary_index,
        redis=fake_redis,
    )
    assert res3["ok"] is True and res3["updated"] is True
    assert len(uploaded_payloads) == 2

    # 4. Switching back to emby_native deletes custom Primary image and restores native collage.
    settings_native = _test_settings(douban_collections_poster_style="emby_native")
    res4 = await sync_collection_poster(
        session,
        settings_native,
        chart_key="douban_movie_horror",
        spec=spec,
        collection_id="box_h",
        emby=emby,
        primary_index=primary_index,
        redis=fake_redis,
    )
    assert res4["ok"] is True and res4["updated"] is True
    assert deleted_primaries == ["box_h"]


@pytest.mark.asyncio
async def test_ensure_chart_targets_queued_backfills_tags_and_resolves_alias(session):
    """Cached missing chart entries must backfill missing CatalogTargets, tag legacy repair targets,
    and resolve minor Chinese translation gaps like 机智牢房生活 -> 机智的监狱生活."""
    # 1. Missing movie not yet in CatalogTarget
    session.add(
        DoubanChartEntry(
            chart_key="douban_movie_horror",
            rank=4,
            douban_id="1292225",
            title="闪灵",
            year=1980,
            rating=8.3,
            media_type=MediaType.movie,
            tmdb_id="694",
            media_item_id=None,
        )
    )
    # 2. Missing TV whose CatalogTarget already exists under low-priority repair source
    session.add(
        CatalogTarget(
            id="qmt_existing_glory",
            source="repair",
            source_rank=None,
            media_type=MediaType.tv,
            title="黑暗荣耀",
            year=2022,
            tmdb_id="136283",
            status=CatalogTargetStatus.matched,
        )
    )
    session.add(
        DoubanChartEntry(
            chart_key="douban_tv_korean",
            rank=2,
            douban_id="35314632",
            title="黑暗荣耀",
            year=2022,
            rating=8.9,
            media_type=MediaType.tv,
            tmdb_id="136283",
            media_item_id=None,
        )
    )
    # 3. Missing TV with no tmdb_id due to slight Douban/TMDB translation difference
    session.add(
        DoubanChartEntry(
            chart_key="douban_tv_korean",
            rank=11,
            douban_id="27081753",
            title="机智牢房生活",
            year=2017,
            rating=9.4,
            media_type=MediaType.tv,
            tmdb_id=None,
            media_item_id=None,
        )
    )
    await session.flush()

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(request.url.query.decode())
        if "机智牢房生活" in (qs.get("query") or [""])[0]:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 74821,
                            "name": "机智的监狱生活",
                            "original_name": "슬기로운 감빵생활",
                            "first_air_date": "2017-11-22",
                            "popularity": 85.0,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"results": []})

    settings = _test_settings(douban_collections_auto_supplement=True)
    tmdb = TMDBClient(settings, transport=httpx.MockTransport(tmdb_handler))

    res = await _ensure_chart_targets_queued(
        session,
        settings,
        ["douban_movie_horror", "douban_tv_korean"],
        tmdb=tmdb,
    )
    assert res["created"] == 2
    assert res["tagged"] == 1
    assert res["tmdb_resolved"] == 1

    targets = {
        (t.media_type, t.tmdb_id): t
        for t in (await session.execute(select(CatalogTarget))).scalars().all()
    }
    shining = targets[(MediaType.movie, "694")]
    assert shining.source == "douban_chart:douban_movie_horror"
    assert '"douban_chart:douban_movie_horror":4' in (shining.collection_ranks or "")

    glory = targets[(MediaType.tv, "136283")]
    assert glory.status == CatalogTargetStatus.pending
    assert '"douban_chart:douban_tv_korean":2' in (glory.collection_ranks or "")

    playbook = targets[(MediaType.tv, "74821")]
    assert playbook.source == "douban_chart:douban_tv_korean"
    assert playbook.status == CatalogTargetStatus.pending


@pytest.mark.asyncio
async def test_publish_boxsets_root_order_ranks_all_per_user_wish_collections_first():
    from internal.discovery.douban_collections import publish_boxsets_root_order
    from internal.emby.collection_order import load_all_collection_orders

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/Users":
            return httpx.Response(
                200,
                json=[{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}}],
            )
        if path == "/Users/u1/Views":
            return httpx.Response(
                200,
                json={"Items": [{"Id": "view_boxsets", "Name": "合集", "CollectionType": "boxsets"}]},
            )
        if path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[{"Name": "合集", "CollectionType": "boxsets", "ItemId": "view_boxsets"}],
            )
        if path == "/Users/u1/Items" and request.url.params.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {"Id": "col_top250", "Name": "豆瓣电影Top250", "Tags": []},
                        {"Id": "col_wish_admin", "Name": "豆瓣想看 · admin", "Tags": ["sw_wish_owner:u1"]},
                        {"Id": "col_wish_ajun", "Name": "豆瓣想看 · ajun", "Tags": ["sw_wish_owner:u2"]},
                        {"Id": "col_weekly", "Name": "一周口碑电影榜", "Tags": []},
                    ]
                },
            )
        return httpx.Response(404)

    class _HashRedis:
        def __init__(self) -> None:
            self.hashes: dict[str, dict[str, str]] = {}

        async def hset(self, key: str, field: str, value: str) -> None:
            self.hashes.setdefault(key, {})[field] = value

        async def hgetall(self, key: str) -> dict[str, str]:
            return dict(self.hashes.get(key, {}))

    fake_redis = _HashRedis()
    settings = _test_settings()
    emby = EmbyClient(settings, transport=httpx.MockTransport(handler))
    res = await publish_boxsets_root_order(settings, emby=emby, redis=fake_redis)
    assert res is True

    rules = await load_all_collection_orders(redis=fake_redis)
    root = rules["view_boxsets"]
    assert root.ranks["col_wish_admin"] == 1
    assert root.ranks["col_wish_ajun"] == 1
    assert root.ranks["col_top250"] == 2
    assert root.ranks["col_weekly"] > root.ranks["col_top250"]


