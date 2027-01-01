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
    CopyStatus,
    ItemStatus,
    JobStatus,
    MediaFile,
    MediaEpisode,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    TransferJob,
    ResourceRejection,
)
from internal.discovery.directed_search import (
    build_episode_coverage,
    parse_specs,
    recommend_result_combination,
)
from internal.discovery.search_index import SearchCandidate


def test_filename_specs_are_inference_not_exact_probe():
    specs = parse_specs("The.Legend.of.1900.2160p.DV.HDR10.HEVC.REMUX.Atmos.mkv", size=30 * 1024**3)
    assert specs["resolution"] == "2160p / 4K"
    assert specs["hdr"] == "Dolby Vision"
    assert specs["codec"] == "H.265/HEVC"
    assert specs["source"] == "REMUX"
    assert specs["confidence"] == "文件名推断"


def _episode_rows(*episodes: int) -> dict[str, dict]:
    return {
        f"1x{episode}": {
            "fid": f"file-{episode}",
            "parent_id": "root",
            "filename": f"测试剧.S01E{episode:02d}.mkv",
            "relative_path": f"测试剧.S01E{episode:02d}.mkv",
            "size": episode * 1024,
        }
        for episode in episodes
    }


def test_episode_coverage_reports_exact_missing_ranges():
    episodes = _episode_rows(*(episode for episode in range(1, 239) if episode not in {204, 237, 238}))

    coverage = build_episode_coverage(episodes, {1: 238}, series_status="Returning Series")

    assert coverage["found_total"] == 235
    assert coverage["expected_total"] == 238
    assert coverage["missing_total"] == 3
    assert coverage["missing_ranges"] == ["S01E204", "S01E237–E238"]
    assert coverage["coverage_percent"] == 98.7


