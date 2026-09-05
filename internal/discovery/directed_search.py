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
from itertools import combinations
from itertools import zip_longest
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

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
    CopyStatus,
    ItemStatus,
    MediaEpisode,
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
    return _episode_inventory(videos)[0]


def _episode_inventory(
    videos: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str], list[str]]:
    result: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    unrecognized: list[str] = []
    for video in videos:
        name = str(video.get("file_name") or video.get("name") or "")
        path = str(video.get("relative_path") or name)
        season, episode = episode_numbers(path, 0)
        if episode > 0:
            key = f"{season}x{episode}"
            value = {
                "filename": name,
                "fid": str(video.get("fid") or ""),
                "parent_id": video.get("parent_id"),
                "relative_path": video.get("relative_path"),
                "size": video.get("size"),
            }
            current = result.get(key)
            if current is not None:
                duplicates.add(key)
                if int(current.get("size") or 0) >= int(value.get("size") or 0):
                    continue
            result[key] = value
        elif path:
            unrecognized.append(path)
    return result, sorted(duplicates, key=_episode_sort_key), unrecognized


def _episode_sort_key(value: str) -> tuple[int, int]:
    try:
        season, episode = value.split("x", 1)
        return int(season), int(episode)
    except (AttributeError, TypeError, ValueError):
        return (0, 0)


def _expected_episode_keys(expected: dict[int, int] | dict[str, int]) -> set[str]:
    return {
        f"{int(season)}x{episode}"
        for season, count in expected.items()
        for episode in range(1, int(count) + 1)
        if int(season) > 0 and int(count) > 0
    }


def _format_episode_ranges(keys: set[str] | list[str]) -> list[str]:
    grouped: dict[int, list[int]] = {}
    for key in keys:
        season, episode = _episode_sort_key(key)
        if season > 0 and episode > 0:
            grouped.setdefault(season, []).append(episode)
    ranges: list[str] = []
    for season in sorted(grouped):
        episodes = sorted(set(grouped[season]))
        start = previous = episodes[0]
        for episode in [*episodes[1:], -1]:
            if episode == previous + 1:
                previous = episode
                continue
            prefix = f"S{season:02d}E"
            ranges.append(
                f"{prefix}{start:02d}"
                if start == previous
                else f"{prefix}{start:02d}–E{previous:02d}"
            )
            start = previous = episode
    return ranges


def build_episode_coverage(
    episodes: dict[str, dict[str, Any]],
    expected: dict[int, int] | dict[str, int],
    *,
    duplicate_keys: list[str] | None = None,
    unrecognized_files: list[str] | None = None,
    series_status: str | None = None,
) -> dict[str, Any]:
    normalized_expected = {
        str(int(season)): int(count)
        for season, count in expected.items()
        if int(season) > 0 and int(count) > 0
    }
    expected_keys = _expected_episode_keys(normalized_expected)
    found_keys = set(episodes)
    covered_keys = found_keys & expected_keys
    missing_keys = expected_keys - found_keys
    extra_keys = found_keys - expected_keys if expected_keys else set()
    expected_total = len(expected_keys)
    found_total = len(covered_keys) if expected_keys else len(found_keys)
    missing_by_season: dict[str, list[int]] = {}
    found_by_season: dict[str, int] = {}
    for key in sorted(missing_keys, key=_episode_sort_key):
        season, episode = _episode_sort_key(key)
        missing_by_season.setdefault(str(season), []).append(episode)
    for key in sorted(covered_keys, key=_episode_sort_key):
        season, _ = _episode_sort_key(key)
        found_by_season[str(season)] = found_by_season.get(str(season), 0) + 1
    return {
        "basis": "latest_aired",
        "metadata_source": "TMDB",
        "series_status": series_status,
        "numbering": "seasonal",
        "expected_total": expected_total,
        "found_total": found_total,
        "recognized_total": len(found_keys),
        "missing_total": len(missing_keys),
        "coverage_percent": round(found_total * 100 / expected_total, 1)
        if expected_total
        else 0,
        "expected_by_season": normalized_expected,
        "found_by_season": found_by_season,
        "missing_by_season": missing_by_season,
        "missing_ranges": _format_episode_ranges(missing_keys),
        "extra_ranges": _format_episode_ranges(extra_keys),
        "duplicate_ranges": _format_episode_ranges(duplicate_keys or []),
        "unrecognized_count": len(unrecognized_files or []),
        "unrecognized_files": list(unrecognized_files or [])[:20],
    }


