from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from adapters.quark.direct import DirectQuarkAdapter
from internal.config.settings import get_settings
from internal.db.models import (
    AnimeCandidate,
    AnimeMatchStatus,
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.anilist import (
    ANILIST_CLASSIC_CN_COLLECTION,
    ANILIST_CLASSIC_GLOBAL_COLLECTION,
    ANILIST_CLASSIC_CN_PRIORITY_TITLES,
    ANILIST_SEASONAL_COLLECTION,
    AniListClient,
    AniListEntry,
    _prioritize_cn_classics,
    sync_anime_targets,
    write_anime_migration_dry_run,
)
from internal.discovery.supplement import IndependentSearchClient, supplement_catalog
from internal.discovery.tmdb import TMDBClient
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator


def _entry(
    anilist_id: int,
    title: str,
    *,
    country: str = "JP",
    relation_ids: tuple[int, ...] = (),
) -> AniListEntry:
    return AniListEntry(
        anilist_id=anilist_id,
        title=title,
        aliases=(title,),
        season="SUMMER",
        season_year=2026,
        status="RELEASING",
        score=85,
        popularity=1000 - anilist_id,
        media_format="ONA" if country == "CN" else "TV",
        episode_count=12,
        duration=24,
        country_of_origin=country,
        relation_ids=relation_ids,
    )


@pytest.mark.asyncio
async def test_anilist_public_query_filters_non_series_entries():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        observed.update(payload["variables"])
        return httpx.Response(
            200,
            json={
                "data": {
                    "Page": {
                        "pageInfo": {"hasNextPage": False},
                        "media": [
                            {
                                "id": 1,
                                "title": {"native": "时光代理人"},
                                "synonyms": [],
                                "season": "SUMMER",
                                "seasonYear": 2026,
                                "status": "RELEASING",
                                "averageScore": 85,
                                "popularity": 9000,
                                "format": "ONA",
                                "episodes": 12,
                                "duration": 24,
                                "countryOfOrigin": "CN",
                                "startDate": {"year": 2026},
                                "relations": {"edges": []},
                            },
                            {
                                "id": 2,
                                "title": {"native": "时光代理人 特别篇"},
                                "synonyms": [],
                                "season": "SUMMER",
                                "seasonYear": 2026,
                                "status": "FINISHED",
                                "averageScore": 80,
                                "popularity": 8000,
                                "format": "ONA",
                                "episodes": 1,
                                "duration": 24,
                                "countryOfOrigin": "CN",
                                "startDate": {"year": 2026},
                                "relations": {"edges": []},
                            },
                        ],
                    }
                }
            },
        )

    settings = get_settings().model_copy(update={"anilist_api_url": "https://graphql.anilist.test"})
    rows = await AniListClient(settings, httpx.MockTransport(handler)).fetch_pool(
        limit=50,
        sort=["SCORE_DESC", "POPULARITY_DESC"],
        status="FINISHED",
        country="CN",
    )

    assert [row.title for row in rows] == ["时光代理人"]
    assert observed["country"] == "CN"
    assert observed["status"] == "FINISHED"


@pytest.mark.asyncio
async def test_anilist_public_query_supports_multiple_release_statuses():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        observed.update(payload["variables"])
        assert "status_in: $statuses" in payload["query"]
        assert "status: $status" not in payload["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "Page": {
                        "pageInfo": {"hasNextPage": False},
                        "media": [
                            {
                                "id": 3,
                                "title": {"native": "连载国漫"},
                                "synonyms": [],
                                "status": "RELEASING",
                                "averageScore": 85,
                                "popularity": 9000,
                                "format": "ONA",
                                "episodes": 12,
                                "duration": 24,
                                "countryOfOrigin": "CN",
                                "startDate": {"year": 2026},
                                "relations": {"edges": []},
                            },
                            {
                                "id": 4,
                                "title": {"native": "完结国漫"},
                                "synonyms": [],
                                "status": "FINISHED",
                                "averageScore": 84,
                                "popularity": 8000,
                                "format": "TV",
                                "episodes": 12,
                                "duration": 24,
                                "countryOfOrigin": "CN",
                                "startDate": {"year": 2025},
                                "relations": {"edges": []},
                            },
                        ],
                    }
                }
            },
        )

    settings = get_settings().model_copy(update={"anilist_api_url": "https://graphql.anilist.test"})
    rows = await AniListClient(settings, httpx.MockTransport(handler)).fetch_pool(
        limit=20,
        sort=["SCORE_DESC", "POPULARITY_DESC"],
        statuses=["RELEASING", "FINISHED"],
        country="CN",
    )

    assert [row.status for row in rows] == ["RELEASING", "FINISHED"]
    assert observed["statuses"] == ["RELEASING", "FINISHED"]
    assert observed["country"] == "CN"


