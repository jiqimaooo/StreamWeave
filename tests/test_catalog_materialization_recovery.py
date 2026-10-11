"""Catalog retries must preserve published identities and isolate failed targets."""

import pytest
from sqlalchemy import func, select

from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.quark_expand import materialize_verified_share
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget, CatalogTargetStatus, CopyStatus, ItemStatus, MediaEpisode,
    MediaFile, MediaItem, MediaSource, MediaType, PersonalCopy, SourceStatus,
    SearchIndexEntry,
)
from internal.discovery import supplement
from internal.discovery.search_index import SearchCandidate


class ListingAdapter:
    video_quality_score = staticmethod(DirectQuarkAdapter.video_quality_score)


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed_title,filename", [
    ("功夫女足 （62集）徐绍航&唐齐遥", "功夫女足.mp4"),
    ("功夫女足 2026 电影", "1.mp4"),
])
async def test_movie_materialization_cannot_bypass_series_checks(session, indexed_title, filename):
    item = MediaItem(id="movie", media_type=MediaType.movie, title="功夫女足", year=2026)
    placeholder = MediaFile(id="placeholder", media_item_id=item.id, filename="share")
    source = MediaSource(id="source", media_file_id=placeholder.id,
                         share_url="https://pan.quark.cn/s/short-series")
    index = SearchIndexEntry(share_url=source.share_url, raw_title=indexed_title,
                             normalized_text="功夫女足")
    session.add_all([item, placeholder, source, index])
    await session.flush()

    with pytest.raises(ValueError, match="分集|短剧"):
        await materialize_verified_share(session, ListingAdapter(), item, placeholder, source, [{
            "fid": "episode-1", "parent_id": "root", "file_name": filename,
            "relative_path": f"功夫女足/{filename}", "size": 38_382_456,
        }])

    assert placeholder.filename == "share"
    assert source.share_file_id is None
    assert await session.scalar(select(func.count()).select_from(MediaFile)) == 1


def video(number, size):
    name = f"S01E{number:02d}.mkv"
    return {"fid": f"old-{number}", "file_name": name, "relative_path": name,
            "size": size, "parent_id": "root"}


def verified_search(monkeypatch):
    async def search(target, *args):
        return supplement.TargetSearchOutcome(
            target=target,
            verified=(SearchCandidate(target.title, f"https://pan.quark.cn/s/{target.tmdb_id}"),
                      [video(1, 100)]),
        )
    monkeypatch.setattr(supplement, "_search_and_verify_target", search)


@pytest.mark.asyncio
async def test_relisting_old_share_preserves_repaired_episode_and_copy(session):
    item = MediaItem(id="show", media_type=MediaType.tv, title="Show")
    episode = MediaEpisode(id="e1", media_item_id=item.id, season_number=1, episode_number=1)
    media_file = MediaFile(id="canonical", media_item_id=item.id, episode_id=episode.id,
                           filename="fixed-e1.mkv", file_size=500,
                           logical_path="/library/S01E01.strm", status=ItemStatus.active)
    old_source = MediaSource(id="old", media_file_id=media_file.id,
                             share_url="https://pan.quark.cn/s/old", share_file_id="old-1",
                             status=SourceStatus.invalid)
    fixed_source = MediaSource(id="fixed", media_file_id=media_file.id,
                               share_url="https://pan.quark.cn/s/fixed", share_file_id="fixed-1",
                               priority=0, status=SourceStatus.available)
    copy = PersonalCopy(id="ready", media_file_id=media_file.id, source_id=fixed_source.id,
                        quark_file_id="personal-e1", status=CopyStatus.ready)
    session.add_all([item, episode, media_file, old_source, fixed_source, copy])
    await session.flush()

    await materialize_verified_share(session, ListingAdapter(), item, media_file, old_source,
                                     [video(1, 100), video(2, 200)])

    assert media_file.episode_id == episode.id
    assert media_file.filename == "fixed-e1.mkv"
    assert media_file.file_size == 500
    assert media_file.logical_path == "/library/S01E01.strm"
    assert old_source.status == SourceStatus.invalid
    assert (copy.media_file_id, copy.quark_file_id, copy.status) == (
        media_file.id, "personal-e1", CopyStatus.ready,
    )
    old_episode_sources = list((await session.scalars(select(MediaSource).where(
        MediaSource.share_url == old_source.share_url, MediaSource.share_file_id == "old-1",
    ))).all())
    assert old_episode_sources == [old_source]
    second_episode = await session.scalar(select(MediaEpisode).where(MediaEpisode.episode_number == 2))
    assert await session.scalar(select(MediaFile.id).where(MediaFile.episode_id == second_episode.id))


