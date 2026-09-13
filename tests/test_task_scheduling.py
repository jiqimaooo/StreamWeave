from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    TaskState,
)
from internal.monitoring import (
    TASK_DEFINITIONS,
    ensure_task_states,
    request_task_run,
    task_next_run_at,
    wake_task_soon,
)


@pytest.mark.asyncio
async def test_task_defaults_are_initialized_and_saved_values_are_preserved(session):
    assert list(TASK_DEFINITIONS) == [
        "tmdb_sync",
        "catalog_supplement",
        "catalog_metadata",
        "search_index_prefetch",
        "catalog_cleanup",
        "quark_cache_cleanup",
    ]
    legacy_next_run = datetime(2026, 7, 29, 6, 30, tzinfo=timezone.utc)
    session.add(
        TaskState(
            key="search_index_prefetch",
            label="旧搜索索引任务",
            schedule_type="interval",
            interval_minutes=120,
            status="failed",
            completed=7,
            paused=True,
            next_run_at=legacy_next_run,
        )
    )
    await session.commit()
    await ensure_task_states(session)
    await session.commit()

    states = {
        key: await session.get(TaskState, key)
        for key in TASK_DEFINITIONS
    }
    assert states["tmdb_sync"].schedule_type == "daily"
    assert states["tmdb_sync"].schedule_start_at is not None
    assert states["catalog_metadata"].schedule_start_at is not None
    assert states["catalog_cleanup"].schedule_start_at is not None
    assert states["search_index_prefetch"].schedule_type == "cron"
    assert states["search_index_prefetch"].cron_expression == "0 */6 * * *"
    stored_start = states["search_index_prefetch"].schedule_start_at
    assert stored_start is not None
    if stored_start.tzinfo is None:
        stored_start = stored_start.replace(tzinfo=timezone.utc)
    assert stored_start == legacy_next_run
    stored_next = states["search_index_prefetch"].next_run_at
    assert stored_next is not None
    if stored_next.tzinfo is None:
        stored_next = stored_next.replace(tzinfo=timezone.utc)
    assert stored_next == legacy_next_run
    assert states["search_index_prefetch"].paused is True
    assert states["search_index_prefetch"].status == "failed"
    assert states["search_index_prefetch"].completed == 7
    assert states["catalog_supplement"].schedule_type == "cron"
    assert states["catalog_supplement"].cron_expression == "0 * * * *"
    assert states["quark_cache_cleanup"].cron_expression == "0 * * * *"
    assert states["quark_cache_cleanup"].paused is True

    weekly_start = datetime(2026, 8, 5, 4, 0, tzinfo=timezone.utc)
    states["search_index_prefetch"].schedule_type = "weekly"
    states["search_index_prefetch"].schedule_start_at = weekly_start
    states["search_index_prefetch"].cron_expression = None
    states["search_index_prefetch"].paused = True
    states["search_index_prefetch"].next_run_at = legacy_next_run
    await session.commit()

    await ensure_task_states(session)
    await session.commit()
    assert states["search_index_prefetch"].schedule_type == "weekly"
    stored_weekly_start = states["search_index_prefetch"].schedule_start_at
    assert stored_weekly_start is not None
    if stored_weekly_start.tzinfo is None:
        stored_weekly_start = stored_weekly_start.replace(tzinfo=timezone.utc)
    assert stored_weekly_start == weekly_start
    assert states["search_index_prefetch"].paused is True
    assert states["search_index_prefetch"].next_run_at == legacy_next_run


def test_next_run_uses_shanghai_daily_time_and_rolls_to_tomorrow():
    state = TaskState(
        key="tmdb_sync",
        label="热门影视同步",
        schedule_type="daily",
        schedule_start_at=datetime(2026, 7, 29, 6, 0, tzinfo=timezone.utc),
    )
    before = datetime(2026, 7, 29, 5, 0, tzinfo=timezone.utc)
    after = datetime(2026, 7, 29, 7, 0, tzinfo=timezone.utc)

    assert task_next_run_at(state, now=before) == datetime(
        2026, 7, 29, 6, 0, tzinfo=timezone.utc
    )
    assert task_next_run_at(state, now=after) == datetime(
        2026, 7, 30, 6, 0, tzinfo=timezone.utc
    )


