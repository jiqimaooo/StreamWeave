"""Tests for Douban hot variety show discovery, directory generation, and Emby sync."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from internal.config.settings import Settings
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
from internal.discovery.douban import DoubanClient
from internal.discovery.hot_targets import (
    DOUBAN_VARIETY_COLLECTION,
    _resolve_douban_row,
    sync_variety_targets,
)
from internal.discovery.tmdb import TMDBClient
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import (
    CatalogGenerator,
    DOUBAN_HOT_TV_ROOT,
    DOUBAN_HOT_VARIETY_ROOT,
    is_variety,
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        media_library_path=tmp_path / "library",
        tmdb_api_key="test-key",
        emby_url="http://emby.local:8096",
        emby_api_key="emby-key",
        public_base_url="http://sw.local:8000",
    )


@pytest.mark.asyncio
async def test_douban_hot_variety_parses_show_endpoint(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rexxar/api/v2/subject/recent_hot/tv"
        assert request.url.params["category"] == "show"
        assert request.url.params["type"] == "show"
        return httpx.Response(
            200,
            json={
                "total": 2,
                "items": [
                    {
                        "id": "37816990",
                        "title": "现在就出发 第四季",
                        "card_subtitle": "2026 / 中国大陆 / 真人秀",
                        "rating": {"value": 8.4},
                        "pic": {"large": "https://img.example/1.jpg"},
                    },
                    {
                        "id": "36722426",
                        "title": "恋爱兄妹2",
                        "card_subtitle": "2026 / 韩国 / 真人秀",
                        "rating": {"value": 8.1},
                    },
                ],
            },
        )

    client = DoubanClient(_settings(tmp_path), transport=httpx.MockTransport(handler))
    rows = await client.hot_variety()
    assert len(rows) == 2
    assert rows[0]["media_type"] == "tv"
    assert rows[0]["content_kind"] == "variety"
    assert rows[0]["title"] == "现在就出发 第四季"
    assert rows[0]["year"] == 2026
    assert rows[1]["rank"] == 2


@pytest.mark.asyncio
async def test_resolve_multi_season_variety_strips_suffix_and_relaxes_year(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query") or ""
        if query == "现在就出发":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 231001,
                            "name": "现在就出发",
                            "original_name": "现在就出发",
                            "first_air_date": "2023-07-29",
                            "popularity": 95.0,
                        }
                    ]
                },
            )
        if query == "恋爱兄妹":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 247002,
                            "name": "恋爱兄妹",
                            "original_name": "연애남매",
                            "first_air_date": "2024-03-01",
                            "popularity": 80.0,
                        }
                    ]
                },
            )
        if query == "奔跑吧":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 65003,
                            "name": "奔跑吧",
                            "original_name": "奔跑吧",
                            "first_air_date": "2014-10-10",
                            "popularity": 88.0,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"results": []})

    tmdb = TMDBClient(_settings(tmp_path), transport=httpx.MockTransport(handler))
    r1 = await _resolve_douban_row(
        tmdb,
        {"media_type": "tv", "title": "现在就出发 第四季", "year": 2026, "rank": 2},
        allow_earlier_year=True,
    )
    r2 = await _resolve_douban_row(
        tmdb,
        {"media_type": "tv", "title": "恋爱兄妹2", "year": 2026, "rank": 8},
        allow_earlier_year=True,
    )
    r3 = await _resolve_douban_row(
        tmdb,
        {"media_type": "tv", "title": "奔跑吧·大湾区篇", "year": 2026, "rank": 10},
        allow_earlier_year=True,
    )
    assert r1 and r1["tmdb_id"] == "231001"
    assert r2 and r2["tmdb_id"] == "247002"
    assert r3 and r3["tmdb_id"] == "65003"


@pytest.mark.asyncio
async def test_variety_generation_publishes_to_variety_root_and_hot_mirror(
    session, tmp_path: Path
):
    settings = _settings(tmp_path)
    item = MediaItem(
        id="mi_var_1",
        media_type=MediaType.tv,
        title="现在就出发",
        year=2023,
        tmdb_id="231001",
        status=ItemStatus.active,
        extra_meta=json.dumps(
            {
                "metadata_hydrated": True,
                "content_kind": "variety",
                "region": "中国",
            },
            ensure_ascii=False,
        ),
    )
    ep = MediaEpisode(
        id="me_var_1",
        media_item_id=item.id,
        season_number=1,
        episode_number=1,
        title="第1期",
    )
    mf = MediaFile(
        id="mf_var_1",
        media_item_id=item.id,
        episode_id=ep.id,
        filename="现在就出发.第01期.4K.mkv",
        status=ItemStatus.active,
    )
    src = MediaSource(
        id="ms_var_1",
        media_file_id=mf.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/variety001",
        share_file_id="fid_var_1",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="qmt_var_1",
        source=DOUBAN_VARIETY_COLLECTION,
        source_rank=2,
        collection_ranks=json.dumps({DOUBAN_VARIETY_COLLECTION: 2}),
        media_type=MediaType.tv,
        title="现在就出发",
        year=2023,
        tmdb_id="231001",
        status=CatalogTargetStatus.matched,
        matched_media_item_id=item.id,
    )
    session.add_all([item, ep, mf, src, target])
    await session.commit()

    assert is_variety(item)
    await CatalogGenerator(session, settings).generate_all(fetch_episode_metadata=False)

    strm_root = tmp_path / "library" / "STRM"
    assert list((strm_root / "综艺" / "中国").rglob("*.strm"))
    assert list((strm_root / DOUBAN_HOT_VARIETY_ROOT).rglob("*.strm"))
    assert not list((strm_root / "电视剧").rglob("*.strm"))
    assert not list((strm_root / DOUBAN_HOT_TV_ROOT).rglob("*.strm"))


@pytest.mark.asyncio
async def test_emby_sync_variety_library_paths_creates_missing_libraries(tmp_path: Path):
    created: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(200, json=[])
        if request.url.path == "/Library/VirtualFolders" and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {"Name": "电影", "Locations": ["/media/STRM/电影"]},
                    {"Name": "电视剧", "Locations": ["/media/STRM/电视剧"]},
                ],
            )
        if request.url.path == "/Library/VirtualFolders" and request.method == "POST":
            created.append(
                (
                    request.url.params.get("name") or "",
                    request.url.params.get("collectionType") or "",
                    request.url.params.get("paths") or "",
                )
            )
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    result = await EmbyClient(
        _settings(tmp_path), transport=httpx.MockTransport(handler)
    ).sync_variety_library_paths()

    assert result["ok"] is True
    assert result["created"] == ["综艺", "豆瓣热门综艺"]
    assert created == [
        ("综艺", "tvshows", "/media/STRM/综艺"),
        ("豆瓣热门综艺", "tvshows", "/media/STRM/豆瓣热门综艺"),
    ]


@pytest.mark.asyncio
async def test_top250_stays_in_primary_library_without_legacy_mirror(
    session, tmp_path: Path
):
    import xml.etree.ElementTree as ET

    settings = _settings(tmp_path)
    item = MediaItem(
        id="mi_top_1",
        media_type=MediaType.movie,
        title="肖申克的救赎",
        year=1994,
        tmdb_id="278",
        status=ItemStatus.active,
        extra_meta=json.dumps(
            {"metadata_hydrated": True, "origin_country": ["US"]},
            ensure_ascii=False,
        ),
    )
    mf = MediaFile(
        id="mf_top_1",
        media_item_id=item.id,
        filename="The.Shawshank.Redemption.1994.2160p.REMUX.mkv",
        status=ItemStatus.active,
    )
    src = MediaSource(
        id="ms_top_1",
        media_file_id=mf.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/top001",
        share_file_id="fid_top_1",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="qmt_top_1",
        source="douban_top250",
        source_rank=1,
        collection_ranks=json.dumps({"douban_top250": 1}),
        media_type=MediaType.movie,
        title="肖申克的救赎",
        year=1994,
        tmdb_id="278",
        status=CatalogTargetStatus.matched,
        matched_media_item_id=item.id,
    )
    session.add_all([item, mf, src, target])
    await session.commit()

    # Pre-seed a legacy Top250 mirror entry to verify it is cleaned up automatically.
    legacy_folder = tmp_path / "library" / "STRM" / "豆瓣电影Top250" / "001. 肖申克的救赎 (1994)"
    legacy_folder.mkdir(parents=True, exist_ok=True)
    (legacy_folder / "movie.nfo").write_text(
        "<movie><title>Top 1. 肖申克的救赎</title><uniqueid type=\"streamweave\">mi_top_1</uniqueid></movie>",
        encoding="utf-8",
    )

    await CatalogGenerator(session, settings).generate_all(fetch_episode_metadata=False)

    top_dir = tmp_path / "library" / "STRM" / "豆瓣电影Top250"
    assert not top_dir.exists()

    # Regular library keeps clean title without Top prefix (Emby BoxSet + proxy handles ranking).
    reg_nfo = next((tmp_path / "library" / "STRM" / "电影").rglob("movie.nfo"))
    reg_root = ET.parse(reg_nfo).getroot()
    assert reg_root.findtext("title") == "肖申克的救赎"

