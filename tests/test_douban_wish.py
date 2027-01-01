"""Tests for personal Douban wish list synchronization and Emby BoxSet integration."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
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
    DoubanWishItem,
    Incident,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    TaskState,
    WatchlistEntry,
)
from internal.discovery.douban import (
    DoubanAuthError,
    DoubanClient,
    normalize_douban_user_id,
)
from internal.discovery.douban_wish import (
    reconcile_douban_wish_emby_collection,
    sync_douban_wish,
)
from internal.discovery.tmdb import TMDBClient
from internal.emby.client import EmbyClient
from internal.watchlist import subscribe


def _test_settings(**overrides) -> Settings:
    base = {
        "app_env": "test",
        "tmdb_api_key": "tmdb-test-key",
        "emby_url": "http://emby.test:8096",
        "emby_api_key": "emby-test-key",
        "douban_user_id": "12345678",
        "douban_cookie": "",
        "douban_wish_collection_name": "豆瓣想看",
        "douban_wish_emby_user_id": "",
        "douban_wish_auto_subscribe": True,
        "douban_wish_sync_removals": True,
        "douban_wish_max_items": 500,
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
    year: int = 2024,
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


def test_normalize_douban_user_id():
    assert normalize_douban_user_id("12345678") == "12345678"
    assert normalize_douban_user_id("  ahbei  ") == "ahbei"
    assert normalize_douban_user_id("https://www.douban.com/people/987654321/") == "987654321"
    assert normalize_douban_user_id("https://movie.douban.com/people/my_name/wish?start=0") == "my_name"
    assert normalize_douban_user_id("m.douban.com/people/user-01/interests") == "user-01"
    assert normalize_douban_user_id("") == ""
    with pytest.raises(ValueError):
        normalize_douban_user_id("../etc/passwd")
    with pytest.raises(ValueError):
        normalize_douban_user_id("https://movie.douban.com/subject/1292052/")


@pytest.mark.asyncio
async def test_douban_wish_rexxar_pagination_and_truncation():
    seen_cookies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("cookie", ""))
        qs = parse_qs(request.url.query.decode())
        start = int(qs.get("start", ["0"])[0])
        if start == 0:
            return httpx.Response(
                200,
                json={
                    "total": 3,
                    "interests": [
                        {
                            "create_time": "2026-06-01 20:00:00",
                            "subject": {
                                "id": "1292052",
                                "title": "肖申克的救赎",
                                "original_title": "The Shawshank Redemption",
                                "year": "1994",
                                "type": "movie",
                                "url": "https://movie.douban.com/subject/1292052/",
                                "pic": {"large": "https://img.example/1.jpg"},
                            },
                        },
                        {
                            "create_time": "2026-05-20 10:00:00",
                            "subject": {
                                "id": "35202793",
                                "title": "漫长的季节",
                                "year": "2023",
                                "type": "tv",
                                "is_tv": True,
                                "episodes_info": "全12集",
                                "url": "https://movie.douban.com/subject/35202793/",
                            },
                        },
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "total": 3,
                "interests": [
                    {
                        "create_time": "2026-05-01 09:00:00",
                        "subject": {
                            "id": "30181250",
                            "title": "沙丘2",
                            "year": "2024",
                            "type": "movie",
                        },
                    }
                ],
            },
        )

    client = DoubanClient(_test_settings(), transport=httpx.MockTransport(handler))
    full = await client.user_wish_list("12345678", cookie="dbcl2=secret_token; ck=abc", limit=500)
    assert full.channel == "rexxar_cookie"
    assert full.is_complete_snapshot is True
    assert full.total == 3
    assert len(full.items) == 3
    assert full.items[0].douban_id == "1292052"
    assert full.items[0].douban_type == "movie"
    assert full.items[1].douban_id == "35202793"
    assert full.items[1].douban_type == "tv"
    assert any("dbcl2=secret_token" in c for c in seen_cookies)

    # When total > limit, snapshot must NOT be marked complete to prevent accidental removals.
    truncated = await client.user_wish_list("12345678", cookie="dbcl2=secret_token", limit=2)
    assert len(truncated.items) == 2
    assert truncated.is_complete_snapshot is False
    assert truncated.warnings


@pytest.mark.asyncio
async def test_douban_wish_falls_back_to_web_html_and_rss():
    web_html = """
    <html>
    <head><title>测试用户想看的电影(2)</title></head>
    <body>
      <h1>测试用户想看的电影(2)</h1>
      <div class="item comment-item">
        <div class="pic"><a href="https://movie.douban.com/subject/1292052/"><img src="https://img/a.jpg" /></a></div>
        <div class="info">
          <ul>
            <li class="title"><a href="https://movie.douban.com/subject/1292052/"><em>肖申克的救赎 / The Shawshank Redemption</em></a></li>
            <li class="intro">1994-09-10 / 蒂姆·罗宾斯</li>
            <li><span class="date">2026-06-02</span></li>
          </ul>
        </div>
      </div>
      <div class="item comment-item">
        <div class="info">
          <ul>
            <li class="title"><a href="https://movie.douban.com/subject/35202793/"><em>繁花 第一季</em></a></li>
            <li class="intro">2023-12-27 / 全30集</li>
            <li><span class="date">2026-06-01</span></li>
          </ul>
        </div>
      </div>
    </body></html>
    """

    def web_fallback_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "m.douban.com":
            return httpx.Response(403, text="forbidden")
        if request.url.host == "movie.douban.com":
            return httpx.Response(200, text=web_html)
        return httpx.Response(404)

    client = DoubanClient(_test_settings(), transport=httpx.MockTransport(web_fallback_handler))
    res = await client.user_wish_list("12345678")
    assert res.channel == "web_html"
    assert res.is_complete_snapshot is True
    assert len(res.items) == 2
    assert res.items[0].title == "肖申克的救赎"
    assert res.items[0].original_title == "The Shawshank Redemption"
    assert res.items[0].year == 1994
    assert res.items[1].douban_type == "tv"

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>想看沙丘2</title>
        <link>https://movie.douban.com/subject/30181250/</link>
        <pubDate>Mon, 01 Jun 2026 12:00:00 GMT</pubDate>
      </item>
      <item>
        <title>看过肖申克的救赎</title>
        <link>https://movie.douban.com/subject/1292052/</link>
        <pubDate>Mon, 01 Jun 2026 10:00:00 GMT</pubDate>
      </item>
      <item>
        <title>想读三体</title>
        <link>https://book.douban.com/subject/2567698/</link>
        <pubDate>Mon, 01 Jun 2026 09:00:00 GMT</pubDate>
      </item>
    </channel></rss>
    """

    def rss_fallback_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"m.douban.com", "movie.douban.com"}:
            return httpx.Response(403, text="blocked")
        if request.url.host == "www.douban.com":
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(404)

    rss_client = DoubanClient(_test_settings(), transport=httpx.MockTransport(rss_fallback_handler))
    rss_res = await rss_client.user_wish_list("12345678")
    assert rss_res.channel == "rss"
    assert rss_res.is_complete_snapshot is False
    assert [row.douban_id for row in rss_res.items] == ["30181250"]
    assert rss_res.items[0].title == "沙丘2"