@pytest.mark.asyncio
async def test_anilist_public_query_supports_title_search():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        observed.update(payload["variables"])
        assert "search: $search" in payload["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "Page": {
                        "pageInfo": {"hasNextPage": False},
                        "media": [
                            {
                                "id": 5,
                                "title": {"native": "凡人修仙传"},
                                "synonyms": [],
                                "status": "RELEASING",
                                "averageScore": 76,
                                "popularity": 3000,
                                "format": "ONA",
                                "episodes": 52,
                                "duration": 20,
                                "countryOfOrigin": "CN",
                                "startDate": {"year": 2026},
                                "relations": {"edges": []},
                            },
                        ],
                    }
                }
            },
        )

    settings = get_settings().model_copy(update={"anilist_api_url": "https://graphql.anilist.test"})
    rows = await AniListClient(settings, httpx.MockTransport(handler)).fetch_pool(
        limit=3,
        sort=["SEARCH_MATCH", "POPULARITY_DESC"],
        statuses=["RELEASING", "FINISHED"],
        country="CN",
        search="凡人修仙传",
    )

    assert rows[0].title == "凡人修仙传"
    assert observed["search"] == "凡人修仙传"


@pytest.mark.asyncio
async def test_anilist_cn_pool_includes_releasing_and_finished():
    settings = get_settings().model_copy(update={"anilist_api_url": "https://graphql.anilist.test"})
    client = AniListClient(settings)
    calls = []

    async def fake_fetch_pool(**kwargs):
        calls.append(kwargs)
        return []

    client.fetch_pool = fake_fetch_pool
    await client.candidate_pools()

    cn_call = next(call for call in calls if call.get("country") == "CN")
    assert cn_call["statuses"] == ["RELEASING", "FINISHED"]
    assert "status" not in cn_call


def test_anilist_cn_classics_prioritize_chinese_audience_titles():
    dynamic_rows = [
        _entry(201 + index, f"普通国漫{index}", country="CN")
        for index in range(30)
    ]
    mortal = _entry(260, "凡人修仙传 第四季", country="CN")

    rows = _prioritize_cn_classics([mortal], dynamic_rows)

    assert rows[0].title == "凡人修仙传 第四季"
    assert "凡人修仙传" in ANILIST_CLASSIC_CN_PRIORITY_TITLES


def test_anilist_cn_priority_keeps_one_featured_entry_per_title():
    dynamic_rows = [_entry(201, "普通国漫", country="CN")]
    priority_rows = [
        _entry(260, "凡人修仙传", country="CN"),
        _entry(261, "凡人修仙传 第四季", country="CN"),
        _entry(263, "凡人修仙传·年番", country="CN"),
        _entry(262, "灵笼", country="CN"),
    ]

    rows = _prioritize_cn_classics(priority_rows, dynamic_rows)

    assert [row.title for row in rows[:3]] == ["凡人修仙传", "灵笼", "普通国漫"]


@pytest.mark.asyncio
async def test_anilist_query_omits_country_filter_for_global_collections():
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert "country" not in payload["variables"]
        assert "countryOfOrigin: $country" not in payload["query"]
        assert "season" not in payload["variables"]
        assert "season: $season" not in payload["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "Page": {
                        "pageInfo": {"hasNextPage": False},
                        "media": [],
                    }
                }
            },
        )

    settings = get_settings().model_copy(update={"anilist_api_url": "https://graphql.anilist.test"})
    await AniListClient(settings, httpx.MockTransport(handler)).fetch_pool(
        limit=10,
        sort=["SCORE_DESC"],
        status="FINISHED",
    )