def test_partial_results_can_recommend_a_complete_minimal_combination():
    expected = {1: 5}
    first_episodes = _episode_rows(1, 2, 4)
    second_episodes = _episode_rows(3, 5)
    first = DirectedSearchResult(
        id="coverage-first",
        job_id="coverage-job",
        share_url="https://pan.quark.cn/s/first",
        candidate_title="测试剧 第一来源",
        share_file_id="first",
        filename="测试剧.S01E01.mkv",
        episode_map=json.dumps(first_episodes),
        coverage_status="partial",
        coverage_detail=json.dumps(build_episode_coverage(first_episodes, expected)),
        status=DirectedSearchResultStatus.unconfirmed,
    )
    second = DirectedSearchResult(
        id="coverage-second",
        job_id="coverage-job",
        share_url="https://pan.quark.cn/s/second",
        candidate_title="测试剧 第二来源",
        share_file_id="second",
        filename="测试剧.S01E03.mkv",
        episode_map=json.dumps(second_episodes),
        coverage_status="partial",
        coverage_detail=json.dumps(build_episode_coverage(second_episodes, expected)),
        status=DirectedSearchResultStatus.unconfirmed,
    )

    recommendation = recommend_result_combination([first, second])

    assert recommendation is not None
    assert recommendation["result_ids"] == [first.id, second.id]
    assert recommendation["coverage_detail"]["found_total"] == 5
    assert recommendation["coverage_detail"]["missing_total"] == 0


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
async def test_episode_job_uses_existing_item_and_target_episode(
    client, auth_headers, session
):
    item = MediaItem(
        id="episode-search-item",
        media_type=MediaType.tv,
        title="延禧攻略",
        year=2018,
        tmdb_id="81133",
    )
    episode = MediaEpisode(
        id="episode-search-target",
        media_item_id=item.id,
        season_number=1,
        episode_number=26,
    )
    session.add_all([item, episode])
    await session.commit()

    response = await client.post(
        "/api/v1/directed-search/jobs",
        headers=auth_headers,
        json={
            "title": "ignored",
            "scope": "episode",
            "target_episode_id": episode.id,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["title"] == "延禧攻略"
    assert payload["mode"] == "upgrade"
    assert payload["scope"] == "episode"
    assert payload["target_episode_id"] == episode.id
    assert payload["tmdb_id"] == "81133"


@pytest.mark.asyncio
async def test_history_lists_jobs_and_clear_retains_active_jobs(
    client, auth_headers, session
):
    now = datetime.now(timezone.utc)
    completed = DirectedSearchJob(
        id="history-completed",
        title="已完成搜索",
        media_type=MediaType.movie,
        status=DirectedSearchJobStatus.success,
        phase="已完成",
        expires_at=now + timedelta(hours=24),
    )
    running = DirectedSearchJob(
        id="history-running",
        title="执行中搜索",
        media_type=MediaType.tv,
        status=DirectedSearchJobStatus.running,
        phase="正在搜索",
        expires_at=now + timedelta(hours=24),
    )
    result = DirectedSearchResult(
        job_id=completed.id,
        share_url="https://pan.quark.cn/s/history",
        candidate_title="历史候选",
        share_file_id="history-file",
        filename="history.mkv",
    )
    session.add_all([completed, running, result])
    await session.commit()
    completed_id = completed.id
    running_id = running.id
    result_id = result.id

    listed = await client.get(
        "/api/v1/directed-search/jobs?limit=30", headers=auth_headers
    )
    assert listed.status_code == 200, listed.text
    assert {row["id"] for row in listed.json()["items"]} == {
        completed.id,
        running.id,
    }

    cleared = await client.delete(
        "/api/v1/directed-search/jobs/history", headers=auth_headers
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"deleted": 1, "active_retained": 1}
    session.expire_all()
    assert await session.get(DirectedSearchJob, completed_id) is None
    assert await session.get(DirectedSearchResult, result_id) is None
    assert await session.get(DirectedSearchJob, running_id) is not None


@pytest.mark.asyncio
async def test_series_payload_distinguishes_representative_and_total_size(
    client, auth_headers, session
):
    job = DirectedSearchJob(
        id="size-job",
        title="大小测试剧",
        media_type=MediaType.tv,
        tmdb_id="100",
        status=DirectedSearchJobStatus.success,
        phase="已完成",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    episode_map = _episode_rows(1, 2)
    episode_map["1x1"]["size"] = 2 * 1024**3
    episode_map["1x2"]["size"] = 3 * 1024**3
    result = DirectedSearchResult(
        id="size-result",
        job_id=job.id,
        share_url="https://pan.quark.cn/s/size",
        candidate_title=job.title,
        share_file_id="file-2",
        filename="大小测试剧.S01E02.mkv",
        file_size=3 * 1024**3,
        episode_map=json.dumps(episode_map),
        coverage_status="complete",
        coverage_detail=json.dumps(build_episode_coverage(episode_map, {1: 2})),
        status=DirectedSearchResultStatus.verified,
    )
    session.add_all([job, result])
    await session.commit()

    response = await client.get(
        f"/api/v1/directed-search/jobs/{job.id}", headers=auth_headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["file_size"] == 3 * 1024**3
    assert response.json()["results"][0]["total_file_size"] == 5 * 1024**3

    preview = await client.post(
        f"/api/v1/directed-search/jobs/{job.id}/apply-preview",
        headers=auth_headers,
        json={"result_id": result.id},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["selected"]["file_size"] == 5 * 1024**3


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
async def test_complete_result_combination_can_preview(client, auth_headers, session):
    expected = {1: 3}
    job = DirectedSearchJob(
        title="组合测试剧",
        media_type=MediaType.tv,
        year=2026,
        mode="new",
        tmdb_id="12",
        status=DirectedSearchJobStatus.success,
        phase="已完成",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    session.add(job)
    await session.flush()
    results = []
    for result_id, episodes in (("combo-a", (1, 2)), ("combo-b", (3,))):
        episode_map = _episode_rows(*episodes)
        results.append(
            DirectedSearchResult(
                id=result_id,
                job_id=job.id,
                share_url=f"https://pan.quark.cn/s/{result_id}",
                candidate_title=f"组合测试剧 {result_id}",
                share_file_id=f"file-{episodes[0]}",
                filename=f"组合测试剧.S01E{episodes[0]:02d}.mkv",
                episode_map=json.dumps(episode_map),
                coverage_status="partial",
                coverage_detail=json.dumps(build_episode_coverage(episode_map, expected)),
                status=DirectedSearchResultStatus.unconfirmed,
            )
        )
    session.add_all(results)
    await session.commit()

    response = await client.post(
        f"/api/v1/directed-search/jobs/{job.id}/apply-preview",
        headers=auth_headers,
        json={"result_ids": [result.id for result in results]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["source_count"] == 2
    assert response.json()["coverage_detail"]["missing_total"] == 0
    await session.refresh(job)
    assert json.loads(job.selected_result_ids) == [result.id for result in results]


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
@pytest.mark.parametrize("reject_same_title", [False, True])
async def test_directed_search_uses_local_uhd_remux_without_remote_lookup(
    session, monkeypatch: pytest.MonkeyPatch, reject_same_title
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
            return [{"fid": "movie-1", "parent_id": "0", "file_name": "The.Legend.of.1900.1998.2160p.REMUX.mkv", "relative_path": "The.Legend.of.1900.1998.2160p.REMUX.mkv", "size": 62 * 1024**3}]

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
    session.add(ResourceRejection(media_type=MediaType.movie, tmdb_id="other-title",
                                  share_url="https://pan.quark.cn/s/1", reason="其他作品的错绑"))
    if reject_same_title:
        session.add(ResourceRejection(media_type=MediaType.movie, tmdb_id=job.tmdb_id,
                                      share_url="https://pan.quark.cn/s/0", reason="此作品的错绑"))
    await session.commit()
    await directed_search.run_directed_search_job(job.id, get_settings())

    await session.refresh(job)
    rows = (await session.execute(select(DirectedSearchResult).where(DirectedSearchResult.job_id == job.id))).scalars().all()
    assert job.status == DirectedSearchJobStatus.success
    assert len(rows) == (3 if reject_same_title else 4)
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
        selected_result_ids=json.dumps(["replace-result-one", "replace-result-two"]),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    first_episode_map = _episode_rows(1)
    second_episode_map = _episode_rows(2)
    first_episode_map["1x1"].update(
        filename="替换测试剧.S01E01.2160p.mkv",
        relative_path="替换测试剧.S01E01.2160p.mkv",
        fid="new-first",
        size=1,
    )
    second_episode_map["1x2"].update(
        filename="替换测试剧.S01E02.2160p.mkv",
        relative_path="替换测试剧.S01E02.2160p.mkv",
        fid="new-second",
        size=1,
    )
    result_one = DirectedSearchResult(
        id="replace-result-one",
        job_id=job.id,
        share_url="https://pan.quark.cn/s/new-one",
        share_id="new-share-one",
        share_file_id="new-first",
        share_parent_id="new-parent",
        candidate_title=item.title,
        filename="替换测试剧.S01E01.2160p.mkv",
        parsed_specs=json.dumps({"resolution": "2160p / 4K"}),
        episode_map=json.dumps(first_episode_map),
        coverage_status="partial",
        coverage_detail=json.dumps(build_episode_coverage(first_episode_map, {1: 2})),
        status=DirectedSearchResultStatus.unconfirmed,
    )
    result_two = DirectedSearchResult(
        id="replace-result-two",
        job_id=job.id,
        share_url="https://pan.quark.cn/s/new-two",
        share_id="new-share-two",
        share_file_id="new-second",
        share_parent_id="new-parent",
        candidate_title=item.title,
        filename="替换测试剧.S01E02.2160p.mkv",
        parsed_specs=json.dumps({"resolution": "2160p / 4K"}),
        episode_map=json.dumps(second_episode_map),
        coverage_status="partial",
        coverage_detail=json.dumps(build_episode_coverage(second_episode_map, {1: 2})),
        status=DirectedSearchResultStatus.unconfirmed,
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
            result_one,
            result_two,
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

    from internal.discovery.directed_application import run_application

    settings = get_settings().model_copy(update={"quark_adapter_mode": "direct"})
    queued = await directed_search.apply_directed_search(
        job.id, [result_one.id, result_two.id], "replace-token", settings
    )
    assert queued["status"] == "queued"
    completed = await run_application(queued["id"], settings)
    assert completed["status"] == "success", completed
    applied = completed["result"]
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
        assert (await verify.get(DirectedSearchResult, result_one.id)).status == DirectedSearchResultStatus.applied
        assert (await verify.get(DirectedSearchResult, result_two.id)).status == DirectedSearchResultStatus.applied


@pytest.mark.asyncio
async def test_episode_search_returns_only_the_selected_episode(
    session, monkeypatch: pytest.MonkeyPatch
):
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.config.settings import get_settings
    from internal.discovery import directed_search

    item = MediaItem(
        id="target-search-item",
        media_type=MediaType.tv,
        title="延禧攻略",
        year=2018,
        tmdb_id="81133",
    )
    episode = MediaEpisode(
        id="target-search-episode",
        media_item_id=item.id,
        season_number=1,
        episode_number=26,
    )
    job = DirectedSearchJob(
        id="target-search-job",
        title=item.title,
        media_type=MediaType.tv,
        year=item.year,
        media_item_id=item.id,
        tmdb_id=item.tmdb_id,
        mode="upgrade",
        scope="episode",
        target_episode_id=episode.id,
        status=DirectedSearchJobStatus.queued,
        phase="排队等待",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    session.add_all([item, episode, job])
    await session.commit()

    class FakeTMDB:
        def __init__(self, _settings):
            pass

        async def details(self, _media_type: str, _tmdb_id: str):
            return {
                "id": 81133,
                "name": "延禧攻略",
                "original_name": "Story of Yanxi Palace",
                "first_air_date": "2018-07-19",
                "status": "Ended",
            }

    class FakeQuark(DirectQuarkAdapter):
        def __init__(self, *args, **kwargs):
            super().__init__(get_settings(), authenticated=False)

        async def list_share_video_files(self, _source, *, max_files=None):
            return [
                {
                    "fid": f"episode-{number}",
                    "parent_id": "root",
                    "file_name": f"延禧攻略.S01E{number:02d}.2160p.mp4",
                    "relative_path": f"延禧攻略/延禧攻略.S01E{number:02d}.2160p.mp4",
                    "size": number * 1024,
                }
                for number in (25, 26, 27)
            ]

    async def local(*_args, **_kwargs):
        return [
            SearchCandidate("延禧攻略 全70集 2018", f"https://pan.quark.cn/s/{index}", "local")
            for index in range(4)
        ]

    monkeypatch.setattr(directed_search, "TMDBClient", FakeTMDB)
    monkeypatch.setattr(directed_search, "DirectQuarkAdapter", FakeQuark)
    monkeypatch.setattr(directed_search, "search_local_candidates", local)

    await directed_search.run_directed_search_job(job.id, get_settings())

    rows = list(
        (
            await session.execute(
                select(DirectedSearchResult).where(
                    DirectedSearchResult.job_id == job.id
                )
            )
        ).scalars()
    )
    assert len(rows) == 4
    assert {row.filename for row in rows} == {"延禧攻略.S01E26.2160p.mp4"}
    assert all(set(json.loads(row.episode_map)) == {"1x26"} for row in rows)
    assert all(row.coverage_status == "complete" for row in rows)


@pytest.mark.asyncio
async def test_episode_apply_stages_new_copy_and_keeps_other_episodes_unchanged(
    session, monkeypatch: pytest.MonkeyPatch
):
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.config.settings import get_settings
    from internal.db.base import get_session_factory
    from internal.discovery import directed_search

    item = MediaItem(
        id="episode-replace-item",
        media_type=MediaType.tv,
        title="延禧攻略",
        year=2018,
        tmdb_id="81133",
    )
    target_episode = MediaEpisode(
        id="episode-replace-target",
        media_item_id=item.id,
        season_number=1,
        episode_number=26,
    )
    other_episode = MediaEpisode(
        id="episode-replace-other",
        media_item_id=item.id,
        season_number=1,
        episode_number=27,
    )
    old_file = MediaFile(
        id="episode-replace-old-file",
        media_item_id=item.id,
        episode_id=target_episode.id,
        filename="延禧攻略.S01E26.old.mp4",
        logical_path="STRM/电视剧/中国/延禧攻略/Season 1/延禧攻略.S01E26.strm",
        status=ItemStatus.active,
    )
    other_file = MediaFile(
        id="episode-replace-other-file",
        media_item_id=item.id,
        episode_id=other_episode.id,
        filename="延禧攻略.S01E27.keep.mp4",
        status=ItemStatus.active,
    )
    old_source = MediaSource(
        id="episode-replace-old-source",
        media_file_id=old_file.id,
        share_url="https://pan.quark.cn/s/old-episode",
        share_file_id="old-26",
    )
    old_copy = PersonalCopy(
        id="episode-replace-old-copy",
        media_file_id=old_file.id,
        source_id=old_source.id,
        quark_file_id="old-personal-26",
        status=CopyStatus.ready,
    )
    job = DirectedSearchJob(
        id="episode-replace-job",
        title=item.title,
        media_type=MediaType.tv,
        media_item_id=item.id,
        tmdb_id=item.tmdb_id,
        mode="upgrade",
        scope="episode",
        target_episode_id=target_episode.id,
        status=DirectedSearchJobStatus.success,
        phase="已完成",
        confirmation_token="episode-token",
        selected_result_ids=json.dumps(["episode-replace-result"]),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    target_map = {
        "1x26": {
            "fid": "new-26",
            "parent_id": "root",
            "filename": "延禧攻略.S01E26.2160p.mp4",
            "relative_path": "延禧攻略.S01E26.2160p.mp4",
            "size": 2 * 1024**3,
        }
    }
    result = DirectedSearchResult(
        id="episode-replace-result",
        job_id=job.id,
        share_url="https://pan.quark.cn/s/new-episode",
        candidate_title="延禧攻略 4K",
        share_file_id="new-26",
        filename="延禧攻略.S01E26.2160p.mp4",
        file_size=2 * 1024**3,
        parsed_specs=json.dumps({"resolution": "2160p / 4K", "codec": "H.265/HEVC"}),
        episode_map=json.dumps(target_map),
        coverage_status="complete",
        coverage_detail=json.dumps({"expected_total": 1, "found_total": 1, "missing_total": 0}),
        status=DirectedSearchResultStatus.verified,
    )
    session.add_all(
        [
            item,
            target_episode,
            other_episode,
            old_file,
            other_file,
            old_source,
            old_copy,
            job,
            result,
        ]
    )
    await session.commit()

    deleted_personal: list[str] = []

    class FakeAdapter(DirectQuarkAdapter):
        def __init__(self):
            super().__init__(get_settings(), authenticated=False)

        async def delete_personal_file(self, _ctx, file_id: str):
            deleted_personal.append(file_id)

    class FakeTransferService:
        def __init__(self, db, **_kwargs):
            self.db = db

        async def ensure_transferred(self, media_file_id: str, **_kwargs):
            source = (
                await self.db.execute(
                    select(MediaSource).where(MediaSource.media_file_id == media_file_id)
                )
            ).scalar_one()
            copy = PersonalCopy(
                media_file_id=media_file_id,
                source_id=source.id,
                quark_file_id="new-personal-26",
                status=CopyStatus.ready,
            )
            transfer = TransferJob(
                media_file_id=media_file_id,
                source_id=source.id,
                status=JobStatus.success,
                target_file_id="new-personal-26",
            )
            self.db.add_all([copy, transfer])
            await self.db.commit()
            return copy, transfer, None

    class FakeEmby:
        enabled = True

        def __init__(self, *_args, **_kwargs):
            pass

        async def has_active_playback(self, logical_paths=None):
            return False

        async def refresh_stream_info(self, *_args, **_kwargs):
            return {"ok": True}

        async def notify_media_updated(self, _paths):
            return {"ok": True, "updated": 1}

    class FakeGenerator:
        def __init__(self, *_args, **_kwargs):
            pass

        async def generate_all(self, **_kwargs):
            return SimpleNamespace(paths=[], strm_files=1)

    import internal.emby.client as emby_client
    import internal.generator.catalog_generator as catalog_generator
    import internal.transfer.service as transfer_service

    monkeypatch.setattr(directed_search, "get_quark_adapter", lambda _settings: FakeAdapter())
    monkeypatch.setattr(emby_client, "EmbyClient", FakeEmby)
    monkeypatch.setattr(catalog_generator, "CatalogGenerator", FakeGenerator)
    monkeypatch.setattr(transfer_service, "TransferService", FakeTransferService)

    from internal.discovery.directed_application import run_application

    settings = get_settings().model_copy(update={"quark_adapter_mode": "direct"})
    queued = await directed_search.apply_directed_search(
        job.id, result.id, "episode-token", settings,
    )
    assert queued["status"] == "queued"
    completed = await run_application(queued["id"], settings)
    assert completed["status"] == "success", completed
    applied = completed["result"]

    assert applied["scope"] == "episode"
    assert applied["episode_id"] == target_episode.id
    assert deleted_personal == ["old-personal-26"]
    factory = get_session_factory()
    async with factory() as verify:
        replaced = await verify.get(MediaFile, old_file.id)
        untouched = await verify.get(MediaFile, other_file.id)
        assert replaced is not None
        assert replaced.filename == "延禧攻略.S01E26.2160p.mp4"
        assert replaced.resolution == "2160p / 4K"
        assert replaced.health_status == "unknown"
        assert untouched is not None
        assert untouched.filename == "延禧攻略.S01E27.keep.mp4"
        ready = list(
            (
                await verify.execute(
                    select(PersonalCopy).where(
                        PersonalCopy.media_file_id == old_file.id,
                        PersonalCopy.status == CopyStatus.ready,
                    )
                )
            ).scalars()
        )
        assert len(ready) == 1
        assert ready[0].quark_file_id == "new-personal-26"
        sources = list(
            (
                await verify.execute(
                    select(MediaSource).where(MediaSource.media_file_id == old_file.id)
                )
            ).scalars()
        )
        assert len(sources) == 1
        assert sources[0].share_file_id == "new-26"


def test_series_priority_outranks_same_title_movie_remux_bundles():
    from internal.discovery.directed_search import _candidate_priority_key, _is_queryable_alias

    tv_2026 = SearchCandidate(
        "哈利波特 (2026) S01E01-E02 4K DV&HDR 内封简繁英字幕 更新02集",
        "https://pan.quark.cn/s/tv2026",
        "local",
    )
    movie_remux = SearchCandidate(
        "【标题】：哈利波特 全8部 4K原盘REMUX 国粤英三音 特效字幕",
        "https://pan.quark.cn/s/movie8",
        "local",
    )
    mega_bundle = SearchCandidate(
        "昆汀电影合集 4K 谍中谍1-8合集4K蓝光原盘 哈利波特系列超全合集",
        "https://pan.quark.cn/s/mega",
        "remote",
    )
    ordered = sorted(
        [mega_bundle, movie_remux, tv_2026],
        key=lambda row: _candidate_priority_key(row, media_type=MediaType.tv, year=2026),
        reverse=True,
    )
    assert ordered[0].share_url == tv_2026.share_url
    assert _is_queryable_alias("Harry Potter") is True
    assert _is_queryable_alias("哈利·波特与魔法石") is True
    assert _is_queryable_alias("Хари Потър и Философският камък") is False


@pytest.mark.asyncio
async def test_directed_search_series_local_4k_skips_remote_movie_bundle_storm(
    session, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, timedelta, timezone
    from adapters.quark.direct import DirectQuarkAdapter
    from internal.config.settings import get_settings
    from internal.discovery import directed_search

    item = MediaItem(
        id="hp-2026-item",
        media_type=MediaType.tv,
        title="哈利·波特",
        year=2026,
        tmdb_id="224377",
    )
    ep1 = MediaEpisode(
        id="hp-2026-ep1",
        media_item_id=item.id,
        season_number=1,
        episode_number=1,
        title="大难不死的男孩",
    )
    job = DirectedSearchJob(
        title="哈利·波特",
        media_type=MediaType.tv,
        year=2026,
        media_item_id=item.id,
        tmdb_id="224377",
        mode="repair",
        scope="episode",
        target_episode_id=ep1.id,
        status=DirectedSearchJobStatus.queued,
        phase="排队等待",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    session.add_all([item, ep1, job])
    await session.commit()

    class FakeTMDB:
        def __init__(self, settings):
            pass

        async def details(self, media_type: str, tmdb_id: str):
            return {
                "id": 224377,
                "name": "哈利·波特",
                "original_name": "Harry Potter",
                "first_air_date": "2026-12-25",
                "status": "Returning Series",
                "seasons": [{"season_number": 1, "episode_count": 2, "air_date": "2026-12-25"}],
                "alternative_titles": {"results": [{"title": "Хари Потър"}]},
            }

    class FakeQuark(DirectQuarkAdapter):
        def __init__(self, *args, **kwargs):
            super().__init__(get_settings(), authenticated=False)

        async def list_share_video_files(self, source, *, max_files=None):
            if source.share_url.endswith("/tv2026"):
                return [
                    {
                        "fid": "ep1-4k",
                        "parent_id": "0",
                        "file_name": "Harry.Potter.2026.S01E01.2160p.HMAX.WEB-DL.DV.HDR.mkv",
                        "relative_path": "Harry.Potter.2026.S01E01.2160p.HMAX.WEB-DL.DV.HDR.mkv",
                        "size": 8 * 1024**3,
                    }
                ]
            return [
                {
                    "fid": "movie-2001",
                    "parent_id": "0",
                    "file_name": "Harry.Potter.2001.2160p.REMUX.mkv",
                    "relative_path": "Harry.Potter.2001.2160p.REMUX.mkv",
                    "size": 65 * 1024**3,
                }
            ]

    remote_called = False

    class ForbiddenRemote:
        def __init__(self, *args, **kwargs):
            pass

        async def search_remote(self, title, year):
            nonlocal remote_called
            remote_called = True
            raise AssertionError("complete local 4K TV hit in repair mode must not query remote")

    async def local(*args, **kwargs):
        return [
            SearchCandidate("【标题】：哈利波特 全8部 4K原盘REMUX", f"https://pan.quark.cn/s/movie{i}", "local")
            for i in range(4)
        ] + [
            SearchCandidate("哈利波特 (2026) S01E01-E02 4K DV&HDR 更新02集", "https://pan.quark.cn/s/tv2026", "local"),
        ]

    monkeypatch.setattr(directed_search, "TMDBClient", FakeTMDB)
    monkeypatch.setattr(directed_search, "DirectQuarkAdapter", FakeQuark)
    monkeypatch.setattr(directed_search, "search_local_candidates", local)
    monkeypatch.setattr(directed_search, "IndependentSearchClient", ForbiddenRemote)

    await directed_search.run_directed_search_job(job.id, get_settings())
    await session.refresh(job)
    rows = (
        await session.execute(select(DirectedSearchResult).where(DirectedSearchResult.job_id == job.id))
    ).scalars().all()
    assert job.status == DirectedSearchJobStatus.success
    assert len(rows) == 1
    assert rows[0].share_url == "https://pan.quark.cn/s/tv2026"
    assert remote_called is False
