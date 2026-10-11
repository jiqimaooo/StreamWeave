import json

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.metadata_enrichment import enrich_metadata_batch
from internal.discovery.tmdb import (
    TMDBClient,
    aired_episode_count,
    aired_episode_limits,
    merge_episode_language_fallback,
)


def test_aired_episode_count_excludes_future_episodes():
    details = {
        "status": "Returning Series",
        "seasons": [
            {"season_number": 0, "episode_count": 4},
            {"season_number": 1, "episode_count": 10},
            {"season_number": 2, "episode_count": 12},
        ],
        "last_episode_to_air": {"season_number": 2, "episode_number": 3},
    }
    assert aired_episode_count(details) == 13
    assert aired_episode_limits(details) == {1: 10, 2: 3}


def test_episode_language_fallback_keeps_chinese_title_and_fills_missing_fields():
    merged = merge_episode_language_fallback(
        {
            "episodes": [
                {
                    "episode_number": 1,
                    "name": "中文标题",
                    "overview": "",
                    "still_path": "/zh.jpg",
                }
            ]
        },
        {
            "episodes": [
                {
                    "episode_number": 1,
                    "name": "English title",
                    "overview": "English overview",
                    "still_path": "/en.jpg",
                }
            ]
        },
    )

    assert merged["episodes"][0]["name"] == "中文标题"
    assert merged["episodes"][0]["overview"] == "English overview"
    assert merged["episodes"][0]["still_path"] == "/zh.jpg"


@pytest.mark.asyncio
async def test_tmdb_details_keep_chinese_and_fill_missing_overview_from_english():
    languages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        language = request.url.params["language"]
        languages.append(language)
        if language == "zh-CN":
            return httpx.Response(
                200,
                json={
                    "id": 123,
                    "title": "中文片名",
                    "overview": "",
                    "poster_path": "/zh-poster.jpg",
                },
            )
        assert language == "en-US"
        return httpx.Response(
            200,
            json={
                "id": 123,
                "title": "English Title",
                "overview": "English fallback overview",
                "poster_path": "/en-poster.jpg",
            },
        )

    tmdb = TMDBClient(
        get_settings().model_copy(
            update={"tmdb_api_key": "key", "tmdb_language": "zh-CN"}
        ),
        httpx.MockTransport(handler),
    )

    details = await tmdb.details("movie", "123")

    assert details["title"] == "中文片名"
    assert details["overview"] == "English fallback overview"
    assert details["poster_path"] == "/zh-poster.jpg"
    assert languages == ["zh-CN", "en-US"]


@pytest.mark.asyncio
@pytest.mark.parametrize("file_status", [ItemStatus.active, ItemStatus.unmatched, ItemStatus.invalid])
async def test_incomplete_series_preserves_existing_file_state_and_requeues(session, file_status):
    item = MediaItem(
        id="series-incomplete",
        media_type=MediaType.tv,
        title="Incomplete",
        tmdb_id="123",
        poster_path="https://image.test/old-poster.jpg",
        extra_meta='{"artwork_cached":true}',
        status=ItemStatus.active,
    )
    episode = MediaEpisode(
        id="episode-1",
        media_item_id=item.id,
        season_number=1,
        episode_number=1,
    )
    media_file = MediaFile(
        id="file-1",
        media_item_id=item.id,
        episode_id=episode.id,
        filename="S01E01.mkv",
        status=file_status,
    )
    source = MediaSource(
        id="source-1",
        media_file_id=media_file.id,
        share_file_id="fid-1",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="target-1",
        source="douban_hot",
        media_type=MediaType.tv,
        title=item.title,
        tmdb_id="123",
        status=CatalogTargetStatus.matched,
        matched_media_item_id=item.id,
    )
    session.add_all([item, episode, media_file, source, target])
    await session.flush()
    loaded = (
        await session.execute(
            select(MediaItem)
            .where(MediaItem.id == item.id)
            .options(selectinload(MediaItem.files).selectinload(MediaFile.sources))
        )
    ).scalar_one()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 123,
                "name": "完整剧名",
                "overview": "剧情简介",
                "poster_path": "/poster.jpg",
                "origin_country": ["CN"],
                "status": "Ended",
                "number_of_episodes": 20,
            },
        )

    tmdb = TMDBClient(
        get_settings().model_copy(update={"tmdb_api_key": "key"}),
        httpx.MockTransport(handler),
    )
    result = await enrich_metadata_batch(session, tmdb, [loaded])

    assert result.incomplete == 1
    assert media_file.status == file_status
    assert target.status == CatalogTargetStatus.pending
    metadata = json.loads(item.extra_meta)
    usable = file_status != ItemStatus.invalid
    assert metadata["publishable"] is usable
    assert metadata["series_complete"] is False
    assert metadata["available_episode_count"] == int(usable)
    assert metadata["missing_episode_count"] == 20 - int(usable)
    from internal.generator.catalog_generator import is_publishable_media
    assert is_publishable_media(item) is (file_status == ItemStatus.active)
    assert metadata["region"] == "中国"
    assert metadata["artwork_cached"] is False
    assert item.poster_path.endswith("/poster.jpg")


