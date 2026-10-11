"""Exercise queue deduplication under real concurrent PostgreSQL requests."""
import asyncio

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
import pytest

from internal.db.migrate import upgrade_database
from internal.db.models import MediaItem, MediaFile, MediaType, PlaybackRepairJob
from test_service_integration import postgres  # noqa: F401


async def test_concurrent_playback_failures_create_one_durable_repair(postgres, monkeypatch):
    import internal.playback.repair as repair
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(repair, "get_session_factory", lambda: factory)
    async with factory() as session:
        item = MediaItem(id="repair-movie", media_type=MediaType.movie, title="Fixture", tmdb_id="1")
        session.add(item)
        await session.flush()
        session.add(MediaFile(id="repair-file", media_item_id=item.id, filename="Fixture.mp4"))
        await session.commit()
    ids = await asyncio.gather(*(repair.enqueue_playback_repair("repair-file", "502") for _ in range(6)))
    assert len(set(ids)) == 1
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(PlaybackRepairJob)) == 1


@pytest.mark.parametrize("background_first", [False, True])
async def test_playback_wins_concurrent_background_repair_insert(postgres, monkeypatch, background_first):
    import internal.playback.repair as repair
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(repair, "get_session_factory", lambda: factory)
    async with factory() as session:
        session.add(MediaItem(id="movie", media_type=MediaType.movie, title="Fixture", tmdb_id="1"))
        await session.flush()
        session.add(MediaFile(id="file", media_item_id="movie", filename="Fixture.mp4"))
        await session.commit()
    requests = [True, True, False, False] if background_first else [False, False, True, True]
    ids = await asyncio.gather(*(repair.enqueue_playback_repair("file", "fixture", resource_only=value) for value in requests))
    assert len(set(ids)) == 1
    async with factory() as session:
        job = await session.get(PlaybackRepairJob, ids[0])
        assert job.phase == "current" and job.status == "queued"
