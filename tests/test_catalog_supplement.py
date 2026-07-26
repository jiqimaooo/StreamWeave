from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from adapters.quark.direct import DirectQuarkAdapter
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaItem,
    MediaType,
    SearchIndexEntry,
)
from internal.discovery.supplement import IndependentSearchClient, supplement_catalog
from internal.discovery.tmdb import TMDBClient
from internal.discovery.xiaoya_catalog import parse_xiaoya_target, sync_xiaoya_targets


def test_xiaoya_parser_discards_playback_url_and_requires_real_tmdb_id():
    target = parse_xiaoya_target(
        "115/电影/测试电影 (2021)/{tmdb-1234}/测试.strm#https://example.invalid/alipan"
    )
    assert target is not None
    assert target.media_type == MediaType.movie
    assert target.title == "测试电影"
    assert target.year == 2021
    assert target.tmdb_id == "1234"
    assert parse_xiaoya_target("115/电影/无标识/电影.strm#https://example.invalid") is None


@pytest.mark.asyncio
async def test_target_sync_deduplicates_episode_lines(session, tmp_path):
    catalog = tmp_path / "strm.txt"
    catalog.write_text(
        "115/电视剧/测试剧 (2020)/{tmdb-88}/Season 1/S01E01.strm#https://a\n"
        "115/电视剧/测试剧 (2020)/{tmdb-88}/Season 1/S01E02.strm#https://b\n",
        encoding="utf-8",
    )
    result = await sync_xiaoya_targets(session, catalog)
    assert result.parsed == 1
    assert result.created == 1


@pytest.mark.asyncio
async def test_target_sync_does_not_match_unverified_existing_item(session, tmp_path):
    session.add(
        MediaItem(
            id="unverified-existing",
            media_type=MediaType.movie,
            title="空记录",
            year=2020,
            tmdb_id="99",
        )
    )
    await session.flush()
    catalog = tmp_path / "strm.txt"
    catalog.write_text(
        "115/电影/空记录 (2020)/{tmdb-99}/空记录.strm#https://ignored\n",
        encoding="utf-8",
    )
    await sync_xiaoya_targets(session, catalog)
    target = (await session.execute(select(CatalogTarget))).scalar_one()
    assert target.status == CatalogTargetStatus.pending
    assert target.matched_media_item_id is None


@pytest.mark.asyncio
async def test_only_verified_quark_result_creates_media(session):
    import json
    from pathlib import Path

    channel_path = Path(get_settings().media_library_path).parent / "channels.json"
    channel_path.write_text(json.dumps([{"name": "test", "channel_id": "test_channel"}]))
    settings = get_settings().model_copy(
        update={
            "search_channel_seed_path": channel_path,
            "quark_cookie": "cookie",
            "tmdb_api_key": "tmdb",
        }
    )
    session.add(
        CatalogTarget(
            id="target-1",
            source="xiaoya",
            media_type=MediaType.tv,
            title="测试剧",
            year=2020,
            tmdb_id="88",
            status=CatalogTargetStatus.pending,
        )
    )
    await session.flush()

    def search_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='''<div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text">测试剧 2020 4K 失效候选 https://pan.quark.cn/s/bad</div></div>
            <div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text">测试剧 2020 4K 可用候选 https://pan.quark.cn/s/abc</div></div>''',
        )

    def quark_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            if b'"pwd_id":"bad"' in request.content:
                return httpx.Response(200, json={"code": 404, "message": "expired"})
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st"}})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"list": [{"fid": "v1", "file_name": "S01E01.2160p.mkv", "size": 100_000_000}]},
                "metadata": {"_total": 1},
            },
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 88,
                "name": "测试剧",
                "status": "Ended",
                "number_of_episodes": 1,
                "origin_country": ["CN"],
            },
        )

    result = await supplement_catalog(
        session,
        settings,
        IndependentSearchClient(settings, httpx.MockTransport(search_handler)),
        DirectQuarkAdapter(settings, transport=httpx.MockTransport(quark_handler)),
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        limit=1,
    )
    assert result.matched == 1
    item = (await session.execute(select(MediaItem))).scalar_one()
    assert item.tmdb_id == "88"
    assert item.title == "测试剧"
    indexed = (await session.execute(select(SearchIndexEntry))).scalars().all()
    assert {row.share_url for row in indexed} == {
        "https://pan.quark.cn/s/bad",
        "https://pan.quark.cn/s/abc",
    }
