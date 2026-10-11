from sqlalchemy.ext.asyncio import async_sessionmaker

from internal.db.migrate import upgrade_database
from test_service_integration import postgres  # noqa: F401
from test_media_quality import assert_shortlist_prefers_original_despite_legacy_scores


async def test_quality_shortlist_uses_titles_with_legacy_postgres_rows(postgres):
    await upgrade_database(postgres)
    async with async_sessionmaker(postgres, expire_on_commit=False)() as session:
        await assert_shortlist_prefers_original_despite_legacy_scores(session)
