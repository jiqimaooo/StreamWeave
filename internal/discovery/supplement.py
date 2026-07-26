"""Search public channel pages and admit only verified Quark videos."""

from __future__ import annotations

import hashlib
import html
import json
import re
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.quark_expand import episode_numbers, materialize_verified_share
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SearchIndexEntry,
    SourceStatus,
)
from internal.discovery.tmdb import (
    TMDBClient,
    aired_episode_count,
    apply_tmdb_details,
)
from internal.failures.registry import FailureRegistry
from internal.discovery.search_index import (
    SearchCandidate,
    mark_index_invalid,
    mark_index_verified,
    search_local_candidates,
    store_candidates,
)
from internal.discovery.source_health import is_permanent_source_error


def _key(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.lower())


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}_{hashlib.sha1(value.encode()).hexdigest()[:24]}"


def _safe_quark_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.hostname != "pan.quark.cn":
        return None
    match = re.fullmatch(r"/s/([A-Za-z0-9]+)", parsed.path.rstrip("/"))
    if not match:
        return None
    return urlunsplit(("https", "pan.quark.cn", f"/s/{match.group(1)}", "", ""))


class IndependentSearchClient:
    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.transport = transport
        self.channels = self._load_channels()
        self._request_semaphore = asyncio.Semaphore(
            max(1, self.settings.search_channel_concurrency)
        )

    def _load_channels(self) -> list[dict[str, str]]:
        path = self.settings.search_channel_seed_path
        if not path.is_file():
            return []
        rows = json.loads(path.read_text(encoding="utf-8"))
        return [
            {"name": str(row.get("name") or ""), "channel_id": str(row["channel_id"])}
            for row in rows
            if re.fullmatch(r"[A-Za-z0-9_]+", str(row.get("channel_id") or ""))
        ]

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

    def _page_candidates(
        self, response_text: str, channel_id: str
    ) -> tuple[list[SearchCandidate], int | None]:
        found: list[SearchCandidate] = []
        message_ids: list[int] = []
        for block in re.split(r'class="tgme_widget_message_wrap', response_text)[1:]:
            text = self._text(block)
            post = re.search(r'data-post="[^"]+/(\d+)"', block)
            message_id = int(post.group(1)) if post else None
            if message_id:
                message_ids.append(message_id)
            for raw_url in re.findall(
                r"https?://pan\.quark\.cn/s/[A-Za-z0-9]+",
                html.unescape(block),
                re.I,
            ):
                url = _safe_quark_url(raw_url)
                if url:
                    found.append(
                        SearchCandidate(
                            text[:2000], url, channel_id, message_id
                        )
                    )
        return found, min(message_ids) if message_ids else None

    async def _search_channel(
        self,
        client: httpx.AsyncClient,
        channel: dict[str, str],
        title: str,
        year: int | None,
    ) -> tuple[bool, list[SearchCandidate]]:
        async with self._request_semaphore:
            try:
                response = await client.get(
                    f"/s/{channel['channel_id']}", params={"q": title}
                )
                response.raise_for_status()
            except Exception:
                return False, []
        target_key = _key(title)
        found: list[SearchCandidate] = []
        page_candidates, _ = self._page_candidates(response.text, channel["channel_id"])
        for candidate in page_candidates:
            text = candidate.title
            if target_key not in _key(text):
                continue
            years = {int(value) for value in re.findall(r"(?:19|20)\d{2}", text)}
            if year and years and year not in years:
                continue
            found.append(candidate)
        return True, found

    async def search_remote(self, title: str, year: int | None) -> list[SearchCandidate]:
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
        if successful < max(1, len(self.channels) // 2):
            raise RuntimeError(
                f"public channel search incomplete: {successful}/{len(self.channels)}"
            )
        candidates = [
            candidate
            for _, batch in channel_results
            for candidate in batch
        ]
        seen: set[str] = set()
        unique_candidates = []
        for candidate in candidates:
            if candidate.share_url in seen:
                continue
            seen.add(candidate.share_url)
            unique_candidates.append(candidate)
        candidates = unique_candidates
        def quality(candidate: SearchCandidate) -> tuple[int, int]:
            name = candidate.title.lower()
            resolution = 4 if ("2160" in name or "4k" in name) else 3 if "1080" in name else 0
            hdr = int(any(tag in name for tag in ("hdr", "dolby", "杜比", "dv")))
            return resolution, hdr

        return sorted(candidates, key=quality, reverse=True)

    async def prefetch(
        self,
        oldest_by_channel: dict[str, int | None],
        *,
        pages_per_channel: int,
        concurrency: int,
    ) -> list[SearchCandidate]:
        """Fetch recent pages plus older backfill pages without title queries."""
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def crawl(channel: dict[str, str]) -> list[SearchCandidate]:
            channel_id = channel["channel_id"]
            candidates: list[SearchCandidate] = []
            before = oldest_by_channel.get(channel_id)
            async with semaphore:
                async with httpx.AsyncClient(
                    base_url="https://t.me",
                    headers={"User-Agent": "Mozilla/5.0 (compatible; StreamWeave/1.0)"},
                    timeout=httpx.Timeout(20, connect=10),
                    follow_redirects=True,
                    transport=self.transport,
                ) as client:
                    # Always refresh the latest page, then continue historical backfill.
                    response = await client.get(f"/s/{channel_id}")
                    response.raise_for_status()
                    latest, latest_oldest = self._page_candidates(response.text, channel_id)
                    candidates.extend(latest)
                    cursor = before or latest_oldest
                    for _ in range(max(0, pages_per_channel - 1)):
                        if not cursor:
                            break
                        response = await client.get(
                            f"/s/{channel_id}", params={"before": cursor}
                        )
                        response.raise_for_status()
                        rows, next_cursor = self._page_candidates(response.text, channel_id)
                        candidates.extend(rows)
                        if not next_cursor or next_cursor >= cursor:
                            break
                        cursor = next_cursor
            return candidates

        batches = await asyncio.gather(
            *(crawl(channel) for channel in self.channels), return_exceptions=True
        )
        return [
            candidate
            for batch in batches
            if isinstance(batch, list)
            for candidate in batch
        ]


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


def _retry_at(attempts: int) -> datetime:
    days = min(30, 2 ** min(max(attempts - 1, 0), 5))
    return datetime.now(timezone.utc) + timedelta(days=days)


async def _search_and_verify_target(
    target: CatalogTarget,
    search_client: IndependentSearchClient,
    quark: DirectQuarkAdapter,
    tmdb: TMDBClient,
    target_semaphore: asyncio.Semaphore,
    candidate_semaphore: asyncio.Semaphore,
    candidates_per_target: int,
    local_candidates: list[SearchCandidate],
) -> TargetSearchOutcome:
    async with target_semaphore:
        try:
            if not tmdb.configured:
                return TargetSearchOutcome(target=target, deferred=True)
            details = await tmdb.details(target.media_type.value, target.tmdb_id)
            if target.media_type == MediaType.movie and not tmdb._movie_is_available(
                str(details.get("release_date") or ""), today=date.today()
            ):
                return TargetSearchOutcome(
                    target=target, deferred=True, tmdb_details=details
                )
            expected_episodes = (
                aired_episode_count(details)
                if target.media_type == MediaType.tv
                else 0
            )
            invalid_urls: set[str] = set()

            async def inspect(candidate: SearchCandidate):
                async with candidate_semaphore:
                    try:
                        videos = await quark.list_share_video_files(
                            Source(share_url=candidate.share_url)
                        )
                        if not videos:
                            return None
                        episodes = {
                            episode_numbers(video["relative_path"], index)
                            for index, video in enumerate(videos, start=1)
                        }
                        return candidate, videos, len(episodes)
                    except Exception as exc:
                        if is_permanent_source_error(exc):
                            invalid_urls.add(candidate.share_url)
                        return None

            async def verify(candidates: list[SearchCandidate]):
                chunk = candidates[: max(1, candidates_per_target)]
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
                complete = [
                    row
                    for row in inspected
                    if not expected_episodes or row[2] >= expected_episodes
                ]
                if not complete:
                    return None
                candidate, videos, _ = max(complete, key=lambda row: row[2])
                return candidate, videos

            local_verified = await verify(local_candidates) if local_candidates else None
            if local_verified:
                return TargetSearchOutcome(
                    target=target,
                    verified=local_verified,
                    invalid_urls=invalid_urls,
                    used_local_index=True,
                    tmdb_details=details,
                    expected_episodes=expected_episodes,
                )

            # Local miss or stale local candidates: query sources once, then cache them.
            remote_candidates = await search_client.search_remote(target.title, target.year)
            remote_verified = await verify(remote_candidates)
            return TargetSearchOutcome(
                target=target,
                verified=remote_verified,
                discovered=remote_candidates,
                invalid_urls=invalid_urls,
                remote_searched=True,
                tmdb_details=details,
                expected_episodes=expected_episodes,
            )
        except Exception as exc:
            return TargetSearchOutcome(target=target, error=exc)


async def prefetch_search_index(
    session: AsyncSession,
    settings: Settings,
    search_client: IndependentSearchClient,
) -> tuple[int, int]:
    """Refresh recent public pages and advance historical backfill."""
    rows = (
        await session.execute(
            select(
                SearchIndexEntry.source_channel,
                func.min(SearchIndexEntry.message_id),
            )
            .where(
                SearchIndexEntry.source_channel.is_not(None),
                SearchIndexEntry.message_id.is_not(None),
            )
            .group_by(SearchIndexEntry.source_channel)
        )
    ).all()
    oldest = {str(channel): message_id for channel, message_id in rows}
    candidates = await search_client.prefetch(
        oldest,
        pages_per_channel=max(1, settings.search_index_prefetch_pages_per_channel),
        concurrency=max(1, settings.search_index_prefetch_concurrency),
    )
    inserted = await store_candidates(session, candidates)
    return len({candidate.share_url for candidate in candidates}), inserted


async def supplement_catalog(
    session: AsyncSession,
    settings: Settings,
    search_client: IndependentSearchClient,
    quark: DirectQuarkAdapter,
    tmdb: TMDBClient,
    *,
    limit: int,
    progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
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
    )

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
                case(
                    (CatalogTarget.source.in_(["douban_hot", "tmdb_trending"]), 0),
                    else_=1,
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

    movie_count = max(1, limit // 2)
    tv_count = max(1, limit - movie_count)
    targets = (await load_targets(MediaType.movie, movie_count)) + (
        await load_targets(MediaType.tv, tv_count)
    )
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
        target.search_attempts += 1
        target.last_searched_at = now
        if outcome.error:
            # Infrastructure/rate-limit failures are not evidence that a title
            # has no resource. Keep it pending for a short retry.
            target.status = CatalogTargetStatus.pending
            target.next_search_at = now + timedelta(minutes=5)
            result.errors.append(f"{target.title}: {outcome.error}")
            failures.record(
                "resource",
                f"catalog_target:{target.id}",
                f"{target.title} ({target.year})" if target.year else target.title,
                str(outcome.error),
                detail={"target_id": target.id, "tmdb_id": target.tmdb_id},
            )
            continue
        if not outcome.verified:
            target.status = CatalogTargetStatus.not_found
            target.next_search_at = _retry_at(target.search_attempts)
            result.not_found += 1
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
            candidate, videos = outcome.verified
            if outcome.used_local_index:
                result.local_matches += 1
            await mark_index_verified(session, candidate.share_url)
            item = (
                await session.execute(
                    select(MediaItem).where(
                        MediaItem.media_type == target.media_type,
                        MediaItem.tmdb_id == target.tmdb_id,
                    )
                )
            ).scalar_one_or_none()
            if item is None:
                item_id = _stable_id("qmi", f"{target.media_type.value}:{target.tmdb_id}")
                item = MediaItem(
                    id=item_id,
                    media_type=target.media_type,
                    title=target.title,
                    year=target.year,
                    tmdb_id=target.tmdb_id,
                    status=ItemStatus.active,
                    extra_meta='{"source":"xiaoya_metadata_independent_search_quark"}',
                )
                session.add(item)
                await session.flush()
            if outcome.tmdb_details:
                apply_tmdb_details(item, outcome.tmdb_details)
            has_verified_source = (
                await session.execute(
                    select(MediaSource.id)
                    .join(MediaFile, MediaFile.id == MediaSource.media_file_id)
                    .where(
                        MediaFile.media_item_id == item.id,
                        MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                        MediaSource.status == SourceStatus.available,
                        MediaSource.share_file_id.is_not(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if not has_verified_source:
                source_key = f"{item.id}:{candidate.share_url}"
                placeholder_id = _stable_id("qmf", source_key)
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
                    id=_stable_id("qms", source_key),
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
            result.matched += 1
            result.media_item_ids.add(item.id)
            failures.resolve("resource", f"catalog_target:{target.id}")
        except Exception as exc:
            target.status = CatalogTargetStatus.not_found
            target.next_search_at = _retry_at(max(1, target.search_attempts))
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
