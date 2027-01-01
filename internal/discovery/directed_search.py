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
import time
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
    candidate_has_excluded_content,
    candidate_is_non_video_noise,
    is_collection_post,
    is_companion_video_path,
    series_video_matches,
    match_movie_video,
    normalize_resource_text,
    select_movie_videos,
    tmdb_title_aliases,
)
from internal.discovery.search_index import (
    SearchCandidate,
    known_invalid_share_urls,
    mark_index_invalid,
    search_local_candidates,
)
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.supplement import IndependentSearchClient, _candidate_matches_aliases
from internal.discovery.tmdb import TMDBClient, aired_episode_limits, tmdb_media_type
from internal.discovery.media_quality import parse_specs, video_quality_rank, is_uhd_original

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".ts", ".webm"}
_CANDIDATE_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")
_SERIES_CANDIDATE_HINT_RE = re.compile(
    r"(?:剧版|美剧|英剧|日剧|韩剧|国剧|国产剧|台剧|港剧|泰剧|番剧|动漫|#剧集|"
    r"S\d{1,2}E\d{1,3}|S\d{1,2}(?!\d)|(?:更|更新|全)\s*\d+\s*(?:集|话|期)|第\s*\d+\s*(?:季|集)|首播)",
    re.I,
)
_MOVIE_OR_BUNDLE_NOISE_RE = re.compile(
    r"(?:全\s*[2-9]\d*\s*部|1\s*[-~～至到]\s*[2-9]\d*\s*部|(?:两|三|四|五|六|七|八|九|十)部(?:合集|曲)|"
    r"系列(?:超全)?合集|电影(?:大)?合集|学习资料|跟.+学英语)",
    re.I,
)
_QUERYABLE_ALIAS_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9\s:：·\-—'’!?！？&.+()（）]+$")
_SINGLE_CANDIDATE_TIMEOUT_SECONDS = 40.0
_SEARCH_SOFT_BUDGET_SECONDS = 145.0


def _candidate_priority_key(
    candidate: SearchCandidate,
    *,
    media_type: MediaType,
    year: int | None,
) -> tuple[int, int, tuple[int, int, int, int, int]]:
    """Rank candidates by year & media-type relevance before raw video quality.

    Without this, multi-movie BluRay REMUX bundles (e.g. Harry Potter 1-8
    movies) outrank a 2026 streaming TV remake and exhaust the search budget.
    """
    title = str(candidate.title or "")
    years = {int(match) for match in _CANDIDATE_YEAR_RE.findall(title)}
    if year is not None and years:
        if year in years:
            year_score = 2
        elif any(abs(found - year) <= 1 for found in years):
            year_score = 1
        elif media_type == MediaType.movie and is_collection_post(title) and any(
            found >= year for found in years
        ):
            year_score = 0
        else:
            year_score = -2
    else:
        year_score = 0

    has_series_hint = bool(_SERIES_CANDIDATE_HINT_RE.search(title))
    has_bundle_noise = bool(_MOVIE_OR_BUNDLE_NOISE_RE.search(title))
    if media_type != MediaType.movie:
        if has_bundle_noise and not has_series_hint:
            kind_score = -3
        elif has_series_hint:
            kind_score = 2
        else:
            kind_score = 0
    else:
        if has_series_hint and not has_bundle_noise:
            kind_score = -2
        elif has_bundle_noise and title.count("合集") >= 2:
            kind_score = -2
        else:
            kind_score = 0

    return (year_score, kind_score, video_quality_rank({"file_name": title}))