@pytest.mark.asyncio
async def test_emby_collection_sync_prefers_primary_items_and_preserves_manual_entries():
    emby_state: dict = {
        "collection_id": None,
        "collection_items": [],
        "created_calls": [],
        "added_calls": [],
        "deleted_calls": [],
    }

    def emby_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        qs = parse_qs(request.url.query.decode())
        if path == "/Users":
            return httpx.Response(
                200,
                json=[
                    {"Id": "u_guest", "Name": "Guest", "Policy": {"IsAdministrator": False, "IsDisabled": False}},
                    {"Id": "u_admin", "Name": "Admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}},
                ],
            )
        if path == "/Users/u_admin/Views":
            return httpx.Response(200, json={"Items": [{"Id": "v_box", "Name": "合集", "CollectionType": "boxsets"}]})
        if path == "/Users/u_admin/Items":
            include_types = qs.get("IncludeItemTypes", [""])[0]
            parent_id = qs.get("ParentId", [""])[0]
            if parent_id and parent_id == emby_state["collection_id"]:
                return httpx.Response(
                    200,
                    json={
                        "Items": [{"Id": iid} for iid in emby_state["collection_items"]],
                        "TotalRecordCount": len(emby_state["collection_items"]),
                    },
                )
            if include_types == "BoxSet":
                if emby_state["collection_id"]:
                    return httpx.Response(200, json={"Items": [{"Id": emby_state["collection_id"], "Name": "豆瓣想看"}]})
                return httpx.Response(200, json={"Items": []})
            return httpx.Response(
                200,
                json={
                    "Items": [
                        # Mirrored Top250 entry must be ignored in favor of primary library item.
                        {
                            "Id": "emby_chart_dup",
                            "Type": "Movie",
                            "Path": "/media/STRM/豆瓣电影Top250/001. 肖申克的救赎 (1994)/Top 001. 肖申克的救赎.1994.strm",
                            "ProviderIds": {"Tmdb": "278", "StreamWeave": "item_shawshank"},
                        },
                        {
                            "Id": "emby_primary_movie",
                            "Type": "Movie",
                            "Path": "/media/STRM/电影/美国/肖申克的救赎 (1994)/肖申克的救赎.1994.strm",
                            "ProviderIds": {"Tmdb": "278", "StreamWeave": "item_shawshank"},
                        },
                        {
                            "Id": "emby_primary_series",
                            "Type": "Series",
                            "Path": "/media/STRM/电视剧/中国/漫长的季节 (2023)",
                            "ProviderIds": {"Tmdb": "224372", "StreamWeave": "item_season"},
                        },
                    ],
                    "TotalRecordCount": 3,
                },
            )
        if path == "/Collections" and request.method == "POST":
            ids = [v for v in qs.get("Ids", [""])[0].split(",") if v]
            emby_state["created_calls"].append(ids)
            emby_state["collection_id"] = "col_999"
            emby_state["collection_items"] = list(ids)
            return httpx.Response(200, json={"Id": "col_999"})
        if path == "/Collections/col_999/Items" and request.method == "POST":
            ids = [v for v in qs.get("Ids", [""])[0].split(",") if v]
            emby_state["added_calls"].append(ids)
            for iid in ids:
                if iid not in emby_state["collection_items"]:
                    emby_state["collection_items"].append(iid)
            return httpx.Response(204)
        if path == "/Collections/col_999/Items" and request.method == "DELETE":
            ids = [v for v in qs.get("Ids", [""])[0].split(",") if v]
            emby_state["deleted_calls"].append(ids)
            emby_state["collection_items"] = [i for i in emby_state["collection_items"] if i not in ids]
            return httpx.Response(204)
        return httpx.Response(404)

    emby = EmbyClient(_test_settings(), transport=httpx.MockTransport(emby_handler))
    index = await emby.build_primary_item_index(user_id="u_admin")
    assert index["by_streamweave"]["item_shawshank"] == "emby_primary_movie"
    assert index["by_tmdb"][("movie", "278")] == "emby_primary_movie"
    assert index["by_tmdb"][("tv", "224372")] == "emby_primary_series"

    # First sync creates collection with both movie and series (not mirrored chart).
    res1 = await emby.sync_collection_items(
        collection_name="豆瓣想看",
        desired_item_ids=["emby_primary_movie", "emby_primary_series"],
        remove_candidate_ids=set(),
    )
    assert res1["ok"] is True
    assert res1["created"] is True
    assert res1["user_name"] == "Admin"
    assert res1["collections_view_visible"] is True
    assert emby_state["collection_items"] == ["emby_primary_movie", "emby_primary_series"]

    # Simulate user manually adding another movie to the Emby collection.
    emby_state["collection_items"].append("emby_user_manual_movie")

    # Second sync removes only the managed movie that was unwished, keeping user's manual item.
    res2 = await emby.sync_collection_items(
        collection_name="豆瓣想看",
        desired_item_ids=["emby_primary_series"],
        remove_candidate_ids={"emby_primary_movie"},
    )
    assert res2["ok"] is True
    assert res2["removed"] == 1
    assert "emby_primary_movie" not in emby_state["collection_items"]
    assert "emby_primary_series" in emby_state["collection_items"]
    assert "emby_user_manual_movie" in emby_state["collection_items"]


@pytest.mark.asyncio
async def test_douban_wish_end_to_end_sync_watchlist_and_removal_safety(session):
    # Pre-seed: 1 playable movie in library; 1 movie manually subscribed by user in watchlist.
    in_lib = await _create_playable_item(
        session,
        item_id="item_shawshank",
        title="肖申克的救赎",
        media_type=MediaType.movie,
        tmdb_id="278",
        year=1994,
    )
    manual_entry, _ = await subscribe(
        session,
        tmdb_id="693134",
        media_type=MediaType.movie,
        details={"id": 693134, "title": "沙丘2", "release_date": "2024-03-01"},
    )
    await session.commit()

    # Recent theatrical release (5 days ago) must still resolve for personal wish list!
    recent_release = (date.today() - timedelta(days=5)).isoformat()

    douban_phase = {"step": 1}
    emby_state = {
        "collection_id": None,
        "collection_items": [],
        "emby_calls": 0,
        "extra_emby_items": [],
    }

    def douban_handler(request: httpx.Request) -> httpx.Response:
        if douban_phase["step"] == 1:
            return httpx.Response(
                200,
                json={
                    "total": 3,
                    "interests": [
                        {
                            "create_time": "2026-06-10 12:00:00",
                            "subject": {"id": "1292052", "title": "肖申克的救赎", "year": "1994", "type": "movie"},
                        },
                        {
                            "create_time": "2026-06-09 12:00:00",
                            "subject": {"id": "30181250", "title": "沙丘2", "year": "2024", "type": "movie"},
                        },
                        {
                            "create_time": "2026-06-08 12:00:00",
                            "subject": {"id": "9990001", "title": "院线新片", "year": str(date.today().year), "type": "movie"},
                        },
                    ],
                },
            )
        if douban_phase["step"] == 2:
            # RSS-like partial failure fallback must NOT remove items.
            if request.url.host in {"m.douban.com", "movie.douban.com"}:
                return httpx.Response(403, text="blocked")
            return httpx.Response(
                200,
                text="""<?xml version="1.0"?><rss><channel>
                <item><title>想看肖申克的救赎</title><link>https://movie.douban.com/subject/1292052/</link></item>
                </channel></rss>""",
            )
        # Step 3: complete snapshot where user unwished ALL 3 items (marked watched).
        return httpx.Response(200, json={"total": 0, "interests": []})

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(request.url.query.decode())
        path = request.url.path
        if path.endswith("/search/movie"):
            q = qs.get("query", [""])[0]
            if "肖申克" in q:
                return httpx.Response(200, json={"results": [{"id": 278, "title": "肖申克的救赎", "release_date": "1994-09-23", "popularity": 100}]})
            if "沙丘" in q:
                return httpx.Response(200, json={"results": [{"id": 693134, "title": "沙丘2", "release_date": "2024-03-01", "popularity": 90}]})
            if "院线新片" in q:
                return httpx.Response(200, json={"results": [{"id": 888001, "title": "院线新片", "release_date": recent_release, "popularity": 80}]})
            return httpx.Response(200, json={"results": []})
        if path.endswith("/movie/888001"):
            return httpx.Response(200, json={"id": 888001, "title": "院线新片", "release_date": recent_release})
        return httpx.Response(404)

    def emby_handler(request: httpx.Request) -> httpx.Response:
        emby_state["emby_calls"] += 1
        path = request.url.path
        qs = parse_qs(request.url.query.decode())
        if path == "/Users":
            return httpx.Response(200, json=[{"Id": "u1", "Name": "Admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}}])
        if path == "/Users/u1/Views":
            return httpx.Response(200, json={"Items": [{"Id": "v1", "CollectionType": "boxsets"}]})
        if path == "/Users/u1/Items":
            if qs.get("ParentId", [""])[0] == emby_state["collection_id"] and emby_state["collection_id"]:
                return httpx.Response(200, json={"Items": [{"Id": iid} for iid in emby_state["collection_items"]], "TotalRecordCount": len(emby_state["collection_items"])})
            if qs.get("IncludeItemTypes", [""])[0] == "BoxSet":
                return httpx.Response(200, json={"Items": [{"Id": emby_state["collection_id"], "Name": "豆瓣想看"}] if emby_state["collection_id"] else []})
            rows = [
                {
                    "Id": "emby_shawshank",
                    "Type": "Movie",
                    "Path": "/media/STRM/电影/美国/肖申克的救赎 (1994)/肖申克的救赎.1994.strm",
                    "ProviderIds": {"Tmdb": "278", "StreamWeave": "item_shawshank"},
                },
                *emby_state["extra_emby_items"],
            ]
            return httpx.Response(200, json={"Items": rows, "TotalRecordCount": len(rows)})
        if path == "/Collections" and request.method == "POST":
            ids = [v for v in qs.get("Ids", [""])[0].split(",") if v]
            emby_state["collection_id"] = "col_wish"
            emby_state["collection_items"] = list(ids)
            return httpx.Response(200, json={"Id": "col_wish"})
        if path == "/Collections/col_wish/Items" and request.method == "POST":
            for iid in [v for v in qs.get("Ids", [""])[0].split(",") if v]:
                if iid not in emby_state["collection_items"]:
                    emby_state["collection_items"].append(iid)
            return httpx.Response(204)
        if path == "/Collections/col_wish/Items" and request.method == "DELETE":
            removed = set(v for v in qs.get("Ids", [""])[0].split(",") if v)
            emby_state["collection_items"] = [i for i in emby_state["collection_items"] if i not in removed]
            return httpx.Response(204)
        return httpx.Response(404)

    settings = _test_settings()
    douban = DoubanClient(settings, transport=httpx.MockTransport(douban_handler))
    tmdb = TMDBClient(settings, transport=httpx.MockTransport(tmdb_handler))
    emby = EmbyClient(settings, transport=httpx.MockTransport(emby_handler))

    # Step 1: Full initial sync.
    res1 = await sync_douban_wish(session, settings, tmdb=tmdb, douban=douban, emby=emby)
    await session.commit()
    assert res1.fetched == 3
    assert res1.matched_new == 3
    assert res1.in_emby_collection == 1
    assert res1.watching == 2
    assert res1.subscribed_new == 1  # Only 院线新片 is newly subscribed; 沙丘2 was already manual!
    assert emby_state["collection_items"] == ["emby_shawshank"]

    # Check catalog_supplement was woken up.
    supp_task = await session.get(TaskState, "catalog_supplement")
    assert supp_task is not None and supp_task.run_requested is True

    # Check managed_watchlist distinction.
    wish_dune = (await session.execute(select(DoubanWishItem).where(DoubanWishItem.douban_id == "30181250"))).scalar_one()
    wish_new = (await session.execute(select(DoubanWishItem).where(DoubanWishItem.douban_id == "9990001"))).scalar_one()
    assert wish_dune.watchlist_entry_id == manual_entry.id
    assert wish_dune.managed_watchlist is False
    assert wish_new.watchlist_entry_id is not None
    assert wish_new.managed_watchlist is True

    # Dirty reconcile when nothing changed must issue ZERO Emby HTTP calls.
    calls_before = emby_state["emby_calls"]
    noop = await reconcile_douban_wish_emby_collection(session, settings, emby=emby, only_if_dirty=True)
    assert noop["skipped"] is True
    assert emby_state["emby_calls"] == calls_before

    # Simulate 院线新片 getting ingested into local library & indexed in Emby -> dirty reconcile auto-adds it!
    new_media = await _create_playable_item(
        session,
        item_id="item_new_movie",
        title="院线新片",
        media_type=MediaType.movie,
        tmdb_id="888001",
        year=date.today().year,
    )
    emby_state["extra_emby_items"].append(
        {
            "Id": "emby_new_movie",
            "Type": "Movie",
            "Path": "/media/STRM/电影/中国/院线新片/院线新片.strm",
            "ProviderIds": {"Tmdb": "888001", "StreamWeave": new_media.id},
        }
    )
    await session.commit()
    reconciled = await reconcile_douban_wish_emby_collection(session, settings, emby=emby, only_if_dirty=True)
    await session.commit()
    assert reconciled["ok"] is True
    assert reconciled["added"] == 1
    assert set(emby_state["collection_items"]) == {"emby_shawshank", "emby_new_movie"}

    # Step 2: RSS fallback (partial snapshot) must NOT remove any existing wish items!
    douban_phase["step"] = 2
    res2 = await sync_douban_wish(session, settings, tmdb=tmdb, douban=douban, emby=emby)
    await session.commit()
    assert res2.channel == "rss"
    assert res2.is_complete_snapshot is False
    assert res2.removed == 0
    assert set(emby_state["collection_items"]) == {"emby_shawshank", "emby_new_movie"}

    # Step 3: Complete snapshot where user cleared all wish items -> Emby collection emptied,
    # primary MediaItems preserved, manual watchlist entry preserved!
    douban_phase["step"] = 3
    res3 = await sync_douban_wish(session, settings, tmdb=tmdb, douban=douban, emby=emby)
    await session.commit()
    assert res3.is_complete_snapshot is True
    assert res3.removed == 3
    assert emby_state["collection_items"] == []
    # Main library MediaItem must NEVER be deleted.
    assert await session.get(MediaItem, in_lib.id) is not None
    assert await session.get(MediaItem, new_media.id) is not None
    # User's manual watchlist entry must remain intact.
    assert await session.get(WatchlistEntry, manual_entry.id) is not None


@pytest.mark.asyncio
async def test_douban_auth_failure_records_incident_and_preserves_existing_items(session):
    session.add(
        DoubanWishItem(
            douban_user_id="12345678",
            douban_id="1292052",
            title="肖申克的救赎",
            status="active",
            tmdb_id="278",
            media_type=MediaType.movie,
            match_status="matched",
            in_emby_collection=True,
        )
    )
    await session.commit()

    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="login required")

    settings = _test_settings(douban_cookie="dbcl2=expired")
    douban = DoubanClient(settings, transport=httpx.MockTransport(auth_fail_handler))
    tmdb = TMDBClient(settings)
    res = await sync_douban_wish(session, settings, tmdb=tmdb, douban=douban)
    await session.commit()

    assert res.errors
    row = (await session.execute(select(DoubanWishItem).where(DoubanWishItem.douban_id == "1292052"))).scalar_one()
    assert row.status == "active"
    assert row.in_emby_collection is True
    incident = (await session.execute(select(Incident).where(Incident.dedup_key == "douban:auth_failed"))).scalar_one_or_none()
    assert incident is not None
    assert incident.status == "open"


@pytest.mark.asyncio
async def test_douban_wish_settings_and_routes_api(client, auth_headers, session, monkeypatch):
    # 1. Save douban_wish settings including URL normalization & encrypted cookie.
    patch_resp = await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={
            "values": {
                "douban_user_id": "https://www.douban.com/people/55667788/",
                "douban_cookie": "dbcl2=top_secret_cookie_value",
                "douban_wish_collection_name": "我的豆瓣想看",
                "douban_wish_auto_subscribe": True,
                "douban_wish_sync_removals": True,
                "douban_wish_max_items": 300,
                "tmdb_api_key": "tmdb-test-key",
            }
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    dw_group = patch_resp.json()["groups"]["douban_wish"]
    assert dw_group["douban_user_id"]["value"] == "55667788"
    assert dw_group["douban_cookie"]["secret"] is True
    assert dw_group["douban_cookie"]["configured"] is True
    assert dw_group["douban_cookie"]["value"] is None
    assert dw_group["douban_wish_collection_name"]["value"] == "我的豆瓣想看"

    # Secrets endpoint reveals decrypted cookie for authorized admin.
    secrets_resp = await client.get("/api/v1/settings/douban_wish/secrets", headers=auth_headers)
    assert secrets_resp.status_code == 200
    assert secrets_resp.json()["values"]["douban_cookie"] == "dbcl2=top_secret_cookie_value"

    # 2. Seed one unmatched wish item and query summary & items endpoints.
    wish = DoubanWishItem(
        douban_user_id="55667788",
        douban_id="36000001",
        title="未匹配冷门片",
        year=2025,
        douban_type="movie",
        status="active",
        match_status="unmatched",
        match_error="未找到匹配",
    )
    session.add(wish)
    await session.commit()

    summary_resp = await client.get("/api/v1/douban-wish/summary", headers=auth_headers)
    assert summary_resp.status_code == 200
    summary = summary_resp.json()
    assert summary["configured"] is True
    assert summary["douban_user_id"] == "55667788"
    assert summary["collection_name"] == "我的豆瓣想看"
    assert summary["counts"]["unmatched"] == 1

    items_resp = await client.get("/api/v1/douban-wish/items?status=unmatched", headers=auth_headers)
    assert items_resp.status_code == 200
    assert items_resp.json()["total"] == 1
    assert items_resp.json()["items"][0]["id"] == wish.id

    # 3. Manual TMDB bind endpoint attaches TMDB ID and subscribes to watchlist.
    async def fake_details(self, media_type: str, tmdb_id: str):
        return {"id": int(tmdb_id), "title": "未匹配冷门片", "release_date": "2025-02-01"}

    monkeypatch.setattr(TMDBClient, "details", fake_details)
    bind_resp = await client.post(
        f"/api/v1/douban-wish/items/{wish.id}/bind-tmdb",
        headers=auth_headers,
        json={"tmdb_id": "778899", "media_type": "movie"},
    )
    assert bind_resp.status_code == 200, bind_resp.text
    bound = bind_resp.json()["item"]
    assert bound["tmdb_id"] == "778899"
    assert bound["state"] == "watching"
    assert bound["watchlist_entry_id"] is not None

    # 4. Trigger full sync queues douban_wish_sync task.
    sync_resp = await client.post(
        "/api/v1/douban-wish/sync",
        headers=auth_headers,
        json={"emby_only": False},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["ok"] is True
    task_row = await session.get(TaskState, "douban_wish_sync", populate_existing=True)
    assert task_row is not None and task_row.run_requested is True

    # 5. Validate douban_wish target and list Emby users endpoints.
    from internal.discovery.douban import DoubanWishEntry, DoubanWishFetchResult

    async def fake_wish_list(self, user_id: str, *, cookie: str = "", limit: int = 500):
        return DoubanWishFetchResult(
            items=[DoubanWishEntry(douban_id="1292052", title="肖申克的救赎", year=1994, douban_type="movie")],
            total=12,
            channel="rexxar_cookie",
            is_complete_snapshot=True,
        )

    async def fake_list_users(self):
        return [{"id": "u_admin", "name": "Admin", "is_admin": True, "disabled": False}]

    monkeypatch.setattr(DoubanClient, "user_wish_list", fake_wish_list)
    monkeypatch.setattr(EmbyClient, "list_users", fake_list_users)

    validate_resp = await client.post(
        "/api/v1/settings/validate",
        headers=auth_headers,
        json={
            "target": "douban_wish",
            "values": {
                "douban_user_id": "https://www.douban.com/people/55667788/",
                "emby_url": "http://emby.test:8096",
                "emby_api_key": "emby-test-key",
            },
        },
    )
    assert validate_resp.status_code == 200
    assert validate_resp.json()["ok"] is True
    assert "12 部" in validate_resp.json()["message"]

    await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={"values": {"emby_url": "http://emby.test:8096", "emby_api_key": "emby-test-key"}},
    )
    users_resp = await client.get("/api/v1/settings/emby/users", headers=auth_headers)
    assert users_resp.status_code == 200
    assert users_resp.json()["enabled"] is True
    assert users_resp.json()["users"][0]["name"] == "Admin"


@pytest.mark.asyncio
async def test_alembic_migration_0007_creates_douban_wish_items(tmp_path: Path):
    db_file = tmp_path / "migration_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    try:
        await upgrade_database(engine)
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            columns = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("douban_wish_items")}
            )
        assert "douban_wish_items" in tables
        assert {
            "douban_user_id",
            "douban_id",
            "tmdb_id",
            "media_item_id",
            "watchlist_entry_id",
            "managed_watchlist",
            "in_emby_collection",
        }.issubset(columns)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_douban_qr_login_manager_and_routes(client, auth_headers, session, monkeypatch):
    from internal.discovery.douban_qr import (
        DoubanQRLoginManager,
        extract_uid_from_dbcl2,
    )
    import apps.api.routes.settings as settings_route_module

    assert extract_uid_from_dbcl2('"24681357:abcdef012345"') == "24681357"
    assert extract_uid_from_dbcl2("24681357:abcdef012345") == "24681357"
    assert extract_uid_from_dbcl2("invalid") is None

    phase = {"step": "pending"}

    def qr_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/passport/login_popup":
            return httpx.Response(
                200,
                text="<html></html>",
                headers={"Set-Cookie": "bid=testbid1234; Path=/; Domain=.douban.com"},
            )
        if path == "/j/mobile/login/qrlogin_code":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "payload": {
                        "code": "douban-qrlogin|TESTCODE",
                        "login_url": "https://accounts.douban.com/passport/qrlogin?code=douban-qrlogin|TESTCODE",
                    },
                },
            )
        if path == "/j/mobile/login/qrlogin_status":
            st = phase["step"]
            if st == "login":
                return httpx.Response(
                    200,
                    json={"status": "success", "payload": {"login_status": "login"}},
                    headers=[
                        ("Set-Cookie", 'dbcl2="24681357:secret_token_val"; Path=/; Domain=.douban.com'),
                        ("Set-Cookie", "ck=xy99; Path=/; Domain=.douban.com"),
                    ],
                )
            return httpx.Response(
                200,
                json={"status": "success", "payload": {"login_status": st}},
            )
        if path == "/mine/":
            return httpx.Response(
                200,
                text="<html><head><title>测试豆瓣昵称</title></head><body></body></html>",
                request=httpx.Request("GET", "https://www.douban.com/people/24681357/"),
            )
        return httpx.Response(404)

    mgr = DoubanQRLoginManager(transport=httpx.MockTransport(qr_handler))
    monkeypatch.setattr(settings_route_module, "douban_qr_manager", mgr)

    start_resp = await client.post("/api/v1/settings/douban/qr/start", headers=auth_headers)
    assert start_resp.status_code == 200, start_resp.text
    start_data = start_resp.json()
    assert start_data["session_id"]
    assert start_data["qr_svg_data_url"].startswith("data:image/svg+xml;base64,")

    sid = start_data["session_id"]
    p1 = await client.get(f"/api/v1/settings/douban/qr/{sid}", headers=auth_headers)
    assert p1.status_code == 200 and p1.json()["status"] == "pending"

    phase["step"] = "scan"
    p2 = await client.get(f"/api/v1/settings/douban/qr/{sid}", headers=auth_headers)
    assert p2.status_code == 200 and p2.json()["status"] == "scanned"

    phase["step"] = "login"
    p3 = await client.get(f"/api/v1/settings/douban/qr/{sid}", headers=auth_headers)
    assert p3.status_code == 200
    body = p3.json()
    assert body["status"] == "confirmed"
    assert body["configured"] is True
    assert body["user_id"] == "24681357"
    assert body["nickname"] == "测试豆瓣昵称"

    # Verify both UID and encrypted cookie were persisted.
    settings_resp = await client.get("/api/v1/settings", headers=auth_headers)
    dw = settings_resp.json()["groups"]["douban_wish"]
    assert dw["douban_user_id"]["value"] == "24681357"
    assert dw["douban_cookie"]["configured"] is True
    assert dw["douban_cookie"]["value"] is None

    secrets_resp = await client.get("/api/v1/settings/douban_wish/secrets", headers=auth_headers)
    saved_cookie = secrets_resp.json()["values"]["douban_cookie"]
    assert "dbcl2=" in saved_cookie
    assert "ck=xy99" in saved_cookie


