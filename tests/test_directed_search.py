from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from internal.db.models import (
    DirectedSearchJob,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    DirectedSearchResultStatus,
    ItemStatus,
    MediaFile,
    MediaEpisode,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    TransferJob,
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


@pytest.mark.asyncio
async def test_upgrade_replaces_old_catalog_rows_and_republishes_complete_series(
    session, monkeypatch: pytest.MonkeyPatch
):
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.config.settings import get_settings
    from internal.db.base import get_session_factory
    from internal.discovery import directed_search

    item = MediaItem(
        id="replace-item",
        media_type=MediaType.tv,
        title="替换测试剧",
        tmdb_id="42",
        extra_meta=json.dumps(
            {
                "metadata_hydrated": True,
                "expected_episode_count": 2,
                "publishable": False,
                "episode_metadata_schema_version": 2,
            }
        ),
    )
    old_episode = MediaEpisode(
        id="replace-old-episode",
        media_item_id=item.id,
        season_number=1,
        episode_number=1,
    )
    old_file = MediaFile(
        id="replace-old-file",
        media_item_id=item.id,
        episode_id=old_episode.id,
        filename="旧资源.S01E01.mkv",
        logical_path="STRM/电视剧/中国/替换测试剧 (2026)/Season 1/旧资源.S01E01.strm",
        status=ItemStatus.active,
    )
    old_source = MediaSource(
        id="replace-old-source",
        media_file_id=old_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/old",
        share_file_id="old-file",
    )
    old_copy = PersonalCopy(
        id="replace-old-copy",
        media_file_id=old_file.id,
        source_id=old_source.id,
        quark_file_id="old-copy",
    )
    old_transfer = TransferJob(
        id="replace-old-transfer",
        media_file_id=old_file.id,
        source_id=old_source.id,
    )
    job = DirectedSearchJob(
        id="replace-job",
        title=item.title,
        media_type=MediaType.tv,
        tmdb_id=item.tmdb_id,
        media_item_id=item.id,
        mode="upgrade",
        status=DirectedSearchJobStatus.success,
        phase="已完成",
        confirmation_token="replace-token",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    result = DirectedSearchResult(
        id="replace-result",
        job_id=job.id,
        share_url="https://pan.quark.cn/s/new",
        share_id="new-share",
        share_file_id="new-first",
        share_parent_id="new-parent",
        candidate_title=item.title,
        filename="替换测试剧.S01E01.2160p.mkv",
        parsed_specs=json.dumps({"resolution": "2160p / 4K"}),
        episode_map=json.dumps(
            {
                "1x1": {
                    "fid": "new-first",
                    "parent_id": "new-parent",
                    "filename": "替换测试剧.S01E01.2160p.mkv",
                    "relative_path": "替换测试剧.S01E01.2160p.mkv",
                    "size": 1,
                },
                "1x2": {
                    "fid": "new-second",
                    "parent_id": "new-parent",
                    "filename": "替换测试剧.S01E02.2160p.mkv",
                    "relative_path": "替换测试剧.S01E02.2160p.mkv",
                    "size": 1,
                },
            }
        ),
        coverage_status="complete",
        status=DirectedSearchResultStatus.verified,
    )
    session.add_all(
        [
            item,
            old_episode,
            old_file,
            old_source,
            old_copy,
            old_transfer,
            job,
            result,
        ]
    )
    await session.commit()

    class FakeAdapter(DirectQuarkAdapter):
        def __init__(self):
            super().__init__(get_settings(), authenticated=False)

    class FakeGenerator:
        def __init__(self, *_args):
            pass

        async def generate_all(self, **_kwargs):
            return SimpleNamespace(paths=[], strm_files=2)

    async def fake_metadata(*_args, **_kwargs):
        return {}

    async def fake_hydrate(*_args, **_kwargs):
        return []

    monkeypatch.setattr(directed_search, "get_quark_adapter", lambda _settings: FakeAdapter())
    monkeypatch.setattr(directed_search, "_metadata", fake_metadata)
    import internal.discovery.tmdb as tmdb
    import internal.generator.catalog_generator as catalog_generator

    monkeypatch.setattr(tmdb, "apply_tmdb_details", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tmdb, "hydrate_tmdb_metadata", fake_hydrate)
    monkeypatch.setattr(catalog_generator, "CatalogGenerator", FakeGenerator)

    applied = await directed_search.apply_directed_search(
        job.id, result.id, "replace-token", get_settings()
    )
    assert applied["generated"] == 2

    factory = get_session_factory()
    async with factory() as verify:
        files = list(
            (
                await verify.execute(
                    select(MediaFile).where(MediaFile.media_item_id == item.id)
                )
            ).scalars()
        )
        assert len(files) == 2
        assert {row.status for row in files} == {ItemStatus.active}
        assert {row.filename for row in files} == {
            "替换测试剧.S01E01.2160p.mkv",
            "替换测试剧.S01E02.2160p.mkv",
        }
        assert (
            await verify.execute(
                select(MediaSource).where(MediaSource.media_file_id == old_file.id)
            )
        ).scalars().all() == []
        assert await verify.get(PersonalCopy, old_copy.id) is None
        assert await verify.get(TransferJob, old_transfer.id) is None
        refreshed_item = await verify.get(MediaItem, item.id)
        assert refreshed_item is not None
        assert json.loads(refreshed_item.extra_meta)["publishable"] is True
        assert (await verify.get(DirectedSearchResult, result.id)).status == DirectedSearchResultStatus.applied
