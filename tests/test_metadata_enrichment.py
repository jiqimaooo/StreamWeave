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
from internal.discovery.tmdb import TMDBClient, aired_episode_count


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


@pytest.mark.asyncio
async def test_incomplete_series_is_unpublished_and_requeued(session):
    item = MediaItem(
        id="series-incomplete",
        media_type=MediaType.tv,
        title="Incomplete",
        tmdb_id="123",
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
    assert item.poster_path.endswith("/poster.jpg")