@pytest.mark.asyncio
async def test_emby_refresh_native_collection_poster_respects_custom_and_refreshes_auto():
    calls: list[tuple[str, str]] = []
    state = {"images": []}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path == "/Items/col_1/Images" and request.method == "GET":
            return httpx.Response(200, json=state["images"])
        if path == "/Items/col_1/Images/Primary" and request.method == "DELETE":
            state["images"] = []
            return httpx.Response(204)
        if path == "/Items/col_1/Refresh" and request.method == "POST":
            state["images"] = [{"ImageType": "Primary", "Path": "emby://playlistcollage", "Size": 0}]
            return httpx.Response(204)
        if path == "/Items/col_1/Images/Primary" and request.method == "GET":
            state["images"] = [
                {
                    "ImageType": "Primary",
                    "Path": "/config/metadata/collections/豆瓣想看/auto_poster_1_2_3.jpg",
                    "Filename": "auto_poster_1_2_3.jpg",
                }
            ]
            return httpx.Response(200, content=b"jpeg-bytes", headers={"Content-Type": "image/jpeg"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = EmbyClient(_test_settings(), transport=httpx.MockTransport(handler))

    # 1. Missing poster triggers native refresh + lazy primary materialization.
    r1 = await client.refresh_native_collection_poster(collection_id="col_1", force_refresh=False)
    assert r1["ok"] is True
    assert r1["refreshed"] is True
    assert ("POST", "/Items/col_1/Refresh") in calls
    assert ("GET", "/Items/col_1/Images/Primary") in calls

    # 2. Already materialized auto_poster without membership change skips redundant refresh.
    calls.clear()
    r2 = await client.refresh_native_collection_poster(collection_id="col_1", force_refresh=False)
    assert r2["ok"] is True
    assert r2["refreshed"] is False
    assert calls == [("GET", "/Items/col_1/Images")]

    # 3. Membership change (force_refresh=True) deletes stale auto_poster and triggers native rebuild.
    calls.clear()
    r3 = await client.refresh_native_collection_poster(collection_id="col_1", force_refresh=True)
    assert r3["ok"] is True
    assert r3["refreshed"] is True
    assert ("DELETE", "/Items/col_1/Images/Primary") in calls
    assert ("POST", "/Items/col_1/Refresh") in calls

    # 4. User-uploaded custom poster.jpg is never deleted or overwritten.
    calls.clear()
    state["images"] = [
        {
            "ImageType": "Primary",
            "Path": "/config/metadata/collections/豆瓣想看/poster.jpg",
            "Filename": "poster.jpg",
        }
    ]
    r4 = await client.refresh_native_collection_poster(collection_id="col_1", force_refresh=True)
    assert r4["ok"] is True
    assert r4["refreshed"] is False
    assert calls == [("GET", "/Items/col_1/Images")]


@pytest.mark.asyncio
async def test_emby_refresh_collections_view_poster_targets_boxsets_view():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[
                    {"Name": "电影", "ItemId": "477", "CollectionType": "movies"},
                    {"Name": "合集", "ItemId": "674025", "CollectionType": "boxsets"},
                ],
            )
        if request.url.path == "/Items/674025/Images":
            return httpx.Response(200, json=[])
        if request.url.path == "/Items/674025/Refresh":
            return httpx.Response(204)
        if request.url.path == "/Items/674025/Images/Primary":
            return httpx.Response(200, content=b"png-bytes", headers={"Content-Type": "image/png"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = EmbyClient(_test_settings(), transport=httpx.MockTransport(handler))
    res = await client.refresh_collections_view_poster(force_refresh=False)
    assert res["ok"] is True
    assert res["refreshed"] is True
    assert ("POST", "/Items/674025/Refresh") in calls
    assert ("GET", "/Items/674025/Images/Primary") in calls


@pytest.mark.asyncio
async def test_emby_collections_view_ordered_first():
    import json

    posted: list[tuple[str, list[str]]] = []
    user_orders = {
        "u_admin": ["3", "475", "477"],
        "u_member": ["674025", "3", "475", "477"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/ScheduledTasks":
            return httpx.Response(200, json=[])
        if path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[
                    {"Name": "豆瓣热门电影", "ItemId": "3"},
                    {"Name": "豆瓣热门剧集", "ItemId": "475"},
                    {"Name": "电影", "ItemId": "477"},
                    {"Name": "合集", "ItemId": "674025", "CollectionType": "boxsets"},
                ],
            )
        if path == "/Users":
            return httpx.Response(
                200,
                json=[
                    {"Id": "u_admin", "Name": "admin", "Policy": {"IsDisabled": False}},
                    {"Id": "u_member", "Name": "ajun", "Policy": {"IsDisabled": False}},
                    {"Id": "u_disabled", "Name": "old", "Policy": {"IsDisabled": True}},
                ],
            )
        for uid in ("u_admin", "u_member"):
            if path == f"/Users/{uid}" and request.method == "GET":
                return httpx.Response(200, json={"Id": uid, "Configuration": {"OrderedViews": list(user_orders[uid])}})
            if path == f"/Users/{uid}/Views" and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {"Id": "3", "Name": "豆瓣热门电影", "CollectionType": "movies"},
                            {"Id": "475", "Name": "豆瓣热门剧集", "CollectionType": "tvshows"},
                            {"Id": "477", "Name": "电影", "CollectionType": "movies"},
                            {"Id": "674025", "Name": "合集", "CollectionType": "boxsets"},
                        ]
                    },
                )
            if path == f"/Users/{uid}/Configuration" and request.method == "POST":
                body = json.loads(request.content)
                user_orders[uid] = list(body["OrderedViews"])
                posted.append((uid, list(body["OrderedViews"])))
                return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = EmbyClient(_test_settings(), transport=httpx.MockTransport(handler))

    # ensure_collections_view_first only updates users whose OrderedViews doesn't already start with boxsets.
    res_first = await client.ensure_collections_view_first()
    assert res_first == {"ok": True, "updated_users": 1}
    assert posted == [("u_admin", ["674025", "3", "475", "477"])]

    # Running order_featured_libraries keeps boxsets at index 0 even without legacy Top250 library.
    user_orders["u_admin"] = ["3", "475", "477", "674025"]
    posted.clear()
    res_order = await client.order_featured_libraries()
    assert res_order == {"ok": True, "ready": True, "updated_users": 1}
    assert posted[0] == ("u_admin", ["674025", "3", "475", "477"])


class _FakeRedisHash:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}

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


