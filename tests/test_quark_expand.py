from __future__ import annotations

import json
import pytest
from sqlalchemy import select

from internal.catalog.quark_expand import expand_quark_shares
from internal.db.models import MediaFile, MediaItem, MediaSource, MediaType, SourceStatus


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
async def test_short_drama_share_splits_top_level_show_folders(session):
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
    assert [show.title for show in shows] == ["第一部短剧", "第二部短剧"]
    files = (await session.execute(select(MediaFile))).scalars().all()
    assert {row.media_item_id for row in files} == {show.id for show in shows}