def _is_queryable_alias(alias: str) -> bool:
    text = str(alias or "").strip()
    return bool(text) and bool(_QUERYABLE_ALIAS_RE.match(text))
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
    client = TMDBClient(settings)
    if not getattr(client, "configured", True):
        job.status = DirectedSearchJobStatus.failed
        job.phase = "媒体信息解析失败"
        job.error = "未配置 TMDB 凭据，无法安全匹配媒体条目"
        return None
    if job.tmdb_id:
        if job.media_type == MediaType.documentary:
            extra_meta = None
            if job.media_item_id:
                existing = await session.get(MediaItem, job.media_item_id)
                extra_meta = existing.extra_meta if existing else None
            primary_kind = tmdb_media_type(MediaType.documentary, extra_meta)
            try:
                details = await client.details(primary_kind, job.tmdb_id)
                details.setdefault("tmdb_kind", primary_kind)
                return details
            except Exception:
                fallback_kind = "tv" if primary_kind == "movie" else "movie"
                details = await client.details(fallback_kind, job.tmdb_id)
                details.setdefault("tmdb_kind", fallback_kind)
                return details
        return await client.details("movie" if job.media_type == MediaType.movie else "tv", job.tmdb_id)
    if job.media_type is None:
        matches = await _auto_type_matches(client, settings, job)
    elif job.media_type == MediaType.anime:
        matches = await _anime_matches(client, settings, job.title)
    elif job.media_type == MediaType.documentary:
        movie_rows, tv_rows = await asyncio.gather(
            client.search("movie", job.title, job.year),
            client.search("tv", job.title, job.year),
        )
        matches = [
            {**row, "media_type": MediaType.documentary.value, "tmdb_kind": kind}
            for pair in zip_longest(
                [(r, "movie") for r in movie_rows],
                [(r, "tv") for r in tv_rows],
            )
            for item in pair
            if item is not None
            for row, kind in (item,)
        ]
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
        job_started_at = time.monotonic()
        local_queries: list[str] = [job.title]
        seen_local_keys = {normalize_resource_text(job.title)}
        original_local = details.get("original_title") or details.get("original_name")
        if original_local and _is_queryable_alias(str(original_local)):
            orig_key = normalize_resource_text(original_local)
            if orig_key and orig_key not in seen_local_keys:
                seen_local_keys.add(orig_key)
                local_queries.append(str(original_local))
        alt_rows = (
            (details.get("alternative_titles") or {}).get("results")
            or (details.get("alternative_titles") or {}).get("titles")
            or []
        )
        for alt_row in alt_rows:
            if len(local_queries) >= 4:
                break
            alt_title = str((alt_row or {}).get("title") or "").strip()
            if not alt_title or not _is_queryable_alias(alt_title):
                continue
            # Prioritize Chinese/localized aliases for local index recall.
            if not re.search(r"[\u4e00-\u9fff]", alt_title):
                continue
            alt_key = normalize_resource_text(alt_title)
            if alt_key and len(alt_key) >= 2 and alt_key not in seen_local_keys:
                seen_local_keys.add(alt_key)
                local_queries.append(alt_title)

        seen_urls: set[str] = set()
        raw_candidates: list[SearchCandidate] = []
        for idx, local_title in enumerate(local_queries):
            local_batch = await search_local_candidates(
                session,
                local_title,
                job.year,
                limit=32 if idx == 0 else 16,
                allow_later_years=job.media_type in {MediaType.tv, MediaType.anime},
            )
            for row in local_batch:
                norm_url = str(row.share_url or "").strip()
                if norm_url and norm_url not in seen_urls:
                    seen_urls.add(norm_url)
                    raw_candidates.append(row)

        if len(raw_candidates) < 4:
            job.phase = "正在查询搜索频道"
            await commit_search(session, job)
            channels = await enabled_search_channels(session, media_only=True)
            await commit_search(session, job)
            remote = (
                await IndependentSearchClient(settings, channels=channels).search_remote(
                    job.title, job.year
                )
                if channels
                else []
            )
            for row in remote:
                norm_url = str(row.share_url or "").strip()
                if norm_url and norm_url not in seen_urls:
                    seen_urls.add(norm_url)
                    raw_candidates.append(row)

        rejection_types = (
            [MediaType.tv, MediaType.anime]
            if job.media_type in {MediaType.tv, MediaType.anime}
            else [job.media_type]
        )
        rejected_urls = set(
            (
                await session.scalars(
                    select(ResourceRejection.share_url).where(
                        ResourceRejection.media_type.in_(rejection_types),
                        ResourceRejection.tmdb_id == job.tmdb_id,
                    )
                )
            ).all()
        )
        aliases = tmdb_title_aliases(details, fallback_title=job.title)
        alias_set = set(aliases)

        dead_redis = None
        try:
            from internal.common.redis import get_redis_client

            dead_redis = await get_redis_client()
        except Exception:  # noqa: BLE001 - cache is optional
            dead_redis = None

        def _dead_key(share_url: str) -> str:
            return f"quark:share:dead:{_share_id(share_url) or share_url}"

        async def _dead_share_urls(share_urls: list[str]) -> set[str]:
            if dead_redis is None or not share_urls:
                return set()
            try:
                values = await dead_redis.mget([_dead_key(url) for url in share_urls])
                return {url for url, val in zip(share_urls, values) if val}
            except Exception:  # noqa: BLE001
                return set()

        async def _is_dead_share(share_url: str) -> bool:
            if dead_redis is None:
                return False
            try:
                return bool(await dead_redis.get(_dead_key(share_url)))
            except Exception:  # noqa: BLE001
                return False

        async def _mark_dead_share(share_url: str) -> None:
            if dead_redis is None:
                return
            try:
                await dead_redis.set(_dead_key(share_url), "1", ex=7 * 24 * 3600)
            except Exception:  # noqa: BLE001
                pass

        async def _filter_and_rank_candidates(
            pool: list[SearchCandidate],
            *,
            limit: int,
            exclude_urls: set[str],
        ) -> list[SearchCandidate]:
            deduped: dict[str, SearchCandidate] = {}
            for candidate in pool:
                url = str(candidate.share_url or "").strip()
                if (
                    not url
                    or url in deduped
                    or url in exclude_urls
                    or url in rejected_urls
                ):
                    continue
                if candidate_has_excluded_content(candidate.title, allowed_aliases=aliases):
                    continue
                if candidate_is_non_video_noise(candidate.title, allowed_aliases=aliases):
                    continue
                if not _candidate_matches_aliases(candidate, alias_set):
                    continue
                deduped[url] = candidate
            if not deduped:
                return []
            candidate_urls = list(deduped.keys())
            known_dead = await _dead_share_urls(candidate_urls)
            known_invalid = await known_invalid_share_urls(session, candidate_urls)
            blocked = known_dead | known_invalid
            alive = [cand for url, cand in deduped.items() if url not in blocked]
            return sorted(
                alive,
                key=lambda row: _candidate_priority_key(
                    row, media_type=job.media_type, year=job.year
                ),
                reverse=True,
            )[:limit]

        candidates = await _filter_and_rank_candidates(
            raw_candidates,
            limit=16,
            exclude_urls=set(),
        )
        job.total = len(candidates)
        await commit_search(session, job)
        # Public share enumeration does not need the user's Cookie.  Keep the
        # authenticated adapter exclusively for explicit probe/apply actions.
        adapter = DirectQuarkAdapter(settings, authenticated=False)
        try:
            expected = aired_episode_limits(details) if job.media_type != MediaType.movie else {}
            job.phase = "正在并行验证夸克分享"
            await commit_search(session, job)
            # Match share_guard's concurrency (2) so candidates do not burn their
            # per-candidate timeout waiting in a queue behind other shares.
            verify_semaphore = asyncio.Semaphore(2)
            dead_urls_found: set[str] = set()

            async def inspect_candidate(candidate: SearchCandidate) -> tuple[list[dict[str, Any]], str | None]:
                from adapters.quark.share_guard import (
                    QuarkSharePermanentError,
                    QuarkShareThrottled,
                    is_share_circuit_open,
                )

                if await _is_dead_share(candidate.share_url):
                    return [], None
                if is_share_circuit_open():
                    return [], "夸克分享接口触发风控限流(403/429)，已熔断冷却"
                async with verify_semaphore:
                    if is_share_circuit_open():
                        return [], "夸克分享接口触发风控限流(403/429)，已熔断冷却"
                    try:
                        async with asyncio.timeout(_SINGLE_CANDIDATE_TIMEOUT_SECONDS):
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
                            safe_videos = [
                                video
                                for video in videos
                                if not is_companion_video_path(
                                    video.get("file_name") or video.get("name"),
                                    video.get("relative_path"),
                                )
                                and series_video_matches(
                                    details,
                                    fallback_title=job.title,
                                    fallback_year=job.year,
                                    candidate_context=context,
                                    video=video,
                                    season=episode_numbers(video.get("relative_path") or video.get("file_name") or "", 0)[0],
                                )
                            ]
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
                        status_code = getattr(getattr(exc, "response", None), "status_code", None)
                        if (
                            isinstance(exc, QuarkSharePermanentError)
                            or is_permanent_source_error(exc)
                            or status_code == 404
                        ):
                            # Deleted/cancelled/banned/locked share: permanent, skip it for a week
                            # and mark it invalid in the local search index.
                            await _mark_dead_share(candidate.share_url)
                            dead_urls_found.add(candidate.share_url)
                            logger.info(
                                "directed search skipped dead/locked share url=%s reason=%s",
                                candidate.share_url,
                                exc,
                            )
                            return [], None
                        if isinstance(exc, QuarkShareThrottled):
                            logger.warning(
                                "directed search throttled url=%s error=%s",
                                candidate.share_url,
                                exc,
                            )
                            return [], str(exc)
                        logger.warning("directed search candidate failed url=%s error=%s", candidate.share_url, exc)
                        return [], "候选验证失败"

            def _row_videos(row: dict[str, Any]) -> list[dict[str, Any]]:
                ep_map = _json_object(row.get("episode_map"))
                if ep_map:
                    return list(ep_map.values())
                return [
                    {
                        "filename": row["filename"],
                        "relative_path": row.get("relative_path"),
                        "size": row.get("file_size"),
                    }
                ]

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
                        for video in _row_videos(row)
                    )
                    for rows, _ in results_batch
                    for row in rows
                )

            def _has_satisfactory_complete_result(results_batch) -> bool:
                if _has_complete_uhd_original(results_batch):
                    return True
                complete_rows = [
                    row
                    for rows, _ in results_batch
                    for row in rows
                    if row.get("coverage_status") == "complete"
                ]
                if not complete_rows:
                    return False
                # Repair mode prioritizes fast playback recovery once any complete verified replacement exists.
                if job.mode == "repair":
                    return True
                # Streaming TV/anime/documentary titles rarely have BluRay REMUX discs;
                # a complete 4K WEB-DL / UHD encode already satisfies the quality ceiling.
                if job.media_type != MediaType.movie:
                    return any(
                        all(video_quality_rank(video)[0] >= 5 for video in _row_videos(row))
                        for row in complete_rows
                    )
                return False

            from internal.common.error_messages import humanize_error_message

            existing_keys = set(
                (await session.execute(
                    select(DirectedSearchResult.share_url, DirectedSearchResult.share_file_id).where(
                        DirectedSearchResult.job_id == job.id
                    )
                )).all()
            )
            persisted_count = 0

            async def _persist_outcomes(batch: list[tuple[list[dict[str, Any]], str | None]]) -> bool:
                nonlocal persisted_count
                for rows, error in batch:
                    persisted_count += 1
                    await session.refresh(job)
                    if job.status == DirectedSearchJobStatus.cancelled:
                        await commit_search(session, job)
                        return False
                    for row in rows:
                        dedup_key = (row.get("share_url"), row.get("share_file_id"))
                        if dedup_key in existing_keys:
                            continue
                        existing_keys.add(dedup_key)
                        session.add(DirectedSearchResult(job_id=job.id, **row))
                    job.phase = "正在并行验证夸克分享"
                    job.completed = persisted_count
                    if error:
                        job.error = humanize_error_message(error, max_length=300)
                    await commit_search(session, job)
                return True

            async def _inspect_batch_with_budget(
                batch_candidates: list[SearchCandidate],
            ) -> list[tuple[list[dict[str, Any]], str | None]]:
                if not batch_candidates:
                    return []
                remaining = _SEARCH_SOFT_BUDGET_SECONDS - (time.monotonic() - job_started_at)
                if remaining <= 5:
                    return []
                tasks = [asyncio.create_task(inspect_candidate(candidate)) for candidate in batch_candidates]
                done, pending = await asyncio.wait(tasks, timeout=remaining)
                for pending_task in pending:
                    pending_task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                    logger.info(
                        "directed search stopped remaining %d slow candidates after budget",
                        len(pending),
                    )
                batch_outcomes: list[tuple[list[dict[str, Any]], str | None]] = []
                for task in tasks:
                    if task in done and not task.cancelled():
                        try:
                            batch_outcomes.append(task.result())
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("directed search task failed error=%s", exc)
                            batch_outcomes.append(([], "候选验证失败"))
                return batch_outcomes

            async def _flush_dead_urls() -> None:
                if not dead_urls_found:
                    return
                to_invalidate = set(dead_urls_found)
                dead_urls_found.clear()
                try:
                    await mark_index_invalid(session, to_invalidate, "夸克分享已失效或受限")
                    await commit_search(session, job)
                except Exception as exc:  # noqa: BLE001 - best-effort index hygiene
                    logger.warning("directed search failed to mark dead urls invalid: %s", exc)

            outcomes = await _inspect_batch_with_budget(candidates)
            await _flush_dead_urls()
            if not await _persist_outcomes(outcomes):
                return

            remaining_before_remote = _SEARCH_SOFT_BUDGET_SECONDS - (time.monotonic() - job_started_at)
            if not _has_satisfactory_complete_result(outcomes) and remaining_before_remote > 20:
                # A local 1080p/encode hit must not suppress a search for higher quality.
                job.phase = "正在查询搜索频道"
                channels = await enabled_search_channels(session, media_only=True)
                await commit_search(session, job)
                search = IndependentSearchClient(settings, channels=channels)
                original = details.get("original_title") or details.get("original_name")
                alternatives = (details.get("alternative_titles") or {}).get("results") or (details.get("alternative_titles") or {}).get("titles") or []
                query_pairs: list[tuple[str, int | None]] = []
                if job.year:
                    query_pairs.append((job.title, job.year))
                    if original and _is_queryable_alias(str(original)):
                        query_pairs.append((str(original), job.year))
                fallback_titles = [job.title]
                if original and _is_queryable_alias(str(original)):
                    fallback_titles.append(str(original))
                fallback_titles.extend(
                    str(row["title"])
                    for row in alternatives
                    if row.get("title") and _is_queryable_alias(str(row["title"]))
                )
                fallback_titles = list(dict.fromkeys(fallback_titles))[:4]
                remote = []
                seen = {candidate.share_url for candidate in candidates}
                if channels:
                    for q_title, q_year in dict.fromkeys(query_pairs):
                        if (_SEARCH_SOFT_BUDGET_SECONDS - (time.monotonic() - job_started_at)) <= 10:
                            break
                        try:
                            remote.extend(await search.search_remote(q_title, q_year))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "directed search remote upgrade query failed title=%s year=%s error=%s",
                                q_title,
                                q_year,
                                exc,
                            )
                    matched_so_far = {
                        candidate.share_url
                        for candidate in remote
                        if candidate.share_url not in seen
                        and candidate.share_url not in rejected_urls
                        and not candidate_is_non_video_noise(candidate.title, allowed_aliases=aliases)
                        and _candidate_matches_aliases(candidate, alias_set)
                    }
                    # Only broaden to un-yeared queries if year-scoped search yielded too few hits.
                    if len(matched_so_far) < 8:
                        for title in fallback_titles:
                            if (_SEARCH_SOFT_BUDGET_SECONDS - (time.monotonic() - job_started_at)) <= 10:
                                break
                            try:
                                remote.extend(await search.search_remote(title, None))
                            except Exception as exc:  # noqa: BLE001
                                logger.warning(
                                    "directed search remote upgrade query failed title=%s error=%s",
                                    title,
                                    exc,
                                )
                remote_limit = 16 if job.mode == "repair" else 24
                remote = await _filter_and_rank_candidates(
                    remote,
                    limit=remote_limit,
                    exclude_urls=seen,
                )
                if remote:
                    candidates.extend(remote)
                    job.total = len(candidates)
                    await commit_search(session, job)
                    remote_outcomes = await _inspect_batch_with_budget(remote)
                    await _flush_dead_urls()
                    outcomes.extend(remote_outcomes)
                    if not await _persist_outcomes(remote_outcomes):
                        return

                # If a movie still has no 4K disc/REMUX after plain-title queries,
                # follow up with explicit quality keywords so 4K/BluRay posts
                # buried behind generic 1080p search results can surface.
                if (
                    job.media_type == MediaType.movie
                    and channels
                    and not _has_satisfactory_complete_result(outcomes)
                    and (_SEARCH_SOFT_BUDGET_SECONDS - (time.monotonic() - job_started_at)) > 20
                ):
                    quality_remote = []
                    for quality_query in (f"{job.title} 4K", f"{job.title} 蓝光"):
                        if (_SEARCH_SOFT_BUDGET_SECONDS - (time.monotonic() - job_started_at)) <= 10:
                            break
                        try:
                            quality_remote.extend(await search.search_remote(quality_query, None))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "directed search quality query failed query=%s error=%s",
                                quality_query,
                                exc,
                            )
                    seen = {candidate.share_url for candidate in candidates}
                    quality_remote = await _filter_and_rank_candidates(
                        quality_remote,
                        limit=16,
                        exclude_urls=seen,
                    )
                    if quality_remote:
                        candidates.extend(quality_remote)
                        job.total = len(candidates)
                        await commit_search(session, job)
                        quality_outcomes = await _inspect_batch_with_budget(quality_remote)
                        await _flush_dead_urls()
                        outcomes.extend(quality_outcomes)
                        if not await _persist_outcomes(quality_outcomes):
                            return

            job.completed = len(candidates)
            failures = sum(error is not None for _, error in outcomes)
            successes = sum(error is None for _, error in outcomes)
            result_count = len((await session.execute(select(DirectedSearchResult.id).where(DirectedSearchResult.job_id == job.id))).scalars().all())
            job.status = (DirectedSearchJobStatus.partial if failures and successes else
                          DirectedSearchJobStatus.failed if failures and not result_count else DirectedSearchJobStatus.success)
            job.phase = "部分候选验证失败" if failures and successes else "候选验证失败" if (failures and not result_count) else "已完成"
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
    job_id: str,
    result_ids: str | list[str],
    token: str,
    settings: Settings,
    *,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Durably queue confirmed work; publication is processed by the worker."""
    from internal.discovery.directed_application import enqueue_application

    return await enqueue_application(job_id, result_ids, token, settings, allow_partial=allow_partial)