@pytest.mark.asyncio
async def test_anilist_sync_persists_bounded_candidates_and_only_matched_targets(session, tmp_path):
    pools = {
        ANILIST_SEASONAL_COLLECTION: [_entry(1, "当季新番")],
        ANILIST_CLASSIC_GLOBAL_COLLECTION: [_entry(2, "世界经典")],
        ANILIST_CLASSIC_CN_COLLECTION: [_entry(3, "国漫精选", country="CN")],
    }

    class StaticAniList:
        async def candidate_pools(self):
            return pools

    class StaticTMDB:
        async def search(self, media_type: str, title: str, year=None):
            assert media_type == "tv"
            if title == "国漫精选":
                return []
            return [
                {
                    "id": {"当季新番": 101, "世界经典": 102}[title],
                    "name": title,
                    "original_name": title,
                    "first_air_date": "2026-07-01",
                    "popularity": 50,
                }
            ]

    settings = get_settings().model_copy(
        update={
            "anime_seasonal_limit": 1,
            "anime_classic_global_limit": 1,
            "anime_classic_cn_limit": 1,
            "media_library_path": tmp_path / "library",
            "catalog_path": tmp_path / "catalog",
        }
    )
    result = await sync_anime_targets(session, settings, StaticTMDB(), StaticAniList())

    candidates = list((await session.execute(select(AnimeCandidate))).scalars())
    targets = list((await session.execute(select(CatalogTarget))).scalars())
    assert result.candidates == 3
    assert (result.seasonal, result.classic_global, result.classic_cn) == (1, 1, 1)
    assert result.resolved == 2
    assert len(candidates) == 3
    assert len(targets) == 2
    assert all(target.media_type == MediaType.anime for target in targets)
    unmatched = next(row for row in candidates if row.title == "国漫精选")
    assert unmatched.match_status == AnimeMatchStatus.unmatched
    assert json.loads(unmatched.collections or "{}") == {ANILIST_CLASSIC_CN_COLLECTION: 1}
    assert list((tmp_path / "library" / "处理失败" / "搜索失败").glob("*/诊断信息.json"))


@pytest.mark.asyncio
async def test_anilist_sync_keeps_exact_50_80_20_dynamic_candidate_sets(session, tmp_path):
    pools = {
        ANILIST_SEASONAL_COLLECTION: [_entry(index, f"动漫{index}") for index in range(1, 51)],
        ANILIST_CLASSIC_GLOBAL_COLLECTION: [
            _entry(index, f"动漫{index}") for index in range(101, 181)
        ],
        ANILIST_CLASSIC_CN_COLLECTION: [
            _entry(index, f"动漫{index}", country="CN") for index in range(201, 221)
        ],
    }

    class StaticAniList:
        async def candidate_pools(self):
            return pools

    class StaticTMDB:
        async def search(self, media_type: str, title: str, year=None):
            assert media_type == "tv"
            return [
                {
                    "id": int(title.removeprefix("动漫")),
                    "name": title,
                    "original_name": title,
                    "first_air_date": "2026-01-01",
                    "popularity": 1,
                }
            ]

    settings = get_settings().model_copy(
        update={
            "media_library_path": tmp_path / "library",
            "catalog_path": tmp_path / "catalog",
        }
    )
    result = await sync_anime_targets(session, settings, StaticTMDB(), StaticAniList())

    assert (result.seasonal, result.classic_global, result.classic_cn) == (50, 80, 20)
    assert result.candidates == 150
    assert result.resolved == 150
    assert len(list((await session.execute(select(AnimeCandidate))).scalars())) == 150


@pytest.mark.asyncio
async def test_new_anime_is_published_only_under_new_or_classic(session, tmp_path):
    item = MediaItem(
        id="anime-item",
        media_type=MediaType.anime,
        title="目录测试动画",
        year=2026,
        tmdb_id="123",
        status=ItemStatus.active,
        extra_meta=(
            '{"publishable":true,"metadata_hydrated":true,'
            '"anime_directory_v1":true,"anime_collection":"新番"}'
        ),
    )
    media_file = MediaFile(
        id="anime-file",
        media_item_id=item.id,
        filename="S01E01.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="anime-source",
        media_file_id=media_file.id,
        provider="quark",
        share_file_id="file-id",
        status=SourceStatus.available,
    )
    session.add_all([item, media_file, source])
    await session.flush()
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})

    await session.commit()
    await CatalogGenerator(session, settings).generate_all(item_ids={item.id})

    assert list((tmp_path / "STRM" / "动漫" / "新番").rglob("*.strm"))
    assert not list((tmp_path / "STRM" / "动漫" / "经典").rglob("*.strm"))
    assert not list((tmp_path / "STRM" / "动漫" / "中国").rglob("*.strm"))


