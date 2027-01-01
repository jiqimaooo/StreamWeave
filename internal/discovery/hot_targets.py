"""Turn the selected hot-content list into searchable catalog targets."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx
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


_CHINESE_SEASON_SUFFIX_RE = re.compile(
    r"(?:\s*第\s*([0-9]+|[一二两三四五六七八九十百]+)\s*[季部辑]|\s+season\s*(\d+)|\s+s0*(\d{1,2}))\s*$",
    re.I,
)
_TRAILING_SEASON_DIGIT_RE = re.compile(r"^(.*[^\d\s])\s*([2-9]|1\d)\s*$")
_SUBTITLE_SPLIT_RE = re.compile(r"^(.+?)\s*[·：:]\s*.+$")


def _title_keys(value: str, *, media_type: str | None = None) -> set[str]:
    keys = {_key(value)}
    without_season = _CHINESE_SEASON_SUFFIX_RE.sub("", value).strip()
    if without_season and without_season != value:
        keys.add(_key(without_season))
    if media_type == "tv":
        digit_match = _TRAILING_SEASON_DIGIT_RE.match(without_season or value)
        if digit_match:
            base = digit_match.group(1).strip()
            if len(_key(base)) >= 2:
                keys.add(_key(base))
        sub_match = _SUBTITLE_SPLIT_RE.match(without_season or value)
        if sub_match:
            base = sub_match.group(1).strip()
            if len(_key(base)) >= 2:
                keys.add(_key(base))
    return {key for key in keys if key}


def _series_fallback_queries(title: str) -> list[tuple[str, bool]]:
    """Return stripped base-show titles and whether they imply a later season."""
    queries: list[tuple[str, bool]] = []
    seen: set[str] = {title.strip()}

    def add(text: str, later_season: bool) -> None:
        cleaned = text.strip()
        if cleaned and cleaned not in seen and len(_key(cleaned)) >= 2:
            seen.add(cleaned)
            queries.append((cleaned, later_season))

    season_match = _CHINESE_SEASON_SUFFIX_RE.search(title)
    if season_match:
        raw_num = season_match.group(1) or season_match.group(2) or season_match.group(3) or ""
        later = raw_num not in {"1", "01", "一"}
        base = _CHINESE_SEASON_SUFFIX_RE.sub("", title).strip()
        add(base, later)
    else:
        base = title.strip()

    digit_match = _TRAILING_SEASON_DIGIT_RE.match(base)
    if digit_match:
        add(digit_match.group(1), True)

    sub_match = _SUBTITLE_SPLIT_RE.match(base)
    if sub_match:
        add(sub_match.group(1), True)
    return queries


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
DOUBAN_VARIETY_COLLECTION = "douban_variety"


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


async def _resolve_douban_row(
    tmdb: TMDBClient,
    row: dict,
    *,
    allow_earlier_year: bool = False,
    enforce_availability: bool = True,
) -> dict | None:
    media_type = str(row["media_type"])
    raw_title = str(row["title"])
    source_keys = _title_keys(raw_title, media_type=media_type)

    def matching(
        rows: list[dict],
        keys: set[str],
        *,
        earlier_year_ok: bool,
    ) -> list[dict]:
        matched = []
        for candidate in rows:
            candidate_keys = _title_keys(
                str(candidate.get("title") or candidate.get("name") or ""),
                media_type=media_type,
            ) | _title_keys(
                str(candidate.get("original_title") or candidate.get("original_name") or ""),
                media_type=media_type,
            )
            if not keys.intersection(candidate_keys):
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
                if earlier_year_ok:
                    if candidate_year > int(source_year) + 1 or candidate_year < 1990:
                        continue
                else:
                    tolerance = 1
                    if abs(candidate_year - int(source_year)) > tolerance:
                        continue
            matched.append(candidate)
        return matched

    candidates = await tmdb.search(media_type, raw_title, row.get("year"))
    exact = matching(candidates, source_keys, earlier_year_ok=allow_earlier_year)
    if not exact and row.get("year"):
        exact = matching(
            await tmdb.search(media_type, raw_title, None),
            source_keys,
            earlier_year_ok=allow_earlier_year,
        )
    if not exact and media_type == "tv":
        for fallback_title, is_later_season in _series_fallback_queries(raw_title):
            fallback_keys = source_keys | _title_keys(fallback_title, media_type=media_type)
            earlier_ok = allow_earlier_year or is_later_season
            fallback_rows = await tmdb.search(
                media_type,
                fallback_title,
                None if earlier_ok else row.get("year"),
            )
            exact = matching(
                fallback_rows,
                fallback_keys,
                earlier_year_ok=earlier_ok,
            )
            if exact:
                break
    if not exact:
        return None
    candidate = max(exact, key=lambda item: float(item.get("popularity") or 0))
    release_date = str(
        candidate.get("release_date") or candidate.get("first_air_date") or ""
    )
    if enforce_availability:
        from internal.discovery.tmdb import business_today

        if media_type == "movie" and not tmdb._movie_is_available(release_date):
            return None
        if media_type == "tv" and not tmdb._tv_is_available(release_date, today=business_today()):
            return None
    return {
        "tmdb_id": str(candidate["id"]),
        "media_type": media_type,
        "title": candidate.get("title") or candidate.get("name") or raw_title,
        "year": int(release_date[:4]) if len(release_date) >= 4 else row.get("year"),
        "rank": row.get("rank"),
        "source_title": raw_title,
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


_ONGOING_SERIES_STATUSES = {"returning series", "in production"}
_ONGOING_RECHECK_INTERVAL = timedelta(hours=20)


def _item_extra_meta(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _needs_ongoing_recheck(
    target: CatalogTarget,
    item_meta: dict,
    *,
    now: datetime,
) -> bool:
    """Keep active/incomplete episodic hot targets eligible for daily episode catch-up."""
    if target.media_type not in {MediaType.tv, MediaType.anime}:
        return False
    if target.status == CatalogTargetStatus.skipped:
        return False
    series_incomplete = item_meta.get("series_complete") is False
    series_status = str(item_meta.get("series_status") or "").strip().lower()
    is_ongoing = series_status in _ONGOING_SERIES_STATUSES
    if not (series_incomplete or is_ongoing):
        return False
    last_searched = target.last_searched_at
    if last_searched is not None:
        if last_searched.tzinfo is None:
            last_searched = last_searched.replace(tzinfo=timezone.utc)
        if now - last_searched < _ONGOING_RECHECK_INTERVAL:
            return False
    return True


def _apply_existing_item_status(
    target: CatalogTarget,
    media_item_id: str,
    item_meta: dict,
    *,
    now: datetime,
) -> bool:
    """Update target status when a matching MediaItem exists; return True if newly queued."""
    target.matched_media_item_id = media_item_id
    if _needs_ongoing_recheck(target, item_meta, now=now):
        target.status = CatalogTargetStatus.pending
        target.next_search_at = None
        return True
    target.status = CatalogTargetStatus.matched
    target.next_search_at = None
    return False


async def sync_hot_targets(
    session: AsyncSession,
    settings: Settings,
    tmdb: TMDBClient,
    douban: DoubanClient | None = None,
) -> HotTargetSyncResult:
    fetched, rows = await _load_hot_rows(settings, tmdb, douban)
    source = "douban_hot" if settings.trending_source == "douban" else "tmdb_trending"
    result = HotTargetSyncResult(fetched=fetched, resolved=len(rows))
    if not rows:
        return result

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
    now = datetime.now(timezone.utc)
    existing_items: dict[tuple[MediaType, str], str] = {}
    existing_items_meta: dict[str, dict] = {}
    for media_type, tmdb_id, item_id, extra_meta in (
        await session.execute(
            select(
                MediaItem.media_type,
                MediaItem.tmdb_id,
                MediaItem.id,
                MediaItem.extra_meta,
            )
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
    ).all():
        existing_items[(media_type, tmdb_id)] = item_id
        existing_items_meta[item_id] = _item_extra_meta(extra_meta)

    seen: set[tuple[MediaType, str]] = set()
    for row in rows:
        media_type = MediaType(str(row["media_type"]))
        tmdb_id = str(row["tmdb_id"])
        # Avoid duplicating popular anime under both tv and anime when AniList
        # already tracks the same TMDB TV identity as anime.
        if media_type == MediaType.tv and (
            (MediaType.anime, tmdb_id) in existing_targets
            or (MediaType.anime, tmdb_id) in existing_items
        ):
            media_type = MediaType.anime
        key = (media_type, tmdb_id)
        if key in seen:
            continue
        seen.add(key)
        media_item_id = existing_items.get(key)
        target = existing_targets.get(key)
        if target is None:
            new_target = CatalogTarget(
                id=_target_id(media_type, tmdb_id),
                source=source,
                source_rank=row.get("rank"),
                media_type=media_type,
                title=str(row["title"]),
                year=row.get("year"),
                tmdb_id=tmdb_id,
                status=CatalogTargetStatus.pending,
                matched_media_item_id=media_item_id,
            )
            if media_item_id:
                queued = _apply_existing_item_status(
                    new_target,
                    media_item_id,
                    existing_items_meta.get(media_item_id, {}),
                    now=now,
                )
                if not queued:
                    result.already_matched += 1
            session.add(new_target)
            result.created += 1
            continue
        target.source = source
        target.source_rank = row.get("rank")
        target.title = str(row["title"])
        target.year = row.get("year") or target.year
        if media_item_id:
            queued = _apply_existing_item_status(
                target,
                media_item_id,
                existing_items_meta.get(media_item_id, {}),
                now=now,
            )
            if queued:
                result.reprioritized += 1
            else:
                result.already_matched += 1
            continue
        if target.status != CatalogTargetStatus.skipped:
            next_at = target.next_search_at
            if next_at is not None and next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            if not (
                target.status == CatalogTargetStatus.not_found
                and next_at is not None
                and next_at > now
            ):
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
    if not rows:
        return result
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
    now = datetime.now(timezone.utc)
    existing_items: dict[tuple[MediaType, str], str] = {}
    existing_items_meta: dict[str, dict] = {}
    for media_type, tmdb_id, item_id, extra_meta in (
        await session.execute(
            select(
                MediaItem.media_type,
                MediaItem.tmdb_id,
                MediaItem.id,
                MediaItem.extra_meta,
            )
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
    ).all():
        existing_items[(media_type, tmdb_id)] = item_id
        existing_items_meta[item_id] = _item_extra_meta(extra_meta)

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
        elif target.status not in {CatalogTargetStatus.matched, CatalogTargetStatus.skipped}:
            now_utc = datetime.now(timezone.utc)
            next_at = target.next_search_at
            if next_at is not None and next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            if not (
                target.status == CatalogTargetStatus.not_found
                and next_at is not None
                and next_at > now_utc
            ):
                target.status = CatalogTargetStatus.pending
                target.next_search_at = None

    await session.flush()
    return result


def _mark_item_as_variety(item: MediaItem) -> None:
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    if metadata.get("content_kind") == "variety":
        return
    metadata["content_kind"] = "variety"
    item.extra_meta = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))


async def sync_variety_targets(
    session: AsyncSession,
    settings: Settings,
    tmdb: TMDBClient,
    douban: DoubanClient | None = None,
) -> HotTargetSyncResult:
    """Synchronize Douban recent-hot variety shows into searchable catalog targets."""
    douban = douban or DoubanClient(settings)
    source_rows = await douban.hot_variety()
    semaphore = asyncio.Semaphore(8)

    async def resolve(row: dict) -> dict | None:
        async with semaphore:
            matched = await _resolve_douban_row(tmdb, row, allow_earlier_year=True)
            if matched:
                return matched
            try:
                aliases = await douban.aliases(str(row["douban_id"]), media_type="tv")
            except (httpx.HTTPError, KeyError):
                return None
            for alias in aliases:
                alternative = await _resolve_douban_row(
                    tmdb,
                    {**row, "title": alias},
                    allow_earlier_year=True,
                )
                if alternative:
                    alternative["rank"] = row.get("rank")
                    alternative["source_title"] = row["title"]
                    return alternative
            return None

    resolved = await asyncio.gather(*(resolve(row) for row in source_rows))
    rows = [row for row in resolved if row is not None]
    result = HotTargetSyncResult(fetched=len(source_rows), resolved=len(rows))
    if not rows:
        return result

    targets = list((await session.execute(select(CatalogTarget))).scalars())
    for target in targets:
        if DOUBAN_VARIETY_COLLECTION not in _collection_ranks(target):
            continue
        _set_collection_rank(target, DOUBAN_VARIETY_COLLECTION, None)
        if target.source == DOUBAN_VARIETY_COLLECTION:
            target.source = "variety_archive"
            target.source_rank = None

    existing_targets = {
        (target.media_type, target.tmdb_id): target for target in targets
    }
    now = datetime.now(timezone.utc)
    existing_items: dict[tuple[MediaType, str], str] = {}
    existing_items_meta: dict[str, dict] = {}
    for media_type, tmdb_id, item_id, extra_meta in (
        await session.execute(
            select(
                MediaItem.media_type,
                MediaItem.tmdb_id,
                MediaItem.id,
                MediaItem.extra_meta,
            )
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
    ).all():
        existing_items[(media_type, tmdb_id)] = item_id
        existing_items_meta[item_id] = _item_extra_meta(extra_meta)

    seen: set[tuple[MediaType, str]] = set()
    matched_item_ids: set[str] = set()
    for row in rows:
        media_type = MediaType.tv
        tmdb_id = str(row["tmdb_id"])
        if (
            (MediaType.anime, tmdb_id) in existing_targets
            or (MediaType.anime, tmdb_id) in existing_items
        ):
            continue
        key = (media_type, tmdb_id)
        if key in seen:
            continue
        seen.add(key)
        media_item_id = existing_items.get(key)
        target = existing_targets.get(key)
        if target is None:
            target = CatalogTarget(
                id=_target_id(media_type, tmdb_id),
                source=DOUBAN_VARIETY_COLLECTION,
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
        elif target.source in {"variety_archive", "hot_archive"}:
            target.source = DOUBAN_VARIETY_COLLECTION
            target.source_rank = row.get("rank")
            result.reprioritized += 1

        _set_collection_rank(
            target, DOUBAN_VARIETY_COLLECTION, int(row.get("rank") or 0)
        )
        target.title = str(row["title"])
        target.year = row.get("year") or target.year
        if media_item_id:
            queued = _apply_existing_item_status(
                target,
                media_item_id,
                existing_items_meta.get(media_item_id, {}),
                now=now,
            )
            matched_item_ids.add(media_item_id)
            if queued:
                result.reprioritized += 1
            else:
                result.already_matched += 1
        elif target.status not in {CatalogTargetStatus.matched, CatalogTargetStatus.skipped}:
            now_utc = datetime.now(timezone.utc)
            next_at = target.next_search_at
            if next_at is not None and next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            if not (
                target.status == CatalogTargetStatus.not_found
                and next_at is not None
                and next_at > now_utc
            ):
                target.status = CatalogTargetStatus.pending
                target.next_search_at = None

    if matched_item_ids:
        existing_media = (
            await session.execute(
                select(MediaItem).where(MediaItem.id.in_(matched_item_ids))
            )
        ).scalars()
        for item in existing_media:
            _mark_item_as_variety(item)

    await session.flush()
    return result
