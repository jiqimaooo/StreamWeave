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
    ResourceRejection,
    TransferJob,
)
from internal.catalog.quark_expand import episode_numbers
from internal.discovery.resource_matching import (
    series_video_matches,
    match_movie_video,
    select_movie_videos,
    tmdb_title_aliases,
)
from internal.discovery.search_index import SearchCandidate, search_local_candidates
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.supplement import IndependentSearchClient, _candidate_matches_aliases
from internal.discovery.tmdb import TMDBClient, aired_episode_limits
from internal.discovery.media_quality import parse_specs, video_quality_rank, is_uhd_original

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
        if season > 0 and episode > 0:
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
                if video_quality_rank(current) >= video_quality_rank(value):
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
        for key, video in _json_object(result.episode_map).items():
            current = assignments.get(key)
            score = video_quality_rank(video)
            if current is None:
                assignments[key] = (result, video)
                continue
            current_score = video_quality_rank(current[1])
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
    all_union = 0
    for result in eligible:
        mask = 0
        for key in set(_json_object(result.episode_map)) & expected:
            mask |= 1 << key_indexes[key]
        if mask:
            masks[result.id] = mask
            all_union |= mask
    # Fast O(N) rejection when all candidates combined still miss at least one episode.
    if all_union != full_mask:
        return None

    def _result_rank(result: DirectedSearchResult) -> tuple[int, int, int, int]:
        cov = _coverage_json(result)
        return (
            int(cov.get("found_total") or 0),
            -int(cov.get("unrecognized_count") or 0),
            int(_json_object(result.parsed_specs).get("sort_score") or 0),
            int(result.file_size or 0),
        )

    def _build_payload(selected_rows: list[DirectedSearchResult]) -> dict[str, Any]:
        detail, assignments = combine_result_coverage(selected_rows)
        used_result_ids = {result.id for result, _video in assignments.values()}
        used = [row for row in selected_rows if row.id in used_result_ids]
        return {
            "result_ids": [result.id for result in used],
            "source_count": len(used),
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
                for result in used
            ],
        }

    # Deduplicate identical coverage masks and drop strictly dominated subsets.
    best_by_mask: dict[int, DirectedSearchResult] = {}
    for result in eligible:
        mask = masks.get(result.id, 0)
        if not mask:
            continue
        prev = best_by_mask.get(mask)
        if prev is None or _result_rank(result) > _result_rank(prev):
            best_by_mask[mask] = result
    unique_masks = list(best_by_mask.keys())
    pruned = [
        best_by_mask[m]
        for m in unique_masks
        if not any(other != m and (m & other) == m for other in unique_masks)
    ]
    pruned.sort(key=lambda r: (bin(masks[r.id]).count("1"), _result_rank(r)), reverse=True)
    search_pool = pruned[:18]
    max_combo_size = min(len(search_pool), 5)
    for size in range(2, max_combo_size + 1):
        complete_sets: list[
            tuple[tuple[int, int, int, int], tuple[DirectedSearchResult, ...]]
        ] = []
        for selected in combinations(search_pool, size):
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
            return _build_payload(list(selected))

    # Greedy set-cover fallback when covering all episodes needs more than 5 shares.
    remaining = full_mask
    greedy: list[DirectedSearchResult] = []
    pool = list(pruned)
    while remaining and pool:
        best = max(
            pool,
            key=lambda r: (bin(masks[r.id] & remaining).count("1"), _result_rank(r)),
        )
        gain = masks[best.id] & remaining
        if not gain:
            break
        greedy.append(best)
        remaining &= ~gain
        pool.remove(best)
    if remaining == 0 and len(greedy) >= 2:
        return _build_payload(greedy)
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
    from internal.directed_search_execution import execute_search

    await execute_search(job_id, settings, lambda: _run_directed_search_job(job_id, settings))


