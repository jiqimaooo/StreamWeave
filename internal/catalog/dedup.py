"""Conservative media-file deduplication and dry-run reporting."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from internal.db.models import (
    CopyStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaType,
    PlaybackLog,
    PlaybackRepairJob,
    SourceStatus,
    TransferJob,
)
from internal.discovery.media_quality import video_quality_rank


@dataclass
class MediaDedupGroup:
    media_item_id: str
    tmdb_id: str | None
    title: str
    media_type: str
    content_key: str
    primary_file_id: str
    duplicate_file_ids: list[str] = field(default_factory=list)
    duplicate_source_ids: list[str] = field(default_factory=list)
    protected_file_ids: list[str] = field(default_factory=list)
    primary_detail: dict[str, object] = field(default_factory=dict)
    duplicate_details: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "media_item_id": self.media_item_id,
            "tmdb_id": self.tmdb_id,
            "title": self.title,
            "media_type": self.media_type,
            "content_key": self.content_key,
            "primary_file_id": self.primary_file_id,
            "duplicate_file_ids": list(self.duplicate_file_ids),
            "duplicate_source_ids": list(self.duplicate_source_ids),
            "protected_file_ids": list(self.protected_file_ids),
            "primary": dict(self.primary_detail),
            "duplicates": [dict(detail) for detail in self.duplicate_details],
        }


def media_content_key(media_file: MediaFile, item: MediaItem) -> str:
    if media_file.episode is not None:
        return f"S{media_file.episode.season_number:02d}E{media_file.episode.episode_number:03d}"
    if item.media_type in {MediaType.movie, MediaType.documentary}:
        return "movie"
    return f"unassigned:{(media_file.filename or '').casefold()}"


def _file_quality_rank(media_file: MediaFile) -> tuple[int, int, int, int, int]:
    hints = " ".join(
        part
        for part in (
            media_file.resolution or "",
            media_file.hdr_type or "",
            media_file.codec or "",
        )
        if part
    )
    return video_quality_rank(
        {
            "filename": media_file.filename or "",
            "size": media_file.file_size,
            "candidate_context": hints,
        }
    )


def _source_rank(media_file: MediaFile) -> tuple[int, tuple[int, int, int, int, int], int, str]:
    available = [
        source
        for source in media_file.sources
        if source.status == SourceStatus.available and source.share_file_id
    ]
    priority = min((source.priority for source in available), default=10_000)
    quality = _file_quality_rank(media_file)
    # Existing published files keep their canonical ID/STRM link; among files
    # with the same publication status, higher technical quality always wins
    # before source priority and ID tie breakers.
    return (
        0 if media_file.logical_path else 1,
        tuple(-value for value in quality),
        priority,
        media_file.id,
    )


def _file_detail(media_file: MediaFile) -> dict[str, object]:
    """Return the review fields needed before a duplicate is merged."""
    return {
        "id": media_file.id,
        "filename": media_file.filename,
        "file_size": media_file.file_size,
        "logical_path": media_file.logical_path,
        "status": media_file.status.value,
        "sources": [
            {
                "id": source.id,
                "provider": source.provider,
                "share_url": source.share_url,
                "share_id": source.share_id,
                "share_file_id": source.share_file_id,
                "share_parent_id": source.share_parent_id,
                "status": source.status.value,
                "priority": source.priority,
            }
            for source in media_file.sources
        ],
    }


async def _load_item_files(
    session: AsyncSession,
    media_item_id: str,
) -> tuple[MediaItem, list[MediaFile]] | None:
    item = (
        await session.execute(
            select(MediaItem)
            .where(MediaItem.id == media_item_id)
            .options(
                selectinload(MediaItem.files)
                .selectinload(MediaFile.sources),
                selectinload(MediaItem.files)
                .selectinload(MediaFile.episode),
                selectinload(MediaItem.files)
                .selectinload(MediaFile.copies),
            )
        )
    ).scalar_one_or_none()
    if item is None:
        return None
    return item, list(item.files)


async def _referenced_file_ids(
    session: AsyncSession,
    file_ids: list[str],
) -> set[str]:
    """Find files that cannot be merged without a separate reference review."""
    if not file_ids:
        return set()
    referenced_ids: set[str] = set()
    referenced_ids.update(
        (
            await session.execute(
                select(PlaybackLog.media_file_id).where(
                    PlaybackLog.media_file_id.in_(file_ids)
                )
            )
        ).scalars()
    )
    referenced_ids.update(
        (
            await session.execute(
                select(TransferJob.media_file_id).where(
                    TransferJob.media_file_id.in_(file_ids)
                )
            )
        ).scalars()
    )
    referenced_ids.update(
        (
            await session.execute(
                select(PlaybackRepairJob.media_file_id).where(
                    PlaybackRepairJob.media_file_id.in_(file_ids)
                )
            )
        ).scalars()
    )
    return referenced_ids


def _build_item_reports(
    item: MediaItem,
    files: list[MediaFile],
    referenced_ids: set[str],
    *,
    dry_run: bool,
) -> list[MediaDedupGroup]:
    """Build reports and optionally merge duplicate groups for one item."""
    groups: dict[str, list[MediaFile]] = {}
    for media_file in files:
        if media_file.status != ItemStatus.active:
            continue
        groups.setdefault(media_content_key(media_file, item), []).append(media_file)

    reports: list[MediaDedupGroup] = []
    for content_key, candidates in groups.items():
        if len(candidates) < 2:
            continue
        ordered = sorted(candidates, key=_source_rank)
        primary, duplicates = ordered[0], ordered[1:]
        report = MediaDedupGroup(
            media_item_id=item.id,
            tmdb_id=item.tmdb_id,
            title=item.title,
            media_type=item.media_type.value,
            content_key=content_key,
            primary_file_id=primary.id,
            primary_detail=_file_detail(primary),
        )
        primary_sources = {
            (
                source.provider,
                source.share_url,
                source.share_file_id,
                source.share_parent_id,
            )
            for source in primary.sources
        }
        primary_quality = _file_quality_rank(primary)
        min_primary_priority = min(
            (source.priority for source in primary.sources),
            default=10,
        )
        for duplicate in duplicates:
            report.duplicate_file_ids.append(duplicate.id)
            report.duplicate_details.append(_file_detail(duplicate))
            if duplicate.copies or duplicate.id in referenced_ids:
                report.protected_file_ids.append(duplicate.id)
                # Do not change a row that still has playback/copy references;
                # it needs an explicit cleanup review after those references
                # are migrated or expired.
                continue
            duplicate_quality = _file_quality_rank(duplicate)
            duplicate_available = [
                source
                for source in duplicate.sources
                if source.status == SourceStatus.available and source.share_file_id
            ]
            promote_duplicate = (
                not dry_run
                and bool(duplicate_available)
                and duplicate_quality > primary_quality
            )
            promoted_source_ids: set[str] = set()
            if promote_duplicate:
                min_primary_priority -= 1
            for source in duplicate.sources:
                identity = (
                    source.provider,
                    source.share_url,
                    source.share_file_id,
                    source.share_parent_id,
                )
                report.duplicate_source_ids.append(source.id)
                if dry_run:
                    continue
                if identity in primary_sources:
                    source.status = SourceStatus.invalid
                    continue
                source.media_file_id = primary.id
                if promote_duplicate and source.status == SourceStatus.available and source.share_file_id:
                    source.priority = min_primary_priority
                    promoted_source_ids.add(source.id)
                primary_sources.add(identity)
            if promote_duplicate and promoted_source_ids:
                primary.filename = duplicate.filename or primary.filename
                if duplicate.file_size:
                    primary.file_size = duplicate.file_size
                if duplicate.resolution:
                    primary.resolution = duplicate.resolution
                if duplicate.codec:
                    primary.codec = duplicate.codec
                if duplicate.hdr_type:
                    primary.hdr_type = duplicate.hdr_type
                primary_quality = duplicate_quality
                for copy in primary.copies:
                    if copy.status == CopyStatus.ready and copy.source_id not in promoted_source_ids:
                        copy.status = CopyStatus.missing
                        copy.cleanup_pending = True
            if not dry_run:
                duplicate.status = ItemStatus.invalid
        reports.append(report)
    return reports


async def deduplicate_media_item_files(
    session: AsyncSession,
    media_item_id: str,
    *,
    dry_run: bool = False,
) -> list[MediaDedupGroup]:
    """Merge duplicate active files while retaining original share data.

    This operation never deletes Quark shares or local files.  Duplicate
    catalog rows are marked invalid, and their distinct sources are attached
    to the canonical row.  Physical STRM/NFO cleanup remains a separate,
    reviewable operation.
    """
    loaded = await _load_item_files(session, media_item_id)
    if loaded is None:
        return []
    item, files = loaded
    duplicate_ids = [
        duplicate.id
        for candidates in _group_active_files(files, item).values()
        if len(candidates) > 1
        for duplicate in sorted(candidates, key=_source_rank)[1:]
    ]
    referenced_ids = await _referenced_file_ids(session, duplicate_ids)
    reports = _build_item_reports(item, files, referenced_ids, dry_run=dry_run)
    if not dry_run:
        await session.flush()
    return reports


def _group_active_files(
    files: list[MediaFile],
    item: MediaItem,
) -> dict[str, list[MediaFile]]:
    groups: dict[str, list[MediaFile]] = {}
    for media_file in files:
        if media_file.status != ItemStatus.active:
            continue
        groups.setdefault(media_content_key(media_file, item), []).append(media_file)
    return groups


async def plan_media_file_dedup(
    session: AsyncSession,
    *,
    media_item_ids: set[str] | None = None,
) -> list[MediaDedupGroup]:
    """Build a complete dry-run report for existing duplicate catalog rows."""
    query = (
        select(MediaItem)
        .options(
            selectinload(MediaItem.files).selectinload(MediaFile.sources),
            selectinload(MediaItem.files).selectinload(MediaFile.episode),
            selectinload(MediaItem.files).selectinload(MediaFile.copies),
        )
        .order_by(MediaItem.id)
    )
    if media_item_ids:
        query = query.where(MediaItem.id.in_(media_item_ids))
    items = list((await session.execute(query)).scalars())
    all_duplicate_ids: list[str] = []
    item_files: list[tuple[MediaItem, list[MediaFile]]] = []
    for item in items:
        files = list(item.files)
        item_files.append((item, files))
        for candidates in _group_active_files(files, item).values():
            if len(candidates) > 1:
                all_duplicate_ids.extend(
                    duplicate.id
                    for duplicate in sorted(candidates, key=_source_rank)[1:]
                )
    referenced_ids = await _referenced_file_ids(session, all_duplicate_ids)
    report: list[MediaDedupGroup] = []
    for item, files in item_files:
        report.extend(_build_item_reports(item, files, referenced_ids, dry_run=True))
    return report