@pytest.mark.asyncio
async def test_douban_top250_collection_sync_uses_primary_movies_prunes_and_publishes_ranks(session):
    import json
    from internal.discovery.douban_top250_collection import (
        reconcile_douban_top250_emby_collection,
    )
    from internal.emby.collection_order import (
        COLLECTION_ORDERS_REDIS_KEY,
        OrderedCollectionRule,
        load_all_collection_orders,
        publish_collection_order,
    )

    m1 = await _create_playable_item(session, item_id="qmi_top1", title="肖申克的救赎", media_type=MediaType.movie, tmdb_id="278", year=1994)
    m5 = await _create_playable_item(session, item_id="qmi_top5", title="千与千寻", media_type=MediaType.movie, tmdb_id="129", year=2001)
    m12 = await _create_playable_item(session, item_id="qmi_top12", title="海上钢琴师", media_type=MediaType.movie, tmdb_id="10376", year=1998)

    session.add_all(
        [
            CatalogTarget(
                id="qmt_top_12",
                source="douban_top250",
                source_rank=12,
                collection_ranks=json.dumps({"douban_top250": 12}),
                media_type=MediaType.movie,
                title="海上钢琴师",
                year=1998,
                tmdb_id="10376",
                status=CatalogTargetStatus.matched,
                matched_media_item_id=m12.id,
            ),
            CatalogTarget(
                id="qmt_top_1",
                source="douban_top250",
                source_rank=1,
                collection_ranks=json.dumps({"douban_top250": 1}),
                media_type=MediaType.movie,
                title="肖申克的救赎",
                year=1994,
                tmdb_id="278",
                status=CatalogTargetStatus.matched,
                matched_media_item_id=m1.id,
            ),
            CatalogTarget(
                id="qmt_top_5",
                source="douban_top250",
                source_rank=5,
                collection_ranks=json.dumps({"douban_top250": 5}),
                media_type=MediaType.movie,
                title="千与千寻",
                year=2001,
                tmdb_id="129",
                status=CatalogTargetStatus.matched,
                matched_media_item_id=m5.id,
            ),
        ]
    )
    await session.flush()

    collection_items = {"emby_m1", "emby_dropped_old"}
    added_batches: list[list[str]] = []
    removed_batches: list[list[str]] = []

    def emby_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/Users":
            return httpx.Response(200, json=[{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}}])
        if path == "/Users/u1":
            return httpx.Response(200, json={"Id": "u1", "Configuration": {"OrderedViews": ["674025", "477"]}})
        if path == "/Users/u1/Views":
            return httpx.Response(200, json={"Items": [{"Id": "674025", "Name": "合集", "CollectionType": "boxsets"}]})
        if path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[])
        if path == "/Items" and request.url.params.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "col_wish_1",
                            "Name": col_state["name"],
                            "Tags": list(col_state["tags"]),
                        }
                    ]
                },
            )
        if path == "/Users/u1/Items":
            include_types = request.url.params.get("IncludeItemTypes", "")
            parent_id = request.url.params.get("ParentId", "")
            if include_types == "BoxSet":
                return httpx.Response(200, json={"Items": [{"Id": "col_top250_new", "Name": "豆瓣电影Top250"}]})
            if parent_id == "col_top250_new":
                return httpx.Response(200, json={"Items": [{"Id": i} for i in sorted(collection_items)], "TotalRecordCount": len(collection_items)})
            # Primary library index query: include both mirrored Top250 items and primary Movie items.
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "emby_mirror_m1",
                            "Type": "Movie",
                            "Name": "Top 1. 肖申克的救赎",
                            "Path": "/media/STRM/豆瓣电影Top250/001. 肖申克的救赎 (1994)/Top 001. 肖申克的救赎.1994.strm",
                            "ProviderIds": {"Tmdb": "278", "streamweave": m1.id},
                        },
                        {
                            "Id": "emby_m1",
                            "Type": "Movie",
                            "Name": "肖申克的救赎",
                            "Path": "/media/STRM/电影/美国/肖申克的救赎 (1994)/肖申克的救赎.1994.strm",
                            "ProviderIds": {"Tmdb": "278", "streamweave": m1.id},
                        },
                        {
                            "Id": "emby_m5",
                            "Type": "Movie",
                            "Name": "千与千寻",
                            "Path": "/media/STRM/电影/日本/千与千寻 (2001)/千与千寻.2001.strm",
                            "ProviderIds": {"Tmdb": "129", "streamweave": m5.id},
                        },
                        {
                            "Id": "emby_m12",
                            "Type": "Movie",
                            "Name": "海上钢琴师",
                            "Path": "/media/STRM/电影/意大利/海上钢琴师 (1998)/海上钢琴师.1998.strm",
                            "ProviderIds": {"Tmdb": "10376", "streamweave": m12.id},
                        },
                    ],
                    "TotalRecordCount": 4,
                },
            )
        if path == "/Collections/col_top250_new/Items" and request.method == "POST":
            ids = [i for i in request.url.params.get("Ids", "").split(",") if i]
            added_batches.append(ids)
            collection_items.update(ids)
            return httpx.Response(204)
        if path == "/Collections/col_top250_new/Items" and request.method == "DELETE":
            ids = [i for i in request.url.params.get("Ids", "").split(",") if i]
            removed_batches.append(ids)
            collection_items.difference_update(ids)
            return httpx.Response(204)
        if path == "/Items/col_top250_new/Images":
            return httpx.Response(200, json=[])
        if path == "/Items/col_top250_new/Refresh":
            return httpx.Response(204)
        if path == "/Items/col_top250_new/Images/Primary":
            return httpx.Response(200, content=b"jpeg")
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    fake_redis = _FakeRedisHash()
    # Seed a stale Top250 rule under an older collection_id to verify automatic cleanup.
    await publish_collection_order(
        OrderedCollectionRule(
            collection_id="col_top250_stale",
            collection_name="豆瓣电影Top250",
            kind="douban_top250",
            title_prefix_template="Top {rank}. ",
            ranks={"old": 1},
        ),
        redis=fake_redis,
    )

    emby = EmbyClient(_test_settings(), transport=httpx.MockTransport(emby_handler))
    res = await reconcile_douban_top250_emby_collection(
        session, _test_settings(), emby=emby, redis=fake_redis
    )
    assert res["ok"] is True
    assert res["order_published"] is True
    assert res["added"] == 2
    assert res["removed"] == 1
    assert added_batches == [["emby_m5", "emby_m12"]]
    assert removed_batches == [["emby_dropped_old"]]
    assert "emby_mirror_m1" not in collection_items

    rules = await load_all_collection_orders(redis=fake_redis)
    assert list(rules.keys()) == ["col_top250_new"]
    assert "col_top250_stale" not in fake_redis.hashes[COLLECTION_ORDERS_REDIS_KEY]
    rule = rules["col_top250_new"]
    assert rule.title_prefix_template == "Top {rank}. "
    assert rule.ranks == {"emby_m1": 1, "emby_m5": 5, "emby_m12": 12}
    assert rule.tmdb_ranks == {"movie:278": 1, "movie:129": 5, "movie:10376": 12}


