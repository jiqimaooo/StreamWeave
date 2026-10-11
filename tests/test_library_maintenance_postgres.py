"""Workflow checkpoints and protected publication against real PostgreSQL."""
from sqlalchemy.ext.asyncio import async_sessionmaker

from internal.db.migrate import upgrade_database
from test_service_integration import postgres  # noqa: F401
from test_library_maintenance import (
    test_consolidation_preserves_weekly_schedules_and_bulk_opt_in as migration,
    test_failed_stage_resumes_without_repeating_scan as resume,
    test_unfinished_or_unknown_resources_keep_existing_entry as protect,
    test_confirmed_not_found_cleanup_preserves_imported_files as cleanup,
    test_one_metadata_failure_does_not_abort_other_items as metadata,
    test_completed_repairs_publish_without_another_scan as continuation,
)


async def factory_for(postgres, monkeypatch):
    from internal import library_maintenance
    await upgrade_database(postgres)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    monkeypatch.setattr(library_maintenance, "get_session_factory", lambda: factory)
    return factory


async def test_postgres_migration_keeps_weekly_schedule_and_bulk_opt_out(postgres, monkeypatch):
    factory = await factory_for(postgres, monkeypatch)
    async with factory() as session:
        await migration(session, True)


async def test_postgres_stage_resume_does_not_repeat_full_scan(postgres, monkeypatch):
    factory = await factory_for(postgres, monkeypatch)
    async with factory() as session:
        await resume(session)


async def test_postgres_pending_repair_retains_publication(postgres, monkeypatch, tmp_path):
    factory = await factory_for(postgres, monkeypatch)
    async with factory() as session:
        await protect(session, tmp_path, "retry")


async def test_postgres_cleanup_retains_imported_files(postgres, monkeypatch, tmp_path):
    factory = await factory_for(postgres, monkeypatch)
    async with factory() as session:
        await cleanup(session, tmp_path)


async def test_postgres_bad_metadata_does_not_abort_other_items(postgres, monkeypatch):
    factory = await factory_for(postgres, monkeypatch)
    async with factory() as session:
        await metadata(session, monkeypatch)


async def test_postgres_completed_repairs_resume_publication_once(postgres, monkeypatch, tmp_path):
    factory = await factory_for(postgres, monkeypatch)
    async with factory() as session:
        await continuation(session, tmp_path, monkeypatch)
