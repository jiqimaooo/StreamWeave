from __future__ import annotations

import json
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from internal.catalog.dedup import deduplicate_media_item_files
from internal.catalog.quark_expand import (
    detect_variety_split_seasons,
    episode_numbers,
    expand_quark_shares,
    is_variety_bonus_video,
    materialize_verified_share,
)
from internal.db.models import (
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)


class ListingAdapter:
    @staticmethod
    def video_quality_score(item):
        return 0, 0, int(item.get("size") or 0)

    async def list_share_video_files(self, source):
        assert source.share_url == "https://pan.quark.cn/s/owned-share"
        return [
            {
                "fid": "episode-1",
                "parent_id": "season-1",
                "file_name": "Own.Show.S01E01.mkv",
                "relative_path": "Season 1/Own.Show.S01E01.mkv",
                "size": 101,
            },
            {
                "fid": "episode-2",
                "parent_id": "season-1",
                "file_name": "Own.Show.S01E02.mkv",
                "relative_path": "Season 1/Own.Show.S01E02.mkv",
                "size": 102,
            },
        ]


class MovieListingAdapter:
    @staticmethod
    def video_quality_score(item):
        return 0, 0, int(item.get("size") or 0)


def test_generic_episode_filename_uses_chinese_parent_season():
    assert episode_numbers(
        "全集/【第二季 (2026) 周更中】/01.mp4", 1
    ) == (2, 1)
    assert episode_numbers(
        "全集/【第一季 (2024)】/第2集.mp4", 2
    ) == (1, 2)


@pytest.mark.asyncio
async def test_materialize_keeps_same_episode_number_in_separate_seasons(session):
    item = MediaItem(
        id="season-aware-show",
        media_type=MediaType.tv,
        title="季数识别测试",
    )
    placeholder = MediaFile(
        id="season-aware-placeholder",
        media_item_id=item.id,
        filename="placeholder",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="season-aware-source",
        media_file_id=placeholder.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/season-aware",
        status=SourceStatus.available,
    )
    session.add_all([item, placeholder, source])
    await session.flush()

    videos = [
        {
            "fid": "s01e01",
            "parent_id": "season-1",
            "file_name": "A.Show.S01E01.mkv",
            "relative_path": "【第一季 (2024)】/A.Show.S01E01.mkv",
            "size": 200,
        },
        {
            "fid": "s02e01",
            "parent_id": "season-2",
            "file_name": "01.mp4",
            "relative_path": "【第二季 (2026)】/01.mp4",
            "size": 100,
        },
    ]

    await materialize_verified_share(
        session, MovieListingAdapter(), item, placeholder, source, videos
    )
    await session.flush()

    rows = (
        await session.execute(
            select(MediaFile)
            .where(MediaFile.media_item_id == item.id)
            .options(selectinload(MediaFile.episode))
        )
    ).scalars().all()
    keys = {
        (row.episode.season_number, row.episode.episode_number)
        for row in rows
        if row.episode is not None and row.status == ItemStatus.active
    }
    assert keys == {(1, 1), (2, 1)}