def _coverage_json(result: DirectedSearchResult) -> dict[str, Any]:
    return _json_object(result.coverage_detail)


def combine_result_coverage(
    results: list[DirectedSearchResult],
) -> tuple[dict[str, Any], dict[str, tuple[DirectedSearchResult, dict[str, Any]]]]:
    """Return union coverage and the best selected source for every episode."""
    expected: dict[str, int] = {}
    assignments: dict[str, tuple[DirectedSearchResult, dict[str, Any]]] = {}
    for result in results:
        detail = _coverage_json(result)
        candidate_expected = detail.get("expected_by_season") or {}
        if not expected and isinstance(candidate_expected, dict):
            expected = {
                str(season): int(count)
                for season, count in candidate_expected.items()
                if int(count or 0) > 0
            }
        specs = _json_object(result.parsed_specs)
        result_score = int(specs.get("sort_score") or 0)
        for key, video in _json_object(result.episode_map).items():
            current = assignments.get(key)
            score = (result_score, int(video.get("size") or 0))
            if current is None:
                assignments[key] = (result, video)
                continue
            current_specs = _json_object(current[0].parsed_specs)
            current_score = (
                int(current_specs.get("sort_score") or 0),
                int(current[1].get("size") or 0),
            )
            if score > current_score:
                assignments[key] = (result, video)
    merged = {key: video for key, (_, video) in assignments.items()}
    status = next(
        (
            _coverage_json(result).get("series_status")
            for result in results
            if _coverage_json(result).get("series_status")
        ),
        None,
    )
    return build_episode_coverage(merged, expected, series_status=status), assignments


