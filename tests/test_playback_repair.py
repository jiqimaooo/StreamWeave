from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from starlette.responses import JSONResponse

from adapters.quark.base import ShareFile, Source
from internal.catalog.importer import DemoCatalogImporter
from internal.config.settings import get_settings
from internal.db.models import (
    ItemStatus, MediaFile, MediaSource, PlaybackRepairJob, SourceStatus, TaskState,
)
from internal.playback.repair import enqueue_playback_repair, next_repair_id, process_playback_repair, _verify_playback_response
from internal.transfer.service import TransferService


@pytest.fixture(autouse=True)
def playback_route_probe(monkeypatch):
    import internal.playback.repair as repair
    monkeypatch.setattr(repair, "_verify_playback_response", AsyncMock())


async def _seed(session):
    await DemoCatalogImporter(session, get_settings().seed_path).import_data()
    await session.commit()


@pytest.mark.asyncio
async def test_repeated_failures_share_one_persistent_job_and_preserve_backoff(session):
    await _seed(session)
    first = await enqueue_playback_repair("mf_test_001", "upstream_502")
    assert first == await enqueue_playback_repair("mf_test_001", "upstream_502")
    row = await session.get(PlaybackRepairJob, first)
    row.status = "retry"
    row.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    await session.commit()
    assert first == await enqueue_playback_repair("mf_test_001", "upstream_502")
    await session.refresh(row)
    assert row.status == "retry"
    assert await next_repair_id(session) is None
    assert await session.scalar(select(func.count()).select_from(PlaybackRepairJob)) == 1


@pytest.mark.asyncio
async def test_priority_current_then_whole_title_independent_of_bulk_pause(session, monkeypatch):
    import internal.playback.repair as repair
    await _seed(session)
    session.add(TaskState(key="catalog_supplement", label="补库", paused=True))
    await session.commit()
    job_id = await enqueue_playback_repair("mf_test_001", "502")
    calls = []

    async def current(*args):
        calls.append("current")
        return {"current_repaired": True}

    async def audit(*args):
        calls.append("audit")
        return {"audited_files": 3, "missing_file_ids": [], "unverified_shares": 0}

    monkeypatch.setattr(repair, "_repair_current", current)
    monkeypatch.setattr(repair, "_audit_title", audit)
    await process_playback_repair(job_id, get_settings(), None)
    await session.refresh(await session.get(PlaybackRepairJob, job_id))
    row = await session.get(PlaybackRepairJob, job_id)
    assert row.phase == "audit" and row.status == "queued"
    assert calls == ["current"]
    await process_playback_repair(job_id, get_settings(), None)
    await session.refresh(row)
    assert calls == ["current", "audit"]
    assert row.status == "success"
    assert (await session.get(TaskState, "catalog_supplement")).paused is True


@pytest.mark.asyncio
async def test_pending_current_entry_runs_before_older_whole_title_audit(session):
    await _seed(session)
    first = await enqueue_playback_repair("mf_test_001", "502")
    first_row = await session.get(PlaybackRepairJob, first)
    first_row.phase = "audit"
    await session.commit()
    other_file = await session.scalar(select(MediaFile).where(MediaFile.id != "mf_test_001", MediaFile.status == ItemStatus.active))
    second = await enqueue_playback_repair(other_file.id, "502")
    assert await next_repair_id(session) == second


@pytest.mark.asyncio
async def test_worker_exception_is_durable_retry_and_does_not_replace_resources(session, monkeypatch):
    import internal.playback.repair as repair
    await _seed(session)
    job_id = await enqueue_playback_repair("mf_test_001", "502")
    monkeypatch.setattr(repair, "_repair_current", AsyncMock(side_effect=TimeoutError("provider timeout")))
    before = (await session.get(MediaFile, "mf_test_001")).filename
    await process_playback_repair(job_id, get_settings(), None)
    row = await session.get(PlaybackRepairJob, job_id)
    await session.refresh(row)
    assert row.status == "retry" and row.phase == "current"
    assert row.attempts == 1
    assert row.next_retry_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
    assert (await session.get(MediaFile, "mf_test_001")).filename == before


