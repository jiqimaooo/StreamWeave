from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlalchemy import select

from adapters.quark.direct import DirectQuarkAdapter
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SearchIndexEntry,
    SourceStatus,
    TaskState,
)
from internal.discovery.search_index import SearchCandidate, store_candidates
from internal.discovery.supplement import (
    IndependentSearchClient,
    _search_and_verify_target,
    supplement_catalog,
)
from internal.discovery.tmdb import TMDBClient


@pytest.mark.asyncio
async def test_verified_movie_candidates_prefer_quality_then_file_size():
    class SearchClient:
        async def search_remote(self, title, year):
            return [
                SearchCandidate(
                    title="指环王1：护戒使者 2001",
                    share_url="https://pan.quark.cn/s/small",
                ),
                SearchCandidate(
                    title="指环王1：护戒使者 2001",
                    share_url="https://pan.quark.cn/s/large",
                ),
            ]

    class Quark:
        video_quality_score = staticmethod(DirectQuarkAdapter.video_quality_score)

        async def list_share_video_files(self, source):
            if source.share_url.endswith("small"):
                return [
                    {
                        "fid": "small-file",
                        "parent_id": "0",
                        "file_name": "The.Lord.of.the.Rings.2001.1080p.mkv",
                        "relative_path": "The.Lord.of.the.Rings.2001.1080p.mkv",
                        "size": 3_000_000_000,
                    }
                ]
            return [
                {
                    "fid": "large-file",
                    "parent_id": "0",
                    "file_name": "The.Lord.of.the.Rings.2001.2160p.REMUX.mkv",
                    "relative_path": "The.Lord.of.the.Rings.2001.2160p.REMUX.mkv",
                    "size": 100_000_000_000,
                }
            ]

    class Tmdb:
        configured = True

        @staticmethod
        def _movie_is_available(release_date, *, today):
            return True

        async def details(self, media_type, tmdb_id):
            return {
                "id": tmdb_id,
                "title": "指环王1：护戒使者",
                "original_title": "The Lord of the Rings: The Fellowship of the Ring",
                "release_date": "2001-12-19",
            }

    target = CatalogTarget(
        id="quality-target",
        source="manual",
        media_type=MediaType.movie,
        title="指环王1：护戒使者",
        year=2001,
        tmdb_id="120",
        status=CatalogTargetStatus.pending,
    )
    outcome = await _search_and_verify_target(
        target,
        SearchClient(),
        Quark(),
        Tmdb(),
        asyncio.Semaphore(1),
        asyncio.Semaphore(2),
        8,
        [],
    )

    assert outcome.verified is not None
    assert outcome.verified[0].share_url.endswith("/large")


@pytest.mark.asyncio
async def test_target_miss_searches_remote_and_caches_with_prefetch_disabled(session):
    settings = get_settings().model_copy(
        update={
            "quark_cookie": "cookie",
            "tmdb_api_key": "tmdb",
            "search_index_prefetch_enabled": False,
        }
    )
    session.add(
        TaskState(
            key="search_index_prefetch",
            label="搜索索引预抓取",
            paused=True,
        )
    )
    session.add(
        CatalogTarget(
            id="target-1",
            source="manual",
            media_type=MediaType.tv,
            title="测试剧",
            year=2020,
            tmdb_id="88",
            status=CatalogTargetStatus.pending,
        )
    )
    await session.flush()
    remote_queries: list[str | None] = []

    def search_handler(request: httpx.Request) -> httpx.Response:
        remote_queries.append(request.url.params.get("q"))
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
        IndependentSearchClient(
            settings,
            httpx.MockTransport(search_handler),
            channels=[{"name": "test", "channel_id": "test_channel"}],
        ),
        DirectQuarkAdapter(settings, transport=httpx.MockTransport(quark_handler)),
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        limit=1,
    )
    assert result.matched == 1
    assert remote_queries == ["测试剧"]
    assert (await session.get(TaskState, "search_index_prefetch")).paused
    item = (await session.execute(select(MediaItem))).scalar_one()
    assert item.tmdb_id == "88"
    assert item.title == "测试剧"
    indexed = (await session.execute(select(SearchIndexEntry))).scalars().all()
    assert {row.share_url for row in indexed} == {
        "https://pan.quark.cn/s/bad",
        "https://pan.quark.cn/s/abc",
    }


