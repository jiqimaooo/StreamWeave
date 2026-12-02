"""Regressions for task ownership, truthful outcomes, and search cancellation."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, select, text, update

from internal.config.settings import get_settings
from internal.db.base import get_session_factory
from internal.db.models import DirectedSearchJob, DirectedSearchJobStatus, TaskState
from internal.monitoring import ensure_task_states, recover_interrupted_tasks, request_task_run, update_task_progress
from internal.task_execution import execute_monitored, result_status


@pytest.mark.parametrize(("result", "status"), [
    ({"success": 3, "failed": 0}, "success"),
    ({"success": 3, "failed": 1}, "partial"),
    ({"success": 0, "failed": 1}, "failed"),
    ({"skipped": True}, "skipped"),
    ({"status": "partial", "failed": 0}, "partial"),
])
def test_result_status_preserves_actual_outcome(result, status):
    assert result_status(result) == status


async def test_local_claim_precedes_first_await(session, monkeypatch):
    import internal.task_execution as execution

    await ensure_task_states(session)
    await session.commit()
    gate = asyncio.Event()
    entered = asyncio.Event()
    calls = 0

    async def blocked_client():
        entered.set()
        await gate.wait()
        return None

    async def operation():
        nonlocal calls
        calls += 1
        return {"success": 1}

    monkeypatch.setattr(execution, "get_redis_client", blocked_client)
    running, handles = set(), {}
    first = asyncio.create_task(execute_monitored("resource_availability", operation, running=running, handles=handles))
    await entered.wait()
    duplicate = await execute_monitored("resource_availability", operation, running=running, handles=handles)
    gate.set()
    await first
    assert duplicate["skipped"] is True
    assert calls == 1
    assert not running and not handles


async def test_separate_worker_sets_cannot_own_same_task(session):
    await ensure_task_states(session)
    await session.commit()
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def operation():
        nonlocal calls
        calls += 1
        entered.set()
        await finish.wait()
        return {"success": 1}

    first = asyncio.create_task(execute_monitored("resource_availability", operation, running=set(), handles={}))
    await entered.wait()
    second = await execute_monitored("resource_availability", operation, running=set(), handles={})
    finish.set()
    await first
    assert calls == 1
    assert second["skipped"] is True


@pytest.mark.parametrize("request_only", [False, True])
async def test_database_claim_failure_preserves_run_for_retry(session, monkeypatch, request_only):
    import internal.task_execution as execution

    await ensure_task_states(session)
    state = await session.get(TaskState, "resource_availability")
    state.run_requested = request_only
    await session.commit()
    calls = 0

    async def unavailable(_session):
        raise RuntimeError("synthetic database claim failure")

    async def no_redis():
        return None

    async def operation():
        nonlocal calls
        calls += 1
        return {"success": 1}

    monkeypatch.setattr(execution, "get_redis_client", no_redis)
    monkeypatch.setattr(execution, "ensure_task_states", unavailable)
    running, handles = set(), {}
    result = await execute_monitored(
        "resource_availability", operation, running=running, handles=handles,
        request_only=request_only,
    )
    await session.refresh(state)
    assert result["status"] == "skipped"
    assert state.run_requested and state.run_owner is None
    assert "等待重试" in state.phase
    assert calls == 0 and not running and not handles

    monkeypatch.setattr(execution, "ensure_task_states", ensure_task_states)
    result = await execute_monitored(
        "resource_availability", operation, running=running, handles=handles, request_only=True,
    )
    await session.refresh(state)
    assert result["status"] == "success" and calls == 1
    assert not state.run_requested and state.run_owner is None


async def test_recovery_does_not_touch_live_owner(session):
    now = datetime.now(timezone.utc)
    live = TaskState(key="live-owner", label="live", status="running", run_owner="other-worker",
                     heartbeat_at=now, lease_expires_at=now + timedelta(seconds=60))
    stale = TaskState(key="stale-owner", label="stale", status="running", run_owner="dead-worker",
                      heartbeat_at=now - timedelta(minutes=2), lease_expires_at=now - timedelta(seconds=60))
    session.add_all([live, stale])
    await session.commit()
    assert await recover_interrupted_tasks(session) == 1
    await session.commit()
    await session.refresh(live)
    await session.refresh(stale)
    assert live.status == "running" and live.run_owner == "other-worker"
    assert stale.status == "interrupted" and stale.run_owner is None


async def test_new_manual_request_survives_finishing_current_run(session):
    await ensure_task_states(session)
    await session.commit()

    async def operation():
        async with get_session_factory()() as request_session:
            await request_task_run(request_session, "resource_availability")
            await request_session.commit()
        return {"success": 2, "failed": 1}

    result = await execute_monitored("resource_availability", operation, running=set(), handles={})
    await session.refresh(await session.get(TaskState, "resource_availability"))
    state = await session.get(TaskState, "resource_availability")
    assert result["status"] == state.status == "partial"
    assert state.run_requested is True
    assert state.run_owner is None


async def test_stale_owner_cannot_publish_progress(session):
    from internal.task_execution import current_task_owner
    from internal.common.leases import LeaseLost

    await ensure_task_states(session)
    state = await session.get(TaskState, "resource_availability")
    state.run_owner = "new-owner"
    await session.commit()
    token = current_task_owner.set(("resource_availability", "old-owner"))
    try:
        with pytest.raises(LeaseLost):
            await update_task_progress(session, "resource_availability", status="success")
    finally:
        current_task_owner.reset(token)
    await session.refresh(state)
    assert state.run_owner == "new-owner"
    assert state.status != "success"


async def test_heartbeat_updates_owned_row(session, monkeypatch):
    import internal.task_execution as execution

    await ensure_task_states(session)
    await session.commit()
    monkeypatch.setattr(execution, "TASK_HEARTBEAT_SECONDS", 0.01)

    async def operation():
        await asyncio.sleep(0.06)
        async with get_session_factory()() as check:
            state = await check.get(TaskState, "resource_availability")
            assert state.heartbeat_at > state.last_started_at
        return {"success": 1}

    result = await execute_monitored("resource_availability", operation, running=set(), handles={})
    assert result["status"] == "success"


async def test_search_claims_queued_job_only_once(session):
    from internal.directed_search_execution import execute_search

    job = DirectedSearchJob(title="claim test", expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    session.add(job)
    await session.commit()
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def operation():
        nonlocal calls
        calls += 1
        entered.set()
        await finish.wait()
        async with get_session_factory()() as save:
            await save.execute(update(DirectedSearchJob).where(DirectedSearchJob.id == job.id).values(status=DirectedSearchJobStatus.success))
            await save.commit()

    first = asyncio.create_task(execute_search(job.id, get_settings(), operation))
    await entered.wait()
    await execute_search(job.id, get_settings(), operation)
    finish.set()
    await first
    await execute_search(job.id, get_settings(), operation)
    assert calls == 1


async def test_search_cancellation_stops_network_work_promptly(session):
    from internal.directed_search_execution import execute_search

    job = DirectedSearchJob(title="cancel test", expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    session.add(job)
    await session.commit()
    entered, closed = asyncio.Event(), asyncio.Event()

    async def operation():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    task = asyncio.create_task(execute_search(job.id, get_settings(), operation))
    await entered.wait()
    await session.execute(update(DirectedSearchJob).where(DirectedSearchJob.id == job.id).values(status=DirectedSearchJobStatus.cancelled))
    await session.commit()
    await asyncio.wait_for(task, timeout=2)
    assert closed.is_set()
    await session.refresh(job)
    assert job.status == DirectedSearchJobStatus.cancelled
    assert job.run_owner is None


async def test_cancelled_manual_request_is_not_started_by_stale_poller(session):
    await ensure_task_states(session)
    state = await session.get(TaskState, "resource_availability")
    state.run_requested = False
    state.status = "interrupted"
    await session.commit()
    called = False

    async def operation():
        nonlocal called
        called = True
        return {"success": 1}

    result = await execute_monitored("resource_availability", operation, running=set(), handles={},
                                    allow_disabled=True, request_only=True)
    assert result["skipped"] is True
    assert not called


async def test_search_index_waits_for_busy_catalog_instead_of_dropping_run(session, monkeypatch):
    from apps.worker import main as worker

    lock = asyncio.Lock()
    await lock.acquire()
    called = asyncio.Event()

    async def no_sync(_session):
        pass

    async def channels(_session):
        return ["channel"]

    class Client:
        configured = True

        def __init__(self, *args, **kwargs):
            pass

    async def prefetch(*args, outcome=None):
        called.set()
        outcome.update(failed=1, succeeded_channels=2)
        return 4, 3

    monkeypatch.setattr(worker, "expand_lock", lock)
    monkeypatch.setattr(worker, "sync_pansou_if_due", no_sync)
    monkeypatch.setattr(worker, "enabled_search_channels", channels)
    monkeypatch.setattr(worker, "IndependentSearchClient", Client)
    monkeypatch.setattr(worker, "prefetch_search_index", prefetch)
    task = asyncio.create_task(worker.op_search_index())
    await asyncio.sleep(0.03)
    assert not task.done() and not called.is_set()
    lock.release()
    result = await task
    assert called.is_set()
    assert result_status(result) == "partial"


async def test_poller_exception_is_supervised_and_restarted(monkeypatch):
    from apps.worker import main as worker

    calls = 0
    recovered = asyncio.Event()

    async def loop():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic database failure")
        recovered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(worker.supervise_loop("test-poller", loop))
    await asyncio.wait_for(recovered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 2


async def test_catalog_lock_is_reentrant_only_for_owning_task():
    from internal.catalog.coordination import catalog_write

    child_entered = asyncio.Event()

    async def child():
        async with catalog_write():
            child_entered.set()

    async with catalog_write() as outer:
        async with catalog_write() as inner:
            assert inner is outer
        contender = asyncio.create_task(child())
        await asyncio.sleep(0.03)
        assert not child_entered.is_set()
    await asyncio.wait_for(contender, timeout=1)
    assert child_entered.is_set()


async def test_catalog_api_and_worker_lock_share_ownership():
    from internal.catalog.coordination import CatalogWorkLock, catalog_write

    worker_lock = CatalogWorkLock()
    entered = asyncio.Event()

    async def api_mutation():
        async with catalog_write():
            entered.set()

    async with worker_lock:
        contender = asyncio.create_task(api_mutation())
        await asyncio.sleep(0.03)
        assert not entered.is_set()
    await asyncio.wait_for(contender, timeout=1)


async def test_shutdown_cancels_poller_and_inflight_work_then_closes_clients(monkeypatch):
    from apps.worker import main as worker
    import adapters.quark.factory as adapters
    import internal.common.redis as redis
    import internal.db.base as database

    order = []
    ready = asyncio.Event()

    async def inflight():
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            order.append("cancelled")

    async def close_adapters():
        order.append("adapters")

    async def close_redis():
        order.append("redis")

    async def close_database():
        order.append("database")

    class Scheduler:
        def shutdown(self, *, wait):
            order.append("scheduler")

    monkeypatch.setattr(adapters, "shutdown_quark_adapters", close_adapters)
    monkeypatch.setattr(redis, "close_redis_client", close_redis)
    monkeypatch.setattr(database, "close_db", close_database)
    task = asyncio.create_task(inflight())
    await ready.wait()
    await worker.shutdown_worker(Scheduler(), [task])
    assert task.cancelled()
    assert order == ["scheduler", "cancelled", "adapters", "redis", "database"]


async def test_unowned_dirty_catalog_transaction_is_rejected_without_commit(session):
    from internal.catalog.coordination import catalog_transaction

    session.add(TaskState(key="pending-write", label="pending"))
    with pytest.raises(RuntimeError, match="before mutating"):
        async with catalog_transaction(session):
            pass
    await session.rollback()
    async with get_session_factory()() as check:
        assert await check.get(TaskState, "pending-write") is None


async def test_nested_catalog_transaction_checks_owner_before_commit(session):
    from internal.catalog.coordination import catalog_transaction, catalog_write
    from internal.common.leases import LeaseLost

    async with catalog_write() as lease:
        session.add(TaskState(key="lost-owner-write", label="pending"))
        original_assert = lease.assert_owned

        async def lost():
            raise LeaseLost("synthetic lost owner")

        lease.assert_owned = lost
        with pytest.raises(LeaseLost):
            async with catalog_transaction(session):
                pass
        await session.rollback()
        lease.assert_owned = original_assert
    async with get_session_factory()() as check:
        assert await check.get(TaskState, "lost-owner-write") is None


@pytest.mark.parametrize("flushed", [False, True])
async def test_nested_generation_leaves_outer_mutations_rollbackable(session, flushed):
    from internal.catalog.coordination import catalog_transaction
    from internal.generator.catalog_generator import CatalogGenerator

    with pytest.raises(RuntimeError, match="after generation"):
        async with catalog_transaction(session):
            session.add(TaskState(key="outer-catalog-write", label="pending"))
            if flushed:
                await session.flush()
            await CatalogGenerator(session, get_settings()).generate_all(item_ids=set())
            raise RuntimeError("failure after generation")

    async with get_session_factory()() as check:
        assert await check.get(TaskState, "outer-catalog-write") is None


async def test_nested_catalog_writer_leaves_explicit_transaction_with_caller(session):
    from internal.catalog.coordination import catalog_transaction, catalog_write

    async with catalog_write():
        with pytest.raises(RuntimeError, match="caller failure"):
            async with session.begin():
                session.add(TaskState(key="caller-owned-write", label="pending"))
                async with catalog_transaction(session):
                    await session.flush()
                raise RuntimeError("caller failure")
    async with get_session_factory()() as check:
        assert await check.get(TaskState, "caller-owned-write") is None


@pytest.mark.parametrize("write_kind", ["flush", "core", "text"])
async def test_unowned_flushed_catalog_write_is_not_implicitly_committed(session, write_kind):
    from internal.catalog.coordination import catalog_transaction

    if write_kind == "flush":
        session.add(TaskState(key="flushed-catalog-write", label="pending"))
        await session.flush()
    else:
        statement = insert(TaskState).values(key="flushed-catalog-write", label="pending")
        if write_kind == "text":
            session.add(TaskState(key="flushed-catalog-write", label="before"))
            await session.commit()
            statement = text("UPDATE task_states SET label = 'pending' WHERE key = 'flushed-catalog-write'")
        await session.execute(statement)
    assert not session.new and not session.dirty and not session.deleted
    with pytest.raises(RuntimeError, match="before mutating"):
        async with catalog_transaction(session):
            pass
    await session.rollback()
    async with get_session_factory()() as check:
        row = await check.get(TaskState, "flushed-catalog-write")
        if write_kind == "text":
            assert row.label == "before"
        else:
            assert row is None


@pytest.mark.parametrize("finish", ["commit", "rollback"])
async def test_completed_write_does_not_block_next_catalog_transaction(session, finish):
    from internal.catalog.coordination import catalog_transaction

    session.add(TaskState(key="completed-write", label="previous"))
    await session.flush()
    await getattr(session, finish)()
    async with catalog_transaction(session):
        session.add(TaskState(key="next-write", label="next"))
    async with get_session_factory()() as check:
        assert (await check.get(TaskState, "next-write")).label == "next"


async def test_root_catalog_transaction_releases_dependency_reads_before_waiting(session):
    from internal.catalog.coordination import catalog_transaction, catalog_write

    session.add(TaskState(key="dependency-read", label="loaded"))
    await session.commit()
    row = await session.scalar(select(TaskState).where(TaskState.key == "dependency-read"))
    entered = asyncio.Event()

    async def contender():
        async with catalog_transaction(session):
            assert row.label == "loaded"
            entered.set()

    async with catalog_write():
        task = asyncio.create_task(contender())
        await asyncio.sleep(0.03)
        assert not entered.is_set()
        assert not session.in_transaction()
        assert row.label == "loaded"
    await asyncio.wait_for(task, timeout=1)
    assert entered.is_set()


async def test_root_catalog_transaction_rolls_back_when_ownership_is_lost(session):
    from internal.catalog.coordination import catalog_transaction, catalog_write
    from internal.common.leases import LeaseLost

    with pytest.raises(LeaseLost):
        async with catalog_transaction(session):
            session.add(TaskState(key="unfenced-write", label="pending"))
            await session.flush()
            async with catalog_write() as lease:
                async def lost():
                    raise LeaseLost("synthetic lost owner")

                lease.assert_owned = lost
    async with get_session_factory()() as check:
        assert await check.get(TaskState, "unfenced-write") is None


async def test_tmdb_dependency_missing_is_skipped(monkeypatch):
    from apps.worker import main as worker

    class MissingTMDB:
        configured = False

        def __init__(self, _settings):
            pass

    monkeypatch.setattr(worker, "TMDBClient", MissingTMDB)
    assert (await worker.op_tmdb_sync())["status"] == "skipped"
    assert (await worker.op_catalog_metadata())["status"] == "skipped"


async def test_tmdb_source_failure_keeps_other_source_results_and_reports_partial(monkeypatch):
    from types import SimpleNamespace
    from apps.worker import main as worker
    from internal.discovery.hot_targets import HotTargetSyncResult
    from internal.discovery.anilist import AnimeSyncResult

    class TMDB:
        configured = True

        def __init__(self, _settings):
            pass

    async def failed_source(*args):
        raise RuntimeError("synthetic source timeout")

    async def successful_top250(*args):
        return HotTargetSyncResult(fetched=2, resolved=2)

    async def successful_variety(*args):
        return HotTargetSyncResult(fetched=0, resolved=0)

    async def successful_anime(*args):
        return AnimeSyncResult(fetched=1, resolved=1)

    class Generator:
        def __init__(self, *args):
            pass

        async def generate_all(self, **kwargs):
            return SimpleNamespace(strm_files=0, removed=0, paths=[], errors=[])

    class Emby:
        enabled = True

        def __init__(self, *args):
            pass

        async def sync_anime_library_path(self):
            return {"ok": True}

        async def sync_variety_library_paths(self):
            return {"ok": True}

        async def notify_media_updated(self, paths):
            return {"ok": True}

    monkeypatch.setattr(worker, "TMDBClient", TMDB)
    monkeypatch.setattr(worker, "sync_hot_targets", failed_source)
    monkeypatch.setattr(worker, "sync_top250_targets", successful_top250)
    monkeypatch.setattr(worker, "sync_variety_targets", successful_variety)
    monkeypatch.setattr(worker, "sync_anime_targets", successful_anime)
    monkeypatch.setattr(worker, "CatalogGenerator", Generator)
    monkeypatch.setattr(worker, "EmbyClient", Emby)
    result = await worker.op_tmdb_sync()
    assert result["status"] == "partial"
    assert result["completed"] == 3
    assert result["failed"] == 1


async def test_failure_list_is_preserved_and_redacted(session):
    await ensure_task_states(session)
    await session.commit()
    async def operation():
        return {"failed": 1, "errors": ["目录已属于其他媒体条目", "token=secret-token-value"]}
    result = await execute_monitored("resource_availability", operation, running=set(), handles={})
    await session.refresh(await session.get(TaskState, "resource_availability"))
    state = await session.get(TaskState, "resource_availability")
    assert state.status == "failed"
    assert "目录已属于其他媒体条目" in state.last_error
    assert "secret-token-value" not in state.last_error
    assert result["error"] == state.last_error


def test_worker_health_rejects_stale_missing_and_future_heartbeat(monkeypatch):
    import json
    from internal.worker_health import assess_heartbeat
    monkeypatch.setattr("internal.worker_health.time.time", lambda: 1000)
    assert assess_heartbeat(json.dumps({"timestamp": 995}))["ok"]
    for value in (None, "invalid", '{"timestamp":900}', '{"timestamp":1100}'):
        assert not assess_heartbeat(value)["ok"]
