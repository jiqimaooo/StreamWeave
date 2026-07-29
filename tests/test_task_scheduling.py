from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from internal.db.models import CatalogTarget, MediaType, TaskState
from internal.monitoring import (
    TASK_DEFINITIONS,
    ensure_task_states,
    task_next_run_at,
    wake_task_soon,
)


@pytest.mark.asyncio
async def test_task_defaults_are_initialized_and_saved_values_are_preserved(session):
    legacy_next_run = datetime(2026, 7, 29, 6, 30, tzinfo=timezone.utc)
    session.add(
        TaskState(
            key="search_index_prefetch",
            label="旧搜索索引任务",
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
    assert states["tmdb_sync"].schedule_time == "14:00"
    assert states["catalog_metadata"].schedule_time == "12:00"
    assert states["catalog_cleanup"].schedule_time == "03:30"
    assert states["search_index_prefetch"].interval_minutes == 360
    assert states["search_index_prefetch"].next_run_at is None
    assert states["search_index_prefetch"].paused is True
    assert states["search_index_prefetch"].status == "failed"
    assert states["search_index_prefetch"].completed == 7
    assert states["catalog_supplement"].interval_minutes == 60

    states["search_index_prefetch"].interval_minutes = 120
    states["search_index_prefetch"].paused = True
    states["search_index_prefetch"].next_run_at = legacy_next_run
    states["tmdb_sync"].schedule_time = None
    await session.commit()

    await ensure_task_states(session)
    await session.commit()
    assert states["search_index_prefetch"].interval_minutes == 120
    assert states["search_index_prefetch"].paused is True
    assert states["search_index_prefetch"].next_run_at == legacy_next_run
    assert states["tmdb_sync"].schedule_time == "14:00"


def test_next_run_uses_shanghai_daily_time_and_rolls_to_tomorrow():
    state = TaskState(
        key="tmdb_sync",
        label="热门影视同步",
        schedule_type="daily",
        schedule_time="14:00",
    )
    before = datetime(2026, 7, 29, 5, 0, tzinfo=timezone.utc)
    after = datetime(2026, 7, 29, 7, 0, tzinfo=timezone.utc)

    assert task_next_run_at(state, now=before) == datetime(
        2026, 7, 29, 6, 0, tzinfo=timezone.utc
    )
    assert task_next_run_at(state, now=after) == datetime(
        2026, 7, 30, 6, 0, tzinfo=timezone.utc
    )


def test_next_run_uses_saved_interval():
    state = TaskState(
        key="catalog_supplement",
        label="资源补库",
        schedule_type="interval",
        interval_minutes=90,
    )
    now = datetime(2026, 7, 29, 6, 0, tzinfo=timezone.utc)
    assert task_next_run_at(state, now=now) == now + timedelta(minutes=90)


@pytest.mark.asyncio
async def test_schedule_patch_is_atomic_and_validates_task_shape(
    client,
    auth_headers,
    session,
):
    updated = await client.patch(
        "/api/v1/tasks/search_index_prefetch/schedule",
        headers=auth_headers,
        json={"enabled": True, "interval_minutes": 120},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["interval_minutes"] == 120
    assert updated.json()["next_run_at"] is not None

    for payload in (
        {"interval_minutes": 4},
        {"interval_minutes": 1441},
        {"schedule_time": "14:00"},
    ):
        rejected = await client.patch(
            "/api/v1/tasks/search_index_prefetch/schedule",
            headers=auth_headers,
            json=payload,
        )
        assert rejected.status_code == 422

    rejected_daily = await client.patch(
        "/api/v1/tasks/tmdb_sync/schedule",
        headers=auth_headers,
        json={"schedule_time": "24:00"},
    )
    assert rejected_daily.status_code == 422
    rejected_daily_shape = await client.patch(
        "/api/v1/tasks/tmdb_sync/schedule",
        headers=auth_headers,
        json={"interval_minutes": 60},
    )
    assert rejected_daily_shape.status_code == 422

    state = await session.get(TaskState, "search_index_prefetch")
    assert state is not None
    await session.refresh(state)
    assert state.interval_minutes == 120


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
    } <= task_columns
    assert "last_message_id" in channel_columns
    await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_manual_supplement_runs_one_batch(monkeypatch):
    from apps.worker import main as worker

    calls = 0

    async def fake_run_monitored(*args, **kwargs):
        nonlocal calls
        calls += 1
        assert kwargs["allow_disabled"] is True
        return {"completed": 1, "work_progressed": 1}

    async def paused(_key):
        return True

    async def remaining():
        return True

    monkeypatch.setattr(worker, "run_monitored", fake_run_monitored)
    monkeypatch.setattr(worker, "_task_paused", paused)
    monkeypatch.setattr(worker, "_catalog_work_remaining", remaining)

    await worker.run_catalog_supplement(allow_disabled=True)
    assert calls == 1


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
async def test_supplement_idle_schedule_is_anchored_to_completion(
    session,
):
    from apps.worker.main import reset_catalog_supplement_idle_schedule

    await ensure_task_states(session)
    state = await session.get(TaskState, "catalog_supplement")
    assert state is not None
    state.interval_minutes = 75
    state.paused = False
    await session.commit()

    finished_at = datetime(2026, 7, 29, 6, 0, tzinfo=timezone.utc)
    next_run_at = await reset_catalog_supplement_idle_schedule(now=finished_at)
    assert next_run_at == finished_at + timedelta(minutes=75)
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