@pytest.mark.asyncio
async def test_two_share_urls_for_one_movie_stay_one_media_file(session):
    item = MediaItem(
        id="same-movie",
        media_type=MediaType.movie,
        title="海上钢琴师",
        year=1998,
        tmdb_id="10376",
    )
    first = MediaFile(
        id="same-movie-a",
        media_item_id=item.id,
        filename="The.Legend.of.1900.1080p.mkv",
        file_size=1_000,
        status=ItemStatus.active,
    )
    second = MediaFile(
        id="same-movie-b",
        media_item_id=item.id,
        filename="The.Legend.of.1900.4K.mkv",
        file_size=2_000,
        status=ItemStatus.active,
    )
    source_a = MediaSource(
        id="same-source-a",
        media_file_id=first.id,
        share_url="https://pan.quark.cn/s/same-movie-a",
        share_file_id="file-a",
        status=SourceStatus.available,
    )
    source_b = MediaSource(
        id="same-source-b",
        media_file_id=second.id,
        share_url="https://pan.quark.cn/s/same-movie-b",
        share_file_id="file-b",
        status=SourceStatus.available,
    )
    session.add_all([item, first, second, source_a, source_b])
    await session.flush()

    videos = [
        {
            "fid": "feature",
            "parent_id": "root",
            "file_name": "The.Legend.of.1900.1998.mkv",
            "relative_path": "The.Legend.of.1900.1998.mkv",
            "size": 1_000,
        }
    ]
    await materialize_verified_share(
        session, MovieListingAdapter(), item, first, source_a, videos
    )
    await materialize_verified_share(
        session, MovieListingAdapter(), item, second, source_b, videos
    )

    active_files = (
        await session.execute(
            select(MediaFile).where(
                MediaFile.media_item_id == item.id,
                MediaFile.status == ItemStatus.active,
            )
        )
    ).scalars().all()
    assert len(active_files) == 1
    sources = (
        await session.execute(
            select(MediaSource).where(MediaSource.media_file_id == active_files[0].id)
        )
    ).scalars().all()
    assert {row.share_url for row in sources} == {
        source_a.share_url,
        source_b.share_url,
    }


@pytest.mark.asyncio
async def test_expand_share_creates_file_level_sources(session):
    item = MediaItem(id="owned-show", media_type=MediaType.tv, title="Own Show", year=2026)
    placeholder = MediaFile(id="placeholder", media_item_id=item.id, filename="Own Show")
    source = MediaSource(
        id="owned-source",
        media_file_id=placeholder.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/owned-share",
    )
    session.add_all([item, placeholder, source])
    await session.flush()

    result = await expand_quark_shares(session, ListingAdapter(), limit=1)
    await session.flush()

    assert result.items_expanded == 1
    assert result.files_created == 2
    files = (await session.execute(select(MediaFile).order_by(MediaFile.filename))).scalars().all()
    assert [row.filename for row in files] == [
        "Own.Show.S01E01.mkv",
        "Own.Show.S01E02.mkv",
    ]
    sources = (await session.execute(select(MediaSource))).scalars().all()
    assert {row.share_file_id for row in sources} == {"episode-1", "episode-2"}
    assert {row.share_parent_id for row in sources} == {"season-1"}


@pytest.mark.asyncio
async def test_duplicate_movie_files_merge_sources_into_one_primary(session):
    item = MediaItem(
        id="duplicate-movie",
        media_type=MediaType.movie,
        title="海上钢琴师",
        year=1998,
        tmdb_id="3782",
    )
    first = MediaFile(
        id="duplicate-movie-a",
        media_item_id=item.id,
        filename="The.Legend.of.1900.1080p.mkv",
        logical_path="STRM/电影/其他/海上钢琴师 (1998)/movie.strm",
        file_size=1_000,
        status=ItemStatus.active,
    )
    second = MediaFile(
        id="duplicate-movie-b",
        media_item_id=item.id,
        filename="海上钢琴师.mkv",
        file_size=900,
        status=ItemStatus.active,
    )
    source_a = MediaSource(
        id="duplicate-source-a",
        media_file_id=first.id,
        share_url="https://pan.quark.cn/s/movie-a",
        share_file_id="file-a",
        status=SourceStatus.available,
    )
    source_b = MediaSource(
        id="duplicate-source-b",
        media_file_id=second.id,
        share_url="https://pan.quark.cn/s/movie-b",
        share_file_id="file-b",
        status=SourceStatus.available,
    )
    session.add_all([item, first, second, source_a, source_b])
    await session.flush()

    report = await deduplicate_media_item_files(session, item.id)

    assert len(report) == 1
    await session.refresh(second)
    await session.refresh(source_b)
    assert second.status == ItemStatus.invalid
    assert source_b.media_file_id == first.id
    active_files = (
        await session.execute(
            select(MediaFile).where(
                MediaFile.media_item_id == item.id,
                MediaFile.status == ItemStatus.active,
            )
        )
    ).scalars().all()
    assert [row.id for row in active_files] == [first.id]


