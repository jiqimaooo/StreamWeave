from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.importer import DemoCatalogImporter
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    SearchIndexEntry,
    SearchSourceChannel,
    SearchSourceConfig,
    SourceStatus,
)
from internal.discovery.search_index import (
    SearchCandidate,
    invalidate_excluded_index_entries,
    search_local_candidates,
    store_candidates,
)
from internal.discovery.supplement import (
    IndependentSearchClient,
    prefetch_search_index,
    supplement_catalog,
)
from internal.discovery.tmdb import TMDBClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.transfer.service import TransferService


@pytest.mark.asyncio
async def test_local_inverted_index_finds_chinese_title(session):
    candidate = SearchCandidate(
        title="狂飙 2023 4K HDR 完整版",
        share_url="https://pan.quark.cn/s/indexed1",
        source_channel="example",
        message_id=123,
    )
    assert await store_candidates(session, [candidate]) == 1
    rows = await search_local_candidates(session, "狂飙", 2023)
    assert [row.share_url for row in rows] == [candidate.share_url]


@pytest.mark.asyncio
async def test_public_page_prefetch_populates_local_index(session):
    settings = get_settings().model_copy(
        update={
            "search_index_prefetch_pages_per_channel": 1,
            "search_index_prefetch_concurrency": 1,
        }
    )
    session.add(SearchSourceConfig(id="default", provider="pansou"))
    source = SearchSourceChannel(
        provider="pansou", channel_id="test_channel", name="测试"
    )
    session.add(source)
    await session.flush()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='''<div class="tgme_widget_message_wrap"><div data-post="test_channel/321"><div class="tgme_widget_message_text">流浪地球2 2023 4K https://pan.quark.cn/s/prefetched</div></div></div>''',
        )

    seen, inserted = await prefetch_search_index(
        session,
        settings,
        IndependentSearchClient(
            settings,
            httpx.MockTransport(handler),
            channels=[{"name": "测试", "channel_id": "test_channel"}],
        ),
    )
    assert (seen, inserted) == (1, 1)
    rows = await search_local_candidates(session, "流浪地球2", 2023)
    assert [row.share_url for row in rows] == [
        "https://pan.quark.cn/s/prefetched"
    ]
    await session.refresh(source)
    assert source.fetch_count == 1
    assert source.success_count == 1
    assert source.quark_links_found == 1
    assert source.last_message_id == 321


@pytest.mark.asyncio
async def test_excluded_index_entry_is_not_resurrected(session):
    excluded = SearchCandidate(
        title="海上钢琴师 书评",
        share_url="https://pan.quark.cn/s/book-review",
    )
    assert await store_candidates(session, [excluded]) == 0

    # A stale row from an older deployment is invalidated and remains so even
    # when the same URL is seen again with a neutral title.
    from internal.db.models import SearchIndexTerm
    from internal.discovery.search_index import index_terms

    row = SearchIndexEntry(
        id="stale-book-review",
        share_url=excluded.share_url,
        raw_title=excluded.title,
        normalized_text="海上钢琴师书评",
        status="available",
    )
    row.terms = [SearchIndexTerm(term=term) for term in index_terms(excluded.title)]
    session.add(row)
    await session.flush()
    assert await search_local_candidates(session, "海上钢琴师", 1998) == []
    await store_candidates(
        session,
        [
            SearchCandidate(
                title="海上钢琴师 1998 4K",
                share_url=excluded.share_url,
            )
        ],
    )
    await session.refresh(row)
    assert row.status == "invalid"
    assert await search_local_candidates(session, "海上钢琴师", 1998) == []


@pytest.mark.asyncio
async def test_adaptation_prose_survives_index_insert_and_local_cleanup(session):
    candidate = SearchCandidate(
        title="挽救计划 2026 4K\n影片改编自安迪·威尔的同名畅销科幻小说。",
        share_url="https://pan.quark.cn/s/adaptation-feature",
    )
    assert await store_candidates(session, [candidate]) == 1
    assert [row.share_url for row in await search_local_candidates(session, "挽救计划", 2026)] == [candidate.share_url]
    assert await invalidate_excluded_index_entries(session) == 0
    row = (await session.execute(select(SearchIndexEntry).where(SearchIndexEntry.share_url == candidate.share_url))).scalar_one()
    assert row.status == "available"
    row.status = "invalid"
    row.last_error = "候选上下文包含非正片内容关键词"
    await session.flush()
    await store_candidates(session, [candidate])
    assert row.status == "invalid"  # Existing rejects require explicit verified repair.
    assert await search_local_candidates(session, "挽救计划", 2026) == []


