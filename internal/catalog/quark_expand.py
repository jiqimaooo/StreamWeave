"""Expand user-owned Quark share directories into file-level catalog rows."""

from __future__ import annotations

import hashlib
import json
import re
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.discovery.media_quality import parse_specs
from internal.db.models import (
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    PlaybackLog,
    SearchIndexEntry,
    SourceStatus,
    TransferJob,
)
from internal.catalog.dedup import deduplicate_media_item_files
from internal.discovery.source_health import is_permanent_source_error
from internal.failures.registry import FailureRegistry
from internal.discovery.resource_matching import (
    is_companion_video_path,
    movie_video_is_serialized,
    series_video_matches,
)

EPISODE_RE = re.compile(r"(?<![a-z0-9])S0*(\d{1,2})[._\-\s]*E0*(\d{1,4})(?!\d)", re.I)
EP_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:ep[._\-\s]*|e)0*(\d{1,4})(?![a-z0-9]|\.\d)",
    re.I,
)
CHINESE_EPISODE_RE = re.compile(
    r"第\s*([0-9]{1,4}|[〇零一二两三四五六七八九十百千]+)\s*[集话話期回]"
)
VARIETY_HALF_EPISODE_RE = re.compile(
    r"第\s*([0-9]{1,3}|[〇零一二两三四五六七八九十百]+)\s*期\s*([上下])"
)
_VARIETY_BONUS_RE = re.compile(
    r"(?:先导片|特别加更|超前彩蛋|超前看|加更(?:版)?|纯享(?:版)?|未播(?:片段|花絮)?|彩蛋|抢先看|会员版|衍生|直拍|特辑|看点|精华版|幕后|陪看|reaction|福利篇|专访|直播回放|特别联动|会客厅|聊天室|花絮|片花|番外)",
    re.I,
)
BRACKET_EP_RE = re.compile(
    r"(?:[\[【]|\s-\s)\s*0*(\d{1,4})(?:v\d)?\s*(?:[\]】]|(?=\s*[\[【(（.]|\s|$))",
    re.I,
)
NUMBER_EPISODE_RE = re.compile(
    r"^0*(\d{1,4})(?!\d)(?!\s*(?:k|p|fps|帧|bit|hz|mbps|kbps)(?![a-z0-9]))(?:\D|$)",
    re.I,
)
SEASON_NUMBER_RE = re.compile(
    r"(?<![a-z0-9])(?:season|s)[._\-\s]*0*(\d{1,2})(?![a-z0-9]|\.\d)", re.I
)
CHINESE_SEASON_RE = re.compile(
    r"(?:第\s*)?([0-9]{1,2}|[〇零一二两三四五六七八九十百]+)\s*季"
)
_SEASON_RANGE_RE = re.compile(
    r"(?:第\s*)?(?:[0-9]{1,2}|[〇零一二两三四五六七八九十]+)\s*[-~～—至到]\s*(?:第\s*)?(?:[0-9]{1,2}|[〇零一二两三四五六七八九十]+)\s*季"
    r"|(?<![a-z0-9])s0*\d{1,2}\s*[-~～—至]\s*s?0*\d{1,2}(?![a-z0-9])",
    re.I,
)
_NON_EPISODE_NUMBERS = {480, 720, 1080, 1440, 2160, 4320}
_CHINESE_DIGITS = {
    "〇": 0,
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _chinese_number(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    if not value:
        return None
    total = 0
    section = 0
    number = 0
    units = {"十": 10, "百": 100, "千": 1000}
    for char in value:
        if char in _CHINESE_DIGITS:
            number = _CHINESE_DIGITS[char]
        elif char in units:
            unit = units[char]
            section += (number or 1) * unit
            number = 0
        else:
            return None
    result = total + section + number
    return result if result > 0 else None


def _is_plausible_episode_number(number: int) -> bool:
    if number <= 0:
        return False
    if number in _NON_EPISODE_NUMBERS:
        return False
    if 1900 <= number <= 2099:
        return False
    return True


def _season_from_path(path: str) -> int:
    # Search from the leaf filename outward so a child folder like "S02" wins
    # over a parent collection folder like "Show S01-S02" or "第1~6季".
    parts = [part for part in PurePosixPath(path.replace("\\", "/")).parts if part]
    for segment in reversed(parts or [path]):
        cleaned_segment = _SEASON_RANGE_RE.sub(" ", segment)
        matches = list(SEASON_NUMBER_RE.finditer(cleaned_segment))
        if len(matches) == 1:
            return int(matches[0].group(1))
        ch_matches = list(CHINESE_SEASON_RE.finditer(cleaned_segment))
        if len(ch_matches) == 1:
            parsed = _chinese_number(ch_matches[0].group(1))
            if parsed is not None:
                return parsed
    cleaned_path = _SEASON_RANGE_RE.sub(" ", path)
    match = SEASON_NUMBER_RE.search(cleaned_path)
    if match:
        return int(match.group(1))
    match = CHINESE_SEASON_RE.search(cleaned_path)
    if match:
        return _chinese_number(match.group(1)) or 1
    return 1


@dataclass
class ExpandResult:
    items_scanned: int = 0
    items_expanded: int = 0
    files_created: int = 0
    item_ids: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


def _stable_id(prefix: str, source_id: str, fid: str) -> str:
    digest = hashlib.sha1(f"{source_id}:{fid}".encode()).hexdigest()[:24]
    return f"{prefix}_{digest}"


def is_variety_bonus_video(path: str) -> bool:
    """Return True when a variety file is a companion extra rather than a main episode."""
    filename = PurePosixPath(path.replace("\\", "/")).name
    return bool(_VARIETY_BONUS_RE.search(filename))


def detect_variety_split_seasons(
    videos: list[dict],
    *,
    is_variety: bool = False,
) -> set[int]:
    """Detect seasons whose variety episodes are published as 第N期上 / 第N期下 pairs."""
    halves_by_season: dict[int, set[str]] = {}
    for video in videos:
        path = str(video.get("relative_path") or video.get("file_name") or "")
        if not path or is_variety_bonus_video(path):
            continue
        filename = PurePosixPath(path.replace("\\", "/")).name
        if EPISODE_RE.search(filename):
            continue
        match = VARIETY_HALF_EPISODE_RE.search(filename)
        if not match:
            continue
        season = _season_from_path(path)
        halves_by_season.setdefault(season, set()).add(match.group(2))
    return {
        season
        for season, halves in halves_by_season.items()
        if (is_variety and bool(halves)) or halves == {"上", "下"}
    }


def episode_numbers(
    path: str,
    fallback: int,
    *,
    split_half_seasons: set[int] | None = None,
) -> tuple[int, int]:
    filename = PurePosixPath(path.replace("\\", "/")).name
    match = EPISODE_RE.search(filename) or EPISODE_RE.search(path)
    if match:
        return int(match.group(1)), int(match.group(2))
    if split_half_seasons:
        half_match = VARIETY_HALF_EPISODE_RE.search(filename) or VARIETY_HALF_EPISODE_RE.search(path)
        if half_match:
            season = _season_from_path(path)
            parsed = _chinese_number(half_match.group(1))
            if season in split_half_seasons and parsed is not None:
                offset = 0 if half_match.group(2) == "上" else 1
                return season, parsed * 2 - 1 + offset
    match = CHINESE_EPISODE_RE.search(filename) or CHINESE_EPISODE_RE.search(path)
    if match:
        parsed = _chinese_number(match.group(1))
        if parsed is not None:
            return _season_from_path(path), parsed
    match = EP_ONLY_RE.search(filename)
    if match:
        parsed = int(match.group(1))
        if _is_plausible_episode_number(parsed):
            return _season_from_path(path), parsed
    match = NUMBER_EPISODE_RE.search(filename)
    if match:
        episode = int(match.group(1))
        if _is_plausible_episode_number(episode):
            return _season_from_path(path), episode
    for bracket in BRACKET_EP_RE.finditer(PurePosixPath(filename).stem):
        parsed = int(bracket.group(1))
        if _is_plausible_episode_number(parsed):
            return _season_from_path(path), parsed
    return _season_from_path(path), fallback


def _is_short_drama(item: MediaItem) -> bool:
    return False  # 短剧已禁用


def _short_show_name(relative_path: str) -> str:
    parts = PurePosixPath(relative_path).parts
    raw = parts[-2] if len(parts) >= 2 else PurePosixPath(relative_path).stem
    raw = re.sub(r"^\s*\d+\s*[.、_-]\s*", "", raw)
    raw = re.sub(r"\s*[（(]\s*\d+\s*集\s*[）)].*$", "", raw)
    raw = re.sub(r"\s*AI短剧\s*$", "", raw, flags=re.I)
    return raw.strip(" .-_—") or "未命名短剧"


async def _find_or_create_episode(
    session: AsyncSession,
    item: MediaItem,
    filename: str,
    fallback: int,
    *,
    split_half_seasons: set[int] | None = None,
) -> MediaEpisode:
    season, episode = episode_numbers(
        filename, fallback, split_half_seasons=split_half_seasons
    )
    existing = (
        await session.execute(
            select(MediaEpisode).where(
                MediaEpisode.media_item_id == item.id,
                MediaEpisode.season_number == season,
                MediaEpisode.episode_number == episode,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = MediaEpisode(
            id=_stable_id("qme", item.id, f"{season}:{episode}"),
            media_item_id=item.id,
            season_number=season,
            episode_number=episode,
            title=filename.rsplit(".", 1)[0][:512],
        )
        session.add(existing)
        await session.flush()
    return existing


async def _expand_short_drama_share(
    session: AsyncSession,
    adapter: DirectQuarkAdapter,
    item: MediaItem,
    placeholder: MediaFile,
    source: MediaSource,
    videos: list[dict],
    result: ExpandResult,
) -> None:
    grouped: dict[str, list[dict]] = {}
    for video in videos:
        grouped.setdefault(_short_show_name(video["relative_path"]), []).append(video)

    first_file = True
    for show_name in sorted(grouped):
        show_item = item
        if show_name != sorted(grouped)[0]:
            show_item_id = _stable_id("qmi", source.id, show_name)
            show_item = await session.get(MediaItem, show_item_id)
            if show_item is None:
                show_item = MediaItem(
                    id=show_item_id,
                    media_type=MediaType.tv,
                    title=show_name,
                    status=item.status,
                    demo_data=item.demo_data,
                    extra_meta=item.extra_meta,
                )
                session.add(show_item)
                await session.flush()
        else:
            item.title = show_name
            item.year = None
            item.media_type = MediaType.tv
        result.item_ids.add(show_item.id)

        best_by_episode: dict[tuple[int, int], dict] = {}
        ordered = sorted(grouped[show_name], key=lambda row: row["relative_path"])
        for index, video in enumerate(ordered, start=1):
            key = episode_numbers(video["relative_path"], index)
            current = best_by_episode.get(key)
            if current is None or adapter.video_quality_score(video) > adapter.video_quality_score(current):
                best_by_episode[key] = video

        for index, key in enumerate(sorted(best_by_episode), start=1):
            video = best_by_episode[key]
            if first_file:
                media_file = placeholder
                media_source = source
                media_file.media_item_id = show_item.id
                first_file = False
            else:
                media_file = MediaFile(
                    id=_stable_id("qmf", source.id, video["fid"]),
                    media_item_id=show_item.id,
                    filename=video["file_name"],
                    file_size=video.get("size"),
                    status=placeholder.status,
                    demo_data=placeholder.demo_data,
                )
                session.add(media_file)
                await session.flush()
                media_source = MediaSource(
                    id=_stable_id("qms", source.id, video["fid"]),
                    media_file_id=media_file.id,
                    provider="quark",
                    share_url=source.share_url,
                    share_id=source.share_id,
                    share_password=source.share_password,
                    priority=source.priority,
                    status=source.status,
                    demo_data=source.demo_data,
                )
                session.add(media_source)

            media_file.filename = video["file_name"]
            media_file.file_size = video.get("size")
            media_source.share_file_id = video["fid"]
            media_source.share_parent_id = video["parent_id"]
            episode = await _find_or_create_episode(
                session, show_item, video["relative_path"], index
            )
            media_file.episode_id = episode.id
            result.files_created += 1


async def materialize_verified_share(
    session: AsyncSession,
    adapter: DirectQuarkAdapter,
    item: MediaItem,
    placeholder: MediaFile,
    source: MediaSource,
    videos: list[dict],
    result: ExpandResult | None = None,
) -> ExpandResult:
    """Turn an already verified video listing into file-level catalog rows."""
    result = result or ExpandResult()
    movie_context = ""
    spec_context = ""
    is_variety_item = False
    if item.media_type == MediaType.movie:
        movie_context = await session.scalar(select(SearchIndexEntry.raw_title).where(
            SearchIndexEntry.share_url == source.share_url,
        )) or ""
        spec_context = movie_context
        videos = [video for video in videos if not movie_video_is_serialized(movie_context, video)]
        if not videos:
            raise ValueError("电影来源包含短剧或分集文件，不能作为电影版本入库")
    elif item.media_type in {MediaType.tv, MediaType.anime} and item.tmdb_id:
        context = await session.scalar(select(SearchIndexEntry.raw_title).where(
            SearchIndexEntry.share_url == source.share_url,
        )) or item.title
        spec_context = context
        metadata = json.loads(item.extra_meta or "{}")
        is_variety_item = metadata.get("content_kind") == "variety"
        videos = [video for video in videos if series_video_matches(
            metadata, fallback_title=item.title, fallback_year=item.year,
            candidate_context=context, video=video,
            season=episode_numbers(video.get("relative_path") or video.get("file_name") or "", 0)[0],
        )]
        if is_variety_item:
            main_videos = [
                video
                for video in videos
                if not is_variety_bonus_video(
                    str(video.get("relative_path") or video.get("file_name") or "")
                )
            ]
            if main_videos:
                videos = main_videos
        else:
            main_videos = [
                video
                for video in videos
                if not is_companion_video_path(
                    video.get("file_name"),
                    video.get("relative_path"),
                )
            ]
            if main_videos:
                videos = main_videos
        if not videos:
            raise ValueError("电视剧来源的标题或年份与媒体身份不一致")
    elif item.media_type in {MediaType.tv, MediaType.anime}:
        metadata = json.loads(item.extra_meta or "{}")
        is_variety_item = metadata.get("content_kind") == "variety"
        if is_variety_item:
            main_videos = [
                video
                for video in videos
                if not is_variety_bonus_video(
                    str(video.get("relative_path") or video.get("file_name") or "")
                )
            ]
            if main_videos:
                videos = main_videos
        else:
            main_videos = [
                video
                for video in videos
                if not is_companion_video_path(
                    video.get("file_name"),
                    video.get("relative_path"),
                )
            ]
            if main_videos:
                videos = main_videos

    split_half_seasons = (
        detect_variety_split_seasons(videos, is_variety=is_variety_item)
        if item.media_type in {MediaType.tv, MediaType.anime}
        else set()
    )
    # Keep all semantically verified versions long enough to attach their
    # sources.  The dedup pass below merges same-movie/same-episode files into
    # one Emby-visible MediaFile; quality only decides the canonical row.
    # Assign deterministic natural-order fallback episode indexes before sorting
    # by quality/size so unrecognized filenames never get shuffled by file size.
    def _natural_key(row: dict) -> list[tuple[int, object]]:
        text = str(row.get("relative_path") or row.get("file_name") or "").lower()
        return [
            (0, int(tok)) if tok.isdigit() else (1, tok)
            for tok in re.split(r"(\d+)", text)
        ]

    natural_order = {
        row["fid"]: pos
        for pos, row in enumerate(sorted(videos, key=_natural_key), start=1)
    }
    videos = sorted(
        videos,
        key=lambda row: adapter.video_quality_score(
            {**row, "candidate_context": movie_context} if movie_context else row
        ),
        reverse=True,
    )

    existing_sources = list((await session.scalars(
        select(MediaSource).join(MediaFile).where(
            MediaFile.media_item_id == item.id,
            MediaSource.provider == source.provider,
            MediaSource.share_url == source.share_url,
        ).order_by(
            case((MediaFile.status == ItemStatus.invalid, 1), else_=0),
            MediaSource.priority,
            MediaSource.id,
        )
    )).all())
    sources_by_fid = {}
    for existing in existing_sources:
        if existing.share_file_id:
            sources_by_fid.setdefault(existing.share_file_id, existing)
    # Only an unused import placeholder may acquire a new content identity.
    # Published files and files with playback/copy history retain their IDs.
    placeholder_unused = (
        not placeholder.episode_id and not placeholder.logical_path
        and placeholder.status in (ItemStatus.active, ItemStatus.unmatched)
        and source.status != SourceStatus.invalid
    )
    if placeholder_unused:
        for model in (PersonalCopy, PlaybackLog, TransferJob):
            if await session.scalar(select(model.id).where(
                model.media_file_id == placeholder.id
            ).limit(1)):
                placeholder_unused = False
                break

    episodic_item = item.media_type in {MediaType.tv, MediaType.anime} or (
        item.media_type == MediaType.documentary
        and (
            len(videos) > 1
            or any(episode_numbers(v.get("relative_path") or v.get("file_name") or "", 0)[1] > 0 for v in videos)
        )
    )

    for index, video in enumerate(videos, start=1):
        fallback_ep = natural_order.get(video["fid"], index)
        existing_source = sources_by_fid.get(video["fid"])
        can_bind_placeholder = placeholder_unused and (
            not source.share_file_id or source.share_file_id == video["fid"]
        ) and (existing_source is None or existing_source.id == source.id)
        if existing_source is not None and not can_bind_placeholder:
            # Listing a file proves it exists, not that a prior rejection was
            # wrong. In particular, never revive a manually rejected source.
            if existing_source.status == SourceStatus.invalid:
                continue
            existing_file = await session.get(MediaFile, existing_source.media_file_id)
            if existing_file.status == ItemStatus.invalid:
                continue
            if episodic_item:
                episode = await _find_or_create_episode(
                    session,
                    item,
                    video["relative_path"],
                    fallback_ep,
                    split_half_seasons=split_half_seasons,
                )
                if existing_file.episode_id != episode.id:
                    raise ValueError("分享文件的集数与已有绑定不一致，请人工核对")
            if existing_file.status == ItemStatus.unmatched:
                existing_file.status = ItemStatus.active
            existing_source.status = SourceStatus.available
            # A source may have been merged into another version's canonical
            # file. Its filename/size must not overwrite that file or its copy.
            continue
        if can_bind_placeholder:
            media_file = placeholder
            media_source = source
            placeholder_unused = False
        else:
            media_file_id = _stable_id("qmf", source.id, video["fid"])
            # A replacement may retain the old deterministic file ID while
            # deleting its source. Do not overwrite the replacement's identity.
            if await session.get(MediaFile, media_file_id) is not None:
                media_file_id = None
            media_file = MediaFile(
                id=media_file_id,
                media_item_id=item.id,
                filename=video["file_name"],
                file_size=video.get("size"),
                status=ItemStatus.active,
                demo_data=placeholder.demo_data,
            )
            session.add(media_file)
            await session.flush()
            media_source_id = _stable_id("qms", source.id, video["fid"])
            if await session.get(MediaSource, media_source_id) is not None:
                media_source_id = None
            media_source = MediaSource(
                id=media_source_id,
                media_file_id=media_file.id,
                provider="quark",
                share_url=source.share_url,
                share_id=source.share_id,
                share_password=source.share_password,
                priority=source.priority + index,
                status=SourceStatus.available,
                demo_data=source.demo_data,
            )
            session.add(media_source)

        media_file.filename = video["file_name"]
        media_file.file_size = video.get("size")
        specs = parse_specs(
            video["file_name"],
            video.get("relative_path") or "",
            video.get("size"),
            context=spec_context,
        )
        media_file.resolution, media_file.codec, media_file.hdr_type = specs["resolution"], specs["codec"], specs["hdr"]
        media_file.status = ItemStatus.active
        media_source.status = SourceStatus.available
        media_source.share_file_id = video["fid"]
        media_source.share_parent_id = video["parent_id"]
        sources_by_fid[video["fid"]] = media_source
        if episodic_item:
            episode = await _find_or_create_episode(
                session,
                item,
                video["relative_path"],
                fallback_ep,
                split_half_seasons=split_half_seasons,
            )
            media_file.episode_id = episode.id
        result.files_created += 1
    result.items_expanded += 1
    result.item_ids.add(item.id)
    await session.flush()
    session.expire(item, ["files"])
    for existing_source in existing_sources:
        existing_file = await session.get(MediaFile, existing_source.media_file_id)
        if existing_file is not None:
            session.expire(existing_file, ["sources", "episode", "copies"])
    await deduplicate_media_item_files(session, item.id)
    return result


async def expand_quark_shares(
    session: AsyncSession,
    adapter: DirectQuarkAdapter,
    *,
    limit: int = 100,
    concurrency: int = 8,
    timeout_seconds: int = 180,
    failure_registry: FailureRegistry | None = None,
    progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
) -> ExpandResult:
    result = ExpandResult()
    query = (
        select(MediaItem)
        .join(MediaItem.files)
        .join(MediaFile.sources)
        .where(
            MediaSource.provider == "quark",
            MediaSource.status != SourceStatus.invalid,
            MediaSource.share_url.is_not(None),
            or_(
                MediaSource.share_file_id.is_(None),
                MediaSource.share_file_id == "",
            ),
        )
        .options(selectinload(MediaItem.files).selectinload(MediaFile.sources))
        .distinct()
        .order_by(MediaItem.created_at)
    )
    items = (await session.execute(query)).scalars().all()
    items.sort(key=lambda item: (not _is_short_drama(item), str(item.created_at or "")))
    pending: list[tuple[MediaItem, MediaFile, MediaSource]] = []
    for item in items:
        unresolved = [
            (media_file, source)
            for media_file in item.files
            for source in media_file.sources
            if (
                source.provider == "quark"
                and source.status != SourceStatus.invalid
                and not source.share_file_id
                and source.share_url
            )
        ]
        if not unresolved:
            continue
        if result.items_scanned >= limit:
            break
        result.items_scanned += 1
        placeholder, source = unresolved[0]
        pending.append((item, placeholder, source))

    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def inspect(entry: tuple[MediaItem, MediaFile, MediaSource]):
        item, placeholder, source = entry
        try:
            async with semaphore:
                share_source = Source(
                    share_id=source.share_id,
                    share_url=source.share_url,
                    share_parent_id=source.share_parent_id,
                    share_password=source.share_password,
                )
                try:
                    videos = await asyncio.wait_for(
                        adapter.list_share_video_files(share_source, max_requests=120),
                        timeout=max(1, timeout_seconds),
                    )
                except TypeError:
                    videos = await asyncio.wait_for(
                        adapter.list_share_video_files(share_source),
                        timeout=max(1, timeout_seconds),
                    )
            if not videos:
                raise FileNotFoundError("No video files found in share")
            return item, placeholder, source, videos, None
        except TimeoutError:
            return (
                item,
                placeholder,
                source,
                [],
                TimeoutError(
                    f"Share directory expansion exceeded {timeout_seconds} seconds"
                ),
            )
        except Exception as exc:  # noqa: BLE001
            return item, placeholder, source, [], exc

    tasks = [asyncio.create_task(inspect(entry)) for entry in pending]
    for completed, task in enumerate(asyncio.as_completed(tasks), start=1):
        item, placeholder, source, videos, error = await task
        if progress_callback:
            await progress_callback(completed, len(tasks))
        try:
            if error:
                raise error
            videos.sort(key=lambda row: row["relative_path"])
            if _is_short_drama(item):
                await _expand_short_drama_share(
                    session, adapter, item, placeholder, source, videos, result
                )
                result.items_expanded += 1
                await session.flush()
                if failure_registry:
                    failure_registry.resolve("share_expand", f"media_item:{item.id}")
                continue
            if item.media_type not in {
                MediaType.movie,
                MediaType.documentary,
                MediaType.tv,
                MediaType.anime,
            }:
                item.media_type = MediaType.tv
            await materialize_verified_share(
                session, adapter, item, placeholder, source, videos, result
            )
            if failure_registry:
                failure_registry.resolve("share_expand", f"media_item:{item.id}")
        except FileNotFoundError as exc:
            source.status = SourceStatus.invalid
            result.errors.append(f"{item.title}: {exc}")
            if failure_registry:
                failure_registry.record(
                    "share_expand",
                    f"media_item:{item.id}",
                    item.title,
                    str(exc),
                    detail={"media_item_id": item.id, "source_id": source.id},
                )
        except Exception as exc:
            if is_permanent_source_error(exc) or isinstance(exc, TimeoutError):
                source.status = SourceStatus.invalid
            result.errors.append(f"{item.title}: {exc}")
            if failure_registry:
                failure_registry.record(
                    "share_expand",
                    f"media_item:{item.id}",
                    item.title,
                    str(exc),
                    detail={"media_item_id": item.id, "source_id": source.id},
                )
    return result