@pytest.mark.asyncio
async def test_douban_wish_reconcile_publishes_wish_at_desc_order_to_redis(session):
    from internal.emby.collection_order import load_all_collection_orders, load_all_wish_owners

    m_old = await _create_playable_item(session, item_id="qmi_w_old", title="沙丘", media_type=MediaType.movie, tmdb_id="438631", year=2021)
    m_new = await _create_playable_item(session, item_id="qmi_w_new", title="信号", media_type=MediaType.tv, tmdb_id="65770", year=2016)
    session.add_all(
        [
            DoubanWishItem(
                douban_user_id="160258445",
                douban_id="3001114",
                title="沙丘",
                year=2021,
                douban_type="movie",
                wish_at=datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc),
                status="active",
                tmdb_id="438631",
                media_type=MediaType.movie,
                match_status="matched",
                media_item_id=m_old.id,
            ),
            DoubanWishItem(
                douban_user_id="160258445",
                douban_id="26310143",
                title="信号",
                year=2016,
                douban_type="tv",
                wish_at=datetime(2026, 12, 31, 13, 42, tzinfo=timezone.utc),
                status="active",
                tmdb_id="65770",
                media_type=MediaType.tv,
                match_status="matched",
                media_item_id=m_new.id,
            ),
        ]
    )
    await session.flush()

    col_state = {"name": "豆瓣想看", "tags": []}

    def emby_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/Users":
            return httpx.Response(200, json=[{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True, "IsDisabled": False}}])
        if path == "/Users/u1":
            return httpx.Response(200, json={"Id": "u1", "Configuration": {"OrderedViews": ["674025"]}})
        if path == "/Users/u1/Views":
            return httpx.Response(200, json={"Items": [{"Id": "674025", "Name": "合集", "CollectionType": "boxsets"}]})
        if path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[])
        if path == "/Items" and request.url.params.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "col_wish_1",
                            "Name": col_state["name"],
                            "Tags": list(col_state["tags"]),
                        }
                    ]
                },
            )
        if path == "/Users/u1/Items/col_wish_1":
            return httpx.Response(
                200,
                json={"Id": "col_wish_1", "Type": "BoxSet", "Name": col_state["name"], "Tags": col_state["tags"]},
            )
        if request.method == "POST" and path == "/Items/col_wish_1":
            body = json.loads(request.content.decode())
            col_state["name"] = body.get("Name", col_state["name"])
            return httpx.Response(204)
        if request.method == "POST" and path == "/Items/col_wish_1/Tags/Add":
            body = json.loads(request.content.decode())
            for tag_obj in body.get("Tags") or []:
                if tag_obj.get("Name") and tag_obj["Name"] not in col_state["tags"]:
                    col_state["tags"].append(tag_obj["Name"])
            return httpx.Response(204)
        if path == "/Users/u1/Items":
            if request.url.params.get("IncludeItemTypes") == "BoxSet":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {
                                "Id": "col_wish_1",
                                "Name": col_state["name"],
                                "Tags": list(col_state["tags"]),
                            }
                        ]
                    },
                )
            if request.url.params.get("ParentId") == "col_wish_1":
                return httpx.Response(200, json={"Items": [{"Id": "emby_old"}, {"Id": "emby_new"}], "TotalRecordCount": 2})
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "emby_old",
                            "Type": "Movie",
                            "Name": "沙丘",
                            "Path": "/media/STRM/电影/美国/沙丘 (2021)/沙丘.2021.strm",
                            "ProviderIds": {"Tmdb": "438631", "streamweave": m_old.id},
                        },
                        {
                            "Id": "emby_new",
                            "Type": "Series",
                            "Name": "信号",
                            "Path": "/media/STRM/电视剧/韩国/信号 (2016)",
                            "ProviderIds": {"Tmdb": "65770", "streamweave": m_new.id},
                        },
                    ],
                    "TotalRecordCount": 2,
                },
            )
        if path == "/Items/col_wish_1/Images":
            return httpx.Response(
                200,
                json=[{"ImageType": "Primary", "Path": "/config/auto_poster_1.jpg", "Filename": "auto_poster_1.jpg"}],
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    fake_redis = _FakeRedisHash()
    settings = _test_settings(douban_user_id="160258445")
    emby = EmbyClient(settings, transport=httpx.MockTransport(emby_handler))
    res = await reconcile_douban_wish_emby_collection(
        session, settings, emby=emby, redis=fake_redis, only_if_dirty=False
    )
    assert res["ok"] is True
    assert col_state["name"] == "豆瓣想看 · admin"
    assert "sw_wish_owner:u1" in col_state["tags"]

    rules = await load_all_collection_orders(redis=fake_redis)
    assert "col_wish_1" in rules
    rule = rules["col_wish_1"]
    assert rule.kind == "douban_wish:u1"
    assert rule.title_prefix_template == ""
    assert rule.ranks == {"emby_new": 1, "emby_old": 2}
    assert rule.tmdb_ranks == {"tv:65770": 1, "movie:438631": 2}

    owners = await load_all_wish_owners(redis=fake_redis)
    assert "col_wish_1" in owners
    assert owners["col_wish_1"].owner_user_id == "u1"
    assert owners["col_wish_1"].display_name == "豆瓣想看"


@pytest.mark.asyncio
async def test_alembic_migration_0009_creates_bindings_and_emby_user_id(tmp_path: Path):
    db_file = tmp_path / "migration_0009_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    try:
        await upgrade_database(engine)
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            binding_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("douban_wish_bindings")}
            )
            item_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("douban_wish_items")}
            )
        assert "douban_wish_bindings" in tables
        assert {
            "emby_user_id",
            "emby_user_name",
            "douban_user_id",
            "douban_cookie_encrypted",
            "emby_collection_id",
            "auto_subscribe",
            "sync_removals",
            "max_items",
        }.issubset(binding_cols)
        assert "emby_user_id" in item_cols
    finally:
        await engine.dispose()


