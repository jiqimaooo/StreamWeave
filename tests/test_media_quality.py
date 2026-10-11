import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from internal.discovery.media_quality import parse_specs, video_quality_rank
from internal.db.models import DirectedSearchJob, DirectedSearchJobStatus, DirectedSearchResult, DirectedSearchResultStatus, MediaType


@pytest.mark.parametrize("better,worse", [
    ("Movie.2160p.REMUX.HDR10.mkv", "Movie.2160p.BDRip.DV.mkv"),
    ("Movie.2160p.WEB-DL.mkv", "Movie.1080p.REMUX.DV.mkv"),
    ("Movie.2160p.REMUX.DV.mkv", "Movie.2160p.REMUX.HDR10+.mkv"),
    ("Movie.2160p.REMUX.HDR10+.mkv", "Movie.2160p.REMUX.HDR10.mkv"),
    ("Movie.2160p.REMUX.TrueHD.mkv", "Movie.2160p.REMUX.AAC.mkv"),
    ("电影【4K原盘】.mkv", "Movie.4K.WEB-DL.DV.mkv"),
    ("Movie_4K_REMUX.mkv", "Movie.1080p.mkv"),
])
def test_quality_priorities_override_file_size(better, worse):
    assert video_quality_rank({"filename": better, "size": 1}) > video_quality_rank({"filename": worse, "size": 100 * 1024**3})
    assert parse_specs(better, size=1)["sort_score"] > parse_specs(worse, size=100 * 1024**3)["sort_score"]


def test_collection_label_cannot_promote_explicit_lower_quality_file():
    specs = parse_specs("Movie.1080p.BDRip.x265.mkv", "4K.REMUX.Collection/Movie.1080p.BDRip.x265.mkv")
    assert specs["resolution"] == "1080p" and specs["source"] == "BluRay"


def test_larger_file_only_wins_after_other_quality_fields_tie():
    assert video_quality_rank({"filename": "Movie.4K.REMUX.mkv", "size": 100}) > video_quality_rank({"filename": "Movie.4K.REMUX.mkv", "size": 99})


def test_episode_duplicates_and_combination_use_each_episode_quality():
    from internal.discovery.directed_search import _episode_inventory, combine_result_coverage
    low = {"fid": "low", "file_name": "Show.S01E01.1080p.mkv", "size": 1000}
    high = {"fid": "high", "file_name": "Show.S01E01.2160p.REMUX.mkv", "size": 100}
    episodes, _, _ = _episode_inventory([low, high])
    assert episodes["1x1"]["fid"] == "high"
    first = DirectedSearchResult(id="low", episode_map=json.dumps({"1x1": {**low, "filename": low["file_name"]}}), parsed_specs=json.dumps({"sort_score": 99999999}))
    second = DirectedSearchResult(id="high", episode_map=json.dumps(episodes))
    _, assignments = combine_result_coverage([first, second])
    assert assignments["1x1"][0].id == "high"


def test_directed_results_rank_quality_ahead_of_semantic_score():
    from apps.api.routes.directed_search import _job_payload
    job = DirectedSearchJob(title="Movie", expires_at=datetime.now(timezone.utc) + timedelta(days=1), media_type=MediaType.movie, status=DirectedSearchJobStatus.success)
    job.results = [DirectedSearchResult(id="low", share_url="https://pan.quark.cn/s/low", filename="Movie.1080p.REMUX.mkv", semantic_score=200, status=DirectedSearchResultStatus.verified, coverage_status="complete"),
                   DirectedSearchResult(id="high", share_url="https://pan.quark.cn/s/high", filename="Movie.4K.REMUX.mkv", semantic_score=100, status=DirectedSearchResultStatus.verified, coverage_status="complete")]
    assert [x["id"] for x in _job_payload(job)["results"]] == ["high", "low"]


