"""Exercise catalog savepoints with PostgreSQL's aborted-transaction behavior."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from internal.config.settings import get_settings
from internal.db.migrate import upgrade_database
from internal.db.models import CatalogTarget, CatalogTargetStatus, MediaFile, MediaItem, MediaType
from internal.discovery import supplement
from test_catalog_materialization_recovery import ListingAdapter, verified_search
from test_service_integration import postgres  # noqa: F401


async def test_postgres_supplement_target_failure_preserves_previous_and_next_results(postgres, monkeypatch):
    await upgrade_database(postgres)
    verified_search(monkeypatch)
    factory = async_sessionmaker(postgres, expire_on_commit=False)
    async with factory() as session:
        # A metadata correction retained the deterministic ID for the old TMDB ID.
        existing = MediaItem(id=supplement._stable_id("qmi", "tv:2"), media_type=MediaType.tv,
                             title="Corrected identity", tmdb_id="999")
        targets = [CatalogTarget(id=f"target-{index}", source="repair", media_type=MediaType.tv,
                                 title=f"Show {index}", tmdb_id=str(index), source_rank=index,
                                 status=CatalogTargetStatus.pending) for index in (1, 2, 3)]
        session.add_all([existing, *targets])
        await session.commit()

        with pytest.warns(match="conflicts with persistent instance"):
            result = await supplement.supplement_catalog(
                session, get_settings(), None, ListingAdapter(), None, limit=6,
            )

        assert result.searched == 3
        assert result.matched == 2
        assert len(result.errors) == 1
        assert "media_items_pkey" in result.errors[0]
        assert session.is_active
        await session.commit()

    async with factory() as session:
        first, failed, last = [await session.get(CatalogTarget, f"target-{index}") for index in (1, 2, 3)]
        assert first.status == last.status == CatalogTargetStatus.matched
        assert failed.status == CatalogTargetStatus.pending
        assert failed.next_search_at is not None
        assert failed.matched_media_item_id is None
        files = list((await session.scalars(select(MediaFile))).all())
        assert {row.media_item_id for row in files} == {
            first.matched_media_item_id, last.matched_media_item_id,
        }
        assert (await session.get(MediaItem, existing.id)).tmdb_id == "999"
