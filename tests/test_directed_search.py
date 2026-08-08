from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from internal.db.models import (
    DirectedSearchJob,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    DirectedSearchResultStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
)
from internal.discovery.directed_search import parse_specs
from internal.discovery.search_index import SearchCandidate


def test_filename_specs_are_inference_not_exact_probe():
    specs = parse_specs("The.Legend.of.1900.2160p.DV.HDR10.HEVC.REMUX.Atmos.mkv", size=30 * 1024**3)
    assert specs["resolution"] == "2160p / 4K"
    assert specs["hdr"] == "Dolby Vision"
    assert specs["codec"] == "H.265/HEVC"
    assert specs["source"] == "REMUX"
    assert specs["confidence"] == "文件名推断"


@pytest.mark.asyncio
async def test_create_job_has_no_media_side_effects(client, auth_headers, session):
    response = await client.post("/api/v1/directed-search/jobs", headers=auth_headers, json={"title": "海上钢琴师", "media_type": "movie", "year": 1998, "media_item_id": None, "mode": "new"})
    assert response.status_code == 200, response.text
    job = await session.get(DirectedSearchJob, response.json()["id"])
    assert job is not None
    assert job.status == DirectedSearchJobStatus.queued
    assert (await session.execute(select(MediaItem))).scalars().all() == []
    assert (await session.execute(select(MediaFile))).scalars().all() == []
    assert (await session.execute(select(MediaSource))).scalars().all() == []


@pytest.mark.asyncio
async def test_incomplete_series_result_cannot_preview(client, auth_headers, session):
    job = DirectedSearchJob(title="测试剧", media_type=MediaType.tv, year=2026, mode="new", tmdb_id="1", status=DirectedSearchJobStatus.success, phase="已完成", expires_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc) + __import__("datetime").timedelta(hours=24))
    session.add(job)
    await session.flush()
    result = DirectedSearchResult(job_id=job.id, share_url="https://pan.quark.cn/s/abc", candidate_title="测试剧", share_file_id="file-1", filename="测试剧.S01E01.mkv", episode_map=json.dumps({"1x1": "测试剧.S01E01.mkv"}), coverage_status="partial", status=DirectedSearchResultStatus.unconfirmed)
    session.add(result)
    await session.commit()
    response = await client.post(f"/api/v1/directed-search/jobs/{job.id}/apply-preview", headers=auth_headers, json={"result_id": result.id})
    assert response.status_code == 409
    assert "完整性" in response.json()["detail"]


@pytest.mark.asyncio
async def test_probe_never_creates_media_or_personal_copy(client, auth_headers, session):
    from datetime import datetime, timedelta, timezone
    job = DirectedSearchJob(title="海上钢琴师", media_type=MediaType.movie, year=1998, mode="new", tmdb_id="423", status=DirectedSearchJobStatus.success, phase="已完成", expires_at=datetime.now(timezone.utc) + timedelta(hours=24))
    session.add(job)
    await session.flush()
    result = DirectedSearchResult(job_id=job.id, share_url="https://pan.quark.cn/s/abc", candidate_title="海上钢琴师", share_file_id="file-1", filename="The.Legend.of.1900.1080p.mkv", coverage_status="complete", status=DirectedSearchResultStatus.verified)
    session.add(result)
    await session.commit()
    response = await client.post(f"/api/v1/directed-search/jobs/{job.id}/results/{result.id}/probe", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["probe_status"] == "unconfirmed"
    assert (await session.execute(select(MediaItem))).scalars().all() == []
    assert (await session.execute(select(MediaFile))).scalars().all() == []


@pytest.mark.asyncio
async def test_directed_search_uses_local_index_without_remote_lookup(
    session, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, timedelta, timezone
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.config.settings import get_settings
    from internal.discovery import directed_search

    job = DirectedSearchJob(
        title="海上钢琴师",
        media_type=MediaType.movie,
        year=1998,
        mode="new",
        tmdb_id="423",
        status=DirectedSearchJobStatus.queued,
        phase="排队等待",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    session.add(job)
    await session.commit()

    class FakeTMDB:
        def __init__(self, settings):
            pass

        async def details(self, media_type: str, tmdb_id: str):
            return {
                "id": 423,
                "title": "海上钢琴师",
                "original_title": "The Legend of 1900",
                "release_date": "1998-10-28",
                "alternative_titles": {"titles": []},
            }

    class FakeQuark(DirectQuarkAdapter):
        def __init__(self, *args, **kwargs):
            super().__init__(get_settings(), authenticated=False)

        async def list_share_video_files(self, source, *, max_files=None):
            return [{"fid": "movie-1", "parent_id": "0", "file_name": "The.Legend.of.1900.1998.1080p.mkv", "relative_path": "The.Legend.of.1900.1998.1080p.mkv", "size": 12 * 1024**3}]

    remote_called = False

    class ForbiddenRemote:
        def __init__(self, *args, **kwargs):
            pass

        async def search_remote(self, title, year):
            nonlocal remote_called
            remote_called = True
            raise AssertionError("local hit must not query remote channels")

    async def local(*args, **kwargs):
        return [
            SearchCandidate(("海上钢琴师 1998 " + "资源介绍" * 400) if index == 0 else "海上钢琴师 1998", f"https://pan.quark.cn/s/{index}", "local")
            for index in range(4)
        ]

    monkeypatch.setattr(directed_search, "TMDBClient", FakeTMDB)
    monkeypatch.setattr(directed_search, "DirectQuarkAdapter", FakeQuark)
    monkeypatch.setattr(directed_search, "search_local_candidates", local)
    monkeypatch.setattr(directed_search, "IndependentSearchClient", ForbiddenRemote)
    await directed_search.run_directed_search_job(job.id, get_settings())

    await session.refresh(job)
    rows = (await session.execute(select(DirectedSearchResult).where(DirectedSearchResult.job_id == job.id))).scalars().all()
    assert job.status == DirectedSearchJobStatus.success
    assert len(rows) == 4
    assert max(len(row.candidate_title) for row in rows) <= 512
    assert remote_called is False
