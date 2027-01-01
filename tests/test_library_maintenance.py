import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget, CatalogTargetStatus, MediaFile, MediaItem, MediaSource, MediaType,
    PlaybackRepairJob, SearchSourceChannel, SourceStatus, TaskState,
)
from internal.generator.catalog_generator import CatalogGenerator
from internal.library_maintenance import _publication, _run_workflow, prefetch_if_due
from internal.monitoring import INTERNAL_TASK_KEYS, ensure_task_states


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [True, False])
async def test_consolidation_preserves_weekly_schedules_and_bulk_opt_in(session, paused):
    start = datetime(2026, 10, 11, 7, 10, tzinfo=timezone.utc)
    session.add_all([
        TaskState(key="resource_availability", label="old", schedule_type="weekly", schedule_start_at=start,
                  task_config='{"concurrency":2}', result_detail='{"_share_cursor":"private"}', paused=False),
        TaskState(key="catalog_supplement", label="old", paused=paused),
        TaskState(key="tmdb_sync", label="old", paused=False, schedule_type="weekly", schedule_start_at=start),
    ])
    await session.commit()
    await ensure_task_states(session)
    await session.commit()
    state = await session.get(TaskState, "resource_availability")
    assert state.schedule_type == "weekly" and state.schedule_start_at.replace(tzinfo=timezone.utc) == start
    assert state.task_config == '{"concurrency":2}' and "private" in state.result_detail
    update = await session.get(TaskState, "tmdb_sync")
    assert json.loads(update.task_config)["auto_catalog"] is (not paused)
    for key in INTERNAL_TASK_KEYS:
        internal = await session.get(TaskState, key)
        assert internal.paused and internal.next_run_at is None
    await ensure_task_states(session)
    assert json.loads(update.task_config)["auto_catalog"] is (not paused)


@pytest.mark.asyncio
async def test_incomplete_scan_never_reaches_metadata_repair_or_deletion(session):
    await ensure_task_states(session)
    await session.commit()
    availability = AsyncMock(return_value={"status": "partial", "scan_complete": False})
    publication = AsyncMock(return_value={})
    result = await _run_workflow("resource_availability", {"availability": availability, "publication": publication})
    assert result["status"] == "partial"
    publication.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_stage_resumes_without_repeating_scan(session):
    await ensure_task_states(session)
    await session.commit()
    availability = AsyncMock(return_value={"scan_complete": True})
    metadata = AsyncMock(side_effect=RuntimeError("metadata temporarily failed"))
    publication = AsyncMock(return_value={"removed": 1})
    operations = {"availability": availability, "metadata": metadata, "publication": publication}
    with pytest.raises(RuntimeError):
        await _run_workflow("resource_availability", operations)
    publication.assert_not_awaited()
    metadata.side_effect = None
    metadata.return_value = {}
    await _run_workflow("resource_availability", operations)
    assert availability.await_count == 1 and metadata.await_count == 2
    publication.assert_awaited_once()


@pytest.mark.asyncio
async def test_stage_retry_repeats_only_selected_stage_and_dependents(session):
    await ensure_task_states(session)
    await session.commit()
    availability = AsyncMock(return_value={"scan_complete": True})
    metadata = AsyncMock(return_value={})
    publication = AsyncMock(return_value={})
    operations = {"availability": availability, "metadata": metadata, "publication": publication}
    await _run_workflow("resource_availability", operations)
    state = await session.get(TaskState, "resource_availability", populate_existing=True)
    state.run_payload = '{"stage":"metadata"}'
    await session.commit()
    await _run_workflow("resource_availability", operations)
    assert availability.await_count == 1 and metadata.await_count == publication.await_count == 2