@pytest.mark.asyncio
async def test_exclusion_cleanup_advances_past_allowed_adaptation_page(session):
    for index in range(501):
        session.add(SearchIndexEntry(
            id=f"adaptation-{index:04}", share_url=f"https://pan.quark.cn/s/adaptation{index}",
            raw_title="挽救计划 2026\n影片改编自安迪·威尔的小说。",
            normalized_text="挽救计划2026影片改编自安迪威尔的小说", status="available",
        ))
    rejected = SearchIndexEntry(
        id="z-companion", share_url="https://pan.quark.cn/s/companion",
        raw_title="挽救计划 小说电子书", normalized_text="挽救计划小说电子书", status="available",
    )
    unrelated = SearchIndexEntry(
        id="z-unrelated", share_url="https://pan.quark.cn/s/unrelated",
        raw_title="其他电影 解说", normalized_text="其他电影解说", status="available",
    )
    session.add_all([rejected, unrelated])
    await session.flush()
    assert await invalidate_excluded_index_entries(session, title="挽救计划") == 1
    assert rejected.status == "invalid" and unrelated.status == "available"
    assert await invalidate_excluded_index_entries(session) == 1


@pytest.mark.asyncio
async def test_remote_search_deduplicates_same_url_across_channels():
    settings = get_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        channel = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            text=(
                '<div class="tgme_widget_message_wrap">'
                f'<div data-post="{channel}/100">'
                '<div class="tgme_widget_message_text">'
                '海上钢琴师 1998 '
                'https://pan.quark.cn/s/sameResult'
                '</div></div></div>'
            ),
        )

    client = IndependentSearchClient(
        settings,
        httpx.MockTransport(handler),
        channels=[
            {"name": "一", "channel_id": "one"},
            {"name": "二", "channel_id": "two"},
        ],
    )
    rows = await client.search_remote("海上钢琴师", 1998)
    assert [row.share_url for row in rows] == [
        "https://pan.quark.cn/s/sameResult"
    ]


@pytest.mark.asyncio
async def test_remote_search_allows_adaptation_prose_but_rejects_commentary():
    def handler(request):
        return httpx.Response(200, text="""
        <div class="tgme_widget_message_wrap"><div data-post="one/101">
          <div class="tgme_widget_message_text">挽救计划 2026 4K<br>
          影片改编自安迪·威尔的同名畅销科幻小说。<br>
          https://pan.quark.cn/s/adaptationFeature</div></div></div>
        <div class="tgme_widget_message_wrap"><div data-post="one/102">
          <div class="tgme_widget_message_text">挽救计划 2026 解说<br>
          影片改编自安迪·威尔的同名畅销科幻小说。<br>
          https://pan.quark.cn/s/adaptationReview</div></div></div>
        """)
    client = IndependentSearchClient(
        get_settings(), httpx.MockTransport(handler),
        channels=[{"name": "one", "channel_id": "one"}],
    )
    rows = await client.search_remote("挽救计划", 2026)
    assert [row.share_url for row in rows] == ["https://pan.quark.cn/s/adaptationFeature"]


def test_roundup_post_assigns_each_share_its_nearest_resource_title():
    client = IndependentSearchClient(get_settings())
    html = """
    <div class="tgme_widget_message_wrap">
      <div data-post="test_channel/322">
        <div class="tgme_widget_message_text">
          金特务：本色回归 更新10集<br>
          夸克：https://pan.quark.cn/s/agentkim<br><br>
          京城奇探 更新36集<br>
          夸克：https://pan.quark.cn/s/citydetective
        </div>
      </div>
    </div>
    """

    rows, _, _, _ = client._page_candidates(html, "test_channel")

    assert [(row.share_url, row.title.splitlines()[0]) for row in rows] == [
        ("https://pan.quark.cn/s/agentkim", "金特务：本色回归 更新10集"),
        ("https://pan.quark.cn/s/citydetective", "京城奇探 更新36集"),
    ]