async def _run_directed_search_job(job_id: str, settings: Settings) -> None:
    from internal.db.base import get_session_factory
    from internal.directed_search_execution import commit_search

    factory = get_session_factory()
    async with factory(autoflush=False) as session:
        job = await session.get(DirectedSearchJob, job_id)
        if not job or job.status in {DirectedSearchJobStatus.cancelled, DirectedSearchJobStatus.expired}:
            return
        await session.commit()
        details = await _metadata(job, settings, session)
        if details is None:
            await commit_search(session, job)
            return
        target_episode = None
        target_key = None
        if job.scope == "episode":
            target_episode = await session.get(MediaEpisode, job.target_episode_id)
            if target_episode is None or target_episode.media_item_id != job.media_item_id:
                job.status = DirectedSearchJobStatus.failed
                job.phase = "目标剧集无效"
                job.error = "所选单集已经不存在，请重新选择"
                await commit_search(session, job)
                return
            target_key = (
                f"{target_episode.season_number}x{target_episode.episode_number}"
            )
        job.status = DirectedSearchJobStatus.running
        job.phase = "正在查询本地索引"
        job.completed = 0
        job.total = 0
        await commit_search(session, job)
        local = await search_local_candidates(session, job.title, job.year, limit=16)
        candidates = list(local)
        if len(candidates) < 4:
            job.phase = "正在查询搜索频道"
            await commit_search(session, job)
            channels = await enabled_search_channels(session)
            await commit_search(session, job)
            remote = await IndependentSearchClient(settings, channels=channels).search_remote(job.title, job.year) if channels else []
            seen = {row.share_url for row in candidates}
            candidates.extend(row for row in remote if row.share_url not in seen)
        rejection_types = (
            [MediaType.tv, MediaType.anime]
            if job.media_type in {MediaType.tv, MediaType.anime}
            else [job.media_type]
        )
        rejected_urls = set((await session.scalars(select(ResourceRejection.share_url).where(
            ResourceRejection.media_type.in_(rejection_types),
            ResourceRejection.tmdb_id == job.tmdb_id,
        ))).all())
        aliases = set(tmdb_title_aliases(details, fallback_title=job.title))
        candidates = sorted([candidate for candidate in candidates
                      if candidate.share_url not in rejected_urls
                      and _candidate_matches_aliases(candidate, aliases)],
                      key=lambda row: video_quality_rank({"file_name": row.title}), reverse=True)[:16]
        job.total = len(candidates)
        await commit_search(session, job)
        # Public share enumeration does not need the user's Cookie.  Keep the
        # authenticated adapter exclusively for explicit probe/apply actions.
        adapter = DirectQuarkAdapter(settings, authenticated=False)
        try:
            aliases = tmdb_title_aliases(details, fallback_title=job.title)
            expected = aired_episode_limits(details) if job.media_type != MediaType.movie else {}
            job.phase = "正在并行验证夸克分享"
            await commit_search(session, job)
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
                                specs = parse_specs(
                                    video.get("file_name") or "",
                                    video.get("relative_path") or "",
                                    video.get("size"),
                                    context=context,
                                )
                                rows.append({"share_url": candidate.share_url, "share_id": _bounded(_share_id(candidate.share_url), 256), "source_channel": _bounded(candidate.source_channel, 256), "candidate_title": _bounded(candidate.title, 512) or job.title, "share_file_id": _bounded(video.get("fid"), 256) or "", "share_parent_id": _bounded(video.get("parent_id"), 256), "filename": _bounded(video.get("file_name"), 512) or "未知文件", "relative_path": _bounded(video.get("relative_path"), 2048), "file_size": video.get("size"), "parsed_specs": json.dumps(specs, ensure_ascii=False), "semantic_score": match.score, "coverage_status": "complete", "status": DirectedSearchResultStatus.verified})
                        else:
                            safe_videos = [video for video in videos if series_video_matches(
                                details, fallback_title=job.title, fallback_year=job.year,
                                candidate_context=context, video=video,
                                season=episode_numbers(video.get("relative_path") or video.get("file_name") or "", 0)[0],
                            )]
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

            def _has_complete_uhd_original(results_batch) -> bool:
                return any(
                    row["coverage_status"] == "complete"
                    and all(
                        is_uhd_original(
                            {
                                **video,
                                "candidate_context": row.get("candidate_title") or "",
                            }
                            if job.media_type == MediaType.movie
                            else video
                        )
                        for video in (
                            _json_object(row.get("episode_map")).values()
                            or [
                                {
                                    "filename": row["filename"],
                                    "relative_path": row.get("relative_path"),
                                    "size": row.get("file_size"),
                                }
                            ]
                        )
                    )
                    for rows, _ in results_batch
                    for row in rows
                )

            outcomes = await asyncio.gather(*(inspect_candidate(candidate) for candidate in candidates))
            if not _has_complete_uhd_original(outcomes):
                # A local 1080p/encode hit must not suppress a search for UHD REMUX.
                channels = await enabled_search_channels(session)
                await commit_search(session, job)
                search = IndependentSearchClient(settings, channels=channels)
                queries = [job.title]
                original = details.get("original_title") or details.get("original_name")
                if original:
                    queries.append(str(original))
                alternatives = (details.get("alternative_titles") or {}).get("results") or (details.get("alternative_titles") or {}).get("titles") or []
                queries.extend(str(row["title"]) for row in alternatives[:2] if row.get("title"))
                remote = []
                for title in dict.fromkeys(queries):
                    if channels:
                        try:
                            remote.extend(await search.search_remote(title, None))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "directed search remote upgrade query failed title=%s error=%s",
                                title,
                                exc,
                            )
                seen = {candidate.share_url for candidate in candidates}
                remote = sorted({candidate.share_url: candidate for candidate in remote
                               if candidate.share_url not in seen
                               and candidate.share_url not in rejected_urls
                               and _candidate_matches_aliases(candidate, set(aliases))}.values(),
                               key=lambda row: video_quality_rank({"file_name": row.title}), reverse=True)[:32]
                candidates.extend(remote)
                job.total = len(candidates)
                await commit_search(session, job)
                outcomes.extend(await asyncio.gather(*(inspect_candidate(candidate) for candidate in remote)))

                # If a movie still has no 4K disc/REMUX after plain-title queries,
                # follow up with explicit quality keywords so 4K/BluRay posts
                # buried behind generic 1080p search results can surface.
                if (
                    job.media_type == MediaType.movie
                    and channels
                    and not _has_complete_uhd_original(outcomes)
                ):
                    quality_remote = []
                    for quality_query in (f"{job.title} 4K", f"{job.title} 蓝光"):
                        try:
                            quality_remote.extend(await search.search_remote(quality_query, None))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "directed search quality query failed query=%s error=%s",
                                quality_query,
                                exc,
                            )
                    seen = {candidate.share_url for candidate in candidates}
                    quality_remote = sorted(
                        {
                            candidate.share_url: candidate
                            for candidate in quality_remote
                            if candidate.share_url not in seen
                            and candidate.share_url not in rejected_urls
                            and _candidate_matches_aliases(candidate, set(aliases))
                        }.values(),
                        key=lambda row: video_quality_rank({"file_name": row.title}),
                        reverse=True,
                    )[:16]
                    if quality_remote:
                        candidates.extend(quality_remote)
                        job.total = len(candidates)
                        await commit_search(session, job)
                        outcomes.extend(
                            await asyncio.gather(
                                *(inspect_candidate(candidate) for candidate in quality_remote)
                            )
                        )
            for index, (rows, error) in enumerate(outcomes, 1):
                await session.refresh(job)
                if job.status == DirectedSearchJobStatus.cancelled:
                    await commit_search(session, job)
                    return
                for row in rows:
                    session.add(DirectedSearchResult(job_id=job.id, **row))
                job.phase = "正在并行验证夸克分享"
                job.completed = index
                if error:
                    job.error = error
                await commit_search(session, job)
            job.completed = len(candidates)
            failures = sum(error is not None for _, error in outcomes)
            successes = sum(error is None for _, error in outcomes)
            job.status = (DirectedSearchJobStatus.partial if failures and successes else
                          DirectedSearchJobStatus.failed if failures else DirectedSearchJobStatus.success)
            job.phase = "部分候选验证失败" if failures and successes else "候选验证失败" if failures else "已完成"
            result_count = len((await session.execute(select(DirectedSearchResult.id).where(DirectedSearchResult.job_id == job.id))).scalars().all())
            if result_count and not failures:
                job.error = None
            await commit_search(session, job)
        finally:
            await adapter.aclose()


async def expire_directed_jobs(session: AsyncSession) -> int:
    from internal.db.models import DirectedSearchApplication

    now = datetime.now(timezone.utc)
    active = select(DirectedSearchApplication.job_id).where(
        DirectedSearchApplication.active_key.is_not(None)
    )
    rows = (await session.execute(select(DirectedSearchJob).where(
        DirectedSearchJob.expires_at < now,
        DirectedSearchJob.status.notin_([DirectedSearchJobStatus.expired, DirectedSearchJobStatus.cancelled]),
        DirectedSearchJob.id.notin_(active),
    ).with_for_update())).scalars().all()
    for row in rows:
        row.status = DirectedSearchJobStatus.expired
        row.phase = "结果已过期"
    return len(rows)


async def apply_directed_search(
    job_id: str, result_ids: str | list[str], token: str, settings: Settings,
) -> dict[str, Any]:
    """Durably queue confirmed work; publication is processed by the worker."""
    from internal.discovery.directed_application import enqueue_application

    return await enqueue_application(job_id, result_ids, token, settings)
