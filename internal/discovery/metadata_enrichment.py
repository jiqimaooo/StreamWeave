"""Hydrate TMDB metadata and queue missing episodes without hiding usable files."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaItem,
    MediaFile,
    MediaType,
    SourceStatus,
)
from internal.discovery.resource_matching import normalize_resource_text
from internal.discovery.tmdb import (
    FULL_METADATA_VERSION,
    TMDBClient,
    clear_tmdb_metadata,
    hydrate_tmdb_metadata,
    tmdb_media_type,
)


@dataclass
class MetadataEnrichmentResult:
    hydrated: int = 0
    incomplete: int = 0
    errors: list[str] = field(default_factory=list)
    item_ids: set[str] = field(default_factory=set)
    failed_item_ids: set[str] = field(default_factory=set)


def _metadata(item: MediaItem) -> dict:
    try:
        return json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        return {}


def _title_key(value: str) -> str:
    return normalize_resource_text(value)


async def _repair_tmdb_id(
    session: AsyncSession,
    tmdb: TMDBClient,
    item: MediaItem,
) -> dict | None:
    request_type = tmdb_media_type(item.media_type)
    candidates = await tmdb.search(request_type, item.title, item.year)
    wanted = _title_key(item.title)
    if not wanted:
        return None
    exact = [
        row
        for row in candidates
        if wanted
        in {
            _title_key(str(row.get("title") or row.get("name") or "")),
            _title_key(
                str(row.get("original_title") or row.get("original_name") or "")
            ),
        }
    ]
    if item.year:
        same_year = [
            row
            for row in exact
            if str(row.get("release_date") or row.get("first_air_date") or "").startswith(
                str(item.year)
            )
        ]
        exact = same_year
    exact = list({str(row["id"]): row for row in exact if row.get("id")}.values())
    if len(exact) != 1:
        return None
    match = exact[0]
    new_tmdb_id = str(match["id"])
    details = await tmdb.details(request_type, new_tmdb_id)
    targets = (
        await session.execute(
            select(CatalogTarget).where(
                CatalogTarget.matched_media_item_id == item.id
            )
        )
    ).scalars()
    for target in targets:
        conflict = (
            await session.execute(
                select(CatalogTarget.id).where(
                    CatalogTarget.media_type == target.media_type,
                    CatalogTarget.tmdb_id == new_tmdb_id,
                    CatalogTarget.id != target.id,
                )
            )
        ).scalar_one_or_none()
        if conflict is None:
            target.tmdb_id = new_tmdb_id
    item.tmdb_id = new_tmdb_id
    return details


def _available_episode_count(item: MediaItem) -> int:
    episode_ids: set[str] = set()
    for media_file in item.files:
        if not media_file.episode_id or media_file.status not in (
            ItemStatus.active,
            ItemStatus.unmatched,
        ):
            continue
        episode = media_file.__dict__.get("episode")
        if episode is not None and episode.season_number <= 0:
            continue
        if any(
            source.status == SourceStatus.available and source.share_file_id
            for source in media_file.sources
        ):
            episode_ids.add(media_file.episode_id)
    return len(episode_ids)


async def enrich_metadata_batch(
    session: AsyncSession,
    tmdb: TMDBClient,
    items: list[MediaItem],
) -> MetadataEnrichmentResult:
    result = MetadataEnrichmentResult()
    details_by_key = await tmdb.details_many(
        [
            (tmdb_media_type(item.media_type), str(item.tmdb_id))
            for item in items
            if item.tmdb_id
        ],
        concurrency=8,
    )
    incomplete_ids: set[str] = set()
    for item in items:
        item_id, title = item.id, item.title
        hydrated, incomplete = result.hydrated, result.incomplete
        try:
            async with session.begin_nested():
                await _enrich_one(session, tmdb, item, details_by_key, result, incomplete_ids)
        except Exception as exc:  # One bad title must not abort the full-library pass.
            await session.refresh(item)
            result.hydrated, result.incomplete = hydrated, incomplete
            result.item_ids.discard(item_id)
            incomplete_ids.discard(item_id)
            result.errors.append(f"{title}: {exc}")
            result.failed_item_ids.add(item_id)

    if incomplete_ids:
        targets = (
            await session.execute(
                select(CatalogTarget).where(
                    CatalogTarget.matched_media_item_id.in_(incomplete_ids)
                )
            )
        ).scalars()
        for target in targets:
            if target.status == CatalogTargetStatus.matched:
                # Newly detected missing episode: wake search immediately once.
                # Already-pending/not_found targets keep their exponential backoff.
                target.status = CatalogTargetStatus.pending
                target.next_search_at = None
    await session.flush()
    return result


async def _enrich_one(session, tmdb, item, details_by_key, result, incomplete_ids):
    key = (tmdb_media_type(item.media_type), str(item.tmdb_id))
    details = details_by_key.get(key)
    if (
        isinstance(details, httpx.HTTPStatusError)
        and details.response.status_code == 404
    ):
        old_tmdb_id = item.tmdb_id
        try:
            details = await _repair_tmdb_id(session, tmdb, item)
        except Exception as exc:  # noqa: BLE001
            details = exc
        if details is not None and not isinstance(details, Exception) and item.tmdb_id != old_tmdb_id:
            await clear_tmdb_metadata(session, item)
    if details is None:
        metadata = _metadata(item)
        metadata.update(
            {
                "metadata_hydrated": True,
                "metadata_schema_version": FULL_METADATA_VERSION,
                "metadata_unavailable": True,
                "region": "其他",
                "publishable": False,
            }
        )
        item.extra_meta = json.dumps(
            metadata, ensure_ascii=False, separators=(",", ":")
        )
        result.errors.append(f"{item.title}: TMDB 影视元数据暂时无法获取")
        result.item_ids.add(item.id)
        return
    if isinstance(details, Exception):
        result.errors.append(f"{item.title}: {details}")
        return
    episode_errors = await hydrate_tmdb_metadata(
        session, tmdb, item, details=details
    )
    result.errors.extend(f"{item.title}: {error}" for error in episode_errors)
    item = (await session.execute(select(MediaItem).where(MediaItem.id == item.id).options(
        selectinload(MediaItem.files).selectinload(MediaFile.sources),
        selectinload(MediaItem.files).selectinload(MediaFile.episode),
    ).execution_options(populate_existing=True))).scalar_one()
    metadata = _metadata(item)
    if item.media_type in {MediaType.tv, MediaType.anime}:
        expected = int(metadata.get("expected_episode_count") or 0)
        available = _available_episode_count(item)
        complete = expected <= 0 or available >= expected
        metadata.update(
            series_complete=complete,
            available_episode_count=available,
            missing_episode_count=max(0, expected - available),
            publishable=complete or available > 0,
        )
        if not complete:
            incomplete_ids.add(item.id)
            result.incomplete += 1
    else:
        metadata["publishable"] = True
    item.extra_meta = json.dumps(
        metadata, ensure_ascii=False, separators=(",", ":")
    )
    result.hydrated += 1
    result.item_ids.add(item.id)
