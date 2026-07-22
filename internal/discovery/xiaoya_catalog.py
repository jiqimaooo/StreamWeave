"""Read Xiaoya's catalog as metadata targets without retaining its URLs."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)

TMDB_PART_RE = re.compile(r"^\{tmdb-(\d+)\}$", re.I)
TITLE_YEAR_RE = re.compile(r"^(.*?)\s*[（(]((?:19|20)\d{2})[）)]\s*$")


@dataclass(frozen=True)
class XiaoyaTarget:
    media_type: MediaType
    title: str
    year: int | None
    tmdb_id: str


@dataclass
class TargetSyncResult:
    parsed: int = 0
    created: int = 0
    already_known: int = 0


def parse_xiaoya_target(line: str) -> XiaoyaTarget | None:
    """Parse only the path before '#'; the Xiaoya playback URL is discarded."""
    raw_path = line.split("#", 1)[0].strip().lstrip("/")
    if not raw_path:
        return None
    parts = PurePosixPath(raw_path).parts
    marker_index = next(
        (index for index, part in enumerate(parts) if TMDB_PART_RE.fullmatch(part)),
        None,
    )
    if marker_index is None or marker_index < 1:
        return None
    tmdb_match = TMDB_PART_RE.fullmatch(parts[marker_index])
    assert tmdb_match is not None
    before = parts[:marker_index]
    if "电影" in before:
        media_type = MediaType.movie
    elif "电视剧" in before:
        media_type = MediaType.tv
    else:
        return None
    folder = parts[marker_index - 1].strip()
    match = TITLE_YEAR_RE.fullmatch(folder)
    title = (match.group(1) if match else folder).strip()
    year = int(match.group(2)) if match else None
    if not title or "刮削失败" in title:
        return None
    return XiaoyaTarget(media_type, title, year, tmdb_match.group(1))


def read_xiaoya_targets(path: Path) -> dict[tuple[MediaType, str], XiaoyaTarget]:
    targets: dict[tuple[MediaType, str], XiaoyaTarget] = {}
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            target = parse_xiaoya_target(line)
            if target:
                targets[(target.media_type, target.tmdb_id)] = target
    return targets


def _target_id(target: XiaoyaTarget) -> str:
    digest = hashlib.sha1(
        f"{target.media_type.value}:{target.tmdb_id}".encode()
    ).hexdigest()[:24]
    return f"qmt_{digest}"


async def sync_xiaoya_targets(session: AsyncSession, path: Path) -> TargetSyncResult:
    targets = read_xiaoya_targets(path)
    result = TargetSyncResult(parsed=len(targets))
    existing_targets = {
        (row.media_type, row.tmdb_id): row
        for row in (await session.execute(select(CatalogTarget))).scalars()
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
                    MediaSource.status == SourceStatus.available,
                    MediaSource.share_file_id.is_not(None),
                )
                .distinct()
            )
        ).all()
    }
    for key, target in targets.items():
        if key in existing_targets:
            result.already_known += 1
            continue
        media_item_id = existing_items.get(key)
        session.add(
            CatalogTarget(
                id=_target_id(target),
                source="xiaoya",
                media_type=target.media_type,
                title=target.title,
                year=target.year,
                tmdb_id=target.tmdb_id,
                status=(
                    CatalogTargetStatus.matched
                    if media_item_id
                    else CatalogTargetStatus.pending
                ),
                matched_media_item_id=media_item_id,
            )
        )
        result.created += 1
    await session.flush()
    return result
