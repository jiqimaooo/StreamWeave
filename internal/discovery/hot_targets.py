"""Turn the selected hot-content list into searchable catalog targets."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.douban import DoubanClient
from internal.discovery.tmdb import TMDBClient


def _key(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.lower())


def _title_keys(value: str) -> set[str]:
    keys = {_key(value)}
    without_season = re.sub(
        r"(?:\s*第[0-9一二三四五六七八九十]+季|\s+season\s*\d+)\s*$",
        "",
        value,
        flags=re.I,
    )
    if without_season != value:
        keys.add(_key(without_season))
    return {key for key in keys if key}


def _target_id(media_type: MediaType, tmdb_id: str) -> str:
    digest = hashlib.sha1(f"{media_type.value}:{tmdb_id}".encode()).hexdigest()[:24]
    return f"qmt_{digest}"


@dataclass
class HotTargetSyncResult:
    fetched: int = 0
    resolved: int = 0
    created: int = 0
    reprioritized: int = 0
    already_matched: int = 0


DOUBAN_TOP250_COLLECTION = "douban_top250"


def _collection_ranks(target: CatalogTarget) -> dict[str, int]:
    try:
        values = json.loads(target.collection_ranks or "{}")
    except (TypeError, ValueError):
        return {}
    return {
        str(key): int(value)
        for key, value in values.items()
        if str(value).isdigit()
    }


def _set_collection_rank(
    target: CatalogTarget,
    collection: str,
    rank: int | None,
) -> None:
    values = _collection_ranks(target)
    if rank is None:
        values.pop(collection, None)
    else:
        values[collection] = rank
    target.collection_ranks = (
        json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        if values
        else None
    )


async def _resolve_douban_row(tmdb: TMDBClient, row: dict) -> dict | None:
    media_type = str(row["media_type"])
    candidates = await tmdb.search(media_type, row["title"], row.get("year"))
    source_keys = _title_keys(str(row["title"]))

    def matching(rows: list[dict]) -> list[dict]:
        matched = []
        for candidate in rows:
            candidate_keys = _title_keys(
                str(candidate.get("title") or candidate.get("name") or "")
            ) | _title_keys(
                str(candidate.get("original_title") or candidate.get("original_name") or "")
            )
            if not source_keys.intersection(candidate_keys):
                continue
            release_date = str(
                candidate.get("release_date") or candidate.get("first_air_date") or ""
            )
            candidate_year = (
                int(release_date[:4])
                if len(release_date) >= 4 and release_date[:4].isdigit()
                else None
            )
            source_year = row.get("year")
            if source_year and candidate_year:
                tolerance = 1
                if abs(candidate_year - int(source_year)) > tolerance:
                    continue
            matched.append(candidate)
        return matched

    exact = matching(candidates)
    if not exact and row.get("year"):
        exact = matching(await tmdb.search(media_type, row["title"], None))
    if not exact:
        return None
    candidate = max(exact, key=lambda item: float(item.get("popularity") or 0))
    release_date = str(
        candidate.get("release_date") or candidate.get("first_air_date") or ""
    )
    if media_type == "movie" and not tmdb._movie_is_available(release_date):
        return None
    if media_type == "tv" and not tmdb._tv_is_available(release_date, today=date.today()):
        return None
    return {
        "tmdb_id": str(candidate["id"]),
        "media_type": media_type,
        "title": candidate.get("title") or candidate.get("name") or row["title"],
        "year": int(release_date[:4]) if len(release_date) >= 4 else row.get("year"),
        "rank": row.get("rank"),
    }


async def _load_hot_rows(
    settings: Settings,
    tmdb: TMDBClient,
    douban: DoubanClient | None,
) -> tuple[int, list[dict]]:
    if settings.trending_source == "tmdb":
        rows = (await tmdb.trending("movie", pages=2)) + (
            await tmdb.trending("tv", pages=2)
        )
        return len(rows), rows

    douban = douban or DoubanClient(settings)
    movie_rows, tv_rows = await asyncio.gather(
        douban.hot("movie"),
        douban.hot("tv"),
    )
    source_rows = movie_rows + tv_rows
    semaphore = asyncio.Semaphore(8)

    async def resolve(row: dict) -> dict | None:
        async with semaphore:
            return await _resolve_douban_row(tmdb, row)

    resolved = await asyncio.gather(*(resolve(row) for row in source_rows))
    return len(source_rows), [row for row in resolved if row is not None]


async def sync_hot_targets(
    session: AsyncSession,
    settings: Settings,
    tmdb: TMDBClient,
    douban: DoubanClient | None = None,
) -> HotTargetSyncResult:
    fetched, rows = await _load_hot_rows(settings, tmdb, douban)
    source = "douban_hot" if settings.trending_source == "douban" else "tmdb_trending"
    result = HotTargetSyncResult(fetched=fetched, resolved=len(rows))

    previous_hot = list(
        (
            await session.execute(
                select(CatalogTarget).where(
                    CatalogTarget.source.in_(["douban_hot", "tmdb_trending"]),
                )
            )
        ).scalars()
    )
    for target in previous_hot:
        target.source = "hot_archive"
        target.source_rank = None

    existing_targets = {
        (target.media_type, target.tmdb_id): target
        for target in (await session.execute(select(CatalogTarget))).scalars()
    }
    existing_items = {
        (media_type, tmdb_id): item_id
        for media_type, tmdb_id, item_id in (
            await session.execute(
                select(MediaItem.media_type, MediaItem.tmdb_id, MediaItem.id)
                .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
                .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
                .where(
                    MediaItem.tmdb_id.is_not(None),
                    MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                    MediaSource.status == SourceStatus.available,
                    MediaSource.share_file_id.is_not(None),
                )
                .distinct()
            )
        ).all()
    }

    seen: set[tuple[MediaType, str]] = set()
    for row in rows:
        media_type = MediaType(str(row["media_type"]))
        tmdb_id = str(row["tmdb_id"])
        key = (media_type, tmdb_id)
        if key in seen:
            continue
        seen.add(key)
        media_item_id = existing_items.get(key)
        target = existing_targets.get(key)
        if target is None:
            session.add(
                CatalogTarget(
                    id=_target_id(media_type, tmdb_id),
                    source=source,
                    source_rank=row.get("rank"),
                    media_type=media_type,
                    title=str(row["title"]),
                    year=row.get("year"),
                    tmdb_id=tmdb_id,
                    status=(
                        CatalogTargetStatus.matched
                        if media_item_id
                        else CatalogTargetStatus.pending
                    ),
                    matched_media_item_id=media_item_id,
                )
            )
            result.created += 1
            if media_item_id:
                result.already_matched += 1
            continue
        target.source = source
        target.source_rank = row.get("rank")
        target.title = str(row["title"])
        target.year = row.get("year") or target.year
        if media_item_id:
            target.matched_media_item_id = media_item_id
            target.status = CatalogTargetStatus.matched
            target.next_search_at = None
            result.already_matched += 1
            continue
        target.status = CatalogTargetStatus.pending
        target.next_search_at = None
        result.reprioritized += 1

    await session.flush()
    return result


async def sync_top250_targets(
    session: AsyncSession,
    settings: Settings,
    tmdb: TMDBClient,
    douban: DoubanClient | None = None,
) -> HotTargetSyncResult:
    """Synchronize Douban Top 250 membership without duplicating search targets."""
    douban = douban or DoubanClient(settings)
    source_rows = await douban.top250()
    semaphore = asyncio.Semaphore(8)

    async def resolve(row: dict) -> dict | None:
        async with semaphore:
            matched = await _resolve_douban_row(tmdb, row)
            if matched:
                return matched
            try:
                aliases = await douban.aliases(str(row["douban_id"]))
            except (httpx.HTTPError, KeyError):
                return None
            for alias in aliases:
                alternative = await _resolve_douban_row(
                    tmdb, {**row, "title": alias}
                )
                if alternative:
                    alternative["title"] = row["title"]
                    alternative["year"] = row.get("year")
                    alternative["rank"] = row.get("rank")
                    return alternative
            return None

    resolved = await asyncio.gather(*(resolve(row) for row in source_rows))
    rows = [row for row in resolved if row is not None]
    result = HotTargetSyncResult(fetched=len(source_rows), resolved=len(rows))
    targets = list((await session.execute(select(CatalogTarget))).scalars())
    for target in targets:
        if DOUBAN_TOP250_COLLECTION not in _collection_ranks(target):
            continue
        _set_collection_rank(target, DOUBAN_TOP250_COLLECTION, None)
        if target.source == DOUBAN_TOP250_COLLECTION:
            target.source = "top250_archive"
            target.source_rank = None

    existing_targets = {
        (target.media_type, target.tmdb_id): target for target in targets
    }
    existing_items = {
        (media_type, tmdb_id): item_id
        for media_type, tmdb_id, item_id in (
            await session.execute(
                select(MediaItem.media_type, MediaItem.tmdb_id, MediaItem.id)
                .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
                .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
                .where(
                    MediaItem.tmdb_id.is_not(None),
                    MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                    MediaSource.status == SourceStatus.available,
                    MediaSource.share_file_id.is_not(None),
                )
                .distinct()
            )
        ).all()
    }

    for row in rows:
        media_type = MediaType.movie
        tmdb_id = str(row["tmdb_id"])
        key = (media_type, tmdb_id)
        media_item_id = existing_items.get(key)
        target = existing_targets.get(key)
        if target is None:
            target = CatalogTarget(
                id=_target_id(media_type, tmdb_id),
                source=DOUBAN_TOP250_COLLECTION,
                source_rank=row.get("rank"),
                media_type=media_type,
                title=str(row["title"]),
                year=row.get("year"),
                tmdb_id=tmdb_id,
                status=(
                    CatalogTargetStatus.matched
                    if media_item_id
                    else CatalogTargetStatus.pending
                ),
                matched_media_item_id=media_item_id,
            )
            session.add(target)
            existing_targets[key] = target
            result.created += 1
        elif target.source == "top250_archive":
            target.source = DOUBAN_TOP250_COLLECTION
            target.source_rank = row.get("rank")
            result.reprioritized += 1

        _set_collection_rank(
            target, DOUBAN_TOP250_COLLECTION, int(row.get("rank") or 0)
        )
        target.title = str(row["title"])
        target.year = row.get("year") or target.year
        if media_item_id:
            target.matched_media_item_id = media_item_id
            target.status = CatalogTargetStatus.matched
            target.next_search_at = None
            result.already_matched += 1
        elif target.status != CatalogTargetStatus.matched:
            target.status = CatalogTargetStatus.pending
            target.next_search_at = None

    await session.flush()
    return result