@pytest.mark.asyncio
async def test_recent_channel_index_is_reused(session):
    session.add(SearchSourceChannel(provider="pansou", channel_id="fixture", name="fixture", enabled=True,
                                    last_checked_at=datetime.now(timezone.utc)))
    await session.commit()
    prefetch = AsyncMock(return_value={})
    assert (await prefetch_if_due(prefetch))["skipped"]
    prefetch.assert_not_awaited()
    row = await session.scalar(select(SearchSourceChannel))
    row.last_checked_at = datetime.now(timezone.utc) - timedelta(hours=7)
    await session.commit()
    await prefetch_if_due(prefetch)
    prefetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_api_exposes_three_workflows_and_protects_internal_schedules(client, auth_headers, session):
    response = await client.get("/api/v1/tasks", headers=auth_headers)
    assert [row["key"] for row in response.json()] == [
        "resource_availability",
        "tmdb_sync",
        "douban_wish_sync",
        "quality_upgrade",
        "quark_cache_cleanup",
    ]
    assert (await client.patch("/api/v1/tasks/catalog_cleanup/schedule", headers=auth_headers,
                               json={"enabled": True})).status_code == 404
    assert (await client.post("/api/v1/tasks/catalog_cleanup/run", headers=auth_headers)).status_code == 404
    updated = await client.patch("/api/v1/tasks/tmdb_sync/schedule", headers=auth_headers, json={"auto_catalog": True})
    assert updated.status_code == 200 and updated.json()["catalog_update"]["auto_catalog"]
    hidden = await session.get(TaskState, "catalog_supplement", populate_existing=True)
    assert hidden.paused


@pytest.mark.asyncio
async def test_stage_api_does_not_expose_checkpoint_or_private_results(client, auth_headers, session):
    await ensure_task_states(session)
    state = await session.get(TaskState, "resource_availability")
    state.result_detail = json.dumps({"_share_cursor": "private", "_workflow": {"stages": {
        "publication": {"label": "目录校准", "status": "partial", "result": {
            "pending": 2, "paths": ["private-path"], "pending_item_ids": ["private-id"],
        }},
    }}})
    await session.commit()
    response = await client.get("/api/v1/tasks", headers=auth_headers)
    assert "private" not in response.text
    assert response.json()[0]["stages"][0]["summary"] == {"pending": 2}
    response = await client.post("/api/v1/tasks/resource_availability/stages/publication/retry", headers=auth_headers)
    assert response.status_code == 200
    assert (await client.post("/api/v1/tasks/resource_availability/stages/metadata/retry", headers=auth_headers)).status_code == 409


async def _published_fixture(session, settings, *, repair_status=None, not_found=False):
    item = MediaItem(id="fixture-item", media_type=MediaType.movie, title="Fixture", year=2002, tmdb_id="123",
                     extra_meta='{"metadata_hydrated":true,"publishable":true}', credits=[])
    file = MediaFile(id="fixture-file", media_item_id=item.id, filename="Fixture.mkv",
                     logical_path="STRM/电影/其他/Fixture (2002)/Fixture (2002).strm")
    source = MediaSource(id="fixture-source", media_file_id=file.id, share_file_id="fid", status=SourceStatus.invalid)
    session.add(item)
    await session.flush()
    session.add(file)
    await session.flush()
    session.add(source)
    await session.flush()
    if not_found:
        session.add(CatalogTarget(source="repair", title="Fixture", media_type=MediaType.movie,
                                  tmdb_id="123", matched_media_item_id=item.id, status=CatalogTargetStatus.not_found))
    if repair_status:
        session.add(PlaybackRepairJob(media_file_id=file.id, status=repair_status, next_retry_at=datetime.now(timezone.utc)))
    await session.commit()
    path = settings.media_library_path / file.logical_path
    generator = CatalogGenerator(session, settings)
    generator._write_strm(path, file.id)
    generator._write_movie_nfo(path.parent / "movie.nfo", item)
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_status", ["queued", "running", "retry", None])
async def test_unfinished_or_unknown_resources_keep_existing_entry(session, tmp_path, repair_status):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    path = await _published_fixture(session, settings, repair_status=repair_status)
    result = await _publication(settings)
    assert result["protected"] == 1 and path.is_symlink() and path.exists()