@pytest.mark.parametrize("wrong_candidate", [False, True])
async def test_retry_searches_again_after_empty_or_wrong_identity_results(session, monkeypatch, wrong_candidate):
    import internal.playback.repair as repair
    from internal.db.models import DirectedSearchJob, DirectedSearchResult, MediaItem, MediaType
    item = MediaItem(id="item", title="正确电影", year=2026, tmdb_id="123", media_type=MediaType.movie)
    session.add(item)
    await session.flush()
    session.add(MediaFile(id="file", media_item_id=item.id, filename="旧资源.mp4"))
    await session.commit()
    job_id = await enqueue_playback_repair("file", "502")
    async def search(search_id, settings):
        async with repair.get_session_factory()() as worker:
            job = await worker.get(DirectedSearchJob, search_id)
            job.status = repair.DirectedSearchJobStatus.partial
            if wrong_candidate:
                worker.add(DirectedSearchResult(job_id=search_id, share_url="https://pan.quark.cn/s/wrong",
                    candidate_title="错误电影 2001", filename="错误电影.2001.mp4", share_file_id="wrong"))
            await worker.commit()
    run = AsyncMock(side_effect=search)
    monkeypatch.setattr(repair, "run_directed_search_job", run)
    monkeypatch.setattr(repair.TransferService, "get_ready_copy", AsyncMock(return_value=None))
    monkeypatch.setattr(repair.TMDBClient, "details", AsyncMock(return_value={"title": item.title, "release_date": "2026-01-01"}))
    for attempt in range(2):
        await process_playback_repair(job_id, get_settings(), None)
        row = await session.get(PlaybackRepairJob, job_id)
        await session.refresh(row)
        assert row.status == "retry" and row.search_job_id is None
        row.next_retry_at = datetime.now(timezone.utc)
        await session.commit()
    assert run.await_count == 2
    assert await session.scalar(select(func.count()).select_from(DirectedSearchJob)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status,queued", [(500, True), (502, True), (504, True), (401, False), (404, False), (503, False)])
async def test_playback_error_queues_repair_without_waiting_for_search(client, session, monkeypatch, status, queued):
    import apps.api.routes.playback as playback
    await _seed(session)
    monkeypatch.setattr(playback, "_play_response", AsyncMock(return_value=JSONResponse(status_code=status, content={"detail": "failed"})))
    response = await client.get("/api/v1/play/mf_test_001", params={"token": "TEST_PLAY_TOKEN"})
    assert response.status_code == status
    assert bool(await session.scalar(select(PlaybackRepairJob.id))) is queued


@pytest.mark.asyncio
async def test_confirmed_share_expiry_invalidates_sibling_bindings_but_file_loss_does_not(session):
    await _seed(session)
    source = await session.get(MediaSource, "ms_demo_001_primary")
    sibling_file = await session.scalar(select(MediaFile).where(MediaFile.id != source.media_file_id))
    sibling = MediaSource(media_file_id=sibling_file.id, provider=source.provider,
                          share_url=source.share_url, share_id=source.share_id, status=SourceStatus.available)
    other = MediaSource(media_file_id=sibling_file.id, provider=source.provider,
                        share_url="https://pan.quark.cn/s/unrelated", status=SourceStatus.available)
    session.add_all([sibling, other])
    await session.commit()
    service = TransferService(session, settings=get_settings())
    calls = []

    async def check(ctx, value):
        calls.append(value.share_file_id)
        return ShareFile("", "", available=False, message="好友已取消了分享")

    service.adapter.check_share_file = check
    await service._invalidate_source_if_confirmed(source, Source(share_file_id="episode2"), "share expired")
    assert sibling.status == SourceStatus.invalid
    assert other.status == SourceStatus.available
    assert calls == ["episode2", None]
    source.status = sibling.status = SourceStatus.available
    await session.commit()

    async def file_only(ctx, value):
        return ShareFile("", "", available=not bool(value.share_file_id), message="file not found" if value.share_file_id else "ok")

    service.adapter.check_share_file = file_only
    await service._invalidate_source_if_confirmed(source, Source(share_file_id="episode2"), "404 file missing")
    assert source.status == SourceStatus.invalid
    assert sibling.status == SourceStatus.available


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tv", "movie"])
@pytest.mark.parametrize("validation_status", ["valid", "unknown"])
async def test_real_replacement_validates_container_before_preserving_original_entry(session, monkeypatch, kind, validation_status):
    import json
    from contextlib import asynccontextmanager
    from adapters.quark.base import MediaValidation
    from adapters.quark.mock import MockQuarkAdapter
    from internal.db.models import CopyStatus, MediaEpisode, MediaItem, MediaType, PersonalCopy
    import internal.playback.repair as repair

    item = MediaItem(id="repair-item", media_type=MediaType(kind), title="正确作品", year=2026, tmdb_id="123")
    episode = MediaEpisode(id="repair-episode", media_item_id=item.id, season_number=1, episode_number=2) if kind == "tv" else None
    file = MediaFile(id="repair-entry", media_item_id=item.id, episode_id=episode.id if episode else None,
                     filename="错误版本.2016.mp4", logical_path="STRM/正确作品.strm", status=ItemStatus.active)
    session.add_all([item, file, *([episode] if episode else [])])
    await session.flush()
    old_source = MediaSource(id="old-source", media_file_id=file.id, provider="quark", status=SourceStatus.available)
    old_copy = PersonalCopy(id="old-ready-copy", media_file_id=file.id, source_id=old_source.id,
                            quark_file_id="old-personal-file", status=CopyStatus.ready)
    session.add_all([old_source, old_copy])
    await session.commit()
    original_get_copy = repair.TransferService.get_ready_copy

    async def existing_copy(service, file_id, **kwargs):
        if file_id == file.id:
            return await service.session.get(PersonalCopy, old_copy.id)
        return await original_get_copy(service, file_id, **kwargs)
    monkeypatch.setattr(repair.TransferService, "get_ready_copy", existing_copy)
    job_id = await enqueue_playback_repair(file.id, "502")
    video = {"fid": "correct-video", "parent_id": "root", "filename": "正确作品.2026.S01E02.mp4" if episode else "正确作品.2026.mp4",
             "relative_path": "正确作品.2026.S01E02.mp4" if episode else "正确作品.2026.mp4", "size": 1024}
    candidate = SimpleNamespace(share_url="https://pan.quark.cn/s/correct", share_id="correct", candidate_title="正确作品 2026",
                                share_file_id=video["fid"], share_parent_id="root", filename=video["filename"], relative_path=video["relative_path"],
                                file_size=1024, episode_map=json.dumps({"1x2": video}) if episode else None)
    monkeypatch.setattr(repair, "_search_results", AsyncMock(return_value=[candidate]))
    monkeypatch.setattr(repair.TMDBClient, "details", AsyncMock(return_value={"name": item.title, "title": item.title, "first_air_date": "2026-01-01", "release_date": "2026-01-01"}))
    monkeypatch.setattr(MockQuarkAdapter, "validate_personal_file", AsyncMock(return_value=MediaValidation(validation_status, "个人文件播放地址暂不可用（HTTP 403）" if validation_status == "unknown" else "ok")))
    monkeypatch.setattr(repair.EmbyClient, "notify_media_updated", AsyncMock(return_value={"ok": True}))

    @asynccontextmanager
    async def not_playing(*args):
        yield []
    monkeypatch.setattr(repair, "_protect_files", not_playing)
    await process_playback_repair(job_id, get_settings(), None)
    await session.refresh(file)
    row = await session.get(PlaybackRepairJob, job_id)
    await session.refresh(row)
    if validation_status == "unknown":
        assert row.phase == "current" and row.status == "retry"
        assert "HTTP 403" in row.error
        assert file.filename == "错误版本.2016.mp4"
        assert (await session.get(PersonalCopy, old_copy.id)).status == CopyStatus.ready
        return
    assert row.phase == "audit" and row.status == "queued", row.error
    assert file.id == "repair-entry" and file.logical_path == "STRM/正确作品.strm"
    assert file.filename == video["filename"]
    copies = list((await session.scalars(select(PersonalCopy).where(PersonalCopy.media_file_id == file.id, PersonalCopy.status == CopyStatus.ready))).all())
    assert len(copies) == 1
    assert copies[0].source_id is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_only", [False, True])
async def test_whole_title_audit_replaces_bad_siblings_and_keeps_unknown_shares(session, monkeypatch, resource_only):
    import json
    from types import SimpleNamespace
    from adapters.quark.base import ShareFile
    from internal.db.models import MediaEpisode, MediaItem, MediaType, SearchIndexEntry
    import internal.playback.repair as repair
    item = MediaItem(id="audit-item", media_type=MediaType.tv, title="九门", year=2026, tmdb_id="271016")
    session.add(item)
    for number, share in [(1, "good"), (2, "expired"), (3, "timeout")]:
        ep = MediaEpisode(id=f"ep-{number}", media_item_id=item.id, season_number=1, episode_number=number)
        mf = MediaFile(id=f"file-{number}", media_item_id=item.id, episode_id=ep.id, filename=f"九门.2026.S01E{number:02d}.mp4")
        session.add_all([ep, mf, MediaSource(id=f"source-{number}", media_file_id=mf.id, provider="quark", share_url=f"https://pan.quark.cn/s/{share}", share_file_id=f"fid-{number}", status=SourceStatus.available),
                         SearchIndexEntry(share_url=f"https://pan.quark.cn/s/{share}", raw_title="九门 2026", normalized_text="九门2026")])
    await session.commit()
    job_id = await enqueue_playback_repair("file-1", "502", resource_only=resource_only)
    row = await session.get(PlaybackRepairJob, job_id)
    row.phase = "audit"
    await session.commit()
    monkeypatch.setattr(repair.TMDBClient, "details", AsyncMock(return_value={"name": "九门", "first_air_date": "2026-07-30"}))

    async def listing(self, source, **kwargs):
        if source.share_url.endswith("expired"):
            raise RuntimeError("好友已取消了分享")
        if source.share_url.endswith("timeout"):
            raise TimeoutError("network timeout")
        return [{"fid": "fid-1", "file_name": "九门.2026.S01E01.mp4", "relative_path": "九门.2026.S01E01.mp4"}]
    monkeypatch.setattr(repair.DirectQuarkAdapter, "list_share_video_files", listing)
    monkeypatch.setattr(repair.DirectQuarkAdapter, "check_share_file", AsyncMock(return_value=ShareFile("", "", available=False, message="好友已取消了分享")))
    candidate = SimpleNamespace(share_url="https://pan.quark.cn/s/replacement", share_id="replacement", candidate_title="九门 2026 全30集",
                                episode_map=json.dumps({"1x2": {"fid": "new-2", "filename": "九门.2026.S01E02.mp4", "relative_path": "九门.2026.S01E02.mp4", "size": 1024}}))
    monkeypatch.setattr(repair, "_search_results", AsyncMock(return_value=[candidate]))
    await process_playback_repair(job_id, get_settings(), None)
    await session.refresh(row)
    await session.refresh(await session.get(MediaSource, "source-2"))
    await session.refresh(await session.get(MediaSource, "source-3"))
    assert (await session.get(MediaSource, "source-2")).status == SourceStatus.invalid
    assert (await session.get(MediaSource, "source-3")).status == SourceStatus.available
    assert await session.scalar(select(MediaSource.id).where(MediaSource.media_file_id == "file-2", MediaSource.share_file_id == "new-2"))
    assert bool(await session.scalar(select(PlaybackRepairJob.id).where(PlaybackRepairJob.media_file_id == "file-2"))) is not resource_only
    assert row.status == "retry" and row.phase == "audit"
    assert json.loads(row.result)["unverified_shares"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_fails", [False, True])
async def test_playback_failure_promotes_queued_and_running_source_only_audits(session, monkeypatch, audit_fails):
    import internal.playback.repair as repair
    await _seed(session)
    jid = await enqueue_playback_repair("mf_test_001", "巡检", resource_only=True)
    row = await session.get(PlaybackRepairJob, jid)
    assert row.phase == "audit"
    assert jid == await enqueue_playback_repair("mf_test_001", "500")
    await session.refresh(row)
    assert row.phase == "current"
    row.status, row.phase, row.result = "queued", "audit", '{"resource_only":true}'
    await session.commit()

    async def audit(*args):
        await enqueue_playback_repair("mf_test_001", "500 during audit")
        if audit_fails:
            raise RuntimeError("background search timed out")
        return {"audited_files": 1}

    monkeypatch.setattr(repair, "_audit_title", audit)
    await process_playback_repair(jid, get_settings(), None)
    await session.refresh(row)
    assert row.phase == "current" and row.status == "queued"


@pytest.mark.asyncio
async def test_new_failure_reopens_completed_repair_and_worker_resumes_after_restart(session, monkeypatch):
    import internal.playback.repair as repair
    await _seed(session)
    job_id = await enqueue_playback_repair("mf_test_001", "502")
    row = await session.get(PlaybackRepairJob, job_id)
    row.status = "success"
    row.next_retry_at = datetime.now(timezone.utc) + timedelta(minutes=2)
    await session.commit()
    assert await enqueue_playback_repair("mf_test_001", "another 502") == job_id
    await session.refresh(row)
    assert row.status == "queued" and row.phase == "current"
    row.status, row.run_owner = "running", "dead-worker"
    row.next_retry_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await session.commit()
    monkeypatch.setattr(repair, "_repair_current", AsyncMock(return_value={"current_repaired": True}))
    await process_playback_repair(job_id, get_settings(), None)
    await session.refresh(row)
    assert row.phase == "audit" and row.status == "queued"
    assert row.run_owner != "dead-worker"


@pytest.mark.asyncio
async def test_sibling_repairs_do_not_recursively_repeat_whole_title_audit(session, monkeypatch):
    import internal.playback.repair as repair
    await _seed(session)
    job_id = await enqueue_playback_repair("mf_test_001", "whole title audit", audit_title=False)
    monkeypatch.setattr(repair, "_repair_current", AsyncMock(return_value={"current_repaired": True}))
    audit = AsyncMock()
    monkeypatch.setattr(repair, "_audit_title", audit)
    await process_playback_repair(job_id, get_settings(), None)
    row = await session.get(PlaybackRepairJob, job_id)
    assert row.status == "success" and row.phase == "done"
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unfixed_api_error_is_not_reported_as_repaired(session, monkeypatch):
    import internal.playback.repair as repair
    await _seed(session)
    job_id = await enqueue_playback_repair("mf_test_001", "500")
    monkeypatch.setattr(repair, "_repair_current", AsyncMock(return_value={"current_repaired": True}))
    monkeypatch.setattr(repair, "_verify_playback_response", AsyncMock(side_effect=RuntimeError("API still returns HTTP 500")))
    audit = AsyncMock()
    monkeypatch.setattr(repair, "_audit_title", audit)
    await process_playback_repair(job_id, get_settings(), None)
    row = await session.get(PlaybackRepairJob, job_id)
    assert row.status == "retry" and row.phase == "current"
    assert "500" in row.error
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [206, 500, 502])
async def test_verification_requests_actual_playback_route_and_rejects_errors(monkeypatch, status):
    import httpx
    import internal.playback.repair as repair
    create_client = httpx.AsyncClient
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(status, content=b"video" * 1024)
    monkeypatch.setattr(repair.httpx, "AsyncClient", lambda **kwargs: create_client(transport=httpx.MockTransport(respond), **kwargs))
    if status == 206:
        await _verify_playback_response(get_settings(), "mf_test_001")
    else:
        with pytest.raises(RuntimeError, match=f"HTTP {status}"):
            await _verify_playback_response(get_settings(), "mf_test_001")
    assert requests[0].url.path == "/api/v1/play/mf_test_001"
    assert requests[0].url.params["token"] == "TEST_PLAY_TOKEN"
    assert requests[0].headers["Range"] == "bytes=0-4095"
