from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy import Text

from internal.config.settings import get_settings
from internal.db.models import (
    ItemStatus,
    MediaCredit,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.tmdb import TMDBClient, hydrate_tmdb_metadata
from internal.generator.catalog_generator import CatalogGenerator


def _movie_details() -> dict:
    cast = [
        {
            "id": index,
            "name": f"演员 {index}",
            "character": f"角色 {index}",
            "profile_path": f"/actor-{index}.jpg",
        }
        for index in range(1, 13)
    ]
    return {
        "id": 278,
        "title": "肖申克的救赎",
        "original_title": "The Shawshank Redemption",
        "overview": "希望让人自由。",
        "tagline": "恐惧让你沦为囚犯。",
        "release_date": "1994-09-23",
        "genres": [{"name": "剧情"}],
        "production_countries": [{"iso_3166_1": "US", "name": "美国"}],
        "production_companies": [{"name": "Castle Rock Entertainment"}],
        "runtime": 142,
        "vote_average": 8.7,
        "vote_count": 27000,
        "original_language": "en",
        "credits": {
            "cast": cast,
            "crew": [
                {"id": 100, "name": "弗兰克·德拉邦特", "job": "Director"},
                {"id": 100, "name": "弗兰克·德拉邦特", "job": "Screenplay", "department": "Writing"},
            ],
        },
        "external_ids": {"imdb_id": "tt0111161"},
        "release_dates": {
            "results": [
                {"iso_3166_1": "US", "release_dates": [{"certification": "R"}]}
            ]
        },
        "keywords": {"keywords": [{"name": "prison"}]},
        "videos": {"results": []},
    }


@pytest.mark.asyncio
async def test_complete_movie_metadata_is_persisted_and_nfo_is_idempotent(session):
    item = MediaItem(
        id="shawshank",
        media_type=MediaType.movie,
        title="肖申克的救赎",
        tmdb_id="278",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="shawshank-file",
        media_item_id=item.id,
        filename="shawshank.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="shawshank-source",
        media_file_id=media_file.id,
        share_file_id="fid-278",
        status=SourceStatus.available,
    )
    session.add_all([item, media_file, source])
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/3/movie/278"
        assert request.url.params["append_to_response"] == "credits,external_ids,release_dates,alternative_titles,keywords,videos"
        return httpx.Response(200, json=_movie_details())

    settings = get_settings().model_copy(update={"tmdb_api_key": "key"})
    client = TMDBClient(settings, httpx.MockTransport(handler))
    await hydrate_tmdb_metadata(session, client, item)
    await session.commit()
    assert item.runtime_minutes == 142
    assert item.rating == 8.7
    assert item.certification == "R"
    assert await session.scalar(
        select(func.count()).select_from(MediaCredit).where(
            MediaCredit.media_item_id == item.id,
            MediaCredit.credit_type == "cast",
        )
    ) == 12

    generator = CatalogGenerator(session, settings)
    await generator.generate_all(item_ids={item.id}, fetch_episode_metadata=False)
    nfo = next(
        path
        for path in (Path(settings.media_library_path) / "STRM" / "电影").rglob("movie.nfo")
        if "<title>肖申克的救赎</title>" in path.read_text(encoding="utf-8")
    )
    root = ET.parse(nfo).getroot()
    assert root.findtext("director") == "弗兰克·德拉邦特"
    assert len(root.findall("actor")) == 12
    assert root.findtext("runtime") == "142"
    assert root.findtext("rating") == "8.7"
    assert root.find("uniqueid[@type='imdb']").text == "tt0111161"
    before = nfo.stat().st_mtime_ns
    await generator.generate_all(item_ids={item.id}, fetch_episode_metadata=False)
    assert nfo.stat().st_mtime_ns == before


@pytest.mark.asyncio
async def test_credit_sorting_accepts_missing_character_for_duplicate_person(session):
    item = MediaItem(
        id="credit-null-role",
        media_type=MediaType.movie,
        title="空角色测试",
        tmdb_id="279",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="credit-null-role-file",
        media_item_id=item.id,
        filename="credit-null-role.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="credit-null-role-source",
        media_file_id=media_file.id,
        share_file_id="fid-279",
        status=SourceStatus.available,
    )
    session.add_all([item, media_file, source])
    await session.flush()

    details = _movie_details()
    details["id"] = 279
    details["credits"]["cast"].append(
        {"id": 1, "name": "演员 1", "character": None}
    )
    settings = get_settings().model_copy(update={"tmdb_api_key": "key"})
    client = TMDBClient(
        settings,
        httpx.MockTransport(lambda _: httpx.Response(200, json=details)),
    )

    errors = await hydrate_tmdb_metadata(session, client, item)

    assert errors == []
    assert await session.scalar(
        select(func.count()).select_from(MediaCredit).where(
            MediaCredit.media_item_id == item.id,
        )
    ) == 15


def test_credit_role_name_uses_unbounded_text_column():
    assert isinstance(MediaCredit.__table__.c.role_name.type, Text)


@pytest.mark.asyncio
async def test_long_credit_character_is_persisted_without_truncation(session):
    item = MediaItem(
        id="credit-long-role",
        media_type=MediaType.movie,
        title="超长角色测试",
        tmdb_id="280",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="credit-long-role-file",
        media_item_id=item.id,
        filename="credit-long-role.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="credit-long-role-source",
        media_file_id=media_file.id,
        share_file_id="fid-280",
        status=SourceStatus.available,
    )
    session.add_all([item, media_file, source])
    await session.flush()

    long_role = "角色 " + ("x" * 600)
    details = _movie_details()
    details["id"] = 280
    details["credits"]["cast"][0]["character"] = long_role
    settings = get_settings().model_copy(update={"tmdb_api_key": "key"})
    client = TMDBClient(
        settings,
        httpx.MockTransport(lambda _: httpx.Response(200, json=details)),
    )

    errors = await hydrate_tmdb_metadata(session, client, item)

    assert errors == []
    assert await session.scalar(
        select(MediaCredit.role_name).where(
            MediaCredit.media_item_id == item.id,
            MediaCredit.person_id == "1",
        )
    ) == long_role


@pytest.mark.asyncio
async def test_complete_series_and_episode_metadata_are_persisted_and_written(session):
    item = MediaItem(
        id="show-full",
        media_type=MediaType.tv,
        title="完整剧集",
        tmdb_id="99",
        status=ItemStatus.active,
    )
    episode = MediaEpisode(
        id="show-full-e1",
        media_item_id=item.id,
        season_number=1,
        episode_number=1,
    )
    media_file = MediaFile(
        id="show-full-file",
        media_item_id=item.id,
        episode_id=episode.id,
        filename="S01E01.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="show-full-source",
        media_file_id=media_file.id,
        share_file_id="fid-99",
        status=SourceStatus.available,
    )
    session.add_all([item, episode, media_file, source])
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/3/tv/99":
            assert request.url.params["append_to_response"] == "credits,external_ids,content_ratings,alternative_titles,keywords,videos"
            return httpx.Response(
                200,
                json={
                    "id": 99,
                    "name": "完整剧集",
                    "first_air_date": "2024-01-01",
                    "status": "Ended",
                    "number_of_episodes": 1,
                    "seasons": [{"season_number": 1, "episode_count": 1}],
                    "episode_run_time": [45],
                    "vote_average": 8.2,
                    "vote_count": 500,
                    "origin_country": ["CN"],
                    "genres": [{"name": "悬疑"}],
                    "production_companies": [{"name": "测试制片厂"}],
                    "credits": {"cast": [], "crew": []},
                    "external_ids": {"tvdb_id": 1234, "imdb_id": "tt0000099"},
                    "content_ratings": {"results": [{"iso_3166_1": "US", "rating": "TV-14"}]},
                    "keywords": {"results": []},
                    "videos": {"results": []},
                },
            )
        assert request.url.path == "/3/tv/99/season/1"
        return httpx.Response(
            200,
            json={
                "episodes": [
                    {
                        "id": 9901,
                        "episode_number": 1,
                        "name": "第一集",
                        "overview": "单集简介",
                        "air_date": "2024-01-01",
                        "runtime": 47,
                        "vote_average": 8.5,
                        "vote_count": 20,
                        "still_path": "/still.jpg",
                        "guest_stars": [{"id": 201, "name": "嘉宾", "character": "证人"}],
                        "crew": [
                            {"id": 202, "name": "单集导演", "job": "Director"},
                            {"id": 203, "name": "单集编剧", "job": "Writer", "department": "Writing"},
                        ],
                    }
                ]
            },
        )

    settings = get_settings().model_copy(update={"tmdb_api_key": "key"})
    client = TMDBClient(settings, httpx.MockTransport(handler))
    errors = await hydrate_tmdb_metadata(session, client, item)
    await session.commit()
    assert errors == []
    assert episode.tmdb_id == "9901"
    assert episode.runtime_minutes == 47
    assert await session.scalar(
        select(func.count()).select_from(MediaCredit).where(
            MediaCredit.episode_id == episode.id
        )
    ) == 3

    await CatalogGenerator(session, settings).generate_all(
        item_ids={item.id}, fetch_episode_metadata=False
    )
    episode_nfo = next(
        path
        for path in (Path(settings.media_library_path) / "STRM" / "电视剧").rglob("*S01E01*.nfo")
        if "<showtitle>完整剧集</showtitle>" in path.read_text(encoding="utf-8")
    )
    root = ET.parse(episode_nfo).getroot()
    assert root.findtext("director") == "单集导演"
    assert root.findtext("credits") == "单集编剧"
    assert root.findtext("runtime") == "47"
    assert root.find("actor/name").text == "嘉宾"
    assert root.find("uniqueid[@type='tmdb']").text == "9901"