def test_next_run_uses_selected_weekday_and_month_day():
    weekly = TaskState(
        key="catalog_metadata",
        label="元数据与剧集完整性校验",
        schedule_type="weekly",
        schedule_start_at=datetime(2026, 7, 29, 4, 0, tzinfo=timezone.utc),
    )
    monthly = TaskState(
        key="catalog_cleanup",
        label="全库孤儿清理",
        schedule_type="monthly",
        schedule_start_at=datetime(2026, 7, 29, 19, 30, tzinfo=timezone.utc),
    )
    now = datetime(2026, 7, 30, 0, 0, tzinfo=timezone.utc)
    assert task_next_run_at(weekly, now=now) == datetime(
        2026, 8, 5, 4, 0, tzinfo=timezone.utc
    )
    assert task_next_run_at(monthly, now=now) == datetime(
        2026, 8, 29, 19, 30, tzinfo=timezone.utc
    )


def test_next_run_uses_custom_cron_after_start_date():
    state = TaskState(
        key="catalog_supplement",
        label="资源补库",
        schedule_type="cron",
        schedule_start_at=datetime(2026, 7, 29, 6, 15, tzinfo=timezone.utc),
        cron_expression="0 */6 * * *",
    )
    now = datetime(2026, 7, 29, 6, 0, tzinfo=timezone.utc)
    assert task_next_run_at(state, now=now) == datetime(
        2026, 7, 29, 10, 0, tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_schedule_patch_is_atomic_and_validates_task_shape(
    client,
    auth_headers,
    session,
):
    updated = await client.patch(
        "/api/v1/tasks/search_index_prefetch/schedule",
        headers=auth_headers,
        json={
            "enabled": True,
            "schedule_type": "weekly",
            "schedule_start_at": "2026-08-05T12:00:00+08:00",
            "cron_expression": None,
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["schedule_type"] == "weekly"
    response_start = datetime.fromisoformat(updated.json()["schedule_start_at"])
    if response_start.tzinfo is None:
        response_start = response_start.replace(tzinfo=timezone.utc)
    assert response_start == datetime(
        2026, 8, 5, 4, 0, tzinfo=timezone.utc
    )
    assert updated.json()["cron_expression"] is None
    assert updated.json()["next_run_at"] is not None

    for payload in (
        {"schedule_type": "daily"},
        {
            "schedule_type": "daily",
            "schedule_start_at": "2026-08-05T12:00:00",
        },
        {
            "schedule_type": "daily",
            "schedule_start_at": "2026-08-05T12:00:00+08:00",
            "cron_expression": "0 12 * * *",
        },
        {
            "schedule_type": "cron",
            "schedule_start_at": "2026-08-05T12:00:00+08:00",
            "cron_expression": "not a cron",
        },
        {
            "schedule_type": "cron",
            "schedule_start_at": "2026-08-05T12:00:00+08:00",
            "cron_expression": "61 * * * *",
        },
    ):
        rejected = await client.patch(
            "/api/v1/tasks/search_index_prefetch/schedule",
            headers=auth_headers,
            json=payload,
        )
        assert rejected.status_code == 422

    custom = await client.patch(
        "/api/v1/tasks/search_index_prefetch/schedule",
        headers=auth_headers,
        json={
            "schedule_type": "cron",
            "schedule_start_at": "2026-08-05T12:00:00+08:00",
            "cron_expression": " 0   */6  * * * ",
        },
    )
    assert custom.status_code == 200, custom.text
    assert custom.json()["cron_expression"] == "0 */6 * * *"
    await client.patch(
        "/api/v1/tasks/search_index_prefetch/schedule",
        headers=auth_headers,
        json={"enabled": False},
    )
    rejected_while_disabled = await client.patch(
        "/api/v1/tasks/search_index_prefetch/schedule",
        headers=auth_headers,
        json={
            "schedule_type": "cron",
            "schedule_start_at": "2026-08-05T12:00:00+08:00",
            "cron_expression": "61 * * * *",
        },
    )
    assert rejected_while_disabled.status_code == 422

    state = await session.get(TaskState, "search_index_prefetch")
    assert state is not None
    await session.refresh(state)
    assert state.schedule_type == "cron"
    assert state.cron_expression == "0 */6 * * *"


@pytest.mark.asyncio
async def test_disabling_running_task_keeps_run_status_and_manual_run_available(
    client,
    auth_headers,
    session,
):
    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_cleanup")
    assert state is not None
    state.status = "running"
    state.next_run_at = datetime.now(timezone.utc) + timedelta(hours=1)
    await session.commit()

    disabled = await client.patch(
        "/api/v1/tasks/catalog_cleanup/schedule",
        headers=auth_headers,
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    assert disabled.json()["status"] == "running"
    assert disabled.json()["next_run_at"] is None

    manual = await client.post(
        "/api/v1/tasks/catalog_cleanup/run",
        headers=auth_headers,
    )
    assert manual.status_code == 200, manual.text
    assert manual.json()["enabled"] is False
    await session.refresh(state)
    assert state.paused is True
    assert state.run_requested is True

    retried = await client.post(
        "/api/v1/tasks/catalog_cleanup/retry",
        headers=auth_headers,
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["enabled"] is False
    await session.refresh(state)
    assert state.paused is True
    assert state.retry_requested is True


@pytest.mark.asyncio
async def test_running_task_can_request_stop(client, auth_headers, session):
    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_cleanup")
    assert state is not None
    state.status = "running"
    state.run_requested = True
    await session.commit()

    stopped = await client.post(
        "/api/v1/tasks/catalog_cleanup/stop",
        headers=auth_headers,
    )

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "running"
    assert stopped.json()["stop_requested"] is True
    assert stopped.json()["phase"] == "正在停止"
    await session.refresh(state)
    assert state.cancel_requested is True
    assert state.run_requested is False
    assert state.retry_requested is False


@pytest.mark.asyncio
async def test_manual_run_is_immediately_visible_and_can_be_cancelled(
    client,
    auth_headers,
    session,
):
    await ensure_task_states(session)
    state = await session.get(TaskState, "search_index_prefetch")
    assert state is not None
    state.status = "idle"
    state.phase = None
    await session.commit()

    queued = await client.post(
        "/api/v1/tasks/search_index_prefetch/run",
        headers=auth_headers,
    )

    assert queued.status_code == 200, queued.text
    assert queued.json()["status"] == "queued"
    assert queued.json()["phase"] == "等待执行"
    await session.refresh(state)
    assert state.run_requested is True

    stopped = await client.post(
        "/api/v1/tasks/search_index_prefetch/stop",
        headers=auth_headers,
    )
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "interrupted"
    assert stopped.json()["phase"] == "已停止"
    await session.refresh(state)
    assert state.run_requested is False


@pytest.mark.asyncio
async def test_worker_records_cancelled_task_as_stopped(session):
    from apps.worker import main as worker

    await ensure_task_states(session)
    await session.commit()
    worker.running_tasks.clear()
    worker.running_task_handles.clear()
    started = asyncio.Event()

    async def operation():
        started.set()
        await asyncio.Event().wait()
        return {}

    task = asyncio.create_task(
        worker.run_monitored("catalog_cleanup", operation, allow_disabled=True)
    )
    started_waiter = asyncio.create_task(started.wait())
    done, _ = await asyncio.wait(
        {task, started_waiter}, timeout=1, return_when=asyncio.FIRST_COMPLETED
    )
    assert started_waiter in done, (
        f"worker task exited before operation: {task.result() if task.done() else 'timeout'}"
    )
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    state = await session.get(TaskState, "catalog_cleanup")
    assert state is not None
    await session.refresh(state)
    assert state.status == "interrupted"
    assert state.phase == "已停止"
    assert state.cancel_requested is False
    assert state.last_finished_at is not None


@pytest.mark.asyncio
async def test_orphan_cleanup_queues_repair_before_deletion(session):
    from apps.worker.main import _queue_orphan_repairs

    item = MediaItem(
        id="orphan-item",
        media_type=MediaType.movie,
        title="待修复电影",
        year=2026,
        tmdb_id="98765",
    )
    media_file = MediaFile(
        id="orphan-file",
        media_item_id=item.id,
        filename="待修复电影.mkv",
        logical_path="STRM/电影/中国/待修复电影/待修复电影.strm",
    )
    source = MediaSource(
        id="orphan-source",
        media_file_id=media_file.id,
        share_file_id="expired-file",
        status=SourceStatus.invalid,
    )
    session.add_all([item, media_file, source])
    await session.flush()

    queued, unsearchable = await _queue_orphan_repairs(session)

    target = (
        await session.execute(
            select(CatalogTarget).where(CatalogTarget.tmdb_id == "98765")
        )
    ).scalar_one()
    assert queued == {target.id}
    assert unsearchable == 0
    assert target.status == CatalogTargetStatus.pending
    assert target.matched_media_item_id == item.id
    assert target.next_search_at is not None


@pytest.mark.asyncio
async def test_orphan_cleanup_deletes_unsearchable_items(
    session,
    monkeypatch,
):
    from apps.worker import main as worker

    await ensure_task_states(session)
    await session.commit()
    generated = False

    class FakeResult:
        movies = 1
        shows = 0
        removed = 3
        errors = []
        strm_files = 0

    class FakeGenerator:
        def __init__(self, *_args, **_kwargs):
            pass

        async def generate_all(self):
            nonlocal generated
            generated = True
            return FakeResult()

    async def fake_settings():
        return object()

    async def fake_queue(_session):
        return set(), 3

    monkeypatch.setattr(worker, "_settings", fake_settings)
    monkeypatch.setattr(worker, "_queue_orphan_repairs", fake_queue)
    monkeypatch.setattr(worker, "CatalogGenerator", FakeGenerator)

    result = await worker.op_catalog_cleanup()

    assert generated is True
    assert result["removed"] == 3
    assert result["repair_unsearchable"] == 3


@pytest.mark.asyncio
async def test_wake_only_moves_enabled_task_forward(session):
    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None
    original = datetime(2026, 7, 30, 6, 0, tzinfo=timezone.utc)
    wake_at = datetime(2026, 7, 29, 6, 0, tzinfo=timezone.utc)
    state.next_run_at = original
    await session.commit()

    assert await wake_task_soon(session, "catalog_supplement", now=wake_at)
    await session.commit()
    assert state.next_run_at == wake_at

    state.paused = True
    state.next_run_at = original
    await session.commit()
    assert not await wake_task_soon(session, "catalog_supplement", now=wake_at)
    await session.commit()
    assert state.next_run_at == original


@pytest.mark.asyncio
async def test_linked_run_ignores_schedule_switch(session):
    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None
    state.paused = True
    state.next_run_at = None
    await session.commit()

    await request_task_run(session, "catalog_supplement")
    await session.commit()

    assert state.paused is True
    assert state.next_run_at is None
    assert state.run_requested is True


@pytest.mark.asyncio
async def test_first_reconcile_preserves_persisted_wake_and_clamps_past_time(
    session,
):
    from apps.worker.main import reconcile_task_schedules

    class FakeJob:
        def __init__(self, next_run_time):
            self.next_run_time = next_run_time

    class FakeScheduler:
        def __init__(self):
            self.jobs = {}
            self.modified = {}

        def get_job(self, key):
            return self.jobs.get(key)

        def add_job(self, _operation, *, id, **_kwargs):
            self.jobs[id] = FakeJob(
                datetime.now(timezone.utc) + timedelta(days=1)
            )

        def modify_job(self, key, *, next_run_time):
            self.modified[key] = next_run_time
            self.jobs[key].next_run_time = next_run_time

        def remove_job(self, key):
            self.jobs.pop(key, None)

    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None
    state.next_run_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await session.commit()

    scheduler = FakeScheduler()
    before = datetime.now(timezone.utc)
    fingerprints = {}
    published_next_runs = {}
    await reconcile_task_schedules(
        scheduler,
        fingerprints,
        published_next_runs,
    )
    after = datetime.now(timezone.utc)

    scheduled = scheduler.modified["catalog_supplement"]
    assert before <= scheduled <= after
    assert published_next_runs["catalog_supplement"] == scheduled


@pytest.mark.asyncio
async def test_runtime_migration_adds_schedule_and_channel_cursor_columns(
    tmp_path,
    monkeypatch,
):
    import internal.db.base as db_base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE task_states ("
                "key VARCHAR(128) PRIMARY KEY, "
                "label VARCHAR(128) NOT NULL"
                ")"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE search_source_channels ("
                "id VARCHAR(64) PRIMARY KEY"
                ")"
            )
        )

    monkeypatch.setattr(db_base, "_engine", engine)
    monkeypatch.setattr(db_base, "_session_factory", None)
    await db_base.init_db()
    await db_base.init_db()

    async with engine.connect() as conn:
        task_columns = await conn.run_sync(
            lambda sync_conn: {
                column["name"]
                for column in inspect(sync_conn).get_columns("task_states")
            }
        )
        channel_columns = await conn.run_sync(
            lambda sync_conn: {
                column["name"]
                for column in inspect(sync_conn).get_columns(
                    "search_source_channels"
                )
            }
        )
    assert {
        "schedule_type",
        "schedule_time",
        "interval_minutes",
        "schedule_start_at",
        "cron_expression",
        "cancel_requested",
    } <= task_columns
    assert "last_message_id" in channel_columns
    await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_linked_supplement_drains_productive_batches(monkeypatch):
    from apps.worker import main as worker

    calls = 0
    batches = []

    async def fake_run_monitored(*args, **kwargs):
        nonlocal calls
        calls += 1
        assert kwargs["allow_disabled"] is True
        return {
            "completed": 1,
            "work_progressed": 1 if calls == 1 else 0,
        }

    async def paused(_key):
        raise AssertionError("linked drain must not stop at the schedule switch")

    async def remaining():
        return True

    async def reset_schedule(**_kwargs):
        return None

    async def after_batch(result):
        batches.append(result["completed"])

    monkeypatch.setattr(worker, "run_monitored", fake_run_monitored)
    monkeypatch.setattr(worker, "_task_paused", paused)
    monkeypatch.setattr(worker, "_catalog_work_remaining", remaining)
    monkeypatch.setattr(
        worker,
        "reset_catalog_supplement_idle_schedule",
        reset_schedule,
    )

    await worker.run_catalog_supplement(
        allow_disabled=True,
        after_batch=after_batch,
    )
    assert calls == 2
    assert batches == [1, 1]


@pytest.mark.asyncio
async def test_second_supplement_drain_is_skipped_while_lock_is_held():
    from apps.worker import main as worker

    await worker.supplement_drain_lock.acquire()
    try:
        result = await worker.run_catalog_supplement()
    finally:
        worker.supplement_drain_lock.release()
    assert result == {"skipped": True}


@pytest.mark.asyncio
async def test_supplement_idle_schedule_uses_saved_recurrence(
    session,
):
    from apps.worker.main import reset_catalog_supplement_idle_schedule

    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None
    state.schedule_type = "cron"
    state.schedule_start_at = datetime(2026, 7, 29, 0, 0, tzinfo=timezone.utc)
    state.cron_expression = "0 * * * *"
    state.paused = False
    await session.commit()

    finished_at = datetime(2026, 7, 29, 6, 15, tzinfo=timezone.utc)
    next_run_at = await reset_catalog_supplement_idle_schedule(now=finished_at)
    assert next_run_at == datetime(2026, 7, 29, 7, 0, tzinfo=timezone.utc)
    await session.refresh(state)
    stored_next = state.next_run_at
    assert stored_next is not None
    if stored_next.tzinfo is None:
        stored_next = stored_next.replace(tzinfo=timezone.utc)
    assert stored_next == next_run_at


@pytest.mark.asyncio
async def test_supplement_idle_reset_rechecks_targets_under_task_lock(session):
    from apps.worker.main import reset_catalog_supplement_idle_schedule

    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None
    finished_at = datetime(2026, 7, 29, 6, 0, tzinfo=timezone.utc)
    state.next_run_at = finished_at + timedelta(minutes=60)
    session.add(
        CatalogTarget(
            source="test",
            media_type=MediaType.movie,
            title="并发新增目标",
            year=2026,
            tmdb_id="concurrent-target",
        )
    )
    await session.commit()

    next_run_at = await reset_catalog_supplement_idle_schedule(
        now=finished_at,
        recheck_work=True,
    )
    stored_next = next_run_at
    assert stored_next is not None
    if stored_next.tzinfo is None:
        stored_next = stored_next.replace(tzinfo=timezone.utc)
    assert stored_next == finished_at