def test_douban_wish_default_poster_render_and_fingerprint():
    import io
    from PIL import Image
    from internal.discovery.douban_poster import (
        compute_wish_default_poster_fingerprint,
        is_wish_default_poster_fingerprint,
        render_douban_wish_default_poster,
    )

    raw = render_douban_wish_default_poster(collection_name="豆瓣想看")
    assert raw[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.size == (600, 900)

    fp1 = compute_wish_default_poster_fingerprint("豆瓣想看")
    fp2 = compute_wish_default_poster_fingerprint("我的想看")
    assert is_wish_default_poster_fingerprint(fp1) is True
    assert is_wish_default_poster_fingerprint("other:12345") is False
    assert is_wish_default_poster_fingerprint(None) is False
    assert fp1 != fp2


@pytest.mark.asyncio
async def test_douban_wish_multi_user_isolation_default_cover_and_unbind(session):
    """Two Emby users (admin bound via legacy migration, ajun unbound):
    - admin claims legacy boxset, gets renamed + tagged + native collage;
    - ajun gets empty personal boxset + emerald default cover + BlockedTags hiding admin's wish tag;
    - when ajun later binds and adds a playable movie, default cover is deleted to restore native collage;
    - when ajun unbinds, collection becomes empty again, default cover is re-uploaded, and library movie stays intact.
    """
    from internal.db.models import DoubanWishBinding
    from internal.discovery.douban_wish import unbind_douban_wish_binding
    from internal.emby.collection_order import load_all_wish_owners

    m_admin = await _create_playable_item(
        session, item_id="qmi_mu_admin", title="沙丘", media_type=MediaType.movie, tmdb_id="438631", year=2021
    )
    m_ajun = await _create_playable_item(
        session, item_id="qmi_mu_ajun", title="星际穿越", media_type=MediaType.movie, tmdb_id="157336", year=2014
    )
    # Legacy row with emby_user_id="" belonging to old global douban_user_id="160258445".
    session.add(
        DoubanWishItem(
            emby_user_id="",
            douban_user_id="160258445",
            douban_id="3001114",
            title="沙丘",
            year=2021,
            douban_type="movie",
            status="active",
            tmdb_id="438631",
            media_type=MediaType.movie,
            match_status="matched",
            media_item_id=m_admin.id,
        )
    )
    await session.flush()

    boxsets: dict[str, dict] = {
        "col_legacy": {"Id": "col_legacy", "Name": "豆瓣想看", "Tags": [], "Items": ["emby_dune"], "HasPrimary": True}
    }
    user_policies: dict[str, dict] = {
        "u_admin": {"IsAdministrator": True, "IsDisabled": False, "BlockedTags": []},
        "u_ajun": {"IsAdministrator": False, "IsDisabled": False, "BlockedTags": ["keep_custom_tag"]},
    }
    uploaded_covers: list[str] = []
    deleted_covers: list[str] = []
    next_col_seq = {"n": 1}

    def emby_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/Users":
            return httpx.Response(
                200,
                json=[
                    {"Id": "u_admin", "Name": "admin", "Policy": dict(user_policies["u_admin"])},
                    {"Id": "u_ajun", "Name": "ajun", "Policy": dict(user_policies["u_ajun"])},
                ],
            )
        if request.method == "GET" and path in {"/Users/u_admin", "/Users/u_ajun"}:
            uid = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "Id": uid,
                    "Name": "admin" if uid == "u_admin" else "ajun",
                    "Policy": dict(user_policies[uid]),
                    "Configuration": {"OrderedViews": ["view_boxsets"]},
                },
            )
        if request.method == "POST" and path.endswith("/Policy") and path.startswith("/Users/"):
            uid = path.split("/")[2]
            user_policies[uid] = json.loads(request.content.decode())
            return httpx.Response(204)
        if path.endswith("/Views") and path.startswith("/Users/"):
            return httpx.Response(
                200,
                json={"Items": [{"Id": "view_boxsets", "Name": "合集", "CollectionType": "boxsets"}]},
            )
        if path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "/Items" and request.url.params.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {"Id": c["Id"], "Name": c["Name"], "Tags": list(c["Tags"])}
                        for c in boxsets.values()
                    ]
                },
            )
        if request.method == "POST" and path == "/Collections":
            cid = f"col_new_{next_col_seq['n']}"
            next_col_seq["n"] += 1
            raw_ids = [i for i in (request.url.params.get("Ids") or "").split(",") if i]
            boxsets[cid] = {
                "Id": cid,
                "Name": request.url.params.get("Name") or "豆瓣想看",
                "Tags": [],
                "Items": raw_ids,
                "HasPrimary": False,
            }
            return httpx.Response(200, json={"Id": cid})
        if path.startswith("/Collections/") and path.endswith("/Items"):
            cid = path.split("/")[2]
            ids = [i for i in (request.url.params.get("Ids") or "").split(",") if i]
            if request.method == "POST":
                for i in ids:
                    if i not in boxsets[cid]["Items"]:
                        boxsets[cid]["Items"].append(i)
                return httpx.Response(204)
            if request.method == "DELETE":
                boxsets[cid]["Items"] = [i for i in boxsets[cid]["Items"] if i not in ids]
                return httpx.Response(204)
        if request.method == "POST" and path.startswith("/Items/") and path.endswith("/Tags/Add"):
            cid = path.split("/")[2]
            body = json.loads(request.content.decode())
            for t in body.get("Tags") or []:
                if t.get("Name") and t["Name"] not in boxsets[cid]["Tags"]:
                    boxsets[cid]["Tags"].append(t["Name"])
            return httpx.Response(204)
        if request.method == "GET" and path.startswith("/Users/") and "/Items/" in path:
            cid = path.rsplit("/", 1)[-1]
            col = boxsets.get(cid)
            if col is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"Id": cid, "Type": "BoxSet", "Name": col["Name"], "Tags": list(col["Tags"])})
        if request.method == "POST" and path.startswith("/Items/") and path.count("/") == 2:
            cid = path.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode())
            if cid in boxsets and body.get("Name"):
                boxsets[cid]["Name"] = body["Name"]
            return httpx.Response(204)
        if path.startswith("/Items/") and path.endswith("/Images"):
            cid = path.split("/")[2]
            return httpx.Response(
                200,
                json=[{"ImageType": "Primary", "Path": "/tmp/p.jpg"}] if boxsets.get(cid, {}).get("HasPrimary") else [],
            )
        if request.method == "POST" and path.startswith("/Items/") and path.endswith("/Images/Primary"):
            cid = path.split("/")[2]
            uploaded_covers.append(cid)
            boxsets[cid]["HasPrimary"] = True
            return httpx.Response(204)
        if request.method == "DELETE" and path.startswith("/Items/") and path.endswith("/Images/Primary"):
            cid = path.split("/")[2]
            deleted_covers.append(cid)
            boxsets[cid]["HasPrimary"] = False
            return httpx.Response(204)
        if request.method == "POST" and path.startswith("/Items/") and path.endswith("/Refresh"):
            return httpx.Response(204)
        if request.method == "GET" and path.endswith("/Items") and path.startswith("/Users/"):
            if request.url.params.get("IncludeItemTypes") == "BoxSet":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {"Id": c["Id"], "Name": c["Name"], "Tags": list(c["Tags"])}
                            for c in boxsets.values()
                        ]
                    },
                )
            pid = request.url.params.get("ParentId")
            if pid and pid in boxsets:
                return httpx.Response(
                    200,
                    json={"Items": [{"Id": i} for i in boxsets[pid]["Items"]], "TotalRecordCount": len(boxsets[pid]["Items"])},
                )
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "emby_dune",
                            "Type": "Movie",
                            "Name": "沙丘",
                            "Path": "/media/STRM/电影/沙丘 (2021)/沙丘.strm",
                            "ProviderIds": {"Tmdb": "438631", "streamweave": m_admin.id},
                        },
                        {
                            "Id": "emby_interstellar",
                            "Type": "Movie",
                            "Name": "星际穿越",
                            "Path": "/media/STRM/电影/星际穿越 (2014)/星际穿越.strm",
                            "ProviderIds": {"Tmdb": "157336", "streamweave": m_ajun.id},
                        },
                    ],
                    "TotalRecordCount": 2,
                },
            )
        return httpx.Response(204)

    fake_redis = _FakeRedisHash()
    settings = _test_settings(douban_user_id="160258445")
    emby = EmbyClient(settings, transport=httpx.MockTransport(emby_handler))

    # Step 1: Initial reconcile migrates admin and initializes empty boxset + default cover for ajun.
    res1 = await reconcile_douban_wish_emby_collection(
        session, settings, emby=emby, redis=fake_redis, only_if_dirty=False
    )
    assert res1["ok"] is True
    assert boxsets["col_legacy"]["Name"] == "豆瓣想看 · admin"
    assert "sw_wish_owner:u_admin" in boxsets["col_legacy"]["Tags"]
    assert boxsets["col_legacy"]["Items"] == ["emby_dune"]

    ajun_binding = (
        await session.execute(select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == "u_ajun"))
    ).scalar_one()
    ajun_col_id = ajun_binding.emby_collection_id
    assert ajun_col_id is not None and ajun_col_id != "col_legacy"
    assert boxsets[ajun_col_id]["Name"] == "豆瓣想看 · ajun"
    assert "sw_wish_owner:u_ajun" in boxsets[ajun_col_id]["Tags"]
    assert boxsets[ajun_col_id]["Items"] == []
    assert uploaded_covers == [ajun_col_id]  # default emerald cover uploaded for empty boxset
    assert "sw_wish_owner:u_admin" in user_policies["u_ajun"]["BlockedTags"]
    assert "keep_custom_tag" in user_policies["u_ajun"]["BlockedTags"]
    assert "sw_wish_owner:u_ajun" not in user_policies["u_ajun"]["BlockedTags"]

    owners = await load_all_wish_owners(redis=fake_redis)
    assert owners["col_legacy"].owner_user_id == "u_admin"
    assert owners[ajun_col_id].owner_user_id == "u_ajun"

    # Step 2: ajun binds a Douban account with one playable movie -> default cover deleted to restore native collage.
    ajun_binding.douban_user_id = "99887766"
    session.add(
        DoubanWishItem(
            emby_user_id="u_ajun",
            douban_user_id="99887766",
            douban_id="1889243",
            title="星际穿越",
            year=2014,
            douban_type="movie",
            status="active",
            tmdb_id="157336",
            media_type=MediaType.movie,
            match_status="matched",
            media_item_id=m_ajun.id,
        )
    )
    await session.flush()

    res2 = await reconcile_douban_wish_emby_collection(
        session, settings, emby=emby, redis=fake_redis, only_if_dirty=False, emby_user_id="u_ajun"
    )
    assert res2["ok"] is True
    assert boxsets[ajun_col_id]["Items"] == ["emby_interstellar"]
    assert deleted_covers == [ajun_col_id]

    # Step 3: ajun unbinds -> collection cleared to empty, default cover re-uploaded, library movie preserved.
    unbind_res = await unbind_douban_wish_binding(
        session, settings, "u_ajun", emby=emby, redis=fake_redis
    )
    assert unbind_res["ok"] is True
    assert boxsets[ajun_col_id]["Items"] == []
    assert uploaded_covers == [ajun_col_id, ajun_col_id]
    assert (await session.get(MediaItem, m_ajun.id)) is not None


