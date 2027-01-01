from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from adapters.quark.direct import DirectQuarkAdapter
from internal.common.leases import ActivityLease, RedisLease
from internal.config.settings import get_settings
from internal.db.base import get_session_factory
from internal.db.models import (
    CopyStatus, DirectedSearchApplication, DirectedSearchJob, DirectedSearchJobStatus,
    DirectedSearchResult, DirectedSearchResultStatus, ItemStatus, MediaEpisode, MediaFile,
    MediaItem, MediaSource, MediaType, PersonalCopy,
)
from internal.discovery import directed_application as application
from internal.discovery import directed_search


@pytest.mark.parametrize("context,filename", [
    ("功夫女足 （62集）", "功夫女足.mp4"),
    ("功夫女足 2026", "1.mp4"),
])
def test_old_verified_movie_results_cannot_apply_short_series(context, filename):
    job = SimpleNamespace(media_type=MediaType.movie, scope="item")
    result = DirectedSearchResult(candidate_title=context, filename=filename,
                                   relative_path=filename, coverage_status="complete",
                                   status=DirectedSearchResultStatus.verified)
    with pytest.raises(ValueError, match="短剧|分集"):
        application._validate_coverage(job, [result])


async def _episode_case(session, monkeypatch):
    settings = get_settings().model_copy(update={"quark_adapter_mode": "direct"})
    item = MediaItem(id="app-item", media_type=MediaType.tv, title="测试剧", tmdb_id="42")
    episode = MediaEpisode(id="app-episode", media_item_id=item.id, season_number=1, episode_number=1)
    old_file = MediaFile(id="app-old-file", media_item_id=item.id, episode_id=episode.id,
                         filename="测试剧.S01E01.old.mkv", status=ItemStatus.active)
    source = MediaSource(id="app-old-source", media_file_id=old_file.id,
                         share_url="https://pan.quark.cn/s/synthetic-old", share_file_id="old-share-file")
    copy = PersonalCopy(id="app-old-copy", media_file_id=old_file.id, source_id=source.id,
                        quark_file_id="old-personal-file", status=CopyStatus.ready)
    job = DirectedSearchJob(id="app-job", title=item.title, media_type=item.media_type,
                            tmdb_id=item.tmdb_id, media_item_id=item.id, mode="upgrade",
                            scope="episode", target_episode_id=episode.id,
                            confirmation_token="synthetic-confirmation", selected_result_ids='["app-result"]',
                            status=DirectedSearchJobStatus.success,
                            expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    result = DirectedSearchResult(id="app-result", job_id=job.id,
                                  share_url="https://pan.quark.cn/s/synthetic-new",
                                  candidate_title=item.title, filename="测试剧.S01E01.new.mkv",
                                  share_file_id="new-share-file", coverage_status="complete",
                                  status=DirectedSearchResultStatus.verified,
                                  episode_map=json.dumps({"1x1": {"fid": "new-share-file", "parent_id": "0",
                                                                  "filename": "测试剧.S01E01.new.mkv", "size": 1024}}))
    for entity in (item, episode, old_file, source, copy, job, result):
        session.add(entity)
        await session.flush()
    await session.commit()
    control = SimpleNamespace(settings=settings, job_id=job.id, result_id=result.id,
                              file_id=old_file.id, old_copy_id=copy.id, old_source_id=source.id,
                              transfer_calls=0, generated=0, refreshed=0, deleted=[],
                              transfer_failure=False, generate_failure=False, refresh_ok=True,
                              delete_failure=False, playing=False, after_refresh=None,
                              after_generate=None, stream_refresh_ok=True, stream_refreshed=0)

    class Adapter(DirectQuarkAdapter):
        def __init__(self):
            pass

        async def delete_personal_file(self, ctx, file_id):
            if control.delete_failure:
                raise OSError("synthetic delete failure")
            control.deleted.append(file_id)

    class Transfer:
        def __init__(self, db, **kwargs):
            self.db = db

        async def ensure_transferred(self, file_id, **kwargs):
            control.transfer_calls += 1
            if control.transfer_failure:
                raise OSError("synthetic transfer failure")
            existing = await self.db.scalar(select(PersonalCopy).where(
                PersonalCopy.media_file_id == file_id, PersonalCopy.status == CopyStatus.ready,
            ))
            if existing:
                return existing, None, None
            new_source = await self.db.scalar(select(MediaSource).where(MediaSource.media_file_id == file_id))
            new = PersonalCopy(media_file_id=file_id, source_id=new_source.id,
                               quark_file_id="new-personal-file", status=CopyStatus.ready)
            self.db.add(new)
            await self.db.commit()
            return new, None, None

    class Generator:
        def __init__(self, *args, **kwargs):
            pass

        async def generate_all(self, **kwargs):
            control.generated += 1
            if control.after_generate:
                await control.after_generate()
            return SimpleNamespace(paths=["STRM/电视剧/测试剧/Season 1/测试剧.S01E01.strm"],
                                   strm_files=1, errors=["synthetic generation failure"] if control.generate_failure else [])

    class Emby:
        enabled = True

        def __init__(self, *args, **kwargs):
            pass

        async def has_active_playback(self, logical_paths=None):
            return control.playing

        async def notify_media_updated(self, paths):
            control.refreshed += 1
            if control.after_refresh:
                await control.after_refresh()
            return {"ok": control.refresh_ok, "updated": 1}

        async def refresh_stream_info(self, logical_path, title):
            control.stream_refreshed += 1
            return {"ok": control.stream_refresh_ok, "updated": 1}

    import internal.emby.client
    import internal.generator.catalog_generator
    import internal.transfer.service
    monkeypatch.setattr(directed_search, "get_quark_adapter", lambda settings: Adapter())
    monkeypatch.setattr(internal.transfer.service, "TransferService", Transfer)
    monkeypatch.setattr(internal.generator.catalog_generator, "CatalogGenerator", Generator)
    monkeypatch.setattr(internal.emby.client, "EmbyClient", Emby)
    return control


async def _enqueue(control):
    return await application.enqueue_application(
        control.job_id, [control.result_id], "synthetic-confirmation", control.settings,
    )


@pytest.mark.asyncio
async def test_episode_upgrade_retries_stream_metadata_refresh_without_retransfer(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    c.stream_refresh_ok = False
    queued = await _enqueue(c)
    paused = await application.run_application(queued["id"], c.settings)
    assert paused["status"] == "partial" and paused["phase"] == "refresh"
    assert c.transfer_calls == 1 and c.deleted == []
    c.stream_refresh_ok = True
    await application.retry_application(queued["id"])
    assert (await application.run_application(queued["id"], c.settings))["status"] == "success"
    assert c.transfer_calls == 1 and c.stream_refreshed == 2


@pytest.mark.asyncio
async def test_confirmation_replay_is_idempotent_and_same_title_is_exclusive(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    first, replay = await asyncio.gather(_enqueue(c), _enqueue(c))
    assert first["id"] == replay["id"]
    assert first["status"] == "queued"
    await session.refresh(await session.get(DirectedSearchJob, c.job_id))
    assert (await session.get(DirectedSearchJob, c.job_id)).confirmation_token is None
    assert await session.scalar(select(func.count()).select_from(DirectedSearchApplication)) == 1
    assert await session.scalar(select(func.count()).select_from(MediaFile)) == 1
    competitor = DirectedSearchJob(id="competing-job", title="另一个搜索名称", media_type=MediaType.anime,
                                  tmdb_id="42", media_item_id="app-item", mode="upgrade", scope="item",
                                  confirmation_token="competing-confirmation", selected_result_ids='["competing-result"]',
                                  status=DirectedSearchJobStatus.success,
                                  expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    candidate = DirectedSearchResult(id="competing-result", job_id=competitor.id,
                                    share_url="https://pan.quark.cn/s/competing-synthetic",
                                    candidate_title="测试剧", filename="test.mkv", share_file_id="candidate",
                                    coverage_status="complete", status=DirectedSearchResultStatus.verified)
    session.add_all([competitor, candidate])
    await session.commit()
    with pytest.raises(ValueError, match="已有未完成"):
        await application.enqueue_application(competitor.id, [candidate.id], "competing-confirmation", c.settings)
    await session.refresh(competitor)
    assert competitor.confirmation_token == "competing-confirmation"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["cancelled", "expired", "wall-clock-expired", "running"])
async def test_invalid_job_state_cannot_consume_confirmation(session, monkeypatch, state):
    c = await _episode_case(session, monkeypatch)
    job = await session.get(DirectedSearchJob, c.job_id)
    if state == "wall-clock-expired":
        job.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    else:
        job.status = DirectedSearchJobStatus(state)
    await session.commit()
    with pytest.raises(ValueError):
        await _enqueue(c)
    assert await session.scalar(select(func.count()).select_from(DirectedSearchApplication)) == 0
    await session.refresh(job)
    assert job.confirmation_token == "synthetic-confirmation"


@pytest.mark.asyncio
async def test_api_queues_without_applying_and_preserves_history(client, auth_headers, session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    monkeypatch.setenv("QUARK_ADAPTER_MODE", "direct")
    get_settings.cache_clear()
    response = await client.post(f"/api/v1/directed-search/jobs/{c.job_id}/apply", headers=auth_headers,
                                 json={"result_ids": [c.result_id], "confirmation_token": "synthetic-confirmation"})
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    assert c.transfer_calls == c.generated == 0
    page = await client.get(f"/api/v1/directed-search/jobs/{c.job_id}", headers=auth_headers)
    assert page.json()["application"]["id"] == response.json()["id"]
    assert "confirmation_hash" not in page.json()["application"]
    cancelled = await client.post(f"/api/v1/directed-search/jobs/{c.job_id}/cancel", headers=auth_headers)
    assert cancelled.status_code == 409
    cleared = await client.delete("/api/v1/directed-search/jobs/history", headers=auth_headers)
    assert cleared.json() == {"deleted": 0, "active_retained": 1}
    repeated = await client.post(f"/api/v1/directed-search/jobs/{c.job_id}/apply-preview", headers=auth_headers,
                                json={"result_ids": [c.result_id]})
    assert repeated.status_code == 409


@pytest.mark.asyncio
async def test_cancel_invalidates_existing_preview(client, auth_headers, session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    cancelled = await client.post(f"/api/v1/directed-search/jobs/{c.job_id}/cancel", headers=auth_headers)
    assert cancelled.status_code == 200
    with pytest.raises(ValueError):
        await _enqueue(c)
    preview = await client.post(f"/api/v1/directed-search/jobs/{c.job_id}/apply-preview", headers=auth_headers,
                               json={"result_ids": [c.result_id]})
    assert preview.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,phase", [("generate_failure", "generate"), ("refresh_ok", "refresh"),
                                          ("delete_failure", "cleanup")])
async def test_publication_failure_resumes_without_reapplying_catalog(session, monkeypatch, failure, phase):
    c = await _episode_case(session, monkeypatch)
    setattr(c, failure, failure != "refresh_ok")
    queued = await _enqueue(c)
    paused = await application.run_application(queued["id"], c.settings)
    assert paused["status"] == "partial", paused
    assert paused["phase"] == phase
    assert paused["next_retry_at"] is not None
    assert c.deleted == []
    async with get_session_factory()() as verify:
        assert (await verify.get(DirectedSearchResult, c.result_id)).status == DirectedSearchResultStatus.verified
        assert await verify.get(PersonalCopy, c.old_copy_id) is not None
        assert (await verify.get(MediaFile, c.file_id)).filename.endswith(".new.mkv")
        assert await verify.scalar(select(func.count()).select_from(MediaFile)) == 1
    setattr(c, failure, failure == "refresh_ok")
    await application.retry_application(queued["id"])
    completed = await application.run_application(queued["id"], c.settings)
    assert completed["status"] == "success", completed
    assert c.transfer_calls == 1
    assert c.generated == (2 if phase == "generate" else 1)
    assert c.deleted == ["old-personal-file"]
    # A completed operation is also replay-safe after its confirmation was consumed.
    assert (await _enqueue(c))["id"] == queued["id"]
    await application.run_application(queued["id"], c.settings)
    assert c.deleted == ["old-personal-file"]
    async with get_session_factory()() as verify:
        assert (await verify.get(DirectedSearchResult, c.result_id)).status == DirectedSearchResultStatus.applied
        assert await verify.get(PersonalCopy, c.old_copy_id) is None
        assert await verify.get(MediaSource, c.old_source_id) is None
        assert (await verify.get(DirectedSearchApplication, queued["id"])).active_key is None


@pytest.mark.asyncio
async def test_transfer_failure_retains_old_source_and_reuses_staging_on_retry(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    c.transfer_failure = True
    queued = await _enqueue(c)
    paused = await application.run_application(queued["id"], c.settings)
    assert paused["status"] == "partial"
    assert paused["phase"] == "transfer"
    async with get_session_factory()() as verify:
        assert (await verify.get(MediaFile, c.file_id)).filename.endswith(".old.mkv")
        assert (await verify.get(PersonalCopy, c.old_copy_id)).status == CopyStatus.ready
        assert await verify.scalar(select(func.count()).select_from(MediaFile)) == 2
        staged_id = json.loads((await verify.get(DirectedSearchApplication, queued["id"])).state)["staged_file_id"]
    c.transfer_failure = False
    await application.retry_application(queued["id"])
    assert (await application.run_application(queued["id"], c.settings))["status"] == "success"
    async with get_session_factory()() as verify:
        assert await verify.scalar(select(func.count()).select_from(MediaFile)) == 1
        assert await verify.get(MediaFile, staged_id) is None
        assert await verify.get(MediaFile, c.file_id) is not None


@pytest.mark.asyncio
async def test_playback_started_during_refresh_defers_cleanup_and_preserves_copy(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    activity = ActivityLease(None, f"playback:active:{c.file_id}", allow_local=True)
    c.after_refresh = activity.acquire
    queued = await _enqueue(c)
    try:
        paused = await application.run_application(queued["id"], c.settings)
        assert paused["status"] == "partial", paused
        assert paused["phase"] == "cleanup"
        assert c.deleted == []
        async with get_session_factory()() as verify:
            assert await verify.get(PersonalCopy, c.old_copy_id) is not None
    finally:
        await activity.release()
    c.after_refresh = None
    await application.retry_application(queued["id"])
    assert (await application.run_application(queued["id"], c.settings))["status"] == "success"
    assert c.generated == c.refreshed == 1
    assert c.deleted == ["old-personal-file"]


@pytest.mark.asyncio
async def test_application_lease_prevents_duplicate_worker_and_expiry_keeps_work(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    queued = await _enqueue(c)
    lease = RedisLease(None, f"directed-application:{queued['id']}", allow_local=True)
    await lease.acquire()
    try:
        assert await application.run_application(queued["id"], c.settings) is None
        assert c.transfer_calls == 0
    finally:
        await lease.release()
    job = await session.get(DirectedSearchJob, c.job_id)
    job.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()
    assert await directed_search.expire_directed_jobs(session) == 0
    await session.commit()
    assert await application.recover_pending_directed_applications(c.settings) == 1
    async with get_session_factory()() as verify:
        assert (await verify.get(DirectedSearchApplication, queued["id"])).status == "success"


@pytest.mark.asyncio
async def test_shared_ready_cloud_file_is_not_deleted(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    unrelated = MediaFile(id="unrelated-file", media_item_id="app-item", filename="other.mkv")
    shared = PersonalCopy(id="shared-copy", media_file_id=unrelated.id,
                          quark_file_id="old-personal-file", status=CopyStatus.ready)
    session.add_all([unrelated, shared])
    await session.commit()
    queued = await _enqueue(c)
    completed = await application.run_application(queued["id"], c.settings)
    assert completed["status"] == "success", completed
    assert c.deleted == []
    async with get_session_factory()() as verify:
        assert (await verify.get(PersonalCopy, shared.id)).status == CopyStatus.ready


@pytest.mark.asyncio
async def test_interrupted_worker_resumes_from_committed_phase(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    queued = await _enqueue(c)
    transfer = application._transfer_episode

    async def interrupted(*args, **kwargs):
        await transfer(*args, **kwargs)
        raise asyncio.CancelledError()

    monkeypatch.setattr(application, "_transfer_episode", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await application.run_application(queued["id"], c.settings)
    async with get_session_factory()() as verify:
        row = await verify.get(DirectedSearchApplication, queued["id"])
        assert row.status == "running"
        assert row.phase == "catalog"
        assert (await verify.get(MediaFile, c.file_id)).filename.endswith(".old.mkv")
    monkeypatch.setattr(application, "_transfer_episode", transfer)
    assert await application.recover_pending_directed_applications(c.settings) == 1
    assert c.transfer_calls == 1
    assert c.deleted == ["old-personal-file"]


@pytest.mark.asyncio
async def test_old_owner_cannot_advance_or_mark_new_owner_failed(session, monkeypatch):
    from internal.common.leases import LeaseLost

    c = await _episode_case(session, monkeypatch)
    queued = await _enqueue(c)

    async def takeover():
        async with get_session_factory()() as other:
            row = await other.get(DirectedSearchApplication, queued["id"])
            row.run_owner = "different-executor"
            row.error = "new owner marker"
            await other.commit()

    c.after_generate = takeover
    with pytest.raises(LeaseLost):
        await application.run_application(queued["id"], c.settings)
    async with get_session_factory()() as verify:
        row = await verify.get(DirectedSearchApplication, queued["id"])
        assert row.run_owner == "different-executor"
        assert row.phase == "generate"
        assert row.status == "running"
        assert row.error == "new owner marker"
        assert await verify.get(PersonalCopy, c.old_copy_id) is not None
    assert c.deleted == []


@pytest.mark.asyncio
async def test_abandon_unpublished_work_releases_title_and_defers_staged_cleanup(client, auth_headers, session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    c.playing = True
    queued = await _enqueue(c)
    paused = await application.run_application(queued["id"], c.settings)
    assert paused["phase"] == "catalog"
    assert paused["status"] == "partial"
    assert paused["can_cancel"] is True
    c.playing = False
    cancelled = await application.abandon_application(queued["id"], c.settings)
    assert cancelled["status"] == "cancelled"
    assert cancelled["can_retry"] is False
    assert c.deleted == []
    assert (await application.run_application(queued["id"], c.settings))["status"] == "cancelled"
    assert (await application.retry_application(queued["id"]))["status"] == "cancelled"
    assert await application.recover_pending_directed_applications(c.settings) == 0
    assert c.transfer_calls == 1
    async with get_session_factory()() as verify:
        row = await verify.get(DirectedSearchApplication, queued["id"])
        assert row.active_key is None
        staged_id = json.loads(row.state)["staged_file_id"]
        assert (await verify.get(MediaFile, staged_id)).status == ItemStatus.invalid
        staged_copy = await verify.scalar(select(PersonalCopy).where(PersonalCopy.media_file_id == staged_id))
        assert staged_copy.status == CopyStatus.missing
        assert staged_copy.cleanup_pending is True
        assert (await verify.get(PersonalCopy, c.old_copy_id)).status == CopyStatus.ready
        assert (await verify.get(MediaFile, c.file_id)).filename.endswith(".old.mkv")
    preview = await client.post(f"/api/v1/directed-search/jobs/{c.job_id}/apply-preview", headers=auth_headers,
                               json={"result_ids": [c.result_id]})
    assert preview.status_code == 200, preview.text
    next_job = await application.enqueue_application(c.job_id, [c.result_id],
                                                     preview.json()["confirmation_token"], c.settings)
    assert next_job["id"] != queued["id"]


@pytest.mark.asyncio
async def test_published_partial_application_cannot_be_abandoned(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    c.generate_failure = True
    queued = await _enqueue(c)
    paused = await application.run_application(queued["id"], c.settings)
    assert paused["phase"] == "generate"
    assert paused["can_cancel"] is False
    with pytest.raises(ValueError, match="开始发布"):
        await application.abandon_application(queued["id"], c.settings)
    async with get_session_factory()() as verify:
        row = await verify.get(DirectedSearchApplication, queued["id"])
        assert row.active_key is not None
        assert row.phase == "generate"


@pytest.mark.asyncio
async def test_application_only_checks_playback_for_affected_paths(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    file = await session.get(MediaFile, c.file_id)
    file.logical_path = "STRM/电视剧/测试剧/Season 1/测试剧.S01E01.strm"
    await session.commit()
    checked = []

    class Emby:
        enabled = True

        def __init__(self, settings):
            pass

        async def has_active_playback(self, logical_paths=None):
            checked.append(logical_paths)
            return logical_paths is None  # An unrelated title is playing.

    import internal.emby.client
    monkeypatch.setattr(internal.emby.client, "EmbyClient", Emby)
    async with application._protect_files([c.file_id], c.settings, None):
        pass
    assert checked == [{file.logical_path}]
    async with application._protect_files([], c.settings, None):
        pass
    assert len(checked) == 1
    file.logical_path = None
    await session.commit()
    with pytest.raises(application.ApplicationDeferred, match="播放会话"):
        async with application._protect_files([c.file_id], c.settings, None):
            pass


@pytest.mark.asyncio
async def test_unobservable_redirect_playback_defers_resource_application(session, monkeypatch):
    c = await _episode_case(session, monkeypatch)
    copy = await session.get(PersonalCopy, c.old_copy_id)
    copy.last_played_at = datetime.now(timezone.utc) - timedelta(days=1)
    await session.commit()

    class Emby:
        enabled = False

        def __init__(self, settings):
            pass

        async def has_active_playback(self, logical_paths=None):
            return False

    import internal.emby.client
    monkeypatch.setattr(internal.emby.client, "EmbyClient", Emby)
    queued = await _enqueue(c)
    paused = await application.run_application(queued["id"], c.settings)
    assert paused["status"] == "partial"
    assert paused["phase"] == "catalog"
    assert "直连播放" in paused["error"]
    async with get_session_factory()() as verify:
        assert (await verify.get(PersonalCopy, c.old_copy_id)).status == CopyStatus.ready
        assert (await verify.get(MediaFile, c.file_id)).filename.endswith(".old.mkv")


@pytest.mark.asyncio
async def test_abandon_reports_coordination_outage_without_changing_application(client, auth_headers, session, monkeypatch):
    from internal.common.leases import LeaseUnavailable

    c = await _episode_case(session, monkeypatch)
    c.transfer_failure = True
    queued = await _enqueue(c)
    assert (await application.run_application(queued["id"], c.settings))["status"] == "partial"

    async def unavailable():
        raise LeaseUnavailable("synthetic coordination outage")

    import internal.common.redis
    monkeypatch.setattr(internal.common.redis, "get_redis_client", unavailable)
    response = await client.post(f"/api/v1/directed-search/applications/{queued['id']}/cancel", headers=auth_headers)
    assert response.status_code == 503
    async with get_session_factory()() as verify:
        row = await verify.get(DirectedSearchApplication, queued["id"])
        assert row.status == "partial" and row.active_key is not None


@pytest.mark.asyncio
async def test_rejected_share_cannot_be_enqueued_or_published_from_stale_result(session, monkeypatch):
    from internal.db.models import ResourceRejection
    c = await _episode_case(session, monkeypatch)
    rejection = ResourceRejection(media_type=MediaType.tv, tmdb_id="42",
                                  share_url="https://pan.quark.cn/s/synthetic-new", reason="人工确认身份错误")
    session.add(rejection)
    await session.commit()
    with pytest.raises(ValueError, match="人工确认"):
        await _enqueue(c)
    await session.delete(rejection)
    await session.commit()
    queued = await _enqueue(c)
    session.add(ResourceRejection(media_type=MediaType.tv, tmdb_id="42",
                                 share_url="https://pan.quark.cn/s/synthetic-new", reason="确认后发现错误"))
    await session.commit()
    result = await application.run_application(queued["id"], c.settings)
    assert result["status"] == "failed" and "人工确认" in result["error"]
    await session.refresh(await session.get(MediaSource, c.old_source_id))
    assert (await session.get(MediaSource, c.old_source_id)).status.value == "available"
    assert c.generated == 0 and c.deleted == []