@pytest.mark.asyncio
async def test_confirmed_expired_source_is_invalidated_and_requeued(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    source = (
        await session.execute(
            select(MediaSource)
            .options(
                selectinload(MediaSource.media_file).selectinload(MediaFile.media_item)
            )
            .where(MediaSource.media_file_id == "mf_test_001")
        )
    ).scalar_one()
    source.share_id = "INVALID_EXPIRED"
    source.status = SourceStatus.available
    target = CatalogTarget(
        id="repair-target",
        source="manual",
        media_type=source.media_file.media_item.media_type,
        title=source.media_file.media_item.title,
        year=source.media_file.media_item.year,
        tmdb_id=source.media_file.media_item.tmdb_id,
        status=CatalogTargetStatus.matched,
        matched_media_item_id=source.media_file.media_item.id,
    )
    session.add(target)
    await session.flush()

    copy, job, error = await TransferService(session, settings=settings).ensure_transferred(
        "mf_test_001"
    )
    assert copy is None
    assert job is not None
    assert error
    assert source.status == SourceStatus.invalid
    assert target.status == CatalogTargetStatus.pending
    assert target.next_search_at is not None


@pytest.mark.asyncio
async def test_hybrid_search_uses_local_candidate_and_keeps_strm_path(session):
    settings = get_settings().model_copy(
        update={
            "quark_cookie": "cookie",
            "tmdb_api_key": "tmdb",
            "search_index_local_candidate_limit": 8,
        }
    )
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    item = (
        await session.execute(
            select(MediaItem)
            .options(selectinload(MediaItem.files).selectinload(MediaFile.sources))
            .where(MediaItem.id == "mi_demo_tv_001")
        )
    ).scalar_one()
    await session.commit()
    before = await CatalogGenerator(session, settings).generate_all()
    original_path = next(
        path.relative_to(Path(settings.media_library_path))
        for path in Path(settings.media_library_path).rglob("*.strm")
        if "Demo Example Show" in str(path) and "S01E01" in path.name
    )
    for media_file in item.files:
        for source in media_file.sources:
            source.status = SourceStatus.invalid
    target = CatalogTarget(
        id="hybrid-repair-target",
        source="repair",
        media_type=item.media_type,
        title=item.title,
        year=item.year,
        tmdb_id=item.tmdb_id,
        status=CatalogTargetStatus.pending,
        matched_media_item_id=item.id,
    )
    session.add(target)
    await store_candidates(
        session,
        [
            SearchCandidate(
                title=f"{item.title} {item.year} 2160P",
                share_url="https://pan.quark.cn/s/localrepair",
                source_channel="local",
                message_id=456,
            )
        ],
    )

    class LocalOnlyClient(IndependentSearchClient):
        async def search_remote(self, title, year):
            raise AssertionError("live search must not run when local candidate verifies")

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
                            "fid": "replacement-e01",
                            "file_name": "Demo.Example.Show.S01E01.2160p.REMUX.mkv",
                            "size": 1_000_000_000,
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
                "id": item.tmdb_id,
                "name": item.title,
                "status": "Ended",
                "number_of_episodes": 1,
            },
        )

    result = await supplement_catalog(
        session,
        settings,
        LocalOnlyClient(settings),
        DirectQuarkAdapter(settings, transport=httpx.MockTransport(quark_handler)),
        TMDBClient(settings, httpx.MockTransport(tmdb_handler)),
        limit=1,
    )
    assert result.matched == 1
    await session.commit()
    await CatalogGenerator(session, settings).generate_all()
    after_paths = {
        path.relative_to(Path(settings.media_library_path))
        for path in Path(settings.media_library_path).rglob("*.strm")
    }
    assert original_path in after_paths
    indexed = (
        await session.execute(
            select(SearchIndexEntry).where(
                SearchIndexEntry.share_url == "https://pan.quark.cn/s/localrepair"
            )
        )
    ).scalar_one()
    assert indexed.last_verified_at is not None
    assert before.strm_files > 0