@pytest.mark.asyncio
async def test_unavailable_tmdb_metadata_marks_item_unpublishable(session):
    item = MediaItem(
        id="metadata-unavailable",
        media_type=MediaType.movie,
        title="无法匹配的电影",
        tmdb_id="404",
        status=ItemStatus.active,
    )
    session.add(item)
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        if "/search/" in request.url.path:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404, json={"status_message": "not found"})

    tmdb = TMDBClient(
        get_settings().model_copy(update={"tmdb_api_key": "key"}),
        httpx.MockTransport(handler),
    )
    result = await enrich_metadata_batch(session, tmdb, [item])

    metadata = json.loads(item.extra_meta or "{}")
    assert result.errors
    assert metadata["metadata_unavailable"] is True
    assert metadata["publishable"] is False
    assert metadata["region"] == "其他"


@pytest.mark.asyncio
async def test_successful_tmdb_metadata_clears_previous_failure(session):
    item = MediaItem(
        id="metadata-recovered",
        media_type=MediaType.movie,
        title="恢复的电影",
        tmdb_id="123",
        status=ItemStatus.active,
        extra_meta='{"metadata_unavailable":true,"publishable":false}',
    )
    session.add(item)
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 123,
                "title": "恢复的电影",
                "overview": "已恢复",
                "production_countries": [{"iso_3166_1": "GB"}],
            },
        )

    tmdb = TMDBClient(
        get_settings().model_copy(update={"tmdb_api_key": "key"}),
        httpx.MockTransport(handler),
    )
    result = await enrich_metadata_batch(session, tmdb, [item])

    metadata = json.loads(item.extra_meta or "{}")
    assert result.hydrated == 1
    assert "metadata_unavailable" not in metadata
    assert metadata["publishable"] is True
    assert metadata["region"] == "英国"


@pytest.mark.asyncio
async def test_incomplete_anime_keeps_existing_episode_publishable(session):
    item = MediaItem(
        id="incomplete-anime",
        media_type=MediaType.anime,
        title="未完整动漫",
        tmdb_id="2026",
        status=ItemStatus.active,
    )
    episode = MediaEpisode(
        id="incomplete-anime-episode", media_item_id=item.id,
        season_number=1, episode_number=1,
    )
    media_file = MediaFile(
        id="incomplete-anime-file",
        media_item_id=item.id,
        episode_id=episode.id,
        filename="S01E01.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="incomplete-anime-source",
        media_file_id=media_file.id,
        share_file_id="anime-fid-1",
        status=SourceStatus.available,
    )
    session.add_all([item, episode, media_file, source])
    await session.flush()
    loaded = (
        await session.execute(
            select(MediaItem)
            .where(MediaItem.id == item.id)
            .options(selectinload(MediaItem.files).selectinload(MediaFile.sources))
        )
    ).scalar_one()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 2026,
                "name": "未完整动漫",
                "status": "Ended",
                "number_of_episodes": 12,
                "origin_country": ["JP"],
            },
        )

    tmdb = TMDBClient(
        get_settings().model_copy(update={"tmdb_api_key": "key"}),
        httpx.MockTransport(handler),
    )
    result = await enrich_metadata_batch(session, tmdb, [loaded])

    metadata = json.loads(item.extra_meta or "{}")
    assert result.incomplete == 1
    assert result.item_ids == {item.id}
    assert metadata["publishable"] is True
    assert metadata["series_complete"] is False
    assert metadata["expected_episode_count"] == 12
    assert media_file.status == ItemStatus.active


@pytest.mark.asyncio
@pytest.mark.parametrize("title,year,candidates", [
    ("รักหลับ กับ ออฟ - กัน season 2", 2019, [{"id": "wrong", "name": "อื่น season 2", "first_air_date": "2019-01-01"}]),
    ("相同电影", 2025, [{"id": "wrong-year", "title": "相同电影", "release_date": "1974-01-01"}]),
    ("相同电影", 2025, [{"id": "ambiguous-a", "title": "相同电影", "release_date": "2025-01-01"},
                      {"id": "ambiguous-b", "title": "相同电影", "release_date": "2025-02-01"}]),
])
async def test_metadata_id_repair_does_not_guess_foreign_script_year_or_ambiguity(session, title, year, candidates):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from internal.discovery.metadata_enrichment import _repair_tmdb_id
    item = MediaItem(id="identity-repair", media_type=MediaType.tv, title=title, year=year, tmdb_id="old-id")
    session.add(item)
    await session.flush()
    client = SimpleNamespace(search=AsyncMock(return_value=candidates), details=AsyncMock())
    assert await _repair_tmdb_id(session, client, item) is None
    assert item.tmdb_id == "old-id"
    client.details.assert_not_awaited()