@pytest.mark.asyncio
async def test_directed_local_1080_hit_still_searches_for_4k_remux(session, monkeypatch):
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.config.settings import get_settings
    from internal.discovery import directed_search as search
    from internal.discovery.search_index import SearchCandidate
    job = DirectedSearchJob(title="海上钢琴师", year=1998, media_type=MediaType.movie, tmdb_id="423", mode="new", expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    session.add(job);await session.commit()
    details = {"title": job.title, "original_title": "The Legend of 1900", "release_date": "1998-10-28"}
    monkeypatch.setattr(search, "TMDBClient", lambda *_: SimpleNamespace(details=AsyncMock(return_value=details)))
    monkeypatch.setattr(search, "search_local_candidates", AsyncMock(return_value=[SearchCandidate(job.title, f"https://pan.quark.cn/s/local{x}") for x in range(4)]))
    monkeypatch.setattr(search, "enabled_search_channels", AsyncMock(return_value=[{"name": "test", "channel_id": "test"}]))
    remote = AsyncMock(return_value=[SearchCandidate("海上钢琴师 4K 原盘 REMUX", "https://pan.quark.cn/s/remux")])
    monkeypatch.setattr(search, "IndependentSearchClient", lambda *_, **__: SimpleNamespace(search_remote=remote))
    class Adapter(DirectQuarkAdapter):
        def __init__(self, *args, **kwargs):
            super().__init__(get_settings(), authenticated=False)
        async def list_share_video_files(self, source, **kwargs):
            quality = "2160p.REMUX" if source.share_url.endswith("remux") else "1080p"
            return [{"fid": quality, "file_name": f"The.Legend.of.1900.1998.{quality}.mkv", "size": 100}]
    monkeypatch.setattr(search, "DirectQuarkAdapter", Adapter)
    await search.run_directed_search_job(job.id, get_settings())
    rows=(await session.scalars(select(DirectedSearchResult).where(DirectedSearchResult.job_id==job.id))).all()
    assert any("2160p.REMUX" in row.filename for row in rows)
    assert remote.await_count == 2
    assert all(call.args[1] is None for call in remote.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("local_quality,remote_quality,expected", [
    ("1080p", "2160p.REMUX", "remote"),
    ("2160p.BDRip.DV", "2160p.REMUX", "remote"),
    ("2160p.WEB-DL", "1080p", "local"),
    ("1080p", None, "local"),
    ("2160p.REMUX", None, "local"),
])
async def test_catalog_searches_higher_quality_before_falling_back(local_quality, remote_quality, expected):
    import asyncio
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.discovery.search_index import SearchCandidate
    from internal.discovery.supplement import _search_and_verify_target
    from internal.db.models import CatalogTarget
    local=SearchCandidate("正确电影 2002", "https://pan.quark.cn/s/local")
    remote=SearchCandidate("正确电影 4K 原盘合集", "https://pan.quark.cn/s/remote")
    search=SimpleNamespace(search_remote=AsyncMock(return_value=[remote] if remote_quality else []))
    async def listing(source):
        quality=remote_quality if source.share_url.endswith("remote") else local_quality
        return [{"fid": quality, "file_name": f"正确电影.2002.{quality}.mkv", "size": 100}]
    quark=SimpleNamespace(list_share_video_files=listing, video_quality_score=DirectQuarkAdapter.video_quality_score)
    tmdb=SimpleNamespace(configured=True, details=AsyncMock(return_value={"title": "正确电影", "release_date": "2002-01-01"}), _movie_is_available=lambda *_, **__: True)
    target=CatalogTarget(title="正确电影", year=2002, tmdb_id="123", media_type=MediaType.movie)
    result=await _search_and_verify_target(target,search,quark,tmdb,asyncio.Semaphore(1),asyncio.Semaphore(2),8,[local])
    assert result.verified[0].share_url.endswith(expected)
    assert search.search_remote.await_count == (0 if local_quality=="2160p.REMUX" else 1)


@pytest.mark.asyncio
async def test_playback_repair_orders_4k_before_higher_semantic_1080(session):
    from internal.playback.repair import _search_results
    from internal.db.models import MediaFile, MediaItem, PlaybackRepairJob
    from internal.config.settings import get_settings
    item=MediaItem(id="item",title="Movie",media_type=MediaType.movie,tmdb_id="1")
    file=MediaFile(id="file",media_item_id="item",filename="old.mp4")
    job=DirectedSearchJob(id="search",title="Movie",media_type=MediaType.movie,scope="item",status=DirectedSearchJobStatus.success,expires_at=datetime.now(timezone.utc)+timedelta(days=1))
    repair=PlaybackRepairJob(media_file_id="file",search_job_id=job.id,phase="current",next_retry_at=datetime.now(timezone.utc))
    session.add_all([item,file,job,repair]);await session.flush()
    for quality,score in [("1080p",200),("2160p.REMUX",100)]:
        session.add(DirectedSearchResult(job_id=job.id,share_url="https://pan.quark.cn/s/"+quality,filename="Movie."+quality+".mkv",candidate_title="Movie",share_file_id=quality,semantic_score=score))
    await session.commit()
    rows=await _search_results(session,repair,file,item,get_settings(),SimpleNamespace())
    assert rows[0].filename=="Movie.2160p.REMUX.mkv"


async def assert_shortlist_prefers_original_despite_legacy_scores(session):
    from internal.discovery.search_index import SearchCandidate, store_candidates, search_local_candidates
    from internal.db.models import SearchIndexEntry
    await store_candidates(session, [SearchCandidate("正确电影 2002 2160p BDRip DV", f"https://pan.quark.cn/s/encode{x}") for x in range(20)] + [SearchCandidate("正确电影 2002 2160p REMUX", "https://pan.quark.cn/s/original")])
    row=await session.scalar(select(SearchIndexEntry).where(SearchIndexEntry.share_url.endswith("original")))
    row.quality_score=410
    await session.commit()
    rows=await search_local_candidates(session,"正确电影",2002,limit=1)
    assert rows[0].share_url.endswith("original")


async def test_shortlist_prefers_original_despite_legacy_scores(session):
    await assert_shortlist_prefers_original_despite_legacy_scores(session)
