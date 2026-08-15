"""User initiated resource search.

The module deliberately keeps discovery side-effect free: it only persists a
short-lived job and its verified candidates.  Media files and STRM are touched
by ``apply_directed_search`` after an explicit confirmation.
"""

from __future__ import annotations

import json
import re
import secrets
import asyncio
from itertools import zip_longest
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import get_quark_adapter
from internal.config.settings import Settings
from internal.common.logging import get_logger
from internal.db.models import (
    DirectedSearchJob,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    DirectedSearchResultStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    SourceStatus,
    TransferJob,
)
from internal.catalog.quark_expand import episode_numbers
from internal.discovery.resource_matching import (
    contains_excluded_marker,
    extract_years,
    match_movie_video,
    normalize_resource_text,
    select_movie_videos,
    tmdb_title_aliases,
)
from internal.discovery.search_index import SearchCandidate, search_local_candidates
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.supplement import IndependentSearchClient
from internal.discovery.tmdb import TMDBClient, aired_episode_limits

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".ts", ".webm"}
logger = get_logger("directed_search")
def _json_object(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _share_id(url: str) -> str | None:
    value = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return value or None


def _bounded(value: Any, limit: int) -> str | None:
    text = str(value or "").strip()
    return text[:limit] if text else None


def parse_specs(filename: str, relative_path: str = "", size: int | None = None) -> dict[str, Any]:
    text = f"{filename} {relative_path}".lower()
    if "2160" in text or re.search(r"(?:^|[^0-9])4k(?:[^a-z0-9]|$)", text):
        resolution = "2160p / 4K"
    elif "1440" in text or "2k" in text:
        resolution = "1440p"
    elif "1080" in text:
        resolution = "1080p"
    elif "720" in text:
        resolution = "720p"
    elif "480" in text:
        resolution = "480p"
    else:
        resolution = "未知"
    hdr = "Dolby Vision" if re.search(r"dolby.?vision|\bdv\b", text) else "HDR10" if "hdr10" in text else "HDR" if "hdr" in text else "SDR" if "sdr" in text else "未知"
    codec = "H.265/HEVC" if re.search(r"hevc|x265|h265", text) else "AV1" if "av1" in text else "H.264" if re.search(r"x264|h264|avc", text) else "未知"
    source = "REMUX" if "remux" in text else "BluRay" if re.search(r"blu.?ray|bdrip", text) else "WEB-DL" if "web-dl" in text else "WEBRip" if "webrip" in text else "未知"
    audio = [tag.upper() for tag in ("atmos", "ddp", "dts", "aac", "truehd") if tag in text]
    subtitles = [tag for tag in ("中字", "双语", "简", "繁", "内封") if tag in text]
    specs = {"resolution": resolution, "hdr": hdr, "codec": codec, "source": source, "audio": audio, "subtitles": subtitles, "file_size": size, "confidence": "文件名推断"}
    specs["sort_score"] = _score_specs(specs, size)
    return specs


def _score_specs(specs: dict[str, Any], size: int | None) -> int:
    return {"2160p / 4K": 500, "1440p": 400, "1080p": 300, "720p": 200, "480p": 100}.get(specs.get("resolution"), 0) + (20 if specs.get("hdr") not in {None, "未知", "SDR"} else 0) + min(30, int((size or 0) / (1024**3)))


def _episode_map(videos: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for video in videos:
        name = str(video.get("file_name") or video.get("name") or "")
        season, episode = episode_numbers(str(video.get("relative_path") or name), 0)
        if episode > 0:
            result[f"{season}x{episode}"] = {
                "filename": name,
                "fid": str(video.get("fid") or ""),
                "parent_id": video.get("parent_id"),
                "relative_path": video.get("relative_path"),
                "size": video.get("size"),
            }
    return result


async def _anime_matches(client: TMDBClient, settings: Settings, title: str) -> list[dict[str, Any]]:
    """AniList 按标题检索后回解析到 TMDB，候选统一标注动漫类型。"""
    from internal.discovery.anilist import AniListClient, _resolve_tmdb

    entries = await AniListClient(settings).fetch_pool(
        limit=10,
        sort=["SEARCH_MATCH", "POPULARITY_DESC"],
        statuses=["RELEASING", "FINISHED"],
        search=title,
    )
    matches: list[dict[str, Any]] = []
    for entry in entries:
        resolved = await _resolve_tmdb(client, entry)
        if resolved:
            matches.append({
                "id": resolved["tmdb_id"],
                "name": resolved["title"],
                "first_air_date": f"{resolved.get('year')}-01-01" if resolved.get("year") else "",
                "anilist_id": entry.anilist_id,
                "anilist_title": entry.title,
                "media_type": MediaType.anime.value,
            })
    return matches


async def _auto_type_matches(client: TMDBClient, settings: Settings, job: DirectedSearchJob) -> list[dict[str, Any]]:
    """未指定类型时并行跑电影/剧集/动漫三路检索，由用户在候选里确认类型。"""

    async def _safe_anime() -> list[dict[str, Any]]:
        try:
            return await _anime_matches(client, settings, job.title)
        except Exception as exc:  # AniList 故障不应拖垮 TMDB 两路结果
            logger.warning("anime candidate lookup failed title=%s error=%s", job.title, exc)
            return []

    movie_rows, tv_rows, anime_rows = await asyncio.gather(
        client.search("movie", job.title, job.year),
        client.search("tv", job.title, job.year),
        _safe_anime(),
    )
    # AniList 命中的 TMDB 条目按动漫归类，剔除剧集一路的重复候选。
    anime_ids = {str(row.get("id")) for row in anime_rows}
    movies = [{**row, "media_type": MediaType.movie.value} for row in movie_rows]
    tvs = [
        {**row, "media_type": MediaType.tv.value}
        for row in tv_rows
        if str(row.get("id")) not in anime_ids
    ]
    # 轮流取各类型的最优候选，保证 10 条上限内每种类型都有代表。
    merged: list[dict[str, Any]] = []
    for group in zip_longest(movies, tvs, anime_rows):
        merged.extend(row for row in group if row is not None)
    return merged


async def _metadata(job: DirectedSearchJob, settings: Settings, session: AsyncSession) -> dict[str, Any] | None:
    if job.tmdb_id:
        client = TMDBClient(settings)
        return await client.details("movie" if job.media_type == MediaType.movie else "tv", job.tmdb_id)
    client = TMDBClient(settings)
    if not client.configured:
        job.status = DirectedSearchJobStatus.failed
        job.phase = "媒体信息解析失败"
        job.error = "未配置 TMDB 凭据，无法安全匹配媒体条目"
        return None
    if job.media_type is None:
        matches = await _auto_type_matches(client, settings, job)
    elif job.media_type == MediaType.anime:
        matches = await _anime_matches(client, settings, job.title)
    else:
        tmdb_type = "movie" if job.media_type == MediaType.movie else "tv"
        matches = [
            {**row, "media_type": tmdb_type}
            for row in await client.search(tmdb_type, job.title, job.year)
        ]
    job.metadata_candidates = json.dumps(matches[:10], ensure_ascii=False)
    if not matches:
        job.status = DirectedSearchJobStatus.failed
        job.phase = "媒体信息匹配失败"
        job.error = "没有找到可安全确认的 TMDB 媒体条目"
        return None
    job.status = DirectedSearchJobStatus.success
    job.phase = "请选择媒体条目"
    job.total = len(matches[:10])
    job.completed = len(matches[:10])
    return None


async def run_directed_search_job(job_id: str, settings: Settings) -> None:
    from internal.db.base import get_session_factory

    factory = get_session_factory()
    async with factory() as session:
        job = await session.get(DirectedSearchJob, job_id)
        if not job or job.status in {DirectedSearchJobStatus.cancelled, DirectedSearchJobStatus.expired}:
            return
        details = await _metadata(job, settings, session)
        if details is None:
            await session.commit()
            return
        job.status = DirectedSearchJobStatus.running
        job.phase = "正在查询本地索引"
        job.completed = 0
        job.total = 0
        await session.commit()
        local = await search_local_candidates(session, job.title, job.year, limit=16)
        candidates = list(local)
        if len(candidates) < 4:
            job.phase = "正在查询搜索频道"
            await session.commit()
            channels = await enabled_search_channels(session)
            remote = await IndependentSearchClient(settings, channels=channels).search_remote(job.title, job.year) if channels else []
            seen = {row.share_url for row in candidates}
            candidates.extend(row for row in remote if row.share_url not in seen)
        candidates = candidates[:16]
        job.total = len(candidates)
        await session.commit()
        # Public share enumeration does not need the user's Cookie.  Keep the
        # authenticated adapter exclusively for explicit probe/apply actions.
        adapter = DirectQuarkAdapter(settings, authenticated=False)
        aliases = tmdb_title_aliases(details, fallback_title=job.title)
        expected = aired_episode_limits(details) if job.media_type != MediaType.movie else {}
        job.phase = "正在并行验证夸克分享"
        await session.commit()
        verify_semaphore = asyncio.Semaphore(4)

        async def inspect_candidate(candidate: SearchCandidate) -> tuple[list[dict[str, Any]], str | None]:
            async with verify_semaphore:
                try:
                    videos = await adapter.list_share_video_files(Source(share_url=candidate.share_url), max_files=1000)
                    rows: list[dict[str, Any]] = []
                    context = candidate.title
                    if job.media_type == MediaType.movie:
                        selected = select_movie_videos(details, fallback_title=job.title, fallback_year=job.year, candidate_context=context, videos=videos)
                        for video in selected:
                            match = match_movie_video(details, fallback_title=job.title, fallback_year=job.year, candidate_context=context, video=video)
                            if not match:
                                continue
                            specs = parse_specs(video.get("file_name") or "", video.get("relative_path") or "", video.get("size"))
                            rows.append({"share_url": candidate.share_url, "share_id": _bounded(_share_id(candidate.share_url), 256), "source_channel": _bounded(candidate.source_channel, 256), "candidate_title": _bounded(candidate.title, 512) or job.title, "share_file_id": _bounded(video.get("fid"), 256) or "", "share_parent_id": _bounded(video.get("parent_id"), 256), "filename": _bounded(video.get("file_name"), 512) or "未知文件", "relative_path": _bounded(video.get("relative_path"), 2048), "file_size": video.get("size"), "parsed_specs": json.dumps(specs, ensure_ascii=False), "semantic_score": match.score, "coverage_status": "complete", "status": DirectedSearchResultStatus.verified})
                    else:
                        safe_videos = [video for video in videos if not contains_excluded_marker(candidate.title, video.get("file_name"), video.get("relative_path"))]
                        searchable = normalize_resource_text(" ".join([candidate.title, *(str(video.get("relative_path") or video.get("file_name") or "") for video in safe_videos)]))
                        years = extract_years(candidate.title, *(video.get("relative_path") for video in safe_videos))
                        if not any(alias in searchable for alias in aliases) or (job.year and years and job.year not in years):
                            return [], None
                        episodes = _episode_map(safe_videos)
                        complete = not expected or all(f"{season}x{episode}" in episodes for season, count in expected.items() for episode in range(1, count + 1))
                        if episodes:
                            video = safe_videos[0]
                            specs = parse_specs(video.get("file_name") or "", video.get("relative_path") or "", video.get("size"))
                            rows.append({"share_url": candidate.share_url, "share_id": _bounded(_share_id(candidate.share_url), 256), "source_channel": _bounded(candidate.source_channel, 256), "candidate_title": _bounded(candidate.title, 512) or job.title, "share_file_id": _bounded(video.get("fid"), 256) or "", "share_parent_id": _bounded(video.get("parent_id"), 256), "filename": _bounded(video.get("file_name"), 512) or "未知文件", "relative_path": _bounded(video.get("relative_path"), 2048), "file_size": video.get("size"), "parsed_specs": json.dumps(specs, ensure_ascii=False), "semantic_score": float(len(aliases)), "episode_map": json.dumps(episodes, ensure_ascii=False), "coverage_status": "complete" if complete else "partial", "status": DirectedSearchResultStatus.verified if complete else DirectedSearchResultStatus.unconfirmed})
                    return rows, None
                except Exception as exc:  # one bad share must not abort other candidates
                    logger.warning("directed search candidate failed url=%s error=%s", candidate.share_url, exc)
                    return [], "候选验证失败"

        outcomes = await asyncio.gather(*(inspect_candidate(candidate) for candidate in candidates))
        for index, (rows, error) in enumerate(outcomes, 1):
            await session.refresh(job)
            if job.status == DirectedSearchJobStatus.cancelled:
                await adapter.aclose()
                await session.commit()
                return
            for row in rows:
                session.add(DirectedSearchResult(job_id=job.id, **row))
            job.phase = "正在并行验证夸克分享"
            job.completed = index
            if error:
                job.error = error
            await session.commit()
        job.completed = len(candidates)
        job.status = DirectedSearchJobStatus.success
        job.phase = "已完成"
        result_count = len((await session.execute(select(DirectedSearchResult.id).where(DirectedSearchResult.job_id == job.id))).scalars().all())
        if result_count:
            job.error = None
        await adapter.aclose()
        await session.commit()


async def expire_directed_jobs(session: AsyncSession) -> int:
    now = datetime.now(timezone.utc)
    rows = (await session.execute(select(DirectedSearchJob).where(DirectedSearchJob.expires_at < now, DirectedSearchJob.status.notin_([DirectedSearchJobStatus.expired, DirectedSearchJobStatus.cancelled])))).scalars().all()
    for row in rows:
        row.status = DirectedSearchJobStatus.expired
        row.phase = "结果已过期"
    return len(rows)


async def _prepare_upgrade_replacement(
    session: AsyncSession, item: MediaItem
) -> list[str]:
    """Remove old catalog data while leaving the original Quark files untouched."""
    old_files = list(
        (
            await session.execute(
                select(MediaFile).where(MediaFile.media_item_id == item.id)
            )
        ).scalars()
    )
    old_file_ids = [media_file.id for media_file in old_files]
    if not old_file_ids:
        return []

    # Keep the rows until the generator has removed their owned STRM/NFO paths.
    # The database deletes below remove only StreamWeave's catalog and transfer
    # records; they never issue a deletion against the user's Quark drive.
    for media_file in old_files:
        media_file.status = ItemStatus.invalid
    await session.execute(
        delete(PersonalCopy).where(PersonalCopy.media_file_id.in_(old_file_ids))
    )
    await session.execute(
        delete(TransferJob).where(TransferJob.media_file_id.in_(old_file_ids))
    )
    await session.execute(
        delete(MediaSource).where(MediaSource.media_file_id.in_(old_file_ids))
    )
    await session.flush()
    return old_file_ids


async def _refresh_publishable_state(
    session: AsyncSession, item: MediaItem
) -> None:
    """Re-evaluate series completeness after a directed-search replacement."""
    metadata = _json_object(item.extra_meta)
    if item.media_type in {MediaType.tv, MediaType.anime}:
        try:
            expected = int(metadata.get("expected_episode_count") or 0)
        except (TypeError, ValueError):
            expected = 0
        available = await session.scalar(
            select(func.count(func.distinct(MediaFile.episode_id)))
            .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
            .where(
                MediaFile.media_item_id == item.id,
                MediaFile.status.in_((ItemStatus.active, ItemStatus.unmatched)),
                MediaFile.episode_id.is_not(None),
                MediaSource.status == SourceStatus.available,
                MediaSource.share_file_id.is_not(None),
            )
        )
        metadata["publishable"] = expected <= 0 or int(available or 0) >= expected
    else:
        metadata["publishable"] = True
    item.extra_meta = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    await session.flush()


async def apply_directed_search(job_id: str, result_id: str, token: str, settings: Settings) -> dict[str, Any]:
    """Apply one verified result, replacing old catalog sources on upgrades."""
    from internal.catalog.quark_expand import ExpandResult, materialize_verified_share
    from internal.db.base import get_session_factory
    from internal.discovery.tmdb import apply_tmdb_details, hydrate_tmdb_metadata
    from internal.generator.catalog_generator import CatalogGenerator
    from internal.emby.client import EmbyClient

    factory = get_session_factory()
    async with factory() as session:
        job = await session.get(DirectedSearchJob, job_id)
        result = await session.get(DirectedSearchResult, result_id)
        if not job or not result or result.job_id != job_id:
            raise ValueError("搜索结果不存在")
        if job.confirmation_token != token:
            raise ValueError("确认凭证无效或已过期")
        if result.status not in {DirectedSearchResultStatus.verified, DirectedSearchResultStatus.applied} or result.coverage_status != "complete":
            raise ValueError("该候选尚未通过完整性验证")
        adapter = get_quark_adapter(settings)
        if not isinstance(adapter, DirectQuarkAdapter):
            raise ValueError("当前夸克适配器不支持入库")
        details = await _metadata(job, settings, session)
        if details is None:
            raise ValueError("媒体条目尚未选择")
        item = await session.get(MediaItem, job.media_item_id) if job.media_item_id else None
        if item is None:
            item = MediaItem(media_type=job.media_type, title=job.title, year=job.year, tmdb_id=job.tmdb_id)
            session.add(item)
            await session.flush()
        apply_tmdb_details(item, details)
        await hydrate_tmdb_metadata(session, TMDBClient(settings), item)
        replacing = job.mode == "upgrade" and job.media_item_id == item.id
        replaced_file_ids = (
            await _prepare_upgrade_replacement(session, item) if replacing else []
        )
        old_sources = []
        if not replacing:
            old_sources = (
                await session.execute(
                    select(MediaSource)
                    .join(MediaFile)
                    .where(MediaFile.media_item_id == item.id)
                )
            ).scalars().all()
            for old_source in old_sources:
                old_source.priority = max(100, old_source.priority)
        existing_source = next(
            (
                row
                for row in old_sources
                if row.share_url == result.share_url
                and row.share_file_id == result.share_file_id
            ),
            None,
        )
        specs = _json_object(result.parsed_specs)
        if existing_source:
            existing_source.priority = 0
            existing_source.status = SourceStatus.available
            placeholder = await session.get(MediaFile, existing_source.media_file_id)
            assert placeholder is not None
            placeholder.filename = result.filename
            placeholder.file_size = result.file_size
            placeholder.resolution = specs.get("resolution")
            placeholder.codec = specs.get("codec")
            placeholder.hdr_type = specs.get("hdr")
            source = existing_source
        else:
            placeholder = MediaFile(media_item_id=item.id, filename=result.filename, file_size=result.file_size, resolution=specs.get("resolution"), codec=specs.get("codec"), hdr_type=specs.get("hdr"))
            session.add(placeholder)
            await session.flush()
            source = MediaSource(media_file_id=placeholder.id, provider="quark", source_channel=result.source_channel, share_url=result.share_url, share_id=result.share_id or _share_id(result.share_url), share_file_id=result.share_file_id, share_parent_id=result.share_parent_id, priority=0, status=SourceStatus.available)
            session.add(source)
            await session.flush()
        if item.media_type == MediaType.movie:
            videos = [{"fid": result.share_file_id, "parent_id": result.share_parent_id, "file_name": result.filename, "relative_path": result.relative_path or result.filename, "size": result.file_size}]
        else:
            videos = [
                {"fid": value.get("fid"), "parent_id": value.get("parent_id"), "file_name": value.get("filename"), "relative_path": value.get("relative_path") or value.get("filename"), "size": value.get("size")}
                for value in _json_object(result.episode_map).values()
            ]
        if not existing_source:
            await materialize_verified_share(session, adapter, item, placeholder, source, videos, ExpandResult())
        await _refresh_publishable_state(session, item)
        result.status = DirectedSearchResultStatus.applied
        job.status = DirectedSearchJobStatus.success
        job.phase = "已应用"
        job.confirmation_token = None
        await session.commit()
        generated = await CatalogGenerator(session, settings).generate_all(item_ids={item.id})
        if replaced_file_ids:
            await session.execute(
                delete(MediaFile)
                .where(MediaFile.id.in_(replaced_file_ids))
                .execution_options(synchronize_session=False)
            )
        await session.commit()
        refresh = await EmbyClient(settings).notify_media_updated(generated.paths) if generated.paths else {"ok": True, "updated": 0}
        return {"media_item_id": item.id, "generated": generated.strm_files, "emby_refresh": refresh}
