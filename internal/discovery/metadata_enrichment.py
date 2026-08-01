"""Hydrate TMDB metadata and keep incomplete series out of published libraries."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaItem,
    MediaType,
    SourceStatus,
)
from internal.discovery.tmdb import (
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


def _metadata(item: MediaItem) -> dict:
    try:
        return json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        return {}


def _title_key(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.lower())


async def _repair_tmdb_id(
    session: AsyncSession,
    tmdb: TMDBClient,
    item: MediaItem,
) -> dict | None:
    request_type = tmdb_media_type(item.media_type)
    candidates = await tmdb.search(request_type, item.title, item.year)
    wanted = _title_key(item.title)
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
        if same_year:
            exact = same_year
    if not exact:
        return None
    match = max(exact, key=lambda row: float(row.get("popularity") or 0))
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
    return len(
        {
            media_file.episode_id
            for media_file in item.files
            if media_file.episode_id
            and media_file.status in (ItemStatus.active, ItemStatus.unmatched)
            and any(
                source.status == SourceStatus.available and source.share_file_id
                for source in media_file.sources
            )
        }
    )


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
                    "metadata_unavailable": True,
                    "region": "其他",
                    "publishable": False,
                }
            )
            item.extra_meta = json.dumps(
                metadata, ensure_ascii=False, separators=(",", ":")
            )
            result.errors.append(f"{item.title}: TMDB metadata unavailable")
            result.item_ids.add(item.id)
            continue
        if isinstance(details, Exception):
            result.errors.append(f"{item.title}: {details}")
            continue
        episode_errors = await hydrate_tmdb_metadata(
            session, tmdb, item, details=details
        )
        result.errors.extend(f"{item.title}: {error}" for error in episode_errors)
        metadata = _metadata(item)
        if item.media_type in {MediaType.tv, MediaType.anime}:
            expected = int(metadata.get("expected_episode_count") or 0)
            complete = expected <= 0 or _available_episode_count(item) >= expected
            metadata["publishable"] = complete
            if not complete:
                incomplete_ids.add(item.id)
                result.incomplete += 1
                for media_file in item.files:
                    if media_file.status in (ItemStatus.active, ItemStatus.unmatched):
                        media_file.status = ItemStatus.invalid
        else:
            metadata["publishable"] = True
        item.extra_meta = json.dumps(
            metadata, ensure_ascii=False, separators=(",", ":")
        )
        result.hydrated += 1
        result.item_ids.add(item.id)

    if incomplete_ids:
        targets = (
            await session.execute(
                select(CatalogTarget).where(
                    CatalogTarget.matched_media_item_id.in_(incomplete_ids)
                )
            )
        ).scalars()
        for target in targets:
            target.status = CatalogTargetStatus.pending
            target.next_search_at = None
    await session.flush()
    return result
