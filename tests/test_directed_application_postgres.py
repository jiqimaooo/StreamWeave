"""Use the isolated-schema PostgreSQL fixture to validate actual transaction races."""

import asyncio
import os

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from internal.db.migrate import upgrade_database
from internal.db.models import DirectedSearchApplication, DirectedSearchJob
from internal.discovery import directed_application as application
from test_service_integration import postgres  # noqa: F401
from test_directed_application import _episode_case, _enqueue


async def test_postgres_duplicate_confirmation_is_consumed_once(postgres, monkeypatch):
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(application, "get_session_factory", lambda: factory)
    async with factory() as session:
        case = await _episode_case(session, monkeypatch)
    results = await asyncio.gather(*(_enqueue(case) for _ in range(8)))
    assert len({row["id"] for row in results}) == 1
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(DirectedSearchApplication)) == 1
        job = await session.get(DirectedSearchJob, case.job_id)
        assert job.confirmation_token is None
    completed = await application.run_application(results[0]["id"], case.settings)
    assert completed["status"] == "success", completed
    assert case.transfer_calls == 1
    assert case.deleted == ["old-personal-file"]


@pytest.mark.parametrize("takeover_status", ["cancelled", "running"])
async def test_postgres_stale_claim_cannot_resume_abandoned_or_taken_over_application(postgres, monkeypatch, takeover_status):
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(application, "get_session_factory", lambda: factory)
    async with factory() as session:
        case = await _episode_case(session, monkeypatch)
    queued = await _enqueue(case)
    async with factory() as session:
        await session.execute(update(DirectedSearchApplication).where(
            DirectedSearchApplication.id == queued["id"]
        ).values(status="partial", run_owner="previous-owner"))
        await session.commit()
    intercepted = False

    class DelayedSession(AsyncSession):
        async def get(self, entity, ident, **kwargs):
            nonlocal intercepted
            row = await super().get(entity, ident, **kwargs)
            if entity is DirectedSearchApplication and not intercepted:
                intercepted = True
                # Another transaction wins while the old runner still holds
                # its previously read state in the ORM identity map.
                async with factory() as other:
                    await other.execute(update(DirectedSearchApplication).where(
                        DirectedSearchApplication.id == ident
                    ).values(status=takeover_status, error="new owner marker",
                             run_owner=None if takeover_status == "cancelled" else "new-owner",
                             active_key=None if takeover_status == "cancelled" else "item:app-item"))
                    await other.commit()
            return row

    racing_factory = async_sessionmaker(postgres, class_=DelayedSession, expire_on_commit=False)
    monkeypatch.setattr(application, "get_session_factory", lambda: racing_factory)
    result = await application.run_application(queued["id"], case.settings)
    assert result["status"] == takeover_status
    assert result["error"] == "new owner marker"
    assert case.transfer_calls == case.generated == 0
    async with factory() as session:
        row = await session.get(DirectedSearchApplication, queued["id"])
        assert row.attempts == 0
        assert row.run_owner == (None if takeover_status == "cancelled" else "new-owner")


async def test_postgres_and_redis_allow_one_application_executor(postgres, monkeypatch):
    from redis.asyncio import Redis
    import internal.common.redis

    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not configured")
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(application, "get_session_factory", lambda: factory)
    async with factory() as session:
        case = await _episode_case(session, monkeypatch)
    redis = Redis.from_url(url, decode_responses=True)

    async def redis_client():
        return redis

    monkeypatch.setattr(internal.common.redis, "get_redis_client", redis_client)
    queued = await _enqueue(case)
    started, finish = asyncio.Event(), asyncio.Event()

    async def pause_generation():
        started.set()
        await finish.wait()

    case.after_generate = pause_generation
    first = asyncio.create_task(application.run_application(queued["id"], case.settings))
    try:
        async with asyncio.timeout(5):
            await started.wait()
        assert await application.run_application(queued["id"], case.settings) is None
        finish.set()
        assert (await first)["status"] == "success"
        assert case.transfer_calls == case.generated == case.refreshed == 1
        async with factory() as session:
            row = await session.get(DirectedSearchApplication, queued["id"])
            assert row.status == "success" and row.attempts == 1
    finally:
        finish.set()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await redis.delete("directed-application:" + queued["id"])
        await redis.aclose()


async def test_postgres_old_owner_cannot_advance_publication_after_takeover(postgres, monkeypatch):
    from internal.common.leases import LeaseLost

    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(application, "get_session_factory", lambda: factory)
    async with factory() as session:
        case = await _episode_case(session, monkeypatch)
    queued = await _enqueue(case)

    async def takeover():
        async with factory() as session:
            await session.execute(update(DirectedSearchApplication).where(
                DirectedSearchApplication.id == queued["id"]
            ).values(run_owner="new-publication-owner", error="preserve new owner progress"))
            await session.commit()

    case.after_generate = takeover
    with pytest.raises(LeaseLost):
        await application.run_application(queued["id"], case.settings)
    async with factory() as session:
        row = await session.get(DirectedSearchApplication, queued["id"])
        assert row.run_owner == "new-publication-owner"
        assert row.status == "running" and row.phase == "generate"
        assert row.error == "preserve new owner progress"
    assert case.refreshed == 0
    assert case.deleted == []