@pytest.mark.asyncio
async def test_relisting_changed_quality_order_keeps_file_ids_and_existing_metadata(session):
    item = MediaItem(id="show", media_type=MediaType.tv, title="Show")
    placeholder = MediaFile(id="placeholder", media_item_id=item.id, filename="share")
    source = MediaSource(id="source", media_file_id=placeholder.id, share_url="https://pan.quark.cn/s/old")
    session.add_all([item, placeholder, source])
    await session.flush()
    await materialize_verified_share(session, ListingAdapter(), item, placeholder, source,
                                     [video(1, 100), video(2, 200)])
    identities = dict((await session.execute(select(MediaFile.id, MediaFile.episode_id))).all())
    await materialize_verified_share(session, ListingAdapter(), item, placeholder, source,
                                     [video(1, 300), video(2, 200)])
    assert dict((await session.execute(select(MediaFile.id, MediaFile.episode_id))).all()) == identities
    assert placeholder.filename == "S01E02.mkv"
    assert placeholder.file_size == 200
    assert await session.scalar(select(func.count()).select_from(MediaSource)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_file", [False, True])
async def test_supplement_does_not_revive_rejected_source_or_invalid_file(session, monkeypatch, invalid_file):
    verified_search(monkeypatch)
    item = MediaItem(id="show", media_type=MediaType.tv, title="Show", tmdb_id="1")
    episode = MediaEpisode(id="e1", media_item_id=item.id, season_number=1, episode_number=1)
    media_file = MediaFile(id="file", media_item_id=item.id, episode_id=episode.id,
                           filename="S01E01.mkv", status=ItemStatus.invalid if invalid_file else ItemStatus.active)
    source = MediaSource(id="source", media_file_id=media_file.id,
                         share_url="https://pan.quark.cn/s/1", share_file_id="old-1",
                         status=SourceStatus.available if invalid_file else SourceStatus.invalid)
    target = CatalogTarget(id="target", source="repair", media_type=MediaType.tv,
                           title=item.title, tmdb_id=item.tmdb_id, status=CatalogTargetStatus.pending)
    session.add_all([item, episode, media_file, source, target])
    await session.flush()
    result = await supplement.supplement_catalog(session, get_settings(), None, ListingAdapter(), None, limit=1)
    assert result.matched == 0
    assert len(result.errors) == 1
    await session.refresh(media_file)
    await session.refresh(source)
    assert media_file.status == (ItemStatus.invalid if invalid_file else ItemStatus.active)
    assert source.status == (SourceStatus.available if invalid_file else SourceStatus.invalid)
    assert target.status == CatalogTargetStatus.pending
    assert session.is_active


@pytest.mark.asyncio
@pytest.mark.parametrize("source_status", [SourceStatus.available, SourceStatus.unknown])
async def test_verified_existing_import_promotes_unmatched_without_rebinding(session, source_status):
    item = MediaItem(id="imported-show", media_type=MediaType.tv, title="Imported")
    episode = MediaEpisode(id="imported-e1", media_item_id=item.id,
                           season_number=1, episode_number=1)
    media_file = MediaFile(id="imported-file", media_item_id=item.id, episode_id=episode.id,
                           filename="original.mkv", file_size=100, status=ItemStatus.unmatched)
    source = MediaSource(id="imported-source", media_file_id=media_file.id,
                         share_url="https://pan.quark.cn/s/imported", share_file_id="old-1",
                         status=source_status)
    session.add_all([item, episode, media_file, source])
    await session.flush()

    await materialize_verified_share(session, ListingAdapter(), item, media_file, source, [video(1, 100)])

    assert media_file.status == ItemStatus.active
    assert source.status == SourceStatus.available
    assert media_file.episode_id == episode.id
    assert media_file.filename == "original.mkv"
    assert await session.scalar(select(func.count()).select_from(MediaFile)) == 1


@pytest.mark.asyncio
async def test_supplement_after_source_cleanup_preserves_old_deterministic_file(session, monkeypatch):
    verified_search(monkeypatch)
    item = MediaItem(id="show", media_type=MediaType.tv, title="Show", tmdb_id="1")
    episode = MediaEpisode(id="e1", media_item_id=item.id, season_number=1, episode_number=1)
    old_id = supplement._stable_id("qmf", "show:https://pan.quark.cn/s/1")
    media_file = MediaFile(id=old_id, media_item_id=item.id, episode_id=episode.id,
                           filename="fixed.mkv", file_size=500, logical_path="/library/S01E01.strm")
    source = MediaSource(id="fixed", media_file_id=old_id, share_url="https://pan.quark.cn/s/fixed",
                         share_file_id="fixed-1", priority=0)
    copy = PersonalCopy(id="ready", media_file_id=old_id, source_id=source.id, quark_file_id="fixed-personal")
    target = CatalogTarget(id="target", source="repair", media_type=MediaType.tv,
                           title=item.title, tmdb_id=item.tmdb_id, status=CatalogTargetStatus.pending)
    session.add_all([item, episode, media_file, source, copy, target])
    await session.flush()

    result = await supplement.supplement_catalog(session, get_settings(), None, ListingAdapter(), None, limit=1)
    assert result.matched == 1
    assert not result.errors
    assert session.is_active
    assert media_file.filename == "fixed.mkv"
    assert media_file.file_size == 500
    assert copy.media_file_id == old_id
    assert copy.quark_file_id == "fixed-personal"
    active = list((await session.scalars(select(MediaFile).where(MediaFile.status == ItemStatus.active))).all())
    assert active == [media_file]
    assert await session.scalar(select(MediaSource.id).where(MediaSource.share_url == "https://pan.quark.cn/s/1"))


@pytest.mark.asyncio
async def test_supplement_failed_target_savepoint_does_not_abort_remaining_targets(session, monkeypatch):
    verified_search(monkeypatch)
    # A previous metadata correction retained the ID derived from TMDB 1.
    existing = MediaItem(id=supplement._stable_id("qmi", "tv:1"), media_type=MediaType.tv,
                         title="Corrected identity", tmdb_id="999")
    bad = CatalogTarget(id="bad", source="repair", media_type=MediaType.tv,
                        title="First", tmdb_id="1", status=CatalogTargetStatus.pending, source_rank=1)
    good = CatalogTarget(id="good", source="repair", media_type=MediaType.tv,
                         title="Second", tmdb_id="2", status=CatalogTargetStatus.pending, source_rank=2)
    session.add_all([existing, bad, good])
    await session.flush()

    with pytest.warns(match="conflicts with persistent instance"):
        result = await supplement.supplement_catalog(session, get_settings(), None, ListingAdapter(), None, limit=4)
    assert result.matched == 1
    assert len(result.errors) == 1
    assert "UNIQUE" in result.errors[0]
    assert bad.status == CatalogTargetStatus.pending
    assert good.status == CatalogTargetStatus.matched
    assert good.matched_media_item_id is not None
    assert existing.tmdb_id == "999"
    assert session.is_active
    await session.commit()
