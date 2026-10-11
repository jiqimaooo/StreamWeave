from __future__ import annotations

import httpx
import pytest
from datetime import date

from internal.config.settings import get_settings
from internal.db.models import MediaItem, MediaType
from internal.discovery.tmdb import TMDBClient, match_trending_catalog


def test_tmdb_excludes_current_theatrical_movies():
    settings = get_settings().model_copy()
    settings.tmdb_movie_release_delay_days = 60
    client = TMDBClient(settings)

    assert not client._movie_is_available("2026-07-01", today=date(2026, 7, 22))
    assert not client._movie_is_available("2026-08-01", today=date(2026, 7, 22))
    assert not client._movie_is_available("", today=date(2026, 7, 22))
    assert client._movie_is_available("2026-05-01", today=date(2026, 7, 22))


@pytest.mark.asyncio
async def test_tmdb_trending_matches_existing_quark_catalog(session):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("api_key") == "api-key"
        media_type = "movie" if "/movie/" in request.url.path else "tv"
        result = {
            "id": 123 if media_type == "movie" else 456,
            "title": "流浪地球" if media_type == "movie" else None,
            "name": "长剧示例" if media_type == "tv" else None,
            "original_title": "The Wandering Earth" if media_type == "movie" else None,
            "release_date": "2019-02-05" if media_type == "movie" else None,
            "first_air_date": "2025-01-01" if media_type == "tv" else None,
            "overview": "overview",
        }
        return httpx.Response(200, json={"results": [result]})

    item = MediaItem(
        id="candidate",
        media_type=MediaType.movie,
        title="流浪地球 (2019) 4K HDR",
        year=2019,
    )
    session.add(item)
    await session.flush()
    settings = get_settings().model_copy()
    settings.tmdb_read_access_token = ""
    settings.tmdb_api_key = "api-key"
    client = TMDBClient(settings, transport=httpx.MockTransport(handler))

    result = await match_trending_catalog(session, client, pages=1)

    assert result.trending == 2
    assert result.matched == 1
    assert item.tmdb_id == "123"
    assert item.title == "流浪地球"


@pytest.mark.asyncio
async def test_trending_match_preserves_unicode_identity_and_media_type(session, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import internal.discovery.tmdb as tmdb
    item = MediaItem(id="unicode-title", media_type=MediaType.tv,
                     title="รักหลับ กับ ออฟ - กัน season 2", year=2019)
    wrong_type = MediaItem(id="movie-title", media_type=MediaType.movie, title="同名作品", year=2019)
    session.add_all([item, wrong_type])
    await session.flush()
    client = SimpleNamespace(trending=AsyncMock(side_effect=[[], [
        {"title": "อื่น season 2", "tmdb_id": "wrong-thai", "media_type": "tv", "year": 2019},
        {"title": "同名作品", "tmdb_id": "wrong-type", "media_type": "tv", "year": 2019},
    ]]))
    hydrate = AsyncMock()
    monkeypatch.setattr(tmdb, "hydrate_tmdb_metadata", hydrate)
    result = await match_trending_catalog(session, client)
    assert result.matched == 0
    assert item.tmdb_id is None and wrong_type.tmdb_id is None
    hydrate.assert_not_awaited()