@pytest.mark.asyncio
async def test_douban_wish_shared_watchlist_protection_and_trigger_user_attribution(session, monkeypatch):
    """When two Emby users wish the same uncollected movie:
    - trigger attribution lists both users;
    - when user A un-wishes it, user B's shared WatchlistEntry is NOT unsubscribed;
    - auth failure incident for user B includes user B's name in title and scoped dedup key.
    """
    from internal.db.models import DoubanWishBinding, Incident
    from internal.discovery.douban import DoubanAuthError, DoubanWishEntry, DoubanWishFetchResult
    from internal.discovery.douban_wish import resolve_wish_trigger_users
    import internal.discovery.douban_wish as dw_mod

    session.add_all(
        [
            DoubanWishBinding(emby_user_id="u_a", emby_user_name="Alice", douban_user_id="1001", auto_subscribe=True),
            DoubanWishBinding(emby_user_id="u_b", emby_user_name="Bob", douban_user_id="1002", auto_subscribe=True),
        ]
    )
    await session.flush()

    shared_entry = DoubanWishEntry(douban_id="3999999", title="未来大片", year=2026, douban_type="movie")
    wish_lists: dict[str, list[DoubanWishEntry]] = {"1001": [shared_entry], "1002": [shared_entry]}
    auth_fail_for: set[str] = set()

    async def fake_wish_list(self, user_id: str, *, cookie: str = "", limit: int = 500):
        if user_id in auth_fail_for:
            raise DoubanAuthError("Cookie 已失效")
        return DoubanWishFetchResult(
            items=list(wish_lists.get(user_id, [])),
            total=len(wish_lists.get(user_id, [])),
            channel="rexxar_cookie",
            is_complete_snapshot=True,
        )

    async def fake_resolve_row(tmdb, row, **kwargs):
        return {"tmdb_id": "990011", "media_type": "movie", "title": row["title"], "year": row["year"]}

    async def fake_details(self, media_type: str, tmdb_id: str):
        return {"id": int(tmdb_id), "title": "未来大片", "release_date": "2026-06-01"}

    monkeypatch.setattr(DoubanClient, "user_wish_list", fake_wish_list)
    monkeypatch.setattr(dw_mod, "_resolve_douban_row", fake_resolve_row)
    monkeypatch.setattr(TMDBClient, "details", fake_details)

    settings = _test_settings(emby_url="", emby_api_key="")
    res1 = await sync_douban_wish(session, settings)
    assert res1.skipped is False
    assert res1.subscribed_new == 1  # shared WatchlistEntry created once

    watch_entries = (await session.execute(select(WatchlistEntry))).scalars().all()
    assert len(watch_entries) == 1
    triggers = await resolve_wish_trigger_users(session, watchlist_entry_ids=[watch_entries[0].id])
    assert set(triggers) == {"Alice", "Bob"}

    # Alice removes the movie from her Douban wish list, Bob still wants it.
    wish_lists["1001"] = []
    res2 = await sync_douban_wish(session, settings, emby_user_id="u_a")
    assert res2.removed == 1
    assert res2.unsubscribed == 0
    assert len((await session.execute(select(WatchlistEntry))).scalars().all()) == 1
    assert await resolve_wish_trigger_users(session, watchlist_entry_ids=[watch_entries[0].id]) == ["Bob"]

    # Bob's cookie expires -> scoped incident with Bob's username in title.
    auth_fail_for.add("1002")
    await sync_douban_wish(session, settings, emby_user_id="u_b")
    inc = (
        await session.execute(select(Incident).where(Incident.dedup_key == "douban:auth_failed:u_b"))
    ).scalar_one_or_none()
    assert inc is not None
    assert "Bob" in inc.title