def recommend_result_combination(
    results: list[DirectedSearchResult],
) -> dict[str, Any] | None:
    """Find the smallest set of partial candidates whose union is complete."""
    eligible = [
        result
        for result in results
        if result.status
        in {
            DirectedSearchResultStatus.unconfirmed,
            DirectedSearchResultStatus.verified,
        }
        and _json_object(result.episode_map)
        and (_coverage_json(result).get("expected_by_season") or {})
    ]
    if len(eligible) < 2 or any(
        result.coverage_status == "complete" for result in eligible
    ):
        return None
    expected = _expected_episode_keys(
        _coverage_json(eligible[0]).get("expected_by_season") or {}
    )
    if not expected:
        return None
    key_indexes = {key: index for index, key in enumerate(sorted(expected))}
    full_mask = (1 << len(key_indexes)) - 1
    masks: dict[str, int] = {}
    for result in eligible:
        mask = 0
        for key in set(_json_object(result.episode_map)) & expected:
            mask |= 1 << key_indexes[key]
        masks[result.id] = mask
    for size in range(2, len(eligible) + 1):
        complete_sets: list[
            tuple[tuple[int, int, int, int], tuple[DirectedSearchResult, ...]]
        ] = []
        for selected in combinations(eligible, size):
            union = 0
            for result in selected:
                union |= masks[result.id]
            if union != full_mask:
                continue
            found_total = sum(
                int(_coverage_json(result).get("found_total") or 0)
                for result in selected
            )
            unrecognized = sum(
                int(_coverage_json(result).get("unrecognized_count") or 0)
                for result in selected
            )
            quality = sum(
                int(_json_object(result.parsed_specs).get("sort_score") or 0)
                for result in selected
            )
            total_size = sum(int(result.file_size or 0) for result in selected)
            complete_sets.append(
                ((found_total, -unrecognized, quality, total_size), selected)
            )
        if complete_sets:
            selected = max(complete_sets, key=lambda row: row[0])[1]
            detail, assignments = combine_result_coverage(list(selected))
            used_result_ids = {
                result.id for result, _video in assignments.values()
            }
            selected = tuple(row for row in selected if row.id in used_result_ids)
            return {
                "result_ids": [result.id for result in selected],
                "source_count": len(selected),
                "coverage_status": "complete",
                "coverage_detail": detail,
                "sources": [
                    {
                        "id": result.id,
                        "candidate_title": result.candidate_title,
                        "source_channel": result.source_channel,
                        "share_label": urlsplit(result.share_url).path.rsplit("/", 1)[-1][
                            :8
                        ],
                        "contributed_episodes": sum(
                            1
                            for assigned_result, _video in assignments.values()
                            if assigned_result.id == result.id
                        ),
                    }
                    for result in selected
                ],
            }
    return None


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
        target_episode = None
        target_key = None
        if job.scope == "episode":
            target_episode = await session.get(MediaEpisode, job.target_episode_id)
            if target_episode is None or target_episode.media_item_id != job.media_item_id:
                job.status = DirectedSearchJobStatus.failed
                job.phase = "目标剧集无效"
                job.error = "所选单集已经不存在，请重新选择"
                await session.commit()
                return
            target_key = (
                f"{target_episode.season_number}x{target_episode.episode_number}"
            )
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
                        episodes, duplicates, unrecognized = _episode_inventory(safe_videos)
                        if target_key:
                            target_video = episodes.get(target_key)
                            if target_video is None:
                                return [], None
                            episodes = {target_key: target_video}
                            coverage = {
                                "basis": "selected_episode",
                                "metadata_source": "TMDB",
                                "series_status": str(details.get("status") or "") or None,
                                "numbering": "seasonal",
                                "expected_total": 1,
                                "found_total": 1,
                                "recognized_total": 1,
                                "missing_total": 0,
                                "coverage_percent": 100,
                                "expected_by_season": {
                                    str(target_episode.season_number): 1
                                },
                                "found_by_season": {
                                    str(target_episode.season_number): 1
                                },
                                "missing_by_season": {},
                                "missing_ranges": [],
                                "extra_ranges": [],
                                "duplicate_ranges": [],
                                "unrecognized_count": len(unrecognized),
                                "unrecognized_files": unrecognized[:20],
                                "target_episode": (
                                    f"S{target_episode.season_number:02d}"
                                    f"E{target_episode.episode_number:02d}"
                                ),
                            }
                            complete = True
                        else:
                            coverage = build_episode_coverage(
                                episodes,
                                expected,
                                duplicate_keys=duplicates,
                                unrecognized_files=unrecognized,
                                series_status=str(details.get("status") or "") or None,
                            )
                            complete = bool(coverage["expected_total"]) and not coverage["missing_total"]
                        if episodes:
                            video = (
                                episodes[target_key]
                                if target_key
                                else max(safe_videos, key=adapter.video_quality_score)
                            )
                            filename = video.get("file_name") or video.get("filename") or ""
                            specs = parse_specs(filename, video.get("relative_path") or "", video.get("size"))
                            rows.append({"share_url": candidate.share_url, "share_id": _bounded(_share_id(candidate.share_url), 256), "source_channel": _bounded(candidate.source_channel, 256), "candidate_title": _bounded(candidate.title, 512) or job.title, "share_file_id": _bounded(video.get("fid"), 256) or "", "share_parent_id": _bounded(video.get("parent_id"), 256), "filename": _bounded(filename, 512) or "未知文件", "relative_path": _bounded(video.get("relative_path"), 2048), "file_size": video.get("size"), "parsed_specs": json.dumps(specs, ensure_ascii=False), "semantic_score": float(len(aliases)), "episode_map": json.dumps(episodes, ensure_ascii=False), "coverage_status": "complete" if complete else "partial" if coverage["expected_total"] else "unknown", "coverage_detail": json.dumps(coverage, ensure_ascii=False), "status": DirectedSearchResultStatus.verified if complete else DirectedSearchResultStatus.unconfirmed})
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


