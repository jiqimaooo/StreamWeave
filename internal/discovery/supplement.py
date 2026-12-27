"""Search public channel pages and admit only verified Quark videos."""

from __future__ import annotations

import hashlib
import html
import json
import re
import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.quark_expand import (
    detect_variety_split_seasons,
    episode_numbers,
    is_variety_bonus_video,
    materialize_verified_share,
)
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SearchSourceChannel,
    SourceStatus,
    ResourceRejection,
    WatchlistEntry,
    Incident,
    PlaybackRepairJob,
)
from internal.discovery.retry_policy import MAX_RESOURCE_FAILURES, resource_retry_delay
from internal.incidents import record_incident, resolve_incident
from internal.discovery.tmdb import (
    TMDBClient,
    aired_episode_count,
    aired_episode_limits,
    apply_tmdb_details,
    hydrate_tmdb_metadata,
    tmdb_media_type,
)
from internal.failures.registry import FailureRegistry
from internal.discovery.search_index import (
    SearchCandidate,
    invalidate_excluded_index_entries,
    mark_index_invalid,
    mark_index_verified,
    search_local_candidates,
    store_candidates,
)
from internal.discovery.resource_matching import (
    contains_excluded_marker,
    candidate_has_excluded_content,
    extract_years,
    is_companion_video_path,
    match_movie_video,
    resource_text_contains_alias,
    select_movie_videos,
    series_video_matches,
    tmdb_title_aliases,
    normalize_resource_text,
)
from internal.discovery.search_sources import (
    get_search_source_config,
    record_channel_probes,
)
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.media_quality import video_quality_rank, is_uhd_original


def _key(value: str) -> str:
    return normalize_resource_text(value)


_CANDIDATE_TITLE_STOP_MARKERS = (
    "描述",
    "简介",
    "链接",
    "夸克",
    "百度",
    "迅雷",
    "UC",
    "网盘",
    "类型",
    "分享",
    "更多资源",
    "大小",
    "标签",
)


def _candidate_title_area(value: str) -> str:
    """Return the heading portion of a channel post, excluding its description."""
    lines = [re.sub(r"\s+", " ", line).strip() for line in value.splitlines()]
    area: list[str] = []
    for line in lines:
        if not line:
            continue
        normalized = re.sub(r"^[^0-9a-z\u4e00-\u9fff]+", "", line, flags=re.I)
        if any(
            normalized == marker
            or normalized.startswith(f"{marker}:")
            or normalized.startswith(f"{marker}：")
            for marker in _CANDIDATE_TITLE_STOP_MARKERS
        ):
            break
        area.append(line)
        # Roundup posts usually put the title in the first few lines. Keeping
        # this bounded prevents a title mention in a long description from
        # being treated as the resource title.
        if len(area) >= 6:
            break
    return "\n".join(area)


def _candidate_matches_aliases(
    candidate: SearchCandidate, aliases: set[str]
) -> bool:
    title_area = _candidate_title_area(candidate.title)
    return bool(title_area) and any(
        resource_text_contains_alias(title_area, alias) for alias in aliases
    )


def _target_aliases(target: CatalogTarget, details: dict | None) -> set[str]:
    return set(tmdb_title_aliases(details or {}, fallback_title=target.title))


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}_{hashlib.sha1(value.encode()).hexdigest()[:24]}"


def _safe_quark_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.hostname != "pan.quark.cn":
        return None
    match = re.fullmatch(r"/s/([A-Za-z0-9]+)", parsed.path.rstrip("/"))
    if not match:
        return None
    return urlunsplit(("https", "pan.quark.cn", f"/s/{match.group(1)}", "", ""))


@dataclass(frozen=True)
class ChannelProbe:
    channel_id: str
    ok: bool
    latency_ms: int
    name: str | None = None
    link_count: int = 0
    last_post_at: datetime | None = None
    last_message_id: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class PrefetchBatch:
    candidates: list[SearchCandidate]
    probes: list[ChannelProbe]


