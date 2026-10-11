"""Real transaction races for the durable operational inbox."""

import asyncio

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from internal.db.migrate import upgrade_database
from internal.db.models import Incident
from internal.incidents import deliver_notifications, record_incident, save_notification_config
from test_service_integration import postgres  # noqa: F401


async def test_postgres_concurrent_incident_collectors_deduplicate(postgres):
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    async def collect():
        async with factory() as session:
            row = await record_incident(session, kind="test", dedup_key="same-issue", title="Issue",
                                        message="Evidence", fingerprint="same-run")
            await session.commit()
            return row.id
    ids = await asyncio.gather(*(collect() for _ in range(6)))
    assert len(set(ids)) == 1
    async with factory() as session:
        row = (await session.execute(select(Incident))).scalar_one()
        assert row.occurrences == 1


async def test_postgres_notification_workers_skip_locked_delivery(postgres):
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    async with factory() as session:
        await save_notification_config(session, enabled=True, webhook_url="https://notify.example/hook")
        await record_incident(session, kind="test", dedup_key="same-issue", title="Issue",
                              message="Evidence", fingerprint="same-run")
        await session.commit()
    entered, finish = asyncio.Event(), asyncio.Event()
    requests = []
    async def notify(request):
        requests.append(request)
        entered.set()
        await finish.wait()
        return httpx.Response(204)
    async def delivery():
        async with factory() as session:
            result = await deliver_notifications(session, transport=httpx.MockTransport(notify))
            await session.commit()
            return result
    first = asyncio.create_task(delivery())
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            second = await delivery()
        assert second["sent"] == 0
        finish.set()
        assert (await first)["sent"] == 1
        assert len(requests) == 1
    finally:
        finish.set()
        await asyncio.gather(first, return_exceptions=True)