@pytest.mark.asyncio
async def test_anime_supplement_uses_tmdb_tv_and_marks_new_directory(session):
    settings = get_settings().model_copy(update={"quark_cookie": "cookie", "tmdb_api_key": "tmdb"})
    session.add(
        CatalogTarget(
            id="anime-target",
            source=ANILIST_SEASONAL_COLLECTION,
            source_rank=1,
            collection_ranks=json.dumps({ANILIST_SEASONAL_COLLECTION: 1}),
            media_type=MediaType.anime,
            title="补库动画",
            year=2026,
            tmdb_id="88",
            status=CatalogTargetStatus.pending,
        )
    )
    await session.flush()

    def search_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='<div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text">补库动画 2026 https://pan.quark.cn/s/anime123</div></div>',
        )

    def quark_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st"}})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "list": [
                        {
                            "fid": "anime-1",
                            "file_name": "S01E01.mkv",
                            "size": 100_000_000,
                        }
                    ]
                },
                "metadata": {"_total": 1},
            },
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/3/tv/88"
        return httpx.Response(
            200,
            json={
                "id": 88,
                "name": "补库动画",
                "status": "Ended",
                "number_of_episodes": 1,
                "origin_country": ["CN"],
            },
        )

    result = await supplement_catalog(
        session,
        settings,
        IndependentSearchClient(
            settings,
            httpx.MockTransport(search_handler),
            channels=[{"name": "test", "channel_id": "test_channel"}],
        ),
        DirectQuarkAdapter(settings, transport=httpx.MockTransport(quark_handler)),
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        limit=1,
    )

    assert result.matched == 1, result
    item = (await session.execute(select(MediaItem))).scalar_one()
    metadata = json.loads(item.extra_meta or "{}")
    assert item.media_type == MediaType.anime
    assert metadata["anime_directory_v1"] is True
    assert metadata["anime_collection"] == "新番"
    assert metadata["expected_episode_count"] == 1


@pytest.mark.asyncio
async def test_emby_anime_library_uses_one_root_path():
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(200, json=[])
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[
                    {
                        "Name": "动漫",
                        "Locations": [
                            "/media/STRM/动漫/新番",
                            "/media/STRM/动漫/经典",
                        ],
                    }
                ],
            )
        if request.url.path == "/Library/VirtualFolders/Paths":
            return httpx.Response(204)
        raise AssertionError(str(request.url))

    settings = get_settings().model_copy(
        update={"emby_url": "http://emby.test", "emby_api_key": "token"}
    )
    result = await EmbyClient(settings, httpx.MockTransport(handler)).sync_anime_library_path()

    assert result == {
        "ok": True,
        "ready": True,
        "added": 1,
        "removed": 2,
        "path": "/media/STRM/动漫",
    }
    assert requests.count(("POST", "/Library/VirtualFolders/Paths")) == 1
    assert requests.count(("DELETE", "/Library/VirtualFolders/Paths")) == 2


def test_anime_migration_report_is_inventory_only(tmp_path):
    show = tmp_path / "library" / "STRM" / "动漫" / "中国" / "旧动画"
    season = show / "Season 1"
    empty = show / "Empty"
    season.mkdir(parents=True)
    empty.mkdir()
    strm = season / "旧动画.S01E01.strm"
    nfo = season / "旧动画.S01E01.nfo"
    image = season / "旧动画.S01E01-thumb.jpg"
    strm.write_text("https://example.invalid/play", encoding="utf-8")
    nfo.write_text("<episodedetails />", encoding="utf-8")
    image.write_bytes(b"image")
    settings = get_settings().model_copy(
        update={
            "media_library_path": tmp_path / "library",
            "catalog_path": tmp_path / "catalog",
        }
    )

    report = write_anime_migration_dry_run(
        settings,
        [
            {
                "media_item_id": "anime-old",
                "title": "旧动画",
                "old_paths": ["STRM/动漫/中国/旧动画/Season 1/旧动画.S01E01.strm"],
                "new_root": "STRM/动漫/经典",
            }
        ],
    )

    assert report is not None
    payload = json.loads(Path(report).read_text(encoding="utf-8"))
    inventory = payload["items"][0]["inventory"]
    assert payload["mode"] == "dry-run"
    assert inventory["strm"] == ["STRM/动漫/中国/旧动画/Season 1/旧动画.S01E01.strm"]
    assert inventory["nfo"]
    assert inventory["images"]
    assert inventory["empty_directories"] == ["STRM/动漫/中国/旧动画/Empty"]
    assert strm.exists() and nfo.exists() and image.exists() and empty.exists()
