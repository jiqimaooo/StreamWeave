import httpx
import pytest
from sqlalchemy import select

from internal.config.settings import get_settings
from internal.db.models import CatalogTarget
from internal.discovery.douban import DoubanClient
from internal.discovery.hot_targets import sync_hot_targets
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