class ShortDramaAdapter(ListingAdapter):
    async def list_share_video_files(self, source):
        return [
            {
                "fid": "a-1",
                "parent_id": "show-a",
                "file_name": "第1集.mp4",
                "relative_path": "今日更新/01.第一部短剧（2集）/第1集.mp4",
                "size": 101,
            },
            {
                "fid": "b-1",
                "parent_id": "show-b",
                "file_name": "1.mp4",
                "relative_path": "今日更新/02.第二部短剧（1集）/1.mp4",
                "size": 102,
            },
        ]


class OversizedShareAdapter(ListingAdapter):
    async def list_share_video_files(self, source):
        raise TimeoutError("oversized share")


@pytest.mark.asyncio
async def test_oversized_share_is_marked_invalid(session):
    item = MediaItem(id="oversized", media_type=MediaType.movie, title="聚合资源")
    media_file = MediaFile(id="oversized-file", media_item_id=item.id, filename="root")
    source = MediaSource(
        id="oversized-source",
        media_file_id=media_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/oversized",
    )
    session.add_all([item, media_file, source])
    await session.flush()

    result = await expand_quark_shares(session, OversizedShareAdapter(), limit=1)

    assert result.items_expanded == 0
    assert len(result.errors) == 1
    assert source.status == SourceStatus.invalid


@pytest.mark.asyncio
async def test_disabled_short_drama_share_stays_as_one_show(session):
    item = MediaItem(
        id="short-batch",
        media_type=MediaType.tv,
        title="今日短剧汇总",
        extra_meta=json.dumps({"content_kind": "short_drama"}),
    )
    media_file = MediaFile(id="short-placeholder", media_item_id=item.id, filename="batch")
    source = MediaSource(
        id="short-source",
        media_file_id=media_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/short-batch",
    )
    session.add_all([item, media_file, source])
    await session.flush()

    result = await expand_quark_shares(session, ShortDramaAdapter(), limit=1)
    await session.flush()

    assert result.items_expanded == 1
    shows = (await session.execute(select(MediaItem).order_by(MediaItem.title))).scalars().all()
    assert [show.title for show in shows] == ["今日短剧汇总"]
    files = (await session.execute(select(MediaFile))).scalars().all()
    assert {row.media_item_id for row in files} == {show.id for show in shows}


def test_variety_half_episode_numbering_and_bonus_filter():
    videos = [
        {"relative_path": "X现 在JCF 第4季/先导片上：沙滩.mkv", "file_name": "先导片上：沙滩.mkv"},
        {"relative_path": "X现 在JCF 第4季/第1期上：落汤鸡.mkv", "file_name": "第1期上：落汤鸡.mkv"},
        {"relative_path": "X现 在JCF 第4季/第1期下：狼人杀.mkv", "file_name": "第1期下：狼人杀.mkv"},
        {"relative_path": "X现 在JCF 第4季/第1期加更：猜词.mkv", "file_name": "第1期加更：猜词.mkv"},
        {"relative_path": "X现 在JCF 第4季/2026.12.13.第10期下：收官.mkv", "file_name": "2026.12.13.第10期下：收官.mkv"},
        {"relative_path": "X现 在JCF 第4季/2026.12.19.特别加更：KTV.mkv", "file_name": "2026.12.19.特别加更：KTV.mkv"},
    ]
    assert is_variety_bonus_video(videos[0]["relative_path"])
    assert not is_variety_bonus_video(videos[1]["relative_path"])
    assert is_variety_bonus_video(videos[3]["relative_path"])
    assert is_variety_bonus_video(videos[5]["relative_path"])

    split_seasons = detect_variety_split_seasons(videos, is_variety=True)
    assert split_seasons == {4}
    assert episode_numbers(videos[1]["relative_path"], 1, split_half_seasons=split_seasons) == (4, 1)
    assert episode_numbers(videos[2]["relative_path"], 2, split_half_seasons=split_seasons) == (4, 2)
    assert episode_numbers(videos[4]["relative_path"], 3, split_half_seasons=split_seasons) == (4, 20)


