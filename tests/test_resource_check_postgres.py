"""Full-library paging and checkpoints against real PostgreSQL."""
import json
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import async_sessionmaker
from internal.config.settings import get_settings
from internal.db.migrate import upgrade_database
from internal.db.models import MediaFile, MediaItem, MediaSource, MediaType, TaskState
from internal.monitoring import ensure_task_states
from internal.playback.resource_check import TASK_KEY, check_resources
from test_service_integration import postgres  # noqa: F401
from test_resource_check import (
    test_each_run_scans_all_pages_and_next_run_starts_over as full_scan,
    test_interrupted_full_scan_resumes_checkpoint_and_finishes_remaining_pages as resume_scan,
    test_all_saved_copy_pages_are_checked_in_one_run as full_copy_scan,
)


async def test_postgres_scan_marks_only_confirmed_expiry_and_checkpoints_cursor(postgres, monkeypatch):
    import internal.playback.resource_check as checks
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    async with factory() as session:
        await ensure_task_states(session)
        state = await session.get(TaskState, TASK_KEY)
        state.task_config = json.dumps({"check_saved_copies": False})
        session.add(MediaItem(id="item", title="Fixture", media_type=MediaType.movie))
        await session.flush()
        session.add(MediaFile(id="file", media_item_id="item", filename="Fixture.mp4", logical_path="STRM/Fixture.strm"))
        await session.flush()
        session.add(MediaSource(id="source", media_file_id="file", provider="quark", share_url="https://pan.quark.cn/s/fixture", share_file_id="fid"))
        await session.commit()
        client = AsyncMock()
        client.list_share_video_files.side_effect = RuntimeError("share expired")
        queue = AsyncMock(return_value="repair")
        monkeypatch.setattr(checks, "enqueue_playback_repair", queue)
        result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
        assert result["invalid_sources"] == 1 and result["repair_queued"] == 1
        assert (await session.get(MediaSource, "source")).status.value == "invalid"
        await session.refresh(state)
        assert json.loads(state.result_detail)["checked_shares"] == 1


async def test_postgres_full_share_scan_crosses_multiple_pages(postgres):
    await upgrade_database(postgres)
    async with async_sessionmaker(postgres, expire_on_commit=False)() as session:
        await full_scan(session, 20)


async def test_postgres_full_copy_scan_crosses_multiple_pages(postgres):
    await upgrade_database(postgres)
    async with async_sessionmaker(postgres, expire_on_commit=False)() as session:
        await full_copy_scan(session)


async def test_postgres_interrupted_scan_resumes_and_finishes(postgres):
    await upgrade_database(postgres)
    async with async_sessionmaker(postgres, expire_on_commit=False)() as session:
        await resume_scan(session)