@pytest.mark.asyncio
async def test_movie_candidate_description_mention_cannot_steal_resource(session, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(IndependentSearchClient, "search_remote", AsyncMock(return_value=[]))
    settings = get_settings().model_copy(
        update={"quark_cookie": "cookie", "tmdb_api_key": "tmdb"}
    )
    target = CatalogTarget(
        id="group-movie-target",
        source="douban_hot",
        media_type=MediaType.movie,
        title="群体",
        year=2026,
        tmdb_id="1375646",
        status=CatalogTargetStatus.pending,
    )
    session.add(target)
    await session.flush()
    await store_candidates(
        session,
        [
            SearchCandidate(
                title=(
                    "名称：夫妻的博弈 (2026) 更至25集完结 [4K][港剧]\n"
                    "描述：在职场中与公司内男性群体展开博弈的故事。"
                ),
                share_url="https://pan.quark.cn/s/wrong-group",
                source_channel="test",
                message_id=1,
            ),
            SearchCandidate(
                title="名称：群体 군체 (2026) 【1080p】【韩语中字】【韩影】",
                share_url="https://pan.quark.cn/s/right-group",
                source_channel="test",
                message_id=2,
            ),
        ],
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
                            "fid": "group-movie-file",
                            "file_name": "group.2026.1080p.mkv",
                            "size": 100_000_000,
                        }
                    ]
                },
                "metadata": {"_total": 1},
            },
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 1375646,
                "title": "群体",
                "original_title": "군체",
                "release_date": "2026-01-01",
            },
        )

    result = await supplement_catalog(
        session,
        settings,
        IndependentSearchClient(settings),
        DirectQuarkAdapter(settings, transport=httpx.MockTransport(quark_handler)),
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        limit=1,
    )

    sources = list((await session.execute(select(MediaSource))).scalars())
    assert result.matched == 1
    assert [source.share_url for source in sources] == [
        "https://pan.quark.cn/s/right-group"
    ]


@pytest.mark.asyncio
async def test_complete_candidate_is_added_when_item_already_has_partial_share(session):
    settings = get_settings().model_copy(
        update={"quark_cookie": "cookie", "tmdb_api_key": "tmdb"}
    )
    item = MediaItem(
        id="partial-item",
        media_type=MediaType.tv,
        title="待补齐剧集",
        year=2025,
        tmdb_id="99",
        status=ItemStatus.active,
    )
    old_file = MediaFile(
        id="partial-file",
        media_item_id=item.id,
        filename="S01E02.mkv",
        status=ItemStatus.active,
    )
    old_source = MediaSource(
        id="partial-source",
        media_file_id=old_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/old",
        share_file_id="old-fid",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="partial-target",
        source="douban_hot",
        media_type=MediaType.tv,
        title=item.title,
        year=item.year,
        tmdb_id="99",
        status=CatalogTargetStatus.pending,
        matched_media_item_id=item.id,
    )
    session.add_all([item, old_file, old_source, target])
    await session.flush()

    def search_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='<div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text">待补齐剧集 2025 https://pan.quark.cn/s/complete</div></div>',
        )

    def quark_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st"}})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"list": [
                    {"fid": "new-1", "file_name": "S01E01.mkv", "size": 100_000_000},
                    {"fid": "new-2", "file_name": "S01E02.mkv", "size": 100_000_000},
                ]},
                "metadata": {"_total": 2},
            },
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 99,
                "name": "待补齐剧集",
                "status": "Ended",
                "number_of_episodes": 2,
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

    complete_sources = list(
        (
            await session.execute(
                select(MediaSource).where(
                    MediaSource.share_url == "https://pan.quark.cn/s/complete"
                )
            )
        ).scalars()
    )
    assert result.matched == 1
    assert target.status == CatalogTargetStatus.matched
    assert len(complete_sources) == 2