@pytest.mark.asyncio
async def test_materialize_variety_splits_halves_filters_extras_and_uses_context_specs(session):
    from internal.db.models import SearchIndexEntry

    item = MediaItem(
        id="variety-s4-show",
        media_type=MediaType.tv,
        title="现在就出发",
        year=2023,
        tmdb_id="231620",
        extra_meta=json.dumps(
            {
                "content_kind": "variety",
                "first_air_date": "2023-08-13",
                "seasons": [{"season_number": 4, "episode_count": 20, "air_date": "2026-10-10"}],
            },
            ensure_ascii=False,
        ),
    )
    placeholder = MediaFile(
        id="variety-s4-ph",
        media_item_id=item.id,
        filename="placeholder",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="variety-s4-src",
        media_file_id=placeholder.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/variety4k",
        status=SourceStatus.available,
    )
    idx = SearchIndexEntry(
        id="qsi_var4k",
        share_url="https://pan.quark.cn/s/variety4k",
        raw_title="现在就出发 第四季 (2026) 4K 臻彩MAX 中字",
        normalized_text="现在就出发第四季20264k臻彩max中字",
        year=2026,
        status="available",
    )
    session.add_all([item, placeholder, source, idx])
    await session.flush()

    videos = [
        {"fid": "f1", "parent_id": "p", "file_name": "第1期上：落汤鸡.mkv", "relative_path": "X现 在JCF 第4季/第1期上：落汤鸡.mkv", "size": 5_000_000_000},
        {"fid": "f2", "parent_id": "p", "file_name": "第1期下：狼人杀.mkv", "relative_path": "X现 在JCF 第4季/第1期下：狼人杀.mkv", "size": 5_200_000_000},
        {"fid": "f3", "parent_id": "p", "file_name": "第1期加更：猜词.mkv", "relative_path": "X现 在JCF 第4季/第1期加更：猜词.mkv", "size": 1_500_000_000},
        {"fid": "f4", "parent_id": "p", "file_name": "2026.12.13.第10期下：收官.mkv", "relative_path": "X现 在JCF 第4季/2026.12.13.第10期下：收官.mkv", "size": 5_100_000_000},
    ]
    await materialize_verified_share(
        session, MovieListingAdapter(), item, placeholder, source, videos
    )
    await session.flush()

    rows = (
        await session.execute(
            select(MediaFile)
            .where(MediaFile.media_item_id == item.id, MediaFile.status == ItemStatus.active)
            .options(selectinload(MediaFile.episode))
        )
    ).scalars().all()
    mapped = {(r.episode.season_number, r.episode.episode_number): r for r in rows if r.episode}
    assert set(mapped) == {(4, 1), (4, 2), (4, 20)}
    assert mapped[(4, 1)].resolution == "2160p / 4K"
    assert is_variety_bonus_video("2026.08.30_迷妹专访_4K.mp4")
    assert is_variety_bonus_video("2026.07.27_会客厅.mp4")
    assert is_variety_bonus_video("2026.07.26_直播回放_4K.mp4")
    assert is_variety_bonus_video("2026.09.05_福利篇第1期上_4K.mp4")


@pytest.mark.asyncio
async def test_search_local_candidates_focus_sort_works_without_name_error(session):
    from internal.discovery.search_index import SearchCandidate, search_local_candidates, store_candidates

    await store_candidates(
        session,
        [
            SearchCandidate(
                title="现在就出发 第四季 (2026) 4K HDR 高码率",
                share_url="https://pan.quark.cn/s/focus4k001",
            ),
            SearchCandidate(
                title="杂烩贴\n第一行无关\n第二行无关\n第三行无关\n现在就出发 第四季 1080p",
                share_url="https://pan.quark.cn/s/focus1080",
            ),
        ],
    )
    await session.flush()
    found = await search_local_candidates(session, "现在就出发", None, limit=10)
    assert [c.share_url for c in found] == [
        "https://pan.quark.cn/s/focus4k001",
        "https://pan.quark.cn/s/focus1080",
    ]