@pytest.mark.asyncio
async def test_douban_wish_multi_user_bindings_and_qr_routes(client, auth_headers, session, monkeypatch):
    from internal.discovery.douban import DoubanWishEntry, DoubanWishFetchResult
    from internal.discovery.douban_qr import DoubanQRLoginManager
    import apps.api.routes.settings as settings_route_module

    async def fake_list_users(self):
        return [
            {"id": "u_admin", "name": "admin", "is_admin": True, "disabled": False},
            {"id": "u_ajun", "name": "ajun", "is_admin": False, "disabled": False},
        ]

    async def fake_wish_list(self, user_id: str, *, cookie: str = "", limit: int = 500):
        return DoubanWishFetchResult(
            items=[DoubanWishEntry(douban_id="1292052", title="肖申克的救赎", year=1994, douban_type="movie")],
            total=3,
            channel="rexxar_cookie",
            is_complete_snapshot=True,
        )

    monkeypatch.setattr(EmbyClient, "list_users", fake_list_users)
    monkeypatch.setattr(DoubanClient, "user_wish_list", fake_wish_list)

    # Enable Emby in settings so bindings auto-discover active Emby users.
    await client.patch(
        "/api/v1/settings",
        headers=auth_headers,
        json={"values": {"emby_url": "http://emby.test:8096", "emby_api_key": "emby-k"}},
    )

    # 1. GET /bindings lists both active users (default auto_subscribe=True, initially unbound).
    r_list = await client.get("/api/v1/douban-wish/bindings", headers=auth_headers)
    assert r_list.status_code == 200, r_list.text
    b_data = r_list.json()
    assert b_data["total_users"] == 2
    assert b_data["bound_users"] == 0
    by_uid = {b["emby_user_id"]: b for b in b_data["bindings"]}
    assert by_uid["u_admin"]["auto_subscribe"] is True
    assert by_uid["u_ajun"]["bound"] is False

    # 2. PUT /bindings/u_ajun binds manually and validates connectivity.
    r_put = await client.put(
        "/api/v1/douban-wish/bindings/u_ajun",
        headers=auth_headers,
        json={
            "douban_user_id": "https://www.douban.com/people/77889900/",
            "douban_cookie": 'dbcl2="77889900:secret"',
            "auto_subscribe": True,
            "sync_removals": True,
            "max_items": 200,
        },
    )
    assert r_put.status_code == 200, r_put.text
    assert r_put.json()["binding"]["douban_user_id"] == "77889900"
    assert r_put.json()["binding"]["cookie_configured"] is True

    r_val = await client.post(
        "/api/v1/douban-wish/bindings/u_ajun/validate",
        headers=auth_headers,
        json={},
    )
    assert r_val.status_code == 200
    assert r_val.json()["ok"] is True
    assert "3 部" in r_val.json()["message"]

    # 3. Scoped QR login binds u_admin directly to its DoubanWishBinding and queues targeted sync.
    def qr_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/passport/login_popup":
            return httpx.Response(200, text="<html></html>", headers={"Set-Cookie": "bid=b123; Path=/"})
        if path == "/j/mobile/login/qrlogin_code":
            return httpx.Response(
                200,
                json={"status": "success", "payload": {"code": "qr|ADMIN", "login_url": "https://accounts.douban.com/qr?c=1"}},
            )
        if path == "/j/mobile/login/qrlogin_status":
            return httpx.Response(
                200,
                json={"status": "success", "payload": {"login_status": "login"}},
                headers={"Set-Cookie": 'dbcl2="160258445:tok"; Path=/; Domain=.douban.com'},
            )
        if path == "/mine/":
            return httpx.Response(200, text="<html><title>大帅的豆瓣</title></html>")
        return httpx.Response(404)

    monkeypatch.setattr(
        settings_route_module,
        "douban_qr_manager",
        DoubanQRLoginManager(transport=httpx.MockTransport(qr_handler)),
    )
    r_qr_start = await client.post(
        "/api/v1/settings/douban/qr/start",
        headers=auth_headers,
        json={"emby_user_id": "u_admin", "emby_user_name": "admin"},
    )
    assert r_qr_start.status_code == 200
    assert r_qr_start.json()["emby_user_id"] == "u_admin"
    sid = r_qr_start.json()["session_id"]

    r_qr_poll = await client.get(f"/api/v1/settings/douban/qr/{sid}", headers=auth_headers)
    assert r_qr_poll.status_code == 200
    poll_json = r_qr_poll.json()
    assert poll_json["status"] == "confirmed"
    assert poll_json["emby_user_id"] == "u_admin"
    assert poll_json["user_id"] == "160258445"

    r_sum_admin = await client.get("/api/v1/douban-wish/summary?emby_user_id=u_admin", headers=auth_headers)
    assert r_sum_admin.status_code == 200
    assert r_sum_admin.json()["douban_user_id"] == "160258445"
    assert r_sum_admin.json()["douban_nickname"] == "大帅的豆瓣"

    # 4. DELETE /bindings/u_ajun unbinds safely (disable Emby call here via stub reconcile).
    async def fake_reconcile(*args, **kwargs):
        return {"ok": True, "added": 0, "removed": 0, "in_emby_collection": 0}

    import internal.discovery.douban_wish as dw_mod
    monkeypatch.setattr(dw_mod, "reconcile_douban_wish_emby_collection", fake_reconcile)
    r_del = await client.delete("/api/v1/douban-wish/bindings/u_ajun", headers=auth_headers)
    assert r_del.status_code == 200, r_del.text
    assert r_del.json()["ok"] is True

    r_list2 = await client.get("/api/v1/douban-wish/bindings", headers=auth_headers)
    by_uid2 = {b["emby_user_id"]: b for b in r_list2.json()["bindings"]}
    assert by_uid2["u_ajun"]["bound"] is False
    assert by_uid2["u_admin"]["bound"] is True