@pytest.mark.asyncio
async def test_candidate_exceeding_tmdb_episode_limit_is_rejected(session):
    settings = get_settings().model_copy(
        update={"quark_cookie": "cookie", "tmdb_api_key": "tmdb"}
    )
    existing_item = MediaItem(
        id="overcomplete-existing-item",
        media_type=MediaType.tv,
        title="十集剧",
        year=2026,
        tmdb_id="1010",
        status=ItemStatus.active,
    )
    target = CatalogTarget(
        id="overcomplete-target",
        source="repair",
        media_type=MediaType.tv,
        title="十集剧",
        year=2026,
        tmdb_id="1010",
        status=CatalogTargetStatus.pending,
        matched_media_item_id=existing_item.id,
    )
    session.add_all([existing_item, target])
    await session.flush()

    def search_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                '<div class="tgme_widget_message_wrap">'
                '<div class="tgme_widget_message_text">'
                '十集剧 2026 https://pan.quark.cn/s/toomany'
                "</div></div>"
            ),
        )

    def quark_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(
                200, json={"code": 0, "data": {"stoken": "st"}}
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "list": [
                        {
                            "fid": f"episode-{episode}",
                            "file_name": f"S01E{episode:02d}.mkv",
                            "size": 100_000_000,
                        }
                        for episode in range(1, 31)
                    ]
                },
                "metadata": {"_total": 30},
            },
        )

    def tmdb_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 1010,
                "name": "十集剧",
                "status": "Ended",
                "number_of_episodes": 10,
                "seasons": [{"season_number": 1, "episode_count": 10}],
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
        DirectQuarkAdapter(
            settings, transport=httpx.MockTransport(quark_handler)
        ),
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        limit=1,
    )

    assert result.matched == 0
    assert result.not_found == 1
    assert target.status == CatalogTargetStatus.not_found
    assert result.media_item_ids == {existing_item.id}
    assert list((await session.execute(select(MediaItem))).scalars()) == [existing_item]


@pytest.mark.asyncio
async def test_original_name_fallback_obeys_title_gate_and_does_not_poison_share():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from internal.discovery.supplement import _search_and_verify_target
    target = CatalogTarget(media_type=MediaType.tv, title="目标剧集", tmdb_id="99", year=2025)
    wrong = SearchCandidate(title="另一部剧集 2025", share_url="https://pan.quark.cn/s/other-show")
    search = SimpleNamespace(search_remote=AsyncMock(side_effect=[[], [wrong]]))
    quark = SimpleNamespace(list_share_video_files=AsyncMock())
    tmdb = SimpleNamespace(configured=True, details=AsyncMock(return_value={
        "name": "目标剧集", "original_name": "Original Show", "seasons": [],
    }))
    result = await _search_and_verify_target(target, search, quark, tmdb,
                                             asyncio.Semaphore(1), asyncio.Semaphore(1), 3, [])
    assert result.verified is None
    assert result.invalid_urls == set()
    assert result.discovered == []
    quark.list_share_video_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_share_validation_failure_is_not_reported_as_not_found():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from internal.discovery.supplement import _search_and_verify_target
    target = CatalogTarget(media_type=MediaType.tv, title="目标剧集", tmdb_id="99", year=2025)
    candidate = SearchCandidate(title="目标剧集 2025", share_url="https://pan.quark.cn/s/target-show")
    search = SimpleNamespace(search_remote=AsyncMock(return_value=[candidate]))
    quark = SimpleNamespace(list_share_video_files=AsyncMock(side_effect=TimeoutError("Quark timed out")))
    tmdb = SimpleNamespace(configured=True, details=AsyncMock(return_value={"name": "目标剧集", "seasons": []}))
    result = await _search_and_verify_target(target, search, quark, tmdb,
                                             asyncio.Semaphore(1), asyncio.Semaphore(1), 3, [])
    assert result.verified is None and result.error is not None
    assert "Quark timed out" in str(result.error)
    assert result.invalid_urls == set()


@pytest.mark.asyncio
async def test_manually_rejected_share_is_not_revalidated_for_same_title():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from internal.discovery.supplement import _search_and_verify_target
    target = CatalogTarget(media_type=MediaType.tv, title="目标剧集", tmdb_id="99", year=2025)
    candidate = SearchCandidate(title="目标剧集 2025", share_url="https://pan.quark.cn/s/rejected")
    search = SimpleNamespace(search_remote=AsyncMock(return_value=[candidate]))
    quark = SimpleNamespace(list_share_video_files=AsyncMock())
    tmdb = SimpleNamespace(configured=True, details=AsyncMock(return_value={"name": "目标剧集", "seasons": []}))
    result = await _search_and_verify_target(target, search, quark, tmdb,
        asyncio.Semaphore(1), asyncio.Semaphore(1), 3, [], {candidate.share_url})
    assert result.verified is None and result.error is None
    assert result.invalid_urls == set()
    quark.list_share_video_files.assert_not_awaited()