async def _apply_episode_replacement(
    session: AsyncSession,
    job: DirectedSearchJob,
    result: DirectedSearchResult,
    settings: Settings,
    adapter: DirectQuarkAdapter,
) -> dict[str, Any]:
    """Stage, verify and atomically replace exactly one episode source."""
    from internal.generator.catalog_generator import CatalogGenerator
    from internal.emby.client import EmbyClient
    from internal.transfer.service import TransferService

    episode = await session.get(MediaEpisode, job.target_episode_id)
    item = await session.get(MediaItem, job.media_item_id)
    if episode is None or item is None or episode.media_item_id != item.id:
        raise ValueError("目标剧集已经不存在，请重新选择")
    if item.media_type not in {MediaType.tv, MediaType.anime}:
        raise ValueError("只有电视剧和动漫支持单集替换")

    key = f"{episode.season_number}x{episode.episode_number}"
    video = _json_object(result.episode_map).get(key)
    if not video:
        raise ValueError(
            f"所选资源不包含 S{episode.season_number:02d}E{episode.episode_number:02d}"
        )
    try:
        active_playback = await EmbyClient(settings).has_active_playback()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("暂时无法确认 Emby 播放状态，请稍后重试") from exc
    if active_playback:
        raise ValueError("当前正在播放媒体，请停止播放后再替换单集资源")

    old_files = list(
        (
            await session.execute(
                select(MediaFile)
                .where(
                    MediaFile.episode_id == episode.id,
                    MediaFile.status == ItemStatus.active,
                )
                .options(
                    selectinload(MediaFile.sources),
                    selectinload(MediaFile.copies),
                )
                .order_by(MediaFile.created_at, MediaFile.id)
            )
        ).scalars()
    )
    specs = _json_object(result.parsed_specs)
    staged = MediaFile(
        media_item_id=item.id,
        episode_id=episode.id,
        filename=str(video.get("filename") or result.filename),
        file_size=video.get("size") or result.file_size,
        resolution=specs.get("resolution"),
        codec=specs.get("codec"),
        hdr_type=specs.get("hdr"),
        status=ItemStatus.unmatched,
    )
    session.add(staged)
    await session.flush()
    new_source = MediaSource(
        media_file_id=staged.id,
        provider="quark",
        source_channel=result.source_channel,
        share_url=result.share_url,
        share_id=result.share_id or _share_id(result.share_url),
        share_file_id=str(video.get("fid") or result.share_file_id or ""),
        share_parent_id=video.get("parent_id") or result.share_parent_id,
        priority=0,
        status=SourceStatus.available,
    )
    session.add(new_source)
    await session.commit()

    service = TransferService(session, adapter=adapter, settings=settings)
    try:
        new_copy, _transfer, error = await service.ensure_transferred(
            staged.id,
            wait=True,
            verify_existing=True,
        )
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        await session.execute(
            delete(TransferJob).where(TransferJob.media_file_id == staged.id)
        )
        await session.execute(
            delete(MediaSource).where(MediaSource.media_file_id == staged.id)
        )
        await session.execute(delete(MediaFile).where(MediaFile.id == staged.id))
        await session.commit()
        raise ValueError("新单集资源转存验证失败，旧资源未受影响") from exc
    if new_copy is None:
        await session.execute(delete(TransferJob).where(TransferJob.media_file_id == staged.id))
        await session.execute(delete(MediaSource).where(MediaSource.media_file_id == staged.id))
        await session.execute(delete(MediaFile).where(MediaFile.id == staged.id))
        await session.commit()
        raise ValueError(f"新单集资源转存验证失败：{error or '未知原因'}")

    old_file_ids = [row.id for row in old_files]
    old_copies = list(
        (
            await session.execute(
                select(PersonalCopy).where(
                    PersonalCopy.media_file_id.in_(old_file_ids),
                    PersonalCopy.status == CopyStatus.ready,
                )
            )
        ).scalars()
    ) if old_file_ids else []
    for copy in old_copies:
        copy.status = CopyStatus.missing
    await session.flush()

    canonical = old_files[0] if old_files else staged
    if canonical.id != staged.id:
        canonical.filename = staged.filename
        canonical.file_size = staged.file_size
        canonical.resolution = staged.resolution
        canonical.codec = staged.codec
        canonical.hdr_type = staged.hdr_type
        canonical.status = ItemStatus.active
        canonical.health_status = "unknown"
        canonical.health_detail = None
        canonical.health_checked_at = None
        new_source.media_file_id = canonical.id
        new_copy.media_file_id = canonical.id
        new_copy.source_id = new_source.id
        new_copy.fingerprint = canonical.id
        await session.execute(
            update(TransferJob)
            .where(TransferJob.media_file_id == staged.id)
            .values(media_file_id=canonical.id)
        )
        await session.flush()
        await session.execute(delete(MediaFile).where(MediaFile.id == staged.id))
    else:
        staged.status = ItemStatus.active
        staged.health_status = "unknown"

    if old_file_ids:
        await session.execute(
            delete(MediaSource).where(
                MediaSource.media_file_id.in_(old_file_ids),
                MediaSource.id != new_source.id,
            )
        )
        await session.execute(
            delete(TransferJob).where(
                TransferJob.media_file_id.in_(old_file_ids),
                or_(
                    TransferJob.source_id.is_(None),
                    TransferJob.source_id != new_source.id,
                ),
            )
        )
        for duplicate in old_files[1:]:
            duplicate.status = ItemStatus.invalid

    result.status = DirectedSearchResultStatus.applied
    job.status = DirectedSearchJobStatus.success
    job.phase = "单集资源已应用"
    job.confirmation_token = None
    job.selected_result_ids = None
    await session.commit()

    generated = await CatalogGenerator(session, settings).generate_all(
        item_ids={item.id}, fetch_episode_metadata=False
    )
    await session.commit()
    refresh = (
        await EmbyClient(settings).notify_media_updated(generated.paths)
        if generated.paths
        else {"ok": True, "updated": 0}
    )

    deleted_cache = 0
    retained_cleanup = 0
    new_quark_file_id = new_copy.quark_file_id
    for copy in old_copies:
        if copy.quark_file_id == new_quark_file_id:
            await session.delete(copy)
            continue
        try:
            await adapter.delete_personal_file(None, copy.quark_file_id)
        except Exception:  # noqa: BLE001
            retained_cleanup += 1
            logger.warning(
                "Old episode cache cleanup deferred copy_id=%s",
                copy.id,
            )
            continue
        await session.delete(copy)
        deleted_cache += 1

    for duplicate in old_files[1:]:
        remaining_copy = await session.scalar(
            select(func.count())
            .select_from(PersonalCopy)
            .where(PersonalCopy.media_file_id == duplicate.id)
        )
        if not remaining_copy:
            await session.delete(duplicate)
    await session.commit()
    return {
        "media_item_id": item.id,
        "episode_id": episode.id,
        "scope": "episode",
        "generated": generated.strm_files,
        "emby_refresh": refresh,
        "old_cache_deleted": deleted_cache,
        "old_cache_cleanup_pending": retained_cleanup,
    }