class IndependentSearchClient:
    def __init__(
        self,
        settings: Settings,
        transport=None,
        *,
        channels: list[dict[str, str]] | None = None,
    ):
        self.settings = settings
        self.transport = transport
        self.channels = channels or []
        # Cap concurrent public t.me requests so large channel rosters do not
        # trigger connection drops or flood resets when searching remotely.
        self._request_semaphore = asyncio.Semaphore(
            min(max(1, self.settings.search_channel_concurrency), 16)
        )

    @property
    def configured(self) -> bool:
        return bool(self.channels)

    @staticmethod
    def _text(block: str) -> str:
        match = re.search(
            r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
            block,
            re.S,
        )
        raw = match.group(1) if match else block[:5000]
        raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
        raw = re.sub(r"<[^>]+>", " ", raw)
        return re.sub(r"[ \t]+", " ", html.unescape(raw)).strip()

    @staticmethod
    def _context_for_url(text: str, url: str) -> str:
        """Keep single-resource headings intact while slicing roundup posts per link."""
        position = text.find(url)
        if position < 0:
            return text[:2000]
        before = text[:position]
        prior_urls = list(
            re.finditer(
                r"https?://pan\.quark\.cn/s/[A-Za-z0-9]+",
                before,
                re.I,
            )
        )
        if prior_urls:
            before = before[prior_urls[-1].end() :]
        lines = [
            line.strip()
            for line in before.splitlines()
            if line.strip()
        ]
        # Single-link posts put title/year/quality at the top, often 6-10 lines
        # above the link; only trim heavily when slicing a multi-link roundup.
        kept = lines[-10:] if prior_urls else lines
        context = "\n".join(kept)
        return f"{context}\n{url}"[-2000:]

    def _page_candidates(
        self, response_text: str, channel_id: str
    ) -> tuple[list[SearchCandidate], int | None, int | None, datetime | None]:
        found: list[SearchCandidate] = []
        message_ids: list[int] = []
        post_times: list[datetime] = []
        for block in re.split(r'class="tgme_widget_message_wrap', response_text)[1:]:
            text = self._text(block)
            post = re.search(r'data-post="[^"]+/(\d+)"', block)
            message_id = int(post.group(1)) if post else None
            if message_id:
                message_ids.append(message_id)
            posted = re.search(r'<time[^>]+datetime="([^"]+)"', block, re.I)
            if posted:
                try:
                    post_times.append(
                        datetime.fromisoformat(posted.group(1).replace("Z", "+00:00"))
                    )
                except ValueError:
                    pass
            for raw_url in re.findall(
                r"https?://pan\.quark\.cn/s/[A-Za-z0-9]+",
                html.unescape(block),
                re.I,
            ):
                url = _safe_quark_url(raw_url)
                if url:
                    found.append(
                        SearchCandidate(
                            self._context_for_url(text, url),
                            url,
                            channel_id,
                            message_id,
                        )
                    )
        return (
            found,
            min(message_ids) if message_ids else None,
            max(message_ids) if message_ids else None,
            max(post_times) if post_times else None,
        )

    async def _search_channel(
        self,
        client: httpx.AsyncClient,
        channel: dict[str, str],
        title: str,
        year: int | None,
    ) -> tuple[bool, list[SearchCandidate]]:
        response = None
        async with self._request_semaphore:
            for attempt in range(2):
                try:
                    response = await client.get(
                        f"/s/{channel['channel_id']}", params={"q": title}
                    )
                    response.raise_for_status()
                    break
                except Exception:
                    response = None
                    if attempt == 0:
                        await asyncio.sleep(0.35)
        if response is None:
            return False, []
        target_key = _key(title)
        found: list[SearchCandidate] = []
        page_candidates, _, _, _ = self._page_candidates(
            response.text, channel["channel_id"]
        )
        title_years = extract_years(title)
        for candidate in page_candidates:
            text = candidate.title
            if candidate_has_excluded_content(text):
                continue
            if len(target_key) <= 3:
                if not resource_text_contains_alias(text, title):
                    continue
            elif target_key not in _key(text):
                continue
            years = extract_years(text) - title_years
            if year and years and year not in years:
                continue
            found.append(candidate)
        return True, found

    async def search_remote(self, title: str, year: int | None) -> list[SearchCandidate]:
        if not self.channels:
            return []
        async with httpx.AsyncClient(
            base_url="https://t.me",
            headers={"User-Agent": "Mozilla/5.0 (compatible; StreamWeave/1.0)"},
            timeout=httpx.Timeout(20, connect=10),
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            channel_results = await asyncio.gather(
                *(
                    self._search_channel(client, channel, title, year)
                    for channel in self.channels
                )
            )
        successful = sum(1 for ok, _ in channel_results if ok)
        candidates = [
            candidate
            for _, batch in channel_results
            for candidate in batch
        ]
        min_ok = max(1, len(self.channels) // 2)
        if successful == 0 or (not candidates and successful < min_ok):
            raise RuntimeError(
                f"public channel search incomplete: {successful}/{len(self.channels)}"
            )
        seen: set[str] = set()
        unique_candidates = []
        for candidate in candidates:
            if candidate.share_url in seen:
                continue
            seen.add(candidate.share_url)
            unique_candidates.append(candidate)
        candidates = unique_candidates
        return sorted(candidates, key=lambda row: video_quality_rank({"file_name": row.title}), reverse=True)

    async def prefetch(
        self,
        last_message_by_channel: dict[str, int | None],
        *,
        pages_per_channel: int,
        concurrency: int,
    ) -> PrefetchBatch:
        """Fetch only messages newer than each channel's persisted cursor."""
        semaphore = asyncio.Semaphore(max(1, concurrency))
        page_limit = min(3, max(1, pages_per_channel))

        async def crawl(channel: dict[str, str]) -> tuple[list[SearchCandidate], ChannelProbe]:
            channel_id = channel["channel_id"]
            candidates: list[SearchCandidate] = []
            last_message_id = last_message_by_channel.get(channel_id)
            started = time.monotonic()
            last_post_at = None
            try:
                async with semaphore:
                    async with httpx.AsyncClient(
                        base_url="https://t.me",
                        headers={"User-Agent": "Mozilla/5.0 (compatible; StreamWeave/1.0)"},
                        timeout=httpx.Timeout(20, connect=10),
                        follow_redirects=True,
                        transport=self.transport,
                    ) as client:
                        # A new channel starts at the latest page. Existing channels only
                        # fill the bounded gap back to their last successful cursor.
                        response = await client.get(f"/s/{channel_id}")
                        response.raise_for_status()
                        title_match = re.search(
                            r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"',
                            response.text,
                            re.I,
                        )
                        channel_name = (
                            html.unescape(title_match.group(1)).strip()
                            if title_match
                            else None
                        )
                        (
                            latest,
                            oldest_message_id,
                            latest_message_id,
                            last_post_at,
                        ) = self._page_candidates(response.text, channel_id)
                        candidates.extend(
                            row
                            for row in latest
                            if last_message_id is None
                            or (
                                row.message_id is not None
                                and row.message_id > last_message_id
                            )
                        )
                        reached_cursor = (
                            last_message_id is not None
                            and oldest_message_id is not None
                            and oldest_message_id <= last_message_id
                        )
                        cursor = oldest_message_id
                        for _ in range(page_limit - 1):
                            if (
                                last_message_id is None
                                or reached_cursor
                                or not cursor
                            ):
                                break
                            response = await client.get(
                                f"/s/{channel_id}", params={"before": cursor}
                            )
                            response.raise_for_status()
                            (
                                rows,
                                next_cursor,
                                _,
                                page_post_at,
                            ) = self._page_candidates(response.text, channel_id)
                            candidates.extend(
                                row
                                for row in rows
                                if row.message_id is not None
                                and row.message_id > last_message_id
                            )
                            if page_post_at and (
                                last_post_at is None or page_post_at > last_post_at
                            ):
                                last_post_at = page_post_at
                            reached_cursor = (
                                next_cursor is not None
                                and next_cursor <= last_message_id
                            )
                            if not next_cursor or next_cursor >= cursor:
                                break
                            cursor = next_cursor
                latency_ms = round((time.monotonic() - started) * 1000)
                return candidates, ChannelProbe(
                    channel_id=channel_id,
                    ok=True,
                    latency_ms=latency_ms,
                    name=channel_name,
                    link_count=len({row.share_url for row in candidates}),
                    last_post_at=last_post_at,
                    last_message_id=latest_message_id,
                )
            except Exception as exc:
                return [], ChannelProbe(
                    channel_id=channel_id,
                    ok=False,
                    latency_ms=round((time.monotonic() - started) * 1000),
                    error=str(exc) or type(exc).__name__,
                )

        batches = await asyncio.gather(
            *(crawl(channel) for channel in self.channels)
        )
        return PrefetchBatch(
            candidates=[candidate for candidates, _ in batches for candidate in candidates],
            probes=[probe for _, probe in batches],
        )


@dataclass
class SupplementResult:
    searched: int = 0
    matched: int = 0
    not_found: int = 0
    skipped: int = 0
    local_matches: int = 0
    remote_searches: int = 0
    indexed: int = 0
    invalidated: int = 0
    media_item_ids: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


@dataclass
class TargetSearchOutcome:
    target: CatalogTarget
    deferred: bool = False
    verified: tuple[SearchCandidate, list[dict]] | None = None
    discovered: list[SearchCandidate] = field(default_factory=list)
    invalid_urls: set[str] = field(default_factory=set)
    used_local_index: bool = False
    remote_searched: bool = False
    tmdb_details: dict | None = None
    expected_episodes: int = 0
    error: Exception | None = None


def _candidate_quality_rank(
    adapter: DirectQuarkAdapter,
    videos: list[dict],
    *,
    context: str = "",
) -> tuple[int, int, int, int, int]:
    """Rank verified files by technical quality, then by size.

    Semantic matching is evaluated separately and always remains the primary
    safety gate.  This rank is only used after a candidate has been confirmed
    as the requested title, so a large companion video cannot win by size
    alone. Resolution, disc/REMUX source, HDR and lossless audio take precedence
    over file size.
    """
    return max(
        (
            adapter.video_quality_score(
                {**video, "candidate_context": context} if context else video
            )
            for video in videos
        ),
        default=(0, 0, 0, 0, 0),
    )


_HOT_FAST_RETRY_SOURCES = {
    "douban_hot",
    "douban_variety",
    "tmdb_trending",
    "anilist_seasonal",
}


def _is_hot_fast_retry_target(target: CatalogTarget | None) -> bool:
    if target is None:
        return False
    if target.source in _HOT_FAST_RETRY_SOURCES:
        return True
    try:
        ranks = json.loads(target.collection_ranks or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(ranks, dict) and bool(
        set(ranks) & _HOT_FAST_RETRY_SOURCES
    )


def _retry_at(attempts: int, *, target: CatalogTarget | None = None) -> datetime:
    if _is_hot_fast_retry_target(target):
        # Trending/airing shows get daily re-uploads; cap backoff at 24h (6h -> 12h -> 24h).
        hours = min(24, 6 * (2 ** min(max(attempts - 1, 0), 2)))
        return datetime.now(timezone.utc) + timedelta(hours=hours)
    days = min(30, 2 ** min(max(attempts - 1, 0), 5))
    return datetime.now(timezone.utc) + timedelta(days=days)


_VARIETY_GENRE_IDS = {10764, 10767}
_VARIETY_GENRE_NAMES = {"真人秀", "脱口秀", "reality", "talk"}


def _is_variety_target(
    target: CatalogTarget,
    details: dict | None = None,
) -> bool:
    if target.media_type != MediaType.tv:
        return False
    if target.source == "douban_variety":
        return True
    try:
        ranks = json.loads(target.collection_ranks or "{}")
    except (TypeError, ValueError):
        ranks = {}
    if isinstance(ranks, dict) and "douban_variety" in ranks:
        return True
    if details:
        for genre in details.get("genres") or []:
            if isinstance(genre, dict):
                gid = genre.get("id")
                gname = str(genre.get("name") or "").strip().lower()
                if gid in _VARIETY_GENRE_IDS or gname in _VARIETY_GENRE_NAMES:
                    return True
            elif str(genre).strip().lower() in _VARIETY_GENRE_NAMES:
                return True
    return False


def _set_item_content_kind(item: MediaItem, kind: str) -> None:
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    if metadata.get("content_kind") == kind:
        return
    metadata["content_kind"] = kind
    item.extra_meta = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))


async def _search_and_verify_target(
    target: CatalogTarget,
    search_client: IndependentSearchClient,
    quark: DirectQuarkAdapter,
    tmdb: TMDBClient,
    target_semaphore: asyncio.Semaphore,
    candidate_semaphore: asyncio.Semaphore,
    candidates_per_target: int,
    local_candidates: list[SearchCandidate],
    rejected_share_urls: set[str] | None = None,
) -> TargetSearchOutcome:
    async with target_semaphore:
        try:
            if not tmdb.configured:
                return TargetSearchOutcome(target=target, deferred=True)
            request_type = tmdb_media_type(target.media_type)
            details = await tmdb.details(request_type, target.tmdb_id)
            if target.media_type == MediaType.movie and not tmdb._movie_is_available(
                str(details.get("release_date") or ""), today=date.today()
            ):
                return TargetSearchOutcome(
                    target=target, deferred=True, tmdb_details=details
                )
            is_variety = _is_variety_target(target, details)
            series_status = str(details.get("status") or "").strip().lower()
            is_ongoing_series = (
                target.media_type in {MediaType.tv, MediaType.anime}
                and not is_variety
                and series_status not in {"ended", "canceled"}
            )
            expected_episodes = (
                aired_episode_count(details)
                if (
                    target.media_type in {MediaType.tv, MediaType.anime}
                    and not is_variety
                )
                else 0
            )
            aliases = _target_aliases(target, details)
            episode_limits = (
                aired_episode_limits(details)
                if (
                    target.media_type in {MediaType.tv, MediaType.anime}
                    and not is_variety
                )
                else {}
            )
            season_total_limits = {
                int(season.get("season_number") or 0): int(season.get("episode_count") or 0)
                for season in (details.get("seasons") or [])
                if int(season.get("season_number") or 0) > 0
                and int(season.get("episode_count") or 0) > 0
            }
            invalid_urls: set[str] = set()
            verification_errors: list[str] = []

            async def inspect(candidate: SearchCandidate):
                async with candidate_semaphore:
                    try:
                        if candidate.share_url in (rejected_share_urls or set()):
                            return None
                        if not _candidate_matches_aliases(candidate, aliases):
                            return None
                        if candidate_has_excluded_content(candidate.title, allowed_aliases=aliases):
                            return None
                        videos = await quark.list_share_video_files(
                            Source(share_url=candidate.share_url)
                        )
                        if not videos:
                            return None
                        if target.media_type == MediaType.movie:
                            valid_videos = select_movie_videos(
                                details,
                                fallback_title=target.title,
                                fallback_year=target.year,
                                candidate_context=candidate.title,
                                videos=videos,
                            )
                            if not valid_videos:
                                return None
                            best_score = max(
                                match_movie_video(
                                    details,
                                    fallback_title=target.title,
                                    fallback_year=target.year,
                                    candidate_context=candidate.title,
                                    video=video,
                                ).score
                                for video in valid_videos
                            )
                            return (
                                candidate,
                                valid_videos,
                                1,
                                False,
                                best_score,
                                _candidate_quality_rank(
                                    quark, valid_videos, context=candidate.title
                                ),
                            )
                        candidate_videos = videos
                        if is_variety:
                            main_videos = [
                                video
                                for video in videos
                                if not is_variety_bonus_video(
                                    str(video.get("relative_path") or video.get("file_name") or "")
                                )
                            ]
                            if main_videos:
                                candidate_videos = main_videos
                        split_half_seasons = detect_variety_split_seasons(
                            candidate_videos, is_variety=is_variety
                        )
                        valid_videos: list[dict] = []
                        episodes: set[tuple[int, int]] = set()
                        has_out_of_range_episode = False
                        for index, video in enumerate(candidate_videos, start=1):
                            if contains_excluded_marker(
                                video.get("file_name"),
                                video.get("relative_path"),
                            ) or is_companion_video_path(
                                video.get("file_name"),
                                video.get("relative_path"),
                            ):
                                continue
                            season, episode = episode_numbers(
                                video["relative_path"],
                                index,
                                split_half_seasons=split_half_seasons,
                            )
                            if not series_video_matches(
                                details, fallback_title=target.title, fallback_year=target.year,
                                candidate_context=candidate.title, video=video, season=season,
                            ):
                                continue
                            if season == 0:
                                continue
                            limit = episode_limits.get(season)
                            if limit:
                                # Ongoing series often have SVIP early-access episodes ahead of TMDB's
                                # broadcast schedule; allow up to +6 episodes capped by the season total.
                                effective_limit = limit
                                if is_ongoing_series:
                                    season_cap = season_total_limits.get(season) or (limit + 6)
                                    effective_limit = max(limit, min(season_cap, limit + 6))
                                if 1 <= episode <= effective_limit:
                                    valid_videos.append(video)
                                    episodes.add((season, episode))
                                else:
                                    has_out_of_range_episode = True
                            elif episode_limits:
                                has_out_of_range_episode = True
                            else:
                                valid_videos.append(video)
                                episodes.add((season, episode))
                        if not valid_videos:
                            return None
                        return (
                            candidate,
                            valid_videos,
                            len(episodes),
                            has_out_of_range_episode,
                            0,
                            _candidate_quality_rank(
                                quark,
                                valid_videos,
                                context=candidate.title if is_variety else "",
                            ),
                        )
                    except Exception as exc:
                        if is_permanent_source_error(exc):
                            invalid_urls.add(candidate.share_url)
                        else:
                            verification_errors.append(str(exc).strip() or type(exc).__name__)
                        return None

            async def verify(candidates: list[SearchCandidate]):
                from adapters.quark.share_guard import is_share_circuit_open

                ordered = sorted(
                    candidates,
                    key=lambda row: video_quality_rank({"file_name": row.title}),
                    reverse=True,
                )
                batch_size = max(1, candidates_per_target)
                max_inspect = batch_size * 3
                complete: list[tuple] = []
                for offset in range(0, min(len(ordered), max_inspect), batch_size):
                    if is_share_circuit_open():
                        verification_errors.append("夸克分享接口触发风控限流(403/429)，已熔断冷却")
                        break
                    chunk = ordered[offset : offset + batch_size]
                    tasks = [asyncio.create_task(inspect(row)) for row in chunk]
                    try:
                        inspected = [
                            row
                            for row in await asyncio.gather(*tasks)
                            if row is not None
                        ]
                    finally:
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                    batch_complete = [
                        row
                        for row in inspected
                        if (
                            not expected_episodes
                            or (
                                (
                                    row[2] >= expected_episodes
                                    if is_ongoing_series
                                    else row[2] == expected_episodes
                                )
                                and not row[3]
                            )
                        )
                    ]
                    if not batch_complete and is_ongoing_series and expected_episodes > 0:
                        min_acceptable = max(
                            1,
                            min(
                                expected_episodes - 4,
                                int(expected_episodes * 0.7),
                            ),
                        )
                        batch_complete = [
                            row
                            for row in inspected
                            if not row[3] and row[2] >= min_acceptable
                        ]
                    complete.extend(batch_complete)
                    if not is_variety and any(
                        (not is_ongoing_series or row[2] >= expected_episodes)
                        and all(
                            is_uhd_original(
                                {**video, "candidate_context": row[0].title}
                                if target.media_type == MediaType.movie
                                else video
                            )
                            for video in row[1]
                        )
                        for row in batch_complete
                    ):
                        break
                if not complete:
                    return None
                # Identity/coverage are gates; quality orders accepted releases.
                if is_variety or is_ongoing_series:
                    complete.sort(key=lambda row: (row[2], row[5], row[4]), reverse=True)
                else:
                    complete.sort(key=lambda row: (row[5], row[4]), reverse=True)
                candidate, videos, _, _, _, _ = complete[0]
                return candidate, videos

            def _verified_is_uhd_original(
                pair: tuple[SearchCandidate, list[dict]] | None,
            ) -> bool:
                if not pair:
                    return False
                cand, vids = pair
                return all(
                    is_uhd_original(
                        {**video, "candidate_context": cand.title}
                        if target.media_type == MediaType.movie
                        else video
                    )
                    for video in vids
                )

            local_candidates = [
                candidate
                for candidate in local_candidates
                if _candidate_matches_aliases(candidate, aliases)
            ]
            local_verified = await verify(local_candidates) if local_candidates else None
            if not is_variety and _verified_is_uhd_original(local_verified):
                return TargetSearchOutcome(
                    target=target,
                    verified=local_verified,
                    invalid_urls=invalid_urls.difference(
                        {local_verified[0].share_url}
                    ),
                    used_local_index=True,
                    tmdb_details=details,
                    expected_episodes=expected_episodes,
                )

            from adapters.quark.share_guard import QuarkShareThrottled, is_share_circuit_open

            if is_share_circuit_open():
                return TargetSearchOutcome(
                    target=target,
                    verified=local_verified,
                    invalid_urls=invalid_urls,
                    error=(
                        None
                        if local_verified
                        else QuarkShareThrottled("夸克分享接口触发风控限流(403/429)，已熔断冷却")
                    ),
                    remote_searched=False,
                    used_local_index=bool(local_verified),
                    tmdb_details=details,
                    expected_episodes=expected_episodes,
                )

            # Search higher quality before falling back to a local encode/1080p.
            remote_candidates: list[SearchCandidate] = []
            remote_verified_choices: list[tuple[SearchCandidate, list[dict]]] = []
            remote_error: Exception | None = None
            try:
                first_remote = await search_client.search_remote(target.title, None)
            except Exception as exc:  # noqa: BLE001
                remote_error = exc
                first_remote = []
            first_remote = [
                candidate
                for candidate in first_remote
                if _candidate_matches_aliases(candidate, aliases)
            ]
            remote_candidates.extend(first_remote)
            first_verified = await verify(first_remote) if first_remote else None
            if first_verified:
                remote_verified_choices.append(first_verified)
            if not _verified_is_uhd_original(first_verified):
                original_name = details.get("original_title") or details.get("original_name")
                if original_name and _key(str(original_name)) != _key(target.title):
                    try:
                        extra_remote = await search_client.search_remote(str(original_name), None)
                    except Exception as exc:  # noqa: BLE001
                        if remote_error is None:
                            remote_error = exc
                        extra_remote = []
                    extra_remote = [
                        candidate
                        for candidate in extra_remote
                        if _candidate_matches_aliases(candidate, aliases)
                    ]
                    seen_urls = {row.share_url for row in remote_candidates}
                    new_extra = [row for row in extra_remote if row.share_url not in seen_urls]
                    remote_candidates.extend(new_extra)
                    if new_extra:
                        second_verified = await verify(new_extra)
                        if second_verified:
                            remote_verified_choices.append(second_verified)
            choices = [row for row in (local_verified, *remote_verified_choices) if row]
            verified = (
                max(
                    choices,
                    key=lambda row: (
                        (
                            len(row[1]),
                            _candidate_quality_rank(quark, row[1]),
                        )
                        if is_variety
                        else _candidate_quality_rank(
                            quark,
                            row[1],
                            context=row[0].title if target.media_type == MediaType.movie else "",
                        )
                    ),
                )
                if choices
                else None
            )
            if verified:
                invalid_urls.difference_update({verified[0].share_url})
            final_error = None
            if not verified:
                if verification_errors:
                    final_error = RuntimeError("资源验证暂时失败：" + "; ".join(verification_errors[:3]))
                elif remote_error is not None:
                    final_error = remote_error
            return TargetSearchOutcome(
                target=target,
                verified=verified,
                discovered=remote_candidates,
                invalid_urls=invalid_urls,
                error=final_error,
                remote_searched=True,
                used_local_index=bool(verified and verified is local_verified),
                tmdb_details=details,
                expected_episodes=expected_episodes,
            )
        except Exception as exc:
            return TargetSearchOutcome(target=target, error=exc)


async def prefetch_search_index(
    session: AsyncSession,
    settings: Settings,
    search_client: IndependentSearchClient,
    *,
    outcome: dict | None = None,
) -> tuple[int, int]:
    """Store newly published links and atomically advance channel cursors."""
    await invalidate_excluded_index_entries(session)
    config = await get_search_source_config(session)
    rows = (
        await session.execute(
            select(
                SearchSourceChannel.channel_id,
                SearchSourceChannel.last_message_id,
            )
            .where(
                SearchSourceChannel.provider == config.provider,
                SearchSourceChannel.enabled.is_(True),
            )
        )
    ).all()
    cursors = {str(channel): message_id for channel, message_id in rows}
    # No database transaction should remain open while remote channels respond.
    await session.commit()
    batch = await search_client.prefetch(
        cursors,
        pages_per_channel=3,
        concurrency=max(1, settings.search_index_prefetch_concurrency),
    )
    if outcome is not None:
        outcome.update(
            failed=sum(not probe.ok for probe in batch.probes),
            succeeded_channels=sum(probe.ok for probe in batch.probes),
        )
    await record_channel_probes(session, config.provider, batch.probes)
    inserted = await store_candidates(session, batch.candidates)
    return len({candidate.share_url for candidate in batch.candidates}), inserted


def _is_transient_rate_limit_error(error: object) -> bool:
    from adapters.quark.share_guard import QuarkShareThrottled

    if isinstance(error, QuarkShareThrottled):
        return True
    if isinstance(error, httpx.HTTPStatusError) and error.response is not None:
        if error.response.status_code in {403, 429}:
            return True
    text = str(error or "").lower()
    if not text:
        return False
    return any(
        token in text
        for token in (
            "风控限流",
            "熔断冷却",
            "too many requests",
            "rate limit",
            "client error '403",
            "client error '429",
            "status 403",
            "http 403",
            "403 forbidden",
            "403/429",
            "status 429",
            "http 429",
        )
    )


async def _target_failure(session: AsyncSession, target: CatalogTarget, error: object, now: datetime) -> None:
    if _is_transient_rate_limit_error(error):
        # Upstream rate-limiting / 403 circuit breaker is an environment condition,
        # not proof that the target has failed permanently. Defer retry without
        # burning MAX_RESOURCE_FAILURES or marking the target skipped.
        target.status = CatalogTargetStatus.pending
        target.next_search_at = now + timedelta(hours=2)
        return
    key = f"catalog_failure:{target.id}"
    previous = await session.scalar(select(Incident).where(Incident.dedup_key == key))
    failures = (
        json.loads(previous.context or "{}").get("failures", 0)
        if previous and previous.status != "resolved"
        else 0
    ) + 1
    stopped = failures >= MAX_RESOURCE_FAILURES
    target.status = CatalogTargetStatus.skipped if stopped else CatalogTargetStatus.pending
    target.next_search_at = None if stopped else now + resource_retry_delay(failures)
    await record_incident(
        session,
        kind="catalog_failure",
        dedup_key=key,
        title=f"自动补源{'已停止' if stopped else '等待重试'}：{target.title}",
        message=(
            "连续失败达到上限，已停止自动搜索；已有资源保留，可手动重新搜索。"
            if stopped
            else "上游验证暂不可用，已降低重试频率。"
        )
        + str(error)[:1000],
        fingerprint=f"{target.id}:{failures}:{stopped}",
        context={
            "target_id": target.id,
            "failures": failures,
            "status": "stopped" if stopped else "retry",
            "max_failures": MAX_RESOURCE_FAILURES,
        },
        action_path="/watchlist",
    )


async def supplement_catalog(
    session: AsyncSession,
    settings: Settings,
    search_client: IndependentSearchClient,
    quark: DirectQuarkAdapter,
    tmdb: TMDBClient,
    *,
    limit: int,
    progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    include_catalog: bool = True,
    target_ids: set[str] | None = None,
) -> SupplementResult:
    result = SupplementResult()
    failures = FailureRegistry(settings)
    now = datetime.now(timezone.utc)
    eligible = (
        CatalogTarget.status.in_([
            CatalogTargetStatus.pending,
            CatalogTargetStatus.not_found,
        ]),
        or_(CatalogTarget.next_search_at.is_(None), CatalogTarget.next_search_at <= now),
        ~select(WatchlistEntry.id).where(
            WatchlistEntry.target_id == CatalogTarget.id,
            WatchlistEntry.paused.is_(True),
        ).exists(),
        ~select(PlaybackRepairJob.id).join(MediaFile, MediaFile.id == PlaybackRepairJob.media_file_id).where(
            MediaFile.media_item_id == CatalogTarget.matched_media_item_id,
            PlaybackRepairJob.status != "success",
        ).exists(),
    )
    if target_ids is not None:
        eligible += (CatalogTarget.id.in_(target_ids),)
    elif not include_catalog:
        eligible += (or_(CatalogTarget.source == "repair", CatalogTarget.matched_media_item_id.is_not(None), select(WatchlistEntry.id).where(
            WatchlistEntry.target_id == CatalogTarget.id,
            WatchlistEntry.paused.is_(False),
        ).exists()),)

    async def load_targets(media_type: MediaType, count: int) -> list[CatalogTarget]:
        query = (
            select(CatalogTarget)
            .where(
                *eligible,
                CatalogTarget.media_type == media_type,
                ~CatalogTarget.title.ilike("%短剧%"),
                ~CatalogTarget.title.ilike("%short%drama%"),
            )
            .order_by(
                case((select(WatchlistEntry.id).where(
                    WatchlistEntry.target_id == CatalogTarget.id,
                    WatchlistEntry.paused.is_(False),
                ).exists(), 0), else_=1),
                case(
                    (CatalogTarget.source == "anilist_seasonal", 0),
                    (CatalogTarget.source.in_(["douban_hot", "douban_variety", "tmdb_trending"]), 1),
                    (CatalogTarget.source.in_([
                        "anilist_classic_global", "anilist_classic_cn"
                    ]), 2),
                    (CatalogTarget.source == "douban_top250", 3),
                    else_=2,
                ),
                CatalogTarget.source_rank.asc().nullslast(),
                case(
                    (CatalogTarget.matched_media_item_id.is_not(None), 0),
                    else_=1,
                ),
                CatalogTarget.year.desc().nullslast(),
                CatalogTarget.created_at,
            )
            .limit(max(1, count))
        )
        return list((await session.execute(query)).scalars().all())

    if target_ids is not None:
        direct_query = (
            select(CatalogTarget)
            .where(*eligible)
            .order_by(
                CatalogTarget.source_rank.asc().nullslast(),
                CatalogTarget.year.desc().nullslast(),
                CatalogTarget.created_at,
            )
            .limit(max(1, limit))
        )
        targets = list((await session.execute(direct_query)).scalars().all())
    else:
        variety_filter = or_(
            CatalogTarget.source == "douban_variety",
            CatalogTarget.collection_ranks.contains('"douban_variety":'),
        )
        variety_ready = int(
            (
                await session.execute(
                    select(func.count()).select_from(CatalogTarget).where(
                        *eligible,
                        CatalogTarget.media_type == MediaType.tv,
                        variety_filter,
                    )
                )
            ).scalar()
            or 0
        )
        variety_count = min(variety_ready, max(1, limit // 5))
        anime_ready = int(
            (
                await session.execute(
                    select(func.count()).select_from(CatalogTarget).where(
                        *eligible,
                        CatalogTarget.media_type == MediaType.anime,
                    )
                )
            ).scalar()
            or 0
        )
        anime_count = min(anime_ready, max(1, limit // 4))
        doc_ready = int(
            (
                await session.execute(
                    select(func.count()).select_from(CatalogTarget).where(
                        *eligible,
                        CatalogTarget.media_type == MediaType.documentary,
                    )
                )
            ).scalar()
            or 0
        )
        doc_count = min(doc_ready, max(1, limit // 8))
        remaining = max(1, limit - anime_count - doc_count - variety_count)
        movie_count = max(1, remaining // 2)
        tv_count = max(1, remaining - movie_count)
        variety_targets: list[CatalogTarget] = []
        if variety_count:
            variety_query = (
                select(CatalogTarget)
                .where(
                    *eligible,
                    CatalogTarget.media_type == MediaType.tv,
                    variety_filter,
                )
                .order_by(
                    CatalogTarget.source_rank.asc().nullslast(),
                    CatalogTarget.year.desc().nullslast(),
                    CatalogTarget.created_at,
                )
                .limit(variety_count)
            )
            variety_targets = list((await session.execute(variety_query)).scalars().all())
        seen_target_ids = {row.id for row in variety_targets}
        raw_targets = (
            (await load_targets(MediaType.movie, movie_count))
            + variety_targets
            + [row for row in (await load_targets(MediaType.tv, tv_count)) if row.id not in seen_target_ids]
            + (await load_targets(MediaType.anime, anime_count) if anime_count else [])
            + (await load_targets(MediaType.documentary, doc_count) if doc_count else [])
        )
        targets = []
        dedup_ids: set[str] = set()
        for row in raw_targets:
            if row.id not in dedup_ids:
                dedup_ids.add(row.id)
                targets.append(row)
    target_semaphore = asyncio.Semaphore(
        max(1, settings.catalog_supplement_target_concurrency)
    )
    candidate_semaphore = asyncio.Semaphore(
        max(1, settings.quark_share_candidate_concurrency)
    )
    local_candidates = {
        target.id: await search_local_candidates(
            session,
            target.title,
            target.year,
            limit=max(
                settings.search_index_local_candidate_limit,
                settings.quark_candidates_per_target,
            ),
        )
        for target in targets
    }

    rejections: dict[tuple[MediaType, str], set[str]] = {}
    for media_type, tmdb_id, share_url in (await session.execute(
        select(ResourceRejection.media_type, ResourceRejection.tmdb_id, ResourceRejection.share_url)
        .where(ResourceRejection.tmdb_id.in_([target.tmdb_id for target in targets]))
    )).all():
        rejections.setdefault((media_type, tmdb_id), set()).add(share_url)
        if media_type in {MediaType.tv, MediaType.anime}:
            sibling = MediaType.anime if media_type == MediaType.tv else MediaType.tv
            rejections.setdefault((sibling, tmdb_id), set()).add(share_url)

    # Release the read transaction before running minutes of external searches.
    await session.commit()

    search_tasks = [
        asyncio.create_task(
            _search_and_verify_target(
                target,
                search_client,
                quark,
                tmdb,
                target_semaphore,
                candidate_semaphore,
                settings.quark_candidates_per_target,
                local_candidates[target.id],
                rejections.get((target.media_type, target.tmdb_id), set()),
            )
        )
        for target in targets
    ]
    while search_tasks and not all(task.done() for task in search_tasks):
        await asyncio.wait(search_tasks, timeout=2)
        if progress_callback:
            await progress_callback(sum(task.done() for task in search_tasks), len(search_tasks))
    outcomes = await asyncio.gather(
        *search_tasks
    )

    # AsyncSession is deliberately mutated serially after all network work.
    from internal.catalog.coordination import catalog_write

    async with catalog_write():
        discovered_candidates = [
            candidate
            for outcome in outcomes
            for candidate in outcome.discovered
        ]
        invalid_urls = {
            share_url
            for outcome in outcomes
            for share_url in outcome.invalid_urls
        }
        result.indexed += await store_candidates(session, discovered_candidates)
        result.invalidated += await mark_index_invalid(session, invalid_urls)
        for outcome in outcomes:
            target = outcome.target
            if outcome.remote_searched:
                result.remote_searches += 1
            if outcome.deferred:
                target.status = CatalogTargetStatus.pending
                target.next_search_at = now + timedelta(days=7)
                result.skipped += 1
                continue
            result.searched += 1
            if outcome.error:
                # Infrastructure/rate-limit failures are not evidence that a title
                # has no resource. Transient 403/429 rate-limits simply defer retry;
                # repeated non-rate-limit failures back off and stop after the cap.
                err_text = str(outcome.error).strip() or type(outcome.error).__name__
                is_rate_limit = _is_transient_rate_limit_error(outcome.error) or _is_transient_rate_limit_error(err_text)
                if not is_rate_limit:
                    target.search_attempts += 1
                target.last_searched_at = now
                await _target_failure(session, target, outcome.error if is_rate_limit else err_text, datetime.now(timezone.utc))
                result.errors.append(f"{target.title}: {err_text}")
                if not is_rate_limit:
                    failures.record(
                        "resource",
                        f"catalog_target:{target.id}",
                        f"{target.title} ({target.year})" if target.year else target.title,
                        err_text,
                        detail={"target_id": target.id, "tmdb_id": target.tmdb_id},
                    )
                continue
            target.search_attempts += 1
            target.last_searched_at = now
            if not outcome.verified:
                await resolve_incident(session, f"catalog_failure:{target.id}")
                target.status = CatalogTargetStatus.not_found
                target.next_search_at = _retry_at(target.search_attempts, target=target)
                result.not_found += 1
                if target.matched_media_item_id:
                    result.media_item_ids.add(target.matched_media_item_id)
                failures.record(
                    "resource",
                    f"catalog_target:{target.id}",
                    f"{target.title} ({target.year})" if target.year else target.title,
                    "未找到可验证的夸克视频资源",
                    detail={
                        "target_id": target.id,
                        "tmdb_id": target.tmdb_id,
                        "search_attempts": target.search_attempts,
                    },
                )
                continue

            try:
                async with session.begin_nested():
                    candidate, videos = outcome.verified
                    await mark_index_verified(session, candidate.share_url)
                    item = (
                        await session.execute(
                            select(MediaItem).where(
                                MediaItem.media_type == target.media_type,
                                MediaItem.tmdb_id == target.tmdb_id,
                            )
                        )
                    ).scalar_one_or_none()
                    item_created = item is None
                    if item_created:
                        item_id = _stable_id("qmi", f"{target.media_type.value}:{target.tmdb_id}")
                        initial_meta = {"source": "targeted_search_quark"}
                        if target.media_type == MediaType.anime:
                            try:
                                ranks = json.loads(target.collection_ranks or "{}")
                            except (TypeError, ValueError):
                                ranks = {}
                            initial_meta.update(
                                {
                                    "anime_directory_v1": True,
                                    "anime_collection": (
                                        "新番" if "anilist_seasonal" in ranks else "经典"
                                    ),
                                }
                            )
                        item = MediaItem(
                            id=item_id,
                            media_type=target.media_type,
                            title=target.title,
                            year=target.year,
                            tmdb_id=target.tmdb_id,
                            status=ItemStatus.active,
                            extra_meta=json.dumps(
                                initial_meta, ensure_ascii=False, separators=(",", ":")
                            ),
                        )
                        session.add(item)
                        await session.flush()
                    if outcome.tmdb_details:
                        # Persist original/alternative titles and season dates BEFORE
                        # materialize_verified_share re-validates episode identity.
                        apply_tmdb_details(item, outcome.tmdb_details)
                        await session.flush()
                    if _is_variety_target(target, outcome.tmdb_details):
                        _set_item_content_kind(item, "variety")
                        await session.flush()
                    existing_candidate_source = (
                        await session.execute(
                            select(MediaSource)
                            .join(MediaFile, MediaFile.id == MediaSource.media_file_id)
                            .where(
                                MediaFile.media_item_id == item.id,
                                MediaSource.share_url == candidate.share_url,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if existing_candidate_source:
                        placeholder = await session.get(
                            MediaFile, existing_candidate_source.media_file_id
                        )
                        assert placeholder is not None
                        await materialize_verified_share(
                            session,
                            quark,
                            item,
                            placeholder,
                            existing_candidate_source,
                            videos,
                        )
                    else:
                        source_key = f"{item.id}:{candidate.share_url}"
                        placeholder_id = _stable_id("qmf", source_key)
                        if await session.get(MediaFile, placeholder_id) is not None:
                            # Single-episode replacement preserves published file IDs.
                            # A removed source must not make that ID reusable.
                            placeholder_id = None
                        source_id = _stable_id("qms", source_key)
                        if await session.get(MediaSource, source_id) is not None:
                            source_id = None
                        placeholder = MediaFile(
                            id=placeholder_id,
                            media_item_id=item.id,
                            filename=videos[0]["file_name"],
                            file_size=videos[0].get("size"),
                            status=ItemStatus.active,
                        )
                        session.add(placeholder)
                        await session.flush()
                        media_source = MediaSource(
                            id=source_id,
                            media_file_id=placeholder.id,
                            provider="quark",
                            share_url=candidate.share_url,
                            priority=10,
                            status=SourceStatus.available,
                        )
                        session.add(media_source)
                        await session.flush()
                        await materialize_verified_share(
                            session,
                            quark,
                            item,
                            placeholder,
                            media_source,
                            videos,
                        )
                    usable_source = await session.scalar(
                        select(MediaSource.id).join(MediaFile).where(
                            MediaFile.media_item_id == item.id,
                            MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                            MediaSource.share_url == candidate.share_url,
                            MediaSource.status == SourceStatus.available,
                            MediaSource.share_file_id.is_not(None),
                            MediaSource.share_file_id != "",
                        ).limit(1)
                    )
                    if usable_source is None:
                        raise ValueError("该分享的已有文件或来源已失效，需要人工确认后恢复")
                    if outcome.tmdb_details:
                        episode_errors = await hydrate_tmdb_metadata(
                            session, tmdb, item, details=outcome.tmdb_details
                        )
                        result.errors.extend(episode_errors)
                    try:
                        item_metadata = json.loads(item.extra_meta or "{}")
                    except (TypeError, ValueError):
                        item_metadata = {}
                    item_metadata["publishable"] = True
                    item.extra_meta = json.dumps(
                        item_metadata, ensure_ascii=False, separators=(",", ":")
                    )
                    target.status = CatalogTargetStatus.matched
                    target.matched_media_item_id = item.id
                    target.next_search_at = None
                if outcome.used_local_index:
                    result.local_matches += 1
                result.matched += 1
                result.media_item_ids.add(item.id)
                failures.resolve("resource", f"catalog_target:{target.id}")
                await resolve_incident(session, f"catalog_failure:{target.id}")
            except Exception as exc:
                # A failed flush rolls back only this target's savepoint. Refresh
                # expired ORM state before reporting it and continue the batch.
                await session.refresh(target)
                await _target_failure(session, target, exc, datetime.now(timezone.utc))
                result.errors.append(f"{target.title}: {exc}")
                failures.record(
                    "resource",
                    f"catalog_target:{target.id}",
                    f"{target.title} ({target.year})" if target.year else target.title,
                    str(exc),
                    detail={"target_id": target.id, "tmdb_id": target.tmdb_id},
                )
        await session.flush()
    return result
