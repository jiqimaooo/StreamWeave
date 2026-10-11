"""Read-only source/title consistency audits and safe repair queueing."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    SearchIndexEntry,
    SourceStatus,
    ResourceRejection,
)
from internal.discovery.search_index import SearchCandidate
from internal.discovery.supplement import _candidate_matches_aliases
from internal.discovery.resource_matching import movie_video_is_serialized, series_video_matches
from internal.catalog.quark_expand import episode_numbers
from internal.incidents import record_incident, resolve_incident


RESOURCE_MATCH_AUDIT_KEY = "resource_match_audit"
RESOURCE_MATCH_AUDIT_LABEL = "历史资源匹配审计"
RESOURCE_MATCH_AUDIT_DESCRIPTION = (
    "检查已匹配资源的来源标题是否与媒体标题、原名一致；扫描只读，修复需人工确认。"
)
MAX_AUDIT_FINDINGS = 2000


@dataclass(frozen=True)
class AuditFinding:
    id: str
    media_item_id: str
    media_file_id: str
    source_id: str
    title: str
    year: int | None
    media_type: str
    source_url: str
    indexed_title: str
    reason: str

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "media_item_id": self.media_item_id,
            "media_file_id": self.media_file_id,
            "source_id": self.source_id,
            "title": self.title,
            "year": self.year,
            "media_type": self.media_type,
            "source_url": self.source_url,
            "indexed_title": self.indexed_title,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AuditReport:
    checked: int
    suspects: int
    unknown: int
    truncated: bool
    findings: list[AuditFinding]

    def as_dict(self) -> dict:
        return {
            "version": 1,
            "checked": self.checked,
            "suspects": self.suspects,
            "unknown": self.unknown,
            "truncated": self.truncated,
            "findings": [finding.as_dict() for finding in self.findings],
        }


@dataclass(frozen=True)
class AuditRepairResult:
    requested: int
    repaired: int
    skipped: int
    errors: list[str]
    queued_target_ids: list[str]
    media_item_ids: list[str] = field(default_factory=list)


def _finding_id(media_item_id: str, media_file_id: str, source_id: str) -> str:
    value = f"{media_item_id}:{media_file_id}:{source_id}"
    return f"rma_{hashlib.sha1(value.encode()).hexdigest()[:24]}"


def _aliases(title: str, original_title: str | None, extra_meta: str | None) -> set[str]:
    aliases = {title}
    if original_title:
        aliases.add(original_title)
    try:
        metadata = json.loads(extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if isinstance(metadata, dict):
        for key in ("title", "name", "original_title", "original_name"):
            value = metadata.get(key)
            if value:
                aliases.add(str(value))
    return aliases


def _audit_query():
    return (
        select(
            MediaItem.id.label("media_item_id"),
            MediaItem.title.label("title"),
            MediaItem.original_title.label("original_title"),
            MediaItem.year.label("year"),
            MediaItem.extra_meta.label("extra_meta"),
            MediaItem.media_type.label("media_type"),
            MediaFile.id.label("media_file_id"),
            MediaFile.filename.label("filename"),
            MediaSource.id.label("source_id"),
            MediaSource.share_url.label("source_url"),
            SearchIndexEntry.raw_title.label("indexed_title"),
        )
        .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
        .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
        .outerjoin(SearchIndexEntry, SearchIndexEntry.share_url == MediaSource.share_url)
        .where(
            MediaItem.status.in_([ItemStatus.active, ItemStatus.unmatched]),
            MediaItem.tmdb_id.is_not(None),
            MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
            MediaSource.provider == "quark",
            MediaSource.status == SourceStatus.available,
            MediaSource.share_url.is_not(None),
            MediaSource.share_url != "",
            MediaSource.share_file_id.is_not(None),
            MediaSource.share_file_id != "",
        )
        .order_by(MediaItem.id, MediaFile.id, MediaSource.id)
    )


async def scan_resource_match_audit(
    session: AsyncSession,
    *,
    progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
) -> AuditReport:
    """Audit currently usable indexed sources without contacting Quark or TMDB."""
    total = int((await session.execute(
        select(func.count()).select_from(_audit_query().subquery())
    )).scalar() or 0)
    checked = 0
    unknown = 0
    suspects = 0
    findings: list[AuditFinding] = []
    seen: set[str] = set()

    result = await session.stream(_audit_query())
    async for row in result:
        checked += 1
        serialized_movie = row.media_type == MediaType.movie and movie_video_is_serialized(
            row.indexed_title or "", {"file_name": row.filename},
        )
        mismatched_series = row.media_type in {MediaType.tv, MediaType.anime} and not series_video_matches(
            {"name": row.title, "original_name": row.original_title,
             "aliases": list(_aliases(row.title, row.original_title, row.extra_meta))},
            fallback_title=row.title, fallback_year=row.year,
            candidate_context=row.indexed_title or "", video={"file_name": row.filename},
            season=episode_numbers(row.filename, 0)[0],
        )
        if not row.indexed_title and not serialized_movie:
            unknown += 1
        else:
            candidate = SearchCandidate(
                title=row.indexed_title,
                share_url=row.source_url,
            )
            aliases = _aliases(row.title, row.original_title, row.extra_meta)
            if serialized_movie or mismatched_series or not _candidate_matches_aliases(candidate, aliases):
                reason = ("电影条目绑定了短剧或分集文件" if serialized_movie else
                          "电视剧来源文件的标题或年份与媒体身份不一致" if mismatched_series else
                          "来源索引标题与媒体标题及 TMDB 原名均不一致")
                suspects += 1
                finding_id = _finding_id(
                    row.media_item_id,
                    row.media_file_id,
                    row.source_id,
                )
                if finding_id not in seen and len(findings) < MAX_AUDIT_FINDINGS:
                    findings.append(
                        AuditFinding(
                            id=finding_id,
                            media_item_id=row.media_item_id,
                            media_file_id=row.media_file_id,
                            source_id=row.source_id,
                            title=row.title,
                            year=row.year,
                            media_type=row.media_type.value
                            if isinstance(row.media_type, MediaType)
                            else str(row.media_type),
                            source_url=row.source_url,
                            indexed_title=row.indexed_title,
                            reason=reason,
                        )
                    )
                    seen.add(finding_id)
                    await record_incident(
                        session, kind="resource_match", dedup_key=f"resource_match:{row.source_id}",
                        title=f"疑似资源错绑：{row.title}", message=reason + "，请核对后纠错",
                        fingerprint=f"{row.source_url}:{row.indexed_title}",
                        context={"media_item_id": row.media_item_id, "source_id": row.source_id},
                        action_path=f"/media?item={row.media_item_id}", severity="warning",
                    )
        if progress_callback and (checked == total or checked % 200 == 0):
            await progress_callback(checked, total)

    return AuditReport(
        checked=checked,
        suspects=suspects,
        unknown=unknown,
        truncated=suspects > len(findings),
        findings=findings,
    )


async def repair_resource_match_audit(
    session: AsyncSession,
    report: dict,
    *,
    finding_ids: list[str] | None = None,
) -> AuditRepairResult:
    """Invalidate confirmed suspect sources and requeue their catalog targets."""
    raw_findings = report.get("findings") if isinstance(report, dict) else None
    if not isinstance(raw_findings, list):
        return AuditRepairResult(0, 0, 0, ["没有可修复的审计报告"], [])
    selected = set(finding_ids or [])
    available = {
        str(row.get("id")): row
        for row in raw_findings
        if isinstance(row, dict) and row.get("id")
    }
    if selected:
        unknown = sorted(selected - available.keys())
        if unknown:
            return AuditRepairResult(
                len(selected), 0, 0, [f"审计报告中不存在的条目：{', '.join(unknown[:5])}"], []
            )
        rows = [available[key] for key in selected]
    else:
        rows = list(available.values())

    requested = len(rows)
    repaired = 0
    skipped = 0
    errors: list[str] = []
    queued_target_ids: list[str] = []
    media_item_ids: set[str] = set()
    now = datetime.now(timezone.utc)

    for row in rows:
        source_id = str(row.get("source_id") or "")
        try:
            source = await session.get(MediaSource, source_id)
            media_file = await session.get(MediaFile, str(row.get("media_file_id") or ""))
            item = await session.get(MediaItem, str(row.get("media_item_id") or ""))
            if source is None or media_file is None or item is None:
                skipped += 1
                continue
            if (
                source.media_file_id != media_file.id
                or media_file.media_item_id != item.id
                or source.status != SourceStatus.available
                or source.share_url != row.get("source_url")
            ):
                skipped += 1
                continue

            source.status = SourceStatus.invalid
            rejection = (await session.execute(select(ResourceRejection).where(
                ResourceRejection.media_type == item.media_type,
                ResourceRejection.tmdb_id == item.tmdb_id,
                ResourceRejection.share_url == source.share_url,
            ))).scalar_one_or_none()
            if rejection is None:
                session.add(ResourceRejection(
                    media_type=item.media_type, tmdb_id=item.tmdb_id,
                    share_url=source.share_url,
                    reason=str(row.get("reason") or "人工确认来源标题与媒体身份不一致")[:2000],
                ))
            media_item_ids.add(item.id)
            await resolve_incident(session, f"resource_match:{source.id}")
            remaining_sources = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(MediaSource)
                        .where(
                            MediaSource.media_file_id == media_file.id,
                            MediaSource.id != source.id,
                            MediaSource.status == SourceStatus.available,
                            MediaSource.share_file_id.is_not(None),
                            MediaSource.share_file_id != "",
                        )
                    )
                ).scalar()
                or 0
            )
            if remaining_sources == 0:
                media_file.status = ItemStatus.invalid
            await session.execute(
                update(PersonalCopy)
                .where(
                    PersonalCopy.source_id == source.id,
                    PersonalCopy.status == CopyStatus.ready,
                )
                .values(status=CopyStatus.missing)
            )
            target = (
                await session.execute(
                    select(CatalogTarget).where(
                        CatalogTarget.media_type == item.media_type,
                        CatalogTarget.tmdb_id == item.tmdb_id,
                    )
                )
            ).scalar_one_or_none()
            if target is None:
                target = CatalogTarget(
                    source="repair",
                    media_type=item.media_type,
                    title=item.title,
                    year=item.year,
                    tmdb_id=item.tmdb_id,
                )
                session.add(target)
                await session.flush()
            target.status = CatalogTargetStatus.pending
            target.next_search_at = now
            target.matched_media_item_id = item.id
            queued_target_ids.append(target.id)
            repaired += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{row.get('title') or source_id}: {exc}")

    await session.flush()
    return AuditRepairResult(
        requested=requested,
        repaired=repaired,
        skipped=skipped,
        errors=errors,
        queued_target_ids=queued_target_ids,
        media_item_ids=sorted(media_item_ids),
    )
