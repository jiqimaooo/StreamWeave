"""Persistent local index for public Quark search results."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import redact_text
from internal.db.models import SearchIndexEntry, SearchIndexTerm
from internal.discovery.media_quality import parse_specs, video_quality_rank
from internal.discovery.resource_matching import (
    RESOURCE_EXCLUSION_MARKERS,
    candidate_has_excluded_content,
    candidate_is_non_video_noise,
    candidate_title_header,
    extract_years,
    is_collection_post,
    resource_text_contains_alias,
)


def normalize_search_text(value: str) -> str:
    return re.sub(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+", "", value.lower())[:1024]


def index_terms(value: str, *, limit: int = 256) -> list[str]:
    """Generate compact bigram terms; exact text is checked after DB lookup."""
    normalized = normalize_search_text(value)
    if not normalized:
        return []
    if len(normalized) == 1:
        return [normalized]
    seen: set[str] = set()
    terms: list[str] = []
    for index in range(len(normalized) - 1):
        term = normalized[index : index + 2]
        if term not in seen:
            seen.add(term)
            terms.append(term)
        if len(terms) >= limit:
            break
    return terms


def quality_score(title: str) -> int:
    return parse_specs(title)["sort_score"]


@dataclass(frozen=True)
class SearchCandidate:
    title: str
    share_url: str
    source_channel: str | None = None
    message_id: int | None = None


def _entry_id(share_url: str) -> str:
    return f"qsi_{hashlib.sha1(share_url.encode()).hexdigest()[:24]}"


def _year(title: str) -> int | None:
    values = sorted(extract_years(title))
    return values[0] if values else None


async def store_candidates(
    session: AsyncSession, candidates: list[SearchCandidate]
) -> int:
    """Upsert candidates and their n-gram terms. Returns newly inserted rows."""
    unique = {candidate.share_url: candidate for candidate in candidates}
    if not unique:
        return 0
    existing_rows = (
        await session.execute(
            select(SearchIndexEntry).where(SearchIndexEntry.share_url.in_(unique))
        )
    ).scalars().all()
    existing = {row.share_url: row for row in existing_rows}
    inserted = 0
    now = datetime.now(timezone.utc)
    changed_entry_ids: list[str] = []
    rebuilt_terms: list[SearchIndexTerm] = []
    for share_url, candidate in unique.items():
        has_excluded = candidate_has_excluded_content(candidate.title)
        is_noise = candidate_is_non_video_noise(candidate.title)
        excluded = has_excluded or is_noise
        normalized = normalize_search_text(candidate.title)
        row = existing.get(share_url)
        if row is None:
            if excluded:
                # Do not pollute the inverted index with known companion
                # material or non-video noise (games/music/exam/short-drama).
                continue
            row = SearchIndexEntry(
                id=_entry_id(share_url),
                share_url=share_url,
                raw_title=candidate.title,
                normalized_text=normalized,
                year=_year(candidate.title),
                quality_score=quality_score(candidate.title),
                source_channel=candidate.source_channel,
                message_id=candidate.message_id,
                status="available",
                last_seen_at=now,
            )
            row.terms = [SearchIndexTerm(term=term) for term in index_terms(candidate.title)]
            session.add(row)
            inserted += 1
            continue
        if excluded:
            row.status = "invalid"
            row.last_error = (
                "候选上下文包含非正片内容关键词"
                if has_excluded
                else "候选上下文为非影视噪声内容"
            )
            row.last_verified_at = now
            continue
        row.raw_title = candidate.title
        row.last_seen_at = now
        row.source_channel = candidate.source_channel or row.source_channel
        row.message_id = candidate.message_id or row.message_id
        row.quality_score = quality_score(candidate.title)
        if row.normalized_text != normalized:
            row.normalized_text = normalized
            row.year = _year(candidate.title)
            changed_entry_ids.append(row.id)
            for term in index_terms(candidate.title):
                rebuilt_terms.append(SearchIndexTerm(term=term, entry_id=row.id))
        # Invalid entries are permanent local rejects.  A repeated channel
        # crawl must not silently resurrect them.
        if row.status != "invalid":
            row.status = "available"
    if changed_entry_ids:
        for idx in range(0, len(changed_entry_ids), 500):
            chunk = changed_entry_ids[idx : idx + 500]
            await session.execute(
                delete(SearchIndexTerm).where(SearchIndexTerm.entry_id.in_(chunk))
            )
        if rebuilt_terms:
            session.add_all(rebuilt_terms)
    await session.flush()
    return inserted


async def search_local_candidates(
    session: AsyncSession,
    title: str,
    year: int | None,
    *,
    limit: int = 16,
    allow_later_years: bool = False,
) -> list[SearchCandidate]:
    target = normalize_search_text(title)
    terms = index_terms(title, limit=16)
    if not target or not terms:
        return []
    minimum = max(1, int(len(terms) * 0.6))
    # Rank before the shortlist limit, including rows written with older scores.
    text = func.lower(SearchIndexEntry.raw_title)
    resolution = case((or_(text.like("%4320%"), text.like("%8k%")), 6),
                      (or_(text.like("%2160%"), text.like("%4k%"), text.like("%uhd%")), 5),
                      (text.like("%1440%"), 4), (text.like("%1080%"), 3),
                      (text.like("%720%"), 2), (text.like("%480%"), 1), else_=0)
    original = case(
        (
            or_(
                text.like("%remux%"),
                text.like("%原盘%"),
                text.like("%原碟%"),
                text.like("%bdmv%"),
            ),
            2,
        ),
        (
            or_(
                text.like("%蓝光%"),
                text.like("%bluray%"),
                text.like("%blu-ray%"),
                text.like("%blu.ray%"),
                text.like("%bdrip%"),
            ),
            1,
        ),
        else_=0,
    )
    if len(target) == 1:
        rows = (
            await session.execute(
                select(SearchIndexEntry)
                .where(
                    SearchIndexEntry.status == "available",
                    SearchIndexEntry.normalized_text.contains(target),
                )
                .order_by(
                    (resolution * 10 + original).desc(),
                    SearchIndexEntry.quality_score.desc(),
                    SearchIndexEntry.last_seen_at.desc(),
                )
                .limit(max(limit * 8, limit))
            )
        ).scalars().all()
    else:
        ids = (
            await session.execute(
                select(SearchIndexTerm.entry_id)
                .join(SearchIndexEntry, SearchIndexEntry.id == SearchIndexTerm.entry_id)
                .where(
                    SearchIndexTerm.term.in_(terms),
                    SearchIndexEntry.status == "available",
                )
                .group_by(SearchIndexTerm.entry_id)
                .having(func.count(SearchIndexTerm.term) >= minimum)
                .order_by(
                    func.count(SearchIndexTerm.term).desc(),
                    func.max(resolution * 10 + original).desc(),
                    func.max(SearchIndexEntry.last_seen_at).desc(),
                )
                .limit(max(limit * 8, limit))
            )
        ).scalars().all()
        if not ids:
            return []
        rows = (
            await session.execute(
                select(SearchIndexEntry)
                .where(SearchIndexEntry.id.in_(ids))
                .order_by(SearchIndexEntry.quality_score.desc(), SearchIndexEntry.last_seen_at.desc())
            )
        ).scalars().all()
    title_years = extract_years(title)
    title_counts: dict[str, int] = {}
    for row in rows:
        if row.raw_title:
            title_counts[row.raw_title] = title_counts.get(row.raw_title, 0) + 1

    def _focus_score(raw: str) -> int:
        lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
        first = normalize_search_text(lines[0]) if lines else ""
        in_first = bool(target and target in first)
        if in_first and len(lines) <= 2 and len(raw or "") <= 160:
            return 3
        if in_first and len(lines) <= 5:
            return 2
        if len(lines) <= 3 and len(raw or "") <= 220:
            return 1
        return 0

    result = []
    invalidated = False
    now = datetime.now(timezone.utc)
    for row in sorted(
        rows,
        key=lambda value: (
            _focus_score(value.raw_title or ""),
            video_quality_rank({"file_name": value.raw_title}),
            value.last_seen_at.timestamp() if value.last_seen_at else 0.0,
        ),
        reverse=True,
    ):
        # Drop multi-link digest spam walls where a single message attaches >=4 unrelated share links.
        if title_counts.get(row.raw_title or "", 0) >= 4:
            continue
        if candidate_has_excluded_content(row.raw_title, allowed_aliases=(title,)):
            row.status = "invalid"
            row.last_error = "候选上下文包含非正片内容关键词"
            row.last_verified_at = now
            invalidated = True
            continue
        if candidate_is_non_video_noise(row.raw_title, allowed_aliases=(title,)):
            continue
        title_header = candidate_title_header(row.raw_title or "")
        if not title_header:
            continue
        if len(target) <= 3:
            if not resource_text_contains_alias(title_header, title):
                continue
        elif target not in normalize_search_text(title_header):
            continue
        if year:
            entry_years = extract_years(title_header) - title_years
            allow_collection_later = is_collection_post(title_header)
            if entry_years:
                if year not in entry_years:
                    if not (
                        (allow_later_years or allow_collection_later)
                        and any(y >= year for y in entry_years)
                    ):
                        continue
            elif row.year and row.year not in title_years and row.year != year:
                if not ((allow_later_years or allow_collection_later) and row.year >= year):
                    continue
        result.append(
            SearchCandidate(
                title=row.raw_title,
                share_url=row.share_url,
                source_channel=row.source_channel,
                message_id=row.message_id,
            )
        )
        if len(result) >= limit:
            break
    if invalidated:
        await session.flush()
    return result


async def known_invalid_share_urls(
    session: AsyncSession,
    share_urls: set[str] | list[str],
) -> set[str]:
    """Return URLs already confirmed invalid in the local search index."""
    cleaned = [str(url).strip() for url in share_urls if str(url or "").strip()]
    if not cleaned:
        return set()
    rows = (
        await session.execute(
            select(SearchIndexEntry.share_url).where(
                SearchIndexEntry.share_url.in_(cleaned),
                SearchIndexEntry.status == "invalid",
            )
        )
    ).scalars().all()
    return set(rows)


async def mark_index_invalid(
    session: AsyncSession, share_urls: set[str], error: str | None = None
) -> int:
    if not share_urls:
        return 0
    rows = (
        await session.execute(
            select(SearchIndexEntry).where(SearchIndexEntry.share_url.in_(share_urls))
        )
    ).scalars().all()
    for row in rows:
        row.status = "invalid"
        row.last_error = redact_text(error or "verified unavailable")[:1000]
        row.last_verified_at = datetime.now(timezone.utc)
    await session.flush()
    return len(rows)


async def mark_index_verified(session: AsyncSession, share_url: str) -> None:
    row = (
        await session.execute(
            select(SearchIndexEntry).where(SearchIndexEntry.share_url == share_url)
        )
    ).scalar_one_or_none()
    if row and row.status != "invalid":
        row.status = "available"
        row.last_error = None
        row.last_verified_at = datetime.now(timezone.utc)
        await session.flush()


async def invalidate_excluded_index_entries(
    session: AsyncSession,
    *,
    title: str | None = None,
    allowed_aliases: tuple[str, ...] | set[str] | list[str] = (),
) -> int:
    """Invalidate old index rows that predate the candidate content filter."""
    if not RESOURCE_EXCLUSION_MARKERS:
        return 0
    effective_aliases = allowed_aliases or ((title,) if title else ())
    conditions = [
        SearchIndexEntry.raw_title.ilike(f"%{marker}%")
        for marker in RESOURCE_EXCLUSION_MARKERS
    ]
    scope = []
    if title is not None:
        target = normalize_search_text(title)
        if not target:
            return 0
        scope.append(SearchIndexEntry.normalized_text.contains(target))
    # SQL narrows the candidates; the shared semantic check preserves explicit
    # adaptation prose. A raw LIKE update would undo that exception on each read.
    changed, cursor = 0, None
    while True:
        query = select(SearchIndexEntry.id, SearchIndexEntry.raw_title).where(
            SearchIndexEntry.status == "available", or_(*conditions), *scope,
        ).order_by(SearchIndexEntry.id).limit(500)
        if cursor is not None:
            query = query.where(SearchIndexEntry.id > cursor)
        rows = (await session.execute(query)).all()
        if not rows:
            break
        cursor = rows[-1].id
        rejected = [
            row.id
            for row in rows
            if candidate_has_excluded_content(row.raw_title, allowed_aliases=effective_aliases)
        ]
        if rejected:
            result = await session.execute(update(SearchIndexEntry).where(
                SearchIndexEntry.id.in_(rejected), SearchIndexEntry.status == "available",
            ).values(status="invalid", last_error="候选上下文包含非正片内容关键词",
                     last_verified_at=datetime.now(timezone.utc)))
            changed += int(result.rowcount or 0)
    await session.flush()
    return changed
