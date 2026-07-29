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
async def test_incomplete_series_is_unpublished_and_requeued(session):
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
        status=ItemStatus.active,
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
    assert media_file.status == ItemStatus.invalid
    assert target.status == CatalogTargetStatus.pending
    metadata = json.loads(item.extra_meta)
    assert metadata["publishable"] is False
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
async def test_incomplete_anime_is_unpublished_and_requeued(session):
    item = MediaItem(
        id="incomplete-anime",
        media_type=MediaType.anime,
        title="未完整动漫",
        tmdb_id="2026",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="incomplete-anime-file",
        media_item_id=item.id,
        filename="S01E01.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="incomplete-anime-source",
        media_file_id=media_file.id,
        share_file_id="anime-fid-1",
        status=SourceStatus.available,
    )
    session.add_all([item, media_file, source])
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
    assert metadata["publishable"] is False
    assert metadata["expected_episode_count"] == 12
    assert media_file.status == ItemStatus.invalid
