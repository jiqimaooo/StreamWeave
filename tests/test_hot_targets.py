import json

import httpx
import pytest
from sqlalchemy import select

from internal.config.settings import get_settings
from internal.db.models import CatalogTarget
from internal.db.models import (
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.douban import DoubanClient
from internal.discovery.hot_targets import (
    sync_hot_targets,
    sync_top250_targets,
    sync_variety_targets,
)
from internal.discovery.tmdb import TMDBClient


def _settings(source: str):
    return get_settings().model_copy(
        update={
            "trending_source": source,
            "tmdb_read_access_token": "tmdb-token",
            "tmdb_movie_release_delay_days": 60,
        }
    )


@pytest.mark.asyncio
async def test_douban_recent_hot_lists_are_parsed():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/recent_hot/movie")
        assert request.url.params["category"] == "热门"
        return httpx.Response(
            200,
            json={
                "items": [{
                    "id": "1292052",
                    "title": "肖申克的救赎",
                    "card_subtitle": "1994 / 美国 / 剧情",
                    "rating": {"value": 9.7},
                    "pic": {"large": "https://img.test/poster.jpg"},
                }]
            },
        )

    client = DoubanClient(_settings("douban"), httpx.MockTransport(handler))
    rows = await client.hot("movie", limit=20)

    assert rows == [{
        "douban_id": "1292052",
        "media_type": "movie",
        "title": "肖申克的救赎",
        "year": 1994,
        "rank": 1,
        "rating": 9.7,
        "poster": "https://img.test/poster.jpg",
    }]


@pytest.mark.asyncio
async def test_douban_hot_reads_all_pages_and_keeps_original_rank():
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        items = (
            [
                {"id": "db-1", "title": "第一名", "card_subtitle": "2024 / 中国"},
                {"id": "db-2", "title": "第二名", "card_subtitle": "2023 / 中国"},
            ]
            if start == 0
            else [{"id": "db-3", "title": "第三名", "card_subtitle": "2022 / 中国"}]
        )
        return httpx.Response(200, json={"total": 3, "items": items})

    rows = await DoubanClient(
        _settings("douban"), httpx.MockTransport(handler)
    ).hot("movie")

    assert [row["title"] for row in rows] == ["第一名", "第二名", "第三名"]
    assert [row["rank"] for row in rows] == [1, 2, 3]


@pytest.mark.asyncio
async def test_douban_top250_reads_collection_pages_and_keeps_rank():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(
            "/subject_collection/movie_top250/items"
        )
        start = int(request.url.params["start"])
        page = (
            [
                {
                    "id": "1292052",
                    "title": "肖申克的救赎",
                    "rank": 1,
                    "card_subtitle": "1994 / 美国 / 剧情",
                    "rating": {"value": 9.7},
                    "cover_url": "https://img.test/1.jpg",
                },
                {
                    "id": "1291546",
                    "title": "霸王别姬",
                    "rank": 2,
                    "card_subtitle": "1993 / 中国大陆 / 剧情",
                    "rating": {"value": 9.6},
                    "cover_url": "https://img.test/2.jpg",
                },
            ]
            if start == 0
            else []
        )
        return httpx.Response(
            200,
            json={"total": 2, "subject_collection_items": page},
        )

    rows = await DoubanClient(
        _settings("douban"), httpx.MockTransport(handler)
    ).top250()

    assert [(row["title"], row["year"], row["rank"]) for row in rows] == [
        ("肖申克的救赎", 1994, 1),
        ("霸王别姬", 1993, 2),
    ]


@pytest.mark.asyncio
async def test_douban_aliases_deduplicate_original_and_alternative_titles():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/rexxar/api/v2/movie/1292213")
        return httpx.Response(
            200,
            json={
                "original_title": "大话西游之大圣娶亲",
                "aka": [
                    "A Chinese Odyssey Part Two - Cinderella",
                    "大话西游之大圣娶亲",
                ],
            },
        )

    aliases = await DoubanClient(
        _settings("douban"), httpx.MockTransport(handler)
    ).aliases("1292213")

    assert aliases == [
        "大话西游之大圣娶亲",
        "A Chinese Odyssey Part Two - Cinderella",
    ]


@pytest.mark.asyncio
async def test_tmdb_trending_creates_search_targets(session):
    def handler(request: httpx.Request) -> httpx.Response:
        media_type = "movie" if request.url.path.endswith("/movie/week") else "tv"
        row = (
            {"id": 11, "title": "热门电影", "release_date": "2020-01-01"}
            if media_type == "movie"
            else {"id": 22, "name": "热播新剧", "first_air_date": "2025-01-01"}
        )
        return httpx.Response(200, json={"results": [row]})

    settings = _settings("tmdb")
    tmdb = TMDBClient(settings, httpx.MockTransport(handler))
    result = await sync_hot_targets(session, settings, tmdb)

    targets = list((await session.execute(select(CatalogTarget))).scalars())
    assert result.fetched == 4  # one result on each of two requested pages per type
    assert result.created == 2
    assert {(row.source, row.tmdb_id) for row in targets} == {
        ("tmdb_trending", "11"),
        ("tmdb_trending", "22"),
    }


@pytest.mark.asyncio
async def test_douban_hot_is_resolved_to_tmdb_before_target_creation(session):
    def douban_handler(request: httpx.Request) -> httpx.Response:
        is_movie = request.url.path.endswith("/movie")
        return httpx.Response(
            200,
            json={"items": [{
                "id": "db-1" if is_movie else "db-2",
                "title": "豆瓣热门电影" if is_movie else "豆瓣热播剧",
                "card_subtitle": "2020 / 中国大陆" if is_movie else "2025 / 中国大陆",
            }]},
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        is_movie = request.url.path.endswith("/movie")
        return httpx.Response(
            200,
            json={"results": [{
                "id": 101 if is_movie else 202,
                "title": "豆瓣热门电影" if is_movie else None,
                "name": "豆瓣热播剧" if not is_movie else None,
                "release_date": "2020-01-01" if is_movie else None,
                "first_air_date": "2025-01-01" if not is_movie else None,
                "popularity": 10,
            }]},
        )

    settings = _settings("douban")
    tmdb = TMDBClient(settings, httpx.MockTransport(tmdb_handler))
    douban = DoubanClient(settings, httpx.MockTransport(douban_handler))
    result = await sync_hot_targets(session, settings, tmdb, douban)

    targets = list((await session.execute(select(CatalogTarget))).scalars())
    assert result.fetched == 2
    assert result.resolved == 2
    assert result.created == 2
    assert {(row.source, row.tmdb_id) for row in targets} == {
        ("douban_hot", "101"),
        ("douban_hot", "202"),
    }
    assert all(row.source_rank == 1 for row in targets)


@pytest.mark.asyncio
async def test_douban_tv_resolution_retries_without_year_and_ignores_season_suffix(session):
    def douban_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/movie"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(
            200,
            json={"items": [{
                "id": "db-tv",
                "title": "校园之外 第一季",
                "card_subtitle": "2026 / 美国",
            }]},
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        if "first_air_date_year" in request.url.params:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={"results": [{
                "id": 303,
                "name": "校园之外",
                "first_air_date": "2025-12-31",
                "popularity": 5,
            }]},
        )

    settings = _settings("douban")
    result = await sync_hot_targets(
        session,
        settings,
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        DoubanClient(settings, httpx.MockTransport(douban_handler)),
    )

    target = (await session.execute(select(CatalogTarget))).scalar_one()
    assert result.resolved == 1
    assert target.tmdb_id == "303"
    assert target.source_rank == 1


@pytest.mark.asyncio
async def test_top250_membership_does_not_replace_existing_hot_target(session):
    target = CatalogTarget(
        id="shared-target",
        source="douban_hot",
        source_rank=7,
        media_type=MediaType.movie,
        title="肖申克的救赎",
        year=1994,
        tmdb_id="278",
        status=CatalogTargetStatus.pending,
    )
    session.add(target)
    await session.flush()

    class StaticDouban:
        async def top250(self):
            return [{
                "media_type": "movie",
                "title": "肖申克的救赎",
                "year": 1994,
                "rank": 1,
            }]

    class StaticTMDB:
        async def search(self, media_type: str, title: str, year=None):
            return [{
                "id": 278,
                "title": "肖申克的救赎",
                "release_date": "1994-09-23",
                "popularity": 100,
            }]

        @staticmethod
        def _movie_is_available(release_date):
            return True

    result = await sync_top250_targets(
        session, _settings("douban"), StaticTMDB(), StaticDouban()
    )

    assert result.resolved == 1
    assert target.source == "douban_hot"
    assert target.source_rank == 7
    assert json.loads(target.collection_ranks or "{}") == {
        "douban_top250": 1
    }


@pytest.mark.asyncio
async def test_top250_uses_douban_alias_and_accepts_one_year_difference(session):
    class StaticDouban:
        async def top250(self):
            return [{
                "douban_id": "1292213",
                "media_type": "movie",
                "title": "大话西游之大圣娶亲",
                "year": 1995,
                "rank": 21,
            }]

        async def aliases(self, douban_id: str):
            assert douban_id == "1292213"
            return ["A Chinese Odyssey Part Two - Cinderella"]

    class StaticTMDB:
        async def search(self, media_type: str, title: str, year=None):
            if title == "大话西游之大圣娶亲":
                return []
            return [{
                "id": 201,
                "title": "A Chinese Odyssey Part Two: Cinderella",
                "release_date": "1996-02-02",
                "popularity": 50,
            }]

        @staticmethod
        def _movie_is_available(release_date):
            return True

    result = await sync_top250_targets(
        session, _settings("douban"), StaticTMDB(), StaticDouban()
    )

    target = (await session.execute(select(CatalogTarget))).scalar_one()
    assert result.resolved == 1
    assert target.tmdb_id == "201"
    assert target.title == "大话西游之大圣娶亲"
    assert target.year == 1995
    assert json.loads(target.collection_ranks or "{}") == {
        "douban_top250": 21
    }


@pytest.mark.asyncio
async def test_hot_sync_only_marks_items_with_active_files_as_matched(session):
    item = MediaItem(
        id="hot-item",
        media_type=MediaType.tv,
        title="热播剧",
        year=2025,
        tmdb_id="202",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="hot-file",
        media_item_id=item.id,
        filename="S01E01.mkv",
        status=ItemStatus.invalid,
    )
    source = MediaSource(
        id="hot-source",
        media_file_id=media_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/old",
        share_file_id="fid-old",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="hot-target",
        source="douban_hot",
        source_rank=1,
        media_type=MediaType.tv,
        title=item.title,
        year=item.year,
        tmdb_id="202",
        status=CatalogTargetStatus.pending,
        matched_media_item_id=item.id,
    )
    session.add_all([item, media_file, source, target])
    await session.flush()

    class StaticDouban:
        async def hot(self, media_type: str):
            if media_type == "movie":
                return []
            return [{
                "media_type": "tv",
                "title": "热播剧",
                "year": 2025,
                "rank": 1,
            }]

    class StaticTMDB:
        async def search(self, media_type: str, title: str, year=None):
            return [{
                "id": 202,
                "name": "热播剧",
                "first_air_date": "2025-01-01",
                "popularity": 1,
            }]

        @staticmethod
        def _tv_is_available(first_air_date, *, today=None):
            return True

    settings = _settings("douban")
    await sync_hot_targets(session, settings, StaticTMDB(), StaticDouban())
    assert target.status == CatalogTargetStatus.pending

    media_file.status = ItemStatus.active
    await session.flush()
    await sync_hot_targets(session, settings, StaticTMDB(), StaticDouban())
    assert target.status == CatalogTargetStatus.matched


@pytest.mark.asyncio
async def test_variety_sync_requeues_ongoing_show_for_daily_catchup(session):
    from datetime import datetime, timedelta, timezone

    item = MediaItem(
        id="variety-item",
        media_type=MediaType.tv,
        title="现在就出发",
        year=2023,
        tmdb_id="231620",
        status=ItemStatus.active,
        extra_meta=json.dumps(
            {"content_kind": "variety", "series_status": "Returning Series"},
            ensure_ascii=False,
        ),
    )
    media_file = MediaFile(
        id="variety-file",
        media_item_id=item.id,
        filename="S04E01.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="variety-source",
        media_file_id=media_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/var1",
        share_file_id="fid-var-1",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="variety-target",
        source="douban_variety",
        source_rank=1,
        media_type=MediaType.tv,
        title=item.title,
        year=item.year,
        tmdb_id="231620",
        status=CatalogTargetStatus.matched,
        matched_media_item_id=item.id,
        last_searched_at=datetime.now(timezone.utc) - timedelta(days=2),
    )
    session.add_all([item, media_file, source, target])
    await session.flush()

    class StaticDouban:
        async def hot_variety(self):
            return [{
                "douban_id": "37111111",
                "media_type": "tv",
                "title": "现在就出发 第四季",
                "year": 2026,
                "rank": 1,
            }]

    class StaticTMDB:
        async def search(self, media_type: str, title: str, year=None):
            return [{
                "id": 231620,
                "name": "现在就出发",
                "first_air_date": "2023-08-13",
                "popularity": 50,
            }]

        @staticmethod
        def _tv_is_available(first_air_date, *, today=None):
            return True

    settings = _settings("douban")
    res = await sync_variety_targets(session, settings, StaticTMDB(), StaticDouban())
    assert target.status == CatalogTargetStatus.pending
    assert res.reprioritized >= 1

    # Recently searched (<20h ago) should stay matched until the next daily cycle
    target.last_searched_at = datetime.now(timezone.utc) - timedelta(hours=2)
    target.status = CatalogTargetStatus.matched
    await session.flush()
    await sync_variety_targets(session, settings, StaticTMDB(), StaticDouban())
    assert target.status == CatalogTargetStatus.matched