@pytest.mark.asyncio
async def test_confirmed_not_found_cleanup_preserves_imported_files(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    path = await _published_fixture(session, settings, not_found=True)
    imported = path.parent / "personal-notes.txt"
    imported.write_text("keep")
    poster = path.parent / "poster.jpg"
    poster.write_bytes(b"imported artwork")
    result = await _publication(settings)
    assert result["removed"] > 0 and not path.is_symlink()
    assert imported.read_text() == "keep"
    assert poster.read_bytes() == b"imported artwork"


@pytest.mark.asyncio
async def test_orphan_cleanup_removes_only_owned_playback_files(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    generator = CatalogGenerator(session, settings)
    generated = tmp_path / "STRM/电影/其他/Deleted/Deleted.strm"
    generator._write_strm(generated, "deleted-file")
    imported = generated.with_name("imported.strm")
    imported.write_text("https://example.com/private-video.mp4")
    await _publication(settings)
    assert not generated.is_symlink() and imported.exists()


@pytest.mark.asyncio
async def test_one_metadata_failure_does_not_abort_other_items(session, monkeypatch):
    from internal.discovery import metadata_enrichment as enrichment

    items = [MediaItem(id=str(n), title=f"Fixture {n}", media_type=MediaType.movie, tmdb_id=str(n)) for n in [1, 2]]
    session.add_all(items)
    await session.commit()
    tmdb = AsyncMock()
    tmdb.details_many.return_value = {("movie", str(n)): {"id": n, "title": f"Fixture {n}"} for n in [1, 2]}
    original = enrichment.hydrate_tmdb_metadata
    async def hydrate(session, client, item, **kwargs):
        if item.id == "1":
            raise RuntimeError("broken row")
        return await original(session, client, item, **kwargs)
    monkeypatch.setattr(enrichment, "hydrate_tmdb_metadata", hydrate)
    result = await enrichment.enrich_metadata_batch(session, tmdb, items)
    assert result.hydrated == 1 and result.failed_item_ids == {"1"}
    assert "2" in result.item_ids and any("broken row" in error for error in result.errors)


@pytest.mark.asyncio
async def test_completed_repairs_publish_without_another_scan(session, tmp_path, monkeypatch):
    from internal import library_maintenance as maintenance
    await ensure_task_states(session)
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    await _published_fixture(session, settings, repair_status="success")
    state = await session.get(TaskState, "resource_availability")
    state.status = "partial"
    state.result_detail = json.dumps({"_workflow": {"complete": True, "stages": {
        "publication": {"result": {"pending_item_ids": ["fixture-item"]}},
    }}})
    await session.commit()
    publish = AsyncMock(return_value={"failed": 0, "paths": [], "pending_item_ids": []})
    monkeypatch.setattr(maintenance, "_publication", publish)
    await maintenance._continue_cleanup(settings)
    publish.assert_awaited_once_with(settings, item_ids={"fixture-item"})
    await maintenance._continue_cleanup(settings)
    assert publish.await_count == 1


@pytest.mark.asyncio
async def test_repairs_skip_titles_already_owned_by_playback_queue(session, monkeypatch):
    from apps.worker import main as worker
    await ensure_task_states(session)
    session.add(MediaItem(id="queued-item", title="Fixture", tmdb_id="123", media_type=MediaType.movie))
    session.add(MediaFile(id="queued-file", filename="Fixture.mkv", media_item_id="queued-item"))
    session.add(CatalogTarget(source="repair", title="Fixture", tmdb_id="123", media_type=MediaType.movie,
                              matched_media_item_id="queued-item", status=CatalogTargetStatus.pending))
    session.add(PlaybackRepairJob(media_file_id="queued-file", status="queued", next_retry_at=datetime.now(timezone.utc)))
    await session.commit()
    supplement = AsyncMock()
    monkeypatch.setattr(worker, "op_supplement", supplement)
    await worker.op_maintenance_repair()
    supplement.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_opt_out_searches_subscriptions_and_repairs_only(session, monkeypatch):
    from internal.discovery import supplement as discovery
    from internal.db.models import WatchlistEntry

    targets = [CatalogTarget(id=str(n), source="repair" if n == 3 else "tmdb_trending", title=f"Fixture {n}",
                              media_type=MediaType.movie, tmdb_id=str(n)) for n in [1, 2, 3]]
    session.add_all(targets)
    await session.flush()
    session.add(WatchlistEntry(target_id="2", paused=False))
    await session.commit()
    searched = []
    async def search(target, *_args, **_kwargs):
        searched.append(target.id)
        return discovery.TargetSearchOutcome(target=target, error=RuntimeError("network temporarily unavailable"))
    monkeypatch.setattr(discovery, "_search_and_verify_target", search)
    await discovery.supplement_catalog(session, get_settings(), object(), object(), object(), limit=20, include_catalog=False)
    assert set(searched) == {"2", "3"}
    searched.clear()
    await discovery.supplement_catalog(session, get_settings(), object(), object(), object(), limit=20,
                                       include_catalog=False, target_ids={"1"})
    assert searched == ["1"]
