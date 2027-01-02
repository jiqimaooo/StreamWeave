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
from internal.common.error_messages import humanize_error_message
from internal.discovery.tmdb import (
    TMDBClient,
    aired_episode_count,
    aired_episode_limits,
    apply_tmdb_details,
    business_today,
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
    candidate_is_non_video_noise,
    extract_years,
    is_collection_post,
    is_companion_video_path,
    match_movie_video,
    resource_text_contains_alias,
    select_movie_videos,
    series_video_matches,
    tmdb_title_aliases,
    normalize_resource_text,
)
from internal.discovery.search_sources import (
    active_providers,
    get_search_source_config,
    is_non_media_or_non_quark_channel,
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
        inline_split = re.split(
            r"(?:\||｜)\s*(?:描述|简介|剧情简介|内容简介|剧情介绍|内容介绍|资源描述|资源简介)\s*[:：]",
            line,
            maxsplit=1,
            flags=re.I,
        )
        if len(inline_split) > 1:
            head = inline_split[0].strip()
            if head:
                area.append(head)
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
        # Preserve hidden Quark share URLs embedded in anchor href attributes
        # so multi-link roundup slicing can locate each link's local heading.
        raw = re.sub(
            r'<a\b[^>]*href=["\'](https?://pan\.quark\.cn/s/[A-Za-z0-9]+)["\'][^>]*>(.*?)</a>',
            lambda m: m.group(2) if m.group(1) in m.group(2) else f"{m.group(2)} {m.group(1)}",
            raw,
            flags=re.I | re.S,
        )
        raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
        raw = re.sub(r"<[^>]+>", " ", raw)
        return re.sub(r"[ \t]+", " ", html.unescape(raw)).strip()

    @staticmethod
    def _context_for_url(text: str, url: str) -> str:
        """Keep single-resource headings intact while slicing roundup posts per link."""
        position = text.find(url)
        if position < 0:
            share_match = re.search(r"/s/([A-Za-z0-9]+)", url)
            if share_match:
                alt = re.search(
                    rf"https?://pan\.quark\.cn/s/{re.escape(share_match.group(1))}\b",
                    text,
                    re.I,
                )
                if alt:
                    position = alt.start()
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
        query_tokens = [tok for tok in re.split(r"\s+", str(title or "").strip()) if tok]
        found: list[SearchCandidate] = []
        page_candidates, _, _, _ = self._page_candidates(
            response.text, channel["channel_id"]
        )
        title_years = extract_years(title)
        for candidate in page_candidates:
            text = candidate.title
            if candidate_has_excluded_content(text, allowed_aliases=(title,)):
                continue
            if candidate_is_non_video_noise(text, allowed_aliases=(title,)):
                continue
            if len(target_key) <= 3:
                if not resource_text_contains_alias(text, title):
                    continue
            else:
                normalized_text = _key(text)
                if target_key not in normalized_text:
                    # Support multi-token quality queries such as "沙丘 4K" / "沙丘 蓝光",
                    # where the title and quality tag are separated by year or punctuation.
                    if len(query_tokens) <= 1 or not all(
                        resource_text_contains_alias(text, tok)
                        if len(_key(tok)) <= 3
                        else _key(tok) in normalized_text
                        for tok in query_tokens
                        if _key(tok)
                    ):
                        continue
            years = extract_years(text) - title_years
            if year and years and year not in years:
                if not (is_collection_post(text) and any(y >= year for y in years)):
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
        only_cursor_channels: bool = False,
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

        allowed = {cid.lower() for cid in last_message_by_channel} if only_cursor_channels else None
        target_channels = (
            [ch for ch in self.channels if str(ch.get("channel_id") or "").lower() in allowed]
            if allowed is not None
            else self.channels
        )
        batches = await asyncio.gather(
            *(crawl(channel) for channel in target_channels)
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


_SUPPLEMENT_CANDIDATE_TIMEOUT_SECONDS = 40.0
_SUPPLEMENT_SERIES_HINT_RE = re.compile(
    r"(?:剧版|美剧|英剧|日剧|韩剧|国剧|国产剧|台剧|港剧|泰剧|番剧|动漫|#剧集|"
    r"S\d{1,2}E\d{1,3}|S\d{1,2}(?!\d)|(?:更|更新|全)\s*\d+\s*(?:集|话|期)|第\s*\d+\s*(?:季|集)|首播)",
    re.I,
)
_SUPPLEMENT_BUNDLE_NOISE_RE = re.compile(
    r"(?:全\s*[2-9]\d*\s*部|1\s*[-~～至到]\s*[2-9]\d*\s*部|(?:两|三|四|五|六|七|八|九|十)部(?:合集|曲)|"
    r"系列(?:超全)?合集|电影(?:大)?合集|学习资料|跟.+学英语)",
    re.I,
)


def _supplement_candidate_priority_key(
    candidate: SearchCandidate,
    *,
    media_type: MediaType,
    year: int | None,
) -> tuple[int, int, tuple[int, int, int, int, int]]:
    title = str(candidate.title or "")
    years = extract_years(title)
    if year is not None and years:
        if year in years:
            year_score = 2
        elif any(abs(found - year) <= 1 for found in years):
            year_score = 1
        elif media_type == MediaType.movie and is_collection_post(title) and any(
            found >= year for found in years
        ):
            year_score = 0
        elif media_type != MediaType.movie and any(found >= year for found in years):
            year_score = 0
        else:
            year_score = -2
    else:
        year_score = 0
    has_series_hint = bool(_SUPPLEMENT_SERIES_HINT_RE.search(title))
    has_bundle_noise = bool(_SUPPLEMENT_BUNDLE_NOISE_RE.search(title))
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


def _share_dead_redis_key(share_url: str) -> str:
    share_id = urlsplit(share_url).path.rstrip("/").rsplit("/", 1)[-1] or share_url
    return f"quark:share:dead:{share_id}"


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
                str(details.get("release_date") or ""), today=business_today()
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
            throttled_error: Exception | None = None
            inspected_attempts = 0
            transient_failed = 0

            dead_redis = None
            if isinstance(quark, DirectQuarkAdapter):
                try:
                    from internal.common.redis import get_redis_client

                    dead_redis = await get_redis_client()
                except Exception:  # noqa: BLE001 - optional cache
                    dead_redis = None

            async def _filter_dead_urls(urls: list[str]) -> set[str]:
                if dead_redis is None or not urls:
                    return set()
                try:
                    keys = [_share_dead_redis_key(u) for u in urls]
                    values = await dead_redis.mget(keys)
                    return {u for u, val in zip(urls, values) if val}
                except Exception:  # noqa: BLE001
                    return set()

            async def _mark_dead_share(share_url: str) -> None:
                if dead_redis is None:
                    return
                try:
                    await dead_redis.set(_share_dead_redis_key(share_url), "1", ex=7 * 24 * 3600)
                except Exception:  # noqa: BLE001
                    pass

            async def inspect(candidate: SearchCandidate):
                nonlocal throttled_error, inspected_attempts, transient_failed
                from adapters.quark.share_guard import QuarkShareThrottled, is_share_circuit_open

                if is_share_circuit_open():
                    throttled_error = QuarkShareThrottled("夸克分享接口触发风控限流(403/429)，已熔断冷却")
                    return None
                async with candidate_semaphore:
                    if is_share_circuit_open():
                        throttled_error = QuarkShareThrottled("夸克分享接口触发风控限流(403/429)，已熔断冷却")
                        return None
                    try:
                        if candidate.share_url in (rejected_share_urls or set()):
                            return None
                        if not _candidate_matches_aliases(candidate, aliases):
                            return None
                        if candidate_has_excluded_content(candidate.title, allowed_aliases=aliases):
                            return None
                        if candidate_is_non_video_noise(candidate.title, allowed_aliases=aliases):
                            return None
                        inspected_attempts += 1
                        async with asyncio.timeout(_SUPPLEMENT_CANDIDATE_TIMEOUT_SECONDS):
                            if isinstance(quark, DirectQuarkAdapter):
                                videos = await quark.list_share_video_files(
                                    Source(share_url=candidate.share_url),
                                    max_files=1000,
                                )
                            else:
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
                                allowed_aliases=aliases,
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
                            await _mark_dead_share(candidate.share_url)
                        elif isinstance(exc, QuarkShareThrottled):
                            throttled_error = exc
                            transient_failed += 1
                            verification_errors.append(str(exc).strip() or type(exc).__name__)
                        else:
                            transient_failed += 1
                            verification_errors.append(str(exc).strip() or type(exc).__name__)
                        return None

            async def verify(candidates: list[SearchCandidate]):
                from adapters.quark.share_guard import is_share_circuit_open

                filtered = [
                    row
                    for row in candidates
                    if row.share_url not in (rejected_share_urls or set())
                    and row.share_url not in invalid_urls
                    and not candidate_is_non_video_noise(row.title, allowed_aliases=aliases)
                ]
                dead_cached = await _filter_dead_urls([row.share_url for row in filtered])
                if dead_cached:
                    filtered = [row for row in filtered if row.share_url not in dead_cached]
                ordered = sorted(
                    filtered,
                    key=lambda row: _supplement_candidate_priority_key(
                        row, media_type=target.media_type, year=target.year
                    ),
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
                        if (is_variety or is_ongoing_series)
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
                if throttled_error is not None:
                    final_error = throttled_error
                elif verification_errors and (
                    inspected_attempts == 0 or transient_failed >= inspected_attempts
                ):
                    final_error = RuntimeError("资源验证暂时失败：" + "; ".join(verification_errors[:3]))
                elif remote_error is not None and not remote_candidates:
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
    buckets = active_providers(config.provider)
    rows = (
        await session.execute(
            select(
                SearchSourceChannel.channel_id,
                SearchSourceChannel.name,
                SearchSourceChannel.last_message_id,
                SearchSourceChannel.fetch_count,
                SearchSourceChannel.quark_links_found,
            )
            .where(
                SearchSourceChannel.provider.in_(buckets),
                SearchSourceChannel.enabled.is_(True),
            )
        )
    ).all()
    cursors: dict[str, int | None] = {}
    for channel, name, message_id, fetch_count, quark_links_found in rows:
        if is_non_media_or_non_quark_channel(
            str(channel),
            str(name or ""),
            fetch_count=int(fetch_count or 0),
            quark_links_found=int(quark_links_found or 0),
        ):
            continue
        channel_key = str(channel)
        if channel_key not in cursors:
            cursors[channel_key] = message_id
        elif message_id is not None and (
            cursors[channel_key] is None or message_id > cursors[channel_key]
        ):
            cursors[channel_key] = message_id
    # No database transaction should remain open while remote channels respond.
    await session.commit()
    batch = await search_client.prefetch(
        cursors,
        pages_per_channel=3,
        concurrency=max(1, settings.search_index_prefetch_concurrency),
        only_cursor_channels=True,
    )
    if outcome is not None:
        outcome.update(
            failed=sum(not probe.ok for probe in batch.probes),
            succeeded_channels=sum(probe.ok for probe in batch.probes),
        )
    await record_channel_probes(session, config.provider, batch.probes)
    inserted = await store_candidates(session, batch.candidates)
    return len({candidate.share_url for candidate in batch.candidates}), inserted


_CATALOG_FAILURE_COUNT_TTL_SECONDS = 7 * 24 * 3600
_LOCAL_CATALOG_FAILURE_COUNTS: dict[str, int] = {}


def reset_catalog_failure_counts() -> None:
    """Clear in-process catalog failure counters (primarily for tests)."""
    _LOCAL_CATALOG_FAILURE_COUNTS.clear()


def _catalog_failure_redis_key(target_id: str) -> str:
    return f"catalog:target:failures:{target_id}"


async def _next_catalog_failure_count(session: AsyncSession, target_id: str) -> int:
    """Increment and return consecutive non-transient failure count for a target."""
    key = f"catalog_failure:{target_id}"
    redis_client = None
    try:
        from internal.common.redis import get_redis_client

        redis_client = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis_client = None

    count: int | None = None
    if redis_client is not None:
        try:
            raw = await redis_client.get(_catalog_failure_redis_key(target_id))
            if raw is not None:
                count = int(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
        except Exception:  # noqa: BLE001
            redis_client = None

    if count is None and target_id in _LOCAL_CATALOG_FAILURE_COUNTS:
        count = _LOCAL_CATALOG_FAILURE_COUNTS[target_id]

    if count is None:
        previous = await session.scalar(select(Incident).where(Incident.dedup_key == key))
        if previous is not None and previous.status != "resolved":
            try:
                count = int(json.loads(previous.context or "{}").get("failures", 0) or 0)
            except (TypeError, ValueError):
                count = 0
        else:
            count = 0

    next_count = max(1, count + 1)
    _LOCAL_CATALOG_FAILURE_COUNTS[target_id] = next_count
    if redis_client is not None:
        try:
            await redis_client.set(
                _catalog_failure_redis_key(target_id),
                str(next_count),
                ex=_CATALOG_FAILURE_COUNT_TTL_SECONDS,
            )
        except Exception:  # noqa: BLE001
            pass
    return next_count


async def _clear_catalog_failure_count(target_id: str) -> None:
    _LOCAL_CATALOG_FAILURE_COUNTS.pop(target_id, None)
    try:
        from internal.common.redis import get_redis_client

        redis_client = await get_redis_client()
        if redis_client is not None:
            await redis_client.delete(_catalog_failure_redis_key(target_id))
    except Exception:  # noqa: BLE001
        pass


def _is_transient_rate_limit_error(error: object) -> bool:
    from adapters.quark.share_guard import QuarkSharePermanentError, QuarkShareThrottled

    if isinstance(error, QuarkSharePermanentError) or is_permanent_source_error(error):
        return False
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


def _is_transient_network_error(error: object) -> bool:
    """Detect transient upstream connectivity / proxy / timeout errors."""
    from adapters.quark.share_guard import QuarkSharePermanentError

    if isinstance(error, QuarkSharePermanentError) or is_permanent_source_error(error):
        return False
    if isinstance(error, (httpx.TransportError, TimeoutError, ConnectionError)):
        return True
    text = str(error or "").lower()
    if not text:
        return False
    return any(
        token in text
        for token in (
            "connecterror",
            "connecttimeout",
            "readtimeout",
            "writetimeout",
            "pooltimeout",
            "timeouterror",
            "remoteprotocolerror",
            "networkerror",
            "proxyerror",
            "readerror",
            "writeerror",
            "connection refused",
            "connection reset",
            "connectionrefused",
            "connectionreset",
            "broken pipe",
            "timed out",
            "name or service not known",
            "temporary failure in name resolution",
            "nodename nor servname",
            "public channel search incomplete",
            "网络连接被拒绝",
            "请求上游接口超时",
            "请求超时",
            "unexpected_eof_while_reading",
            "eof occurred in violation of protocol",
            "server disconnected without sending a response",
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
    if _is_transient_network_error(error):
        # Transient proxy / DNS / upstream TCP disconnect is an environment
        # outage rather than a per-title permanent failure. Defer retry cleanly
        # without burning MAX_RESOURCE_FAILURES or flooding incidents/notifications.
        target.status = CatalogTargetStatus.pending
        target.next_search_at = now + timedelta(minutes=30)
        return
    key = f"catalog_failure:{target.id}"
    failures = await _next_catalog_failure_count(session, target.id)
    stopped = failures >= MAX_RESOURCE_FAILURES
    target.status = CatalogTargetStatus.skipped if stopped else CatalogTargetStatus.pending
    target.next_search_at = None if stopped else now + resource_retry_delay(failures)
    if not stopped:
        # Mid-retry backoff is normal self-healing; only emit a catalog_failure
        # incident once consecutive failures exhaust MAX_RESOURCE_FAILURES.
        return
    await _clear_catalog_failure_count(target.id)
    await record_incident(
        session,
        kind="catalog_failure",
        dedup_key=key,
        title=f"自动补源已停止：{target.title}",
        message=(
            "连续失败达到上限，已停止自动搜索；已有资源保留，可手动重新搜索。"
            + humanize_error_message(error, fallback=str(error)[:1000], max_length=1000)
        ),
        fingerprint=f"{target.id}:stopped",
        context={
            "target_id": target.id,
            "failures": failures,
            "status": "stopped",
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
                    (
                        or_(
                            CatalogTarget.source.in_([
                                "douban_hot",
                                "douban_variety",
                                "tmdb_trending",
                                "douban_top250",
                            ]),
                            CatalogTarget.source.like("douban_chart:%"),
                            CatalogTarget.collection_ranks.contains('"douban_chart:'),
                            CatalogTarget.collection_ranks.contains('"douban_top250":'),
                        ),
                        1,
                    ),
                    (CatalogTarget.source.in_([
                        "anilist_classic_global", "anilist_classic_cn"
                    ]), 2),
                    else_=3,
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
            allow_later_years=target.media_type in {MediaType.tv, MediaType.anime},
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
                # Infrastructure/rate-limit/network failures are not evidence that a title
                # has no resource. Transient 403/429 rate-limits and network outages simply
                # defer retry; repeated non-transient failures back off and stop after the cap.
                err_text = str(outcome.error).strip() or type(outcome.error).__name__
                is_rate_limit = _is_transient_rate_limit_error(outcome.error) or _is_transient_rate_limit_error(err_text)
                is_network_err = (not is_rate_limit) and (
                    _is_transient_network_error(outcome.error) or _is_transient_network_error(err_text)
                )
                is_transient_env = is_rate_limit or is_network_err
                if not is_transient_env:
                    target.search_attempts += 1
                target.last_searched_at = now
                await _target_failure(
                    session,
                    target,
                    outcome.error if is_transient_env else err_text,
                    datetime.now(timezone.utc),
                )
                result.errors.append(f"{target.title}: {err_text}")
                if not is_transient_env:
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
                await _clear_catalog_failure_count(target.id)
                await resolve_incident(session, f"catalog_failure:{target.id}", reset_fingerprint=True)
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
                        result.errors.extend(f"{item.title}: {error}" for error in episode_errors)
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
                await _clear_catalog_failure_count(target.id)
                await resolve_incident(session, f"catalog_failure:{target.id}", reset_fingerprint=True)
            except Exception as exc:
                # A failed flush rolls back only this target's savepoint. Refresh
                # expired ORM state before reporting it and continue the batch.
                await session.refresh(target)
                is_transient_exc = _is_transient_rate_limit_error(exc) or _is_transient_network_error(exc)
                if not is_transient_exc:
                    target.search_attempts = int(target.search_attempts or 0) + 1
                target.last_searched_at = now
                await _target_failure(session, target, exc, datetime.now(timezone.utc))
                result.errors.append(f"{target.title}: {exc}")
                if not is_transient_exc:
                    failures.record(
                        "resource",
                        f"catalog_target:{target.id}",
                        f"{target.title} ({target.year})" if target.year else target.title,
                        str(exc),
                        detail={"target_id": target.id, "tmdb_id": target.tmdb_id},
                    )
        await session.flush()
    return result
