"""Opt-in real PostgreSQL/Redis checks. Each run owns a fresh schema/key prefix."""
import asyncio
import os
import uuid
from datetime import datetime, timezone, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from internal.db.migrate import upgrade_database, check_schema
from internal.db.models import MediaItem, MediaFile, PersonalCopy, CopyStatus, MediaType, TaskState


@pytest_asyncio.fixture
async def postgres():
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL not configured")
    schema = "sw_test_" + uuid.uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def test_postgres_concurrent_upgrade_and_ready_copy_constraint(postgres):
    await asyncio.gather(upgrade_database(postgres), upgrade_database(postgres))
    await check_schema(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    async with factory() as session:
        item = MediaItem(title="Migration fixture", media_type=MediaType.movie)
        session.add(item)
        await session.flush()
        file = MediaFile(media_item_id=item.id, filename="fixture.mp4")
        session.add(file)
        await session.flush()
        session.add(PersonalCopy(media_file_id=file.id, quark_file_id="one", status=CopyStatus.ready))
        await session.commit()
        session.add(PersonalCopy(media_file_id=file.id, quark_file_id="two", status=CopyStatus.ready))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
    # Another idempotent upgrade must preserve the original copy and its FK.
    await upgrade_database(postgres)
    async with factory() as session:
        copies = (await session.scalars(select(PersonalCopy))).all()
        assert len(copies) == 1 and copies[0].quark_file_id == "one"


async def test_postgres_claim_allows_only_one_worker(postgres, monkeypatch):
    from internal import task_execution
    from redis.asyncio import Redis
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not configured")
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    redis = Redis.from_url(url, decode_responses=True)
    async def client():
        return redis
    monkeypatch.setattr(task_execution, "get_session_factory", lambda: factory)
    monkeypatch.setattr(task_execution, "get_redis_client", client)
    key = "integration-" + uuid.uuid4().hex
    async with factory() as session:
        session.add(TaskState(key=key, label="concurrent ownership", status="queued"))
        await session.commit()
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []
    async def operation():
        calls.append(True)
        started.set()
        await finish.wait()
        return {"success": 1}
    first = asyncio.create_task(task_execution.execute_monitored(key, operation, running=set(), handles={}))
    try:
        async with asyncio.timeout(5):
            await started.wait()
        second = await task_execution.execute_monitored(key, operation, running=set(), handles={})
        assert second["status"] == "skipped"
        finish.set()
        assert (await first)["status"] == "success"
        assert len(calls) == 1
        async with factory() as session:
            row = await session.get(TaskState, key)
            assert row.status == "success" and row.run_owner is None
    finally:
        finish.set()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await redis.delete("task:" + key)
        await redis.aclose()


async def test_postgres_adopts_legacy_database_without_losing_settings(postgres):
    from alembic import command
    from internal.db.migrate import migration_config
    async with postgres.begin() as connection:
        def baseline(conn):
            config = migration_config()
            config.attributes["connection"] = conn
            command.upgrade(config, "0001_baseline")
        await connection.run_sync(baseline)
        await connection.execute(text("DROP TABLE alembic_version"))
        await connection.execute(text("ALTER TABLE media_credits ALTER COLUMN role_name TYPE VARCHAR(512)"))
        await connection.execute(text("ALTER TABLE directed_search_jobs ALTER COLUMN media_type SET NOT NULL"))
        await connection.execute(text("INSERT INTO system_settings (key,value,is_secret) VALUES ('legacy','preserve',false)"))
    await upgrade_database(postgres)
    await check_schema(postgres)
    async with postgres.connect() as conn:
        assert await conn.scalar(text("SELECT value FROM system_settings WHERE key='legacy'")) == "preserve"
        assert await conn.scalar(text("SELECT is_nullable FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='directed_search_jobs' AND column_name='media_type'")) == "YES"


async def test_redis_ownership_expiry_and_active_sessions():
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not configured")
    from redis.asyncio import Redis
    from internal.common.leases import RedisLease, ActivityLease
    redis = Redis.from_url(url, decode_responses=True)
    prefix = "sw-test:" + uuid.uuid4().hex
    try:
        old = RedisLease(redis, prefix, ttl=0.1)
        current = RedisLease(redis, prefix, ttl=1)
        assert await old.acquire()
        await asyncio.sleep(0.15)
        assert await current.acquire()
        await old.release()
        assert await current.renew()
        first, second = ActivityLease(redis, prefix+":active"), ActivityLease(redis, prefix+":active")
        assert await first.acquire()
        assert await second.acquire()
        await first.release()
        assert await second.is_locked()
        await second.release()
        assert not await second.is_locked()
        await current.release()
    finally:
        await redis.delete(prefix, prefix+":active")
        await redis.aclose()