async def apply_directed_search(
    job_id: str,
    result_ids: str | list[str],
    token: str,
    settings: Settings,
) -> dict[str, Any]:
    """Apply one complete result or a complete union of partial results."""
    from internal.catalog.quark_expand import ExpandResult, materialize_verified_share
    from internal.db.base import get_session_factory
    from internal.discovery.tmdb import apply_tmdb_details, hydrate_tmdb_metadata
    from internal.generator.catalog_generator import CatalogGenerator
    from internal.emby.client import EmbyClient

    factory = get_session_factory()
    async with factory() as session:
        job = await session.get(DirectedSearchJob, job_id)
        requested_ids = list(
            dict.fromkeys([result_ids] if isinstance(result_ids, str) else result_ids)
        )
        rows = list(
            (
                await session.execute(
                    select(DirectedSearchResult).where(
                        DirectedSearchResult.job_id == job_id,
                        DirectedSearchResult.id.in_(requested_ids),
                    )
                )
            ).scalars()
        )
        by_id = {row.id: row for row in rows}
        if not job or not requested_ids or len(by_id) != len(requested_ids):
            raise ValueError("搜索结果不存在")
        results = [by_id[result_id] for result_id in requested_ids]
        if job.confirmation_token != token:
            raise ValueError("确认凭证无效或已过期")
        preview_ids = json.loads(job.selected_result_ids or "[]")
        if preview_ids and preview_ids != requested_ids:
            raise ValueError("搜索结果与预览确认内容不一致")
        if any(result.status == DirectedSearchResultStatus.invalid for result in results):
            raise ValueError("候选中包含已失效资源")
        if job.status == DirectedSearchJobStatus.expired:
            raise ValueError("搜索结果已经过期，请重新搜索")
        if job.scope == "episode" and len(results) != 1:
            raise ValueError("单集替换只能选择一个候选")
        if job.media_type == MediaType.movie:
            if len(results) != 1 or results[0].coverage_status != "complete":
                raise ValueError("电影只能应用一个已验证候选")
        elif len(results) == 1:
            result = results[0]
            if (
                result.status
                not in {
                    DirectedSearchResultStatus.verified,
                    DirectedSearchResultStatus.applied,
                }
                or result.coverage_status != "complete"
            ):
                raise ValueError("该候选尚未通过完整性验证")
        else:
            coverage, _assignments = combine_result_coverage(results)
            if not coverage.get("expected_total") or coverage.get("missing_total"):
                raise ValueError("候选组合后仍有缺集")
        adapter = get_quark_adapter(settings)
        if not isinstance(adapter, DirectQuarkAdapter):
            raise ValueError("当前夸克适配器不支持入库")
        if job.scope == "episode":
            return await _apply_episode_replacement(
                session,
                job,
                results[0],
                settings,
                adapter,
            )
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

        videos_by_result: dict[str, list[dict[str, Any]]] = {}
        if job.media_type == MediaType.movie:
            result = results[0]
            videos_by_result[result.id] = [
                {
                    "fid": result.share_file_id,
                    "parent_id": result.share_parent_id,
                    "file_name": result.filename,
                    "relative_path": result.relative_path or result.filename,
                    "size": result.file_size,
                }
            ]
        elif len(results) == 1:
            videos_by_result[results[0].id] = [
                {
                    "fid": value.get("fid"),
                    "parent_id": value.get("parent_id"),
                    "file_name": value.get("filename"),
                    "relative_path": value.get("relative_path")
                    or value.get("filename"),
                    "size": value.get("size"),
                }
                for value in _json_object(results[0].episode_map).values()
            ]
        else:
            _coverage, assignments = combine_result_coverage(results)
            for key in sorted(assignments, key=_episode_sort_key):
                result, value = assignments[key]
                videos_by_result.setdefault(result.id, []).append(
                    {
                        "fid": value.get("fid"),
                        "parent_id": value.get("parent_id"),
                        "file_name": value.get("filename"),
                        "relative_path": value.get("relative_path")
                        or value.get("filename"),
                        "size": value.get("size"),
                    }
                )

        for result in results:
            videos = videos_by_result.get(result.id) or []
            if not videos:
                continue
            representative = max(videos, key=adapter.video_quality_score)
            existing_source = next(
                (
                    row
                    for row in old_sources
                    if row.share_url == result.share_url
                    and row.share_file_id == representative.get("fid")
                ),
                None,
            )
            specs = _json_object(result.parsed_specs)
            if existing_source:
                existing_source.priority = 0
                existing_source.status = SourceStatus.available
                placeholder = await session.get(
                    MediaFile, existing_source.media_file_id
                )
                assert placeholder is not None
                placeholder.filename = str(representative.get("file_name") or result.filename)
                placeholder.file_size = representative.get("size")
                placeholder.resolution = specs.get("resolution")
                placeholder.codec = specs.get("codec")
                placeholder.hdr_type = specs.get("hdr")
                continue
            placeholder = MediaFile(
                media_item_id=item.id,
                filename=str(representative.get("file_name") or result.filename),
                file_size=representative.get("size"),
                resolution=specs.get("resolution"),
                codec=specs.get("codec"),
                hdr_type=specs.get("hdr"),
            )
            session.add(placeholder)
            await session.flush()
            source = MediaSource(
                media_file_id=placeholder.id,
                provider="quark",
                source_channel=result.source_channel,
                share_url=result.share_url,
                share_id=result.share_id or _share_id(result.share_url),
                share_file_id=str(representative.get("fid") or ""),
                share_parent_id=representative.get("parent_id"),
                priority=0,
                status=SourceStatus.available,
            )
            session.add(source)
            await session.flush()
            await materialize_verified_share(
                session, adapter, item, placeholder, source, videos, ExpandResult()
            )
        await _refresh_publishable_state(session, item)
        for result in results:
            result.status = DirectedSearchResultStatus.applied
        job.status = DirectedSearchJobStatus.success
        job.phase = "已应用"
        job.confirmation_token = None
        job.selected_result_ids = None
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
