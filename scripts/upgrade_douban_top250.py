"""Scan Douban Top 250 movies and safely upgrade low-quality or mismatched entries.

This script inspects every movie in the Douban Top 250 collection, searches
both the local search index and enabled public channels, verifies candidate
Quark share listings anonymously (without touching personal account cookies),
and upgrades a movie in-place only when a strictly higher-quality (or properly
matched, replacing an earlier mismatch) file is verified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.coordination import catalog_write
from internal.common.logging import get_logger
from internal.common.redis import get_redis_client
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.db.models import (
    CatalogTarget,
    CopyStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    ResourceRejection,
    SearchIndexEntry,
    SourceStatus,
)
from internal.discovery.hot_targets import DOUBAN_TOP250_COLLECTION
from internal.discovery.media_quality import is_uhd_original, parse_specs, video_quality_rank
from internal.discovery.resource_matching import (
    candidate_has_excluded_content,
    contains_excluded_marker,
    extract_years,
    match_movie_video,
    resource_text_contains_alias,
    select_movie_videos,
    tmdb_title_aliases,
)
from internal.discovery.search_index import (
    SearchCandidate,
    mark_index_invalid,
    mark_index_verified,
    store_candidates,
)
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.supplement import IndependentSearchClient
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.generator.publication import publication_lease

logger = get_logger("upgrade_douban_top250")

_SHARE_ID_RE = re.compile(r"/s/([^/?#]+)")


def _share_id(url: str) -> str | None:
    match = _SHARE_ID_RE.search(url or "")
    return match.group(1) if match else None


def _item_details(item: MediaItem) -> dict[str, Any]:
    details: dict[str, Any] = {}
    try:
        loaded = json.loads(item.extra_meta or "{}")
        if isinstance(loaded, dict):
            details.update(loaded)
    except (TypeError, ValueError):
        pass
    details.setdefault("title", item.title)
    if item.original_title:
        details.setdefault("original_title", item.original_title)
    if item.year and not details.get("release_date"):
        details["release_date"] = f"{item.year}-01-01"
    return details


def _is_clear_mismatch(item: MediaItem, details: dict[str, Any], media_file: MediaFile) -> bool:
    """Detect definite historical misbindings without flagging valid foreign-named releases."""
    filename = str(media_file.filename or "")
    aliases = tmdb_title_aliases(details, fallback_title=item.title)
    if contains_excluded_marker(filename, allowed_aliases=aliases):
        return True
    # Pure numbered files like '08.mp4' or '01国语.mp4'
    stem = Path(filename).stem.strip()
    if re.fullmatch(r"\d{1,3}(?:国语|粤语|英语|原声)?", stem):
        return True
    title_years = extract_years(*aliases)
    file_years = extract_years(filename) - title_years
    expected_year = item.year
    release_date = str(details.get("release_date") or "")
    if release_date[:4].isdigit():
        expected_year = int(release_date[:4])
    if expected_year and file_years:
        if all(abs(y - expected_year) > 1 for y in file_years):
            return True
    # Catch misbound Top250 pack entries like 'Top212.7号房的礼物...' stored under '素媛'
    top_match = re.match(r"top\d{2,3}[._\-\s]+([\u4e00-\u9fff0-9]+)", filename, re.I)
    if top_match:
        pack_title = top_match.group(1)
        if not any(resource_text_contains_alias(pack_title, alias) for alias in aliases):
            return True
    return False


def _is_strict_upgrade(
    cur_rank: tuple[int, int, int, int, int],
    new_rank: tuple[int, int, int, int, int],
    *,
    is_mismatch: bool,
) -> bool:
    if is_mismatch:
        return True
    # Higher resolution, source tier, HDR tier, or lossless audio tier
    if new_rank[:4] > cur_rank[:4]:
        # Do not downgrade a much larger unlabeled high-bitrate file at the same
        # resolution to a smaller WEBRip (source tier 1).
        if (
            new_rank[0] == cur_rank[0]
            and cur_rank[1] == 0
            and new_rank[1] == 1
            and cur_rank[4] > 0
            and cur_rank[4] >= int(new_rank[4] * 1.2)
        ):
            return False
        return True
    # Same quality tier: require substantial bitrate/size upgrade (e.g. 3GB x265 -> 15GB high-bitrate BluRay)
    if new_rank[:4] == cur_rank[:4]:
        old_size = cur_rank[4]
        new_size = new_rank[4]
        if old_size <= 0 and new_size > 0:
            return True
        if new_size >= int(old_size * 1.8) and (new_size - old_size) >= 4 * 1024**3:
            return True
    return False


@dataclass
class UpgradeRecord:
    rank: int
    title: str
    year: int | None
    media_item_id: str
    media_file_id: str
    reason: str
    old_filename: str
    old_spec: str
    old_gb: float
    new_filename: str
    new_spec: str
    new_gb: float
    new_share_url: str


async def run_upgrade(
    *,
    dry_run: bool = False,
    limit: int | None = None,
    start_rank: int = 1,
    end_rank: int = 250,
    remote_fallback: bool = True,
    only_below_4k: bool = False,
    max_local_verify: int = 10,
    max_remote_verify: int = 8,
    report_path: Path | None = None,
) -> dict[str, Any]:
    t_start = time.monotonic()
    factory = get_session_factory()
    async with factory() as db:
        settings = await get_effective_settings(db)
        channels = await enabled_search_channels(db)
        targets = (await db.scalars(select(CatalogTarget))).all()
        top250: list[tuple[int, CatalogTarget]] = []
        for target in targets:
            ranks: dict[str, Any] = {}
            try:
                ranks = json.loads(target.collection_ranks or "{}")
            except (TypeError, ValueError):
                pass
            if target.source == DOUBAN_TOP250_COLLECTION or DOUBAN_TOP250_COLLECTION in ranks:
                rank_val = int(ranks.get(DOUBAN_TOP250_COLLECTION) or target.source_rank or 999)
                if start_rank <= rank_val <= end_rank:
                    top250.append((rank_val, target))
        top250.sort(key=lambda pair: pair[0])
        if limit is not None:
            top250 = top250[:limit]

        item_ids = [t.matched_media_item_id for _, t in top250 if t.matched_media_item_id]
        items = (
            await db.scalars(
                select(MediaItem)
                .where(MediaItem.id.in_(item_ids))
                .options(
                    selectinload(MediaItem.files).selectinload(MediaFile.sources),
                    selectinload(MediaItem.files).selectinload(MediaFile.copies),
                )
            )
        ).all()
        items_by_id = {it.id: it for it in items}

        rejections: dict[str, set[str]] = {}
        for tmdb_id, share_url in (
            await db.execute(
                select(ResourceRejection.tmdb_id, ResourceRejection.share_url).where(
                    ResourceRejection.media_type == MediaType.movie
                )
            )
        ).all():
            rejections.setdefault(str(tmdb_id), set()).add(share_url)

        # Load local search index once into memory for millisecond matching.
        raw_index = (
            await db.execute(
                select(SearchIndexEntry.share_url, SearchIndexEntry.raw_title).where(
                    SearchIndexEntry.status == "available"
                )
            )
        ).all()
        index_entries: list[tuple[str, str, str]] = [
            (url, title, title.lower())
            for url, title in raw_index
            if url and title
        ]

    print(
        f"[init] Loaded {len(top250)} Top250 targets, {len(index_entries)} local index entries, "
        f"{len(channels)} remote channels ({time.monotonic() - t_start:.1f}s)",
        flush=True,
    )

    # Anonymous Quark adapter: never touches personal account cookies.
    quark = DirectQuarkAdapter(settings, authenticated=False)
    search_client = IndependentSearchClient(settings, channels=channels) if (remote_fallback and channels) else None
    redis = await get_redis_client()

    # Share listing cache to avoid hitting Quark twice for collection shares.
    share_cache: dict[str, list[dict[str, Any]] | None] = {}
    share_locks: dict[str, asyncio.Lock] = {}
    permanent_invalid_urls: set[str] = set()
    rate_limit_hits = 0

    async def list_share_cached(share_url: str) -> list[dict[str, Any]] | None:
        nonlocal rate_limit_hits
        if share_url in share_cache:
            return share_cache[share_url]
        lock = share_locks.setdefault(share_url, asyncio.Lock())
        async with lock:
            if share_url in share_cache:
                return share_cache[share_url]
            for attempt in range(3):
                try:
                    videos = await asyncio.wait_for(
                        quark.list_share_video_files(Source(share_url=share_url), max_files=500),
                        timeout=25,
                    )
                    share_cache[share_url] = videos
                    return videos
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code if exc.response is not None else 0
                    body = ""
                    if exc.response is not None:
                        try:
                            body = exc.response.text or ""
                        except Exception:
                            body = ""
                    # Quark returns HTTP 403 with JSON code 41xxx for banned/expired/passworded shares.
                    if code == 403 and any(
                        tok in body
                        for tok in ("410", "封禁", "受限", "失效", "违规", "不存在", "提取码", "取消", "passcode")
                    ):
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
                    if code in {403, 429}:
                        rate_limit_hits += 1
                        backoff = 5 * (attempt + 1)
                        print(f"[rate-limit] HTTP {code} on {share_url}, sleeping {backoff}s...", flush=True)
                        await asyncio.sleep(backoff)
                        continue
                    if is_permanent_source_error(exc) or code == 404:
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
                    share_cache[share_url] = None
                    return None
                except Exception as exc:  # noqa: BLE001
                    if is_permanent_source_error(exc):
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
                    if attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    return None
            return None

    upgraded: list[UpgradeRecord] = []
    skipped_already_best = 0
    skipped_playing = 0
    unchanged = 0
    errors: list[str] = []
    discovered_to_store: list[SearchCandidate] = []

    try:
        for idx, (rank, target) in enumerate(top250, start=1):
            item = items_by_id.get(target.matched_media_item_id) if target.matched_media_item_id else None
            if item is None:
                continue
            active_files = [f for f in item.files if f.status == ItemStatus.active]
            if not active_files:
                continue
            primary = max(
                active_files,
                key=lambda f: (
                    1 if f.logical_path else 0,
                    video_quality_rank({"filename": f.filename, "size": f.file_size}),
                ),
            )
            details = _item_details(item)
            aliases = tmdb_title_aliases(details, fallback_title=item.title)
            cur_specs = parse_specs(primary.filename or "", size=primary.file_size)
            cur_rank = video_quality_rank({"filename": primary.filename, "size": primary.file_size})
            is_mismatch = _is_clear_mismatch(item, details, primary)

            if (
                not is_mismatch
                and (
                    (only_below_4k and cur_rank[0] >= 5)
                    or (
                        is_uhd_original({"filename": primary.filename, "size": primary.file_size})
                        and (primary.file_size or 0) >= 25 * 1024**3
                    )
                )
            ):
                skipped_already_best += 1
                continue

            rejected_urls = rejections.get(str(item.tmdb_id or ""), set())
            existing_urls = {
                s.share_url
                for s in primary.sources
                if s.share_url and s.status == SourceStatus.available
            }

            # 1) Match local index candidates in RAM
            needles = [a.lower() for a in aliases if len(a) >= 2] or [item.title.lower()]
            local_cands: list[SearchCandidate] = []
            for url, raw_title, low in index_entries:
                if url in rejected_urls or url in permanent_invalid_urls:
                    continue
                if not any(n in low for n in needles):
                    continue
                if candidate_has_excluded_content(raw_title, allowed_aliases=aliases):
                    continue
                if not any(resource_text_contains_alias(raw_title, a) for a in aliases):
                    continue
                # Pre-filter: skip candidates whose title clearly cannot beat current quality
                title_rank = video_quality_rank({"file_name": raw_title})
                if not is_mismatch:
                    if cur_rank[0] >= 5 and title_rank[0] in {1, 2, 3}:
                        continue  # Already 4K, skip explicit 1080p/720p posts
                    if cur_rank[0] >= 5 and cur_rank[1] >= 3 and title_rank[1] in {1, 2}:
                        continue  # Already 4K BluRay, skip explicit WEB-DL/WEBRip
                    if cur_rank[0] == 3 and cur_rank[1] == 4 and title_rank[0] <= 3 and title_rank[1] < 4:
                        continue  # Already 1080p REMUX, skip lower 1080p
                local_cands.append(SearchCandidate(title=raw_title, share_url=url, source_channel="local"))

            local_cands.sort(
                key=lambda c: (
                    video_quality_rank({"file_name": c.title}),
                    0 if c.share_url in existing_urls else 1,
                ),
                reverse=True,
            )

            best_choice: tuple[SearchCandidate, dict[str, Any], tuple[int, int, int, int, int]] | None = None
            verified_urls: set[str] = set()

            async def inspect_candidates(cands: list[SearchCandidate], cap: int) -> None:
                nonlocal best_choice
                checked = 0
                for cand in cands:
                    if checked >= cap:
                        break
                    if cand.share_url in verified_urls or cand.share_url in rejected_urls or cand.share_url in permanent_invalid_urls:
                        continue
                    verified_urls.add(cand.share_url)
                    checked += 1
                    videos = await list_share_cached(cand.share_url)
                    if not videos:
                        continue
                    valid = select_movie_videos(
                        details,
                        fallback_title=item.title,
                        fallback_year=item.year,
                        candidate_context=cand.title,
                        videos=videos,
                    )
                    if not valid:
                        continue
                    for video in valid:
                        enriched = {**video, "candidate_context": cand.title}
                        v_rank = video_quality_rank(enriched)
                        if not _is_strict_upgrade(cur_rank, v_rank, is_mismatch=is_mismatch):
                            continue
                        if best_choice is None or v_rank > best_choice[2]:
                            best_choice = (cand, video, v_rank)
                    if best_choice is not None and is_uhd_original(
                        {**best_choice[1], "candidate_context": best_choice[0].title}
                    ):
                        # Found genuine 4K disc/REMUX; stop inspecting remaining candidates.
                        break

            await inspect_candidates(local_cands, max_local_verify)

            # 2) If we still haven't found a 4K disc/REMUX, query remote channels
            need_remote = (
                search_client is not None
                and (
                    best_choice is None
                    or not is_uhd_original(
                        {**best_choice[1], "candidate_context": best_choice[0].title}
                    )
                )
            )
            if need_remote:
                queries = [f"{item.title} 4K", item.title]
                if item.original_title and item.original_title.lower() != item.title.lower():
                    queries.append(item.original_title)
                remote_pool: dict[str, SearchCandidate] = {}

                async def _remote_one(query: str) -> list[SearchCandidate]:
                    try:
                        return await asyncio.wait_for(
                            search_client.search_remote(query, None),
                            timeout=18,
                        )
                    except Exception:
                        return []

                batches = await asyncio.gather(*(_remote_one(q) for q in dict.fromkeys(queries)))
                for found_rows in batches:
                    for cand in found_rows:
                        if cand.share_url in rejected_urls or cand.share_url in verified_urls or cand.share_url in permanent_invalid_urls:
                            continue
                        if candidate_has_excluded_content(cand.title, allowed_aliases=aliases):
                            continue
                        if not any(resource_text_contains_alias(cand.title, a) for a in aliases):
                            continue
                        remote_pool.setdefault(cand.share_url, cand)
                remote_list = sorted(
                    remote_pool.values(),
                    key=lambda c: video_quality_rank({"file_name": c.title}),
                    reverse=True,
                )
                if remote_list:
                    discovered_to_store.extend(remote_list[:12])
                    await inspect_candidates(remote_list, max_remote_verify)

            if best_choice is None:
                unchanged += 1
                if idx % 25 == 0:
                    print(
                        f"[progress] {idx}/{len(top250)} upgraded={len(upgraded)} unchanged={unchanged} "
                        f"already_uhd_orig={skipped_already_best} cached_shares={len(share_cache)}",
                        flush=True,
                    )
                continue

            cand, video, new_rank = best_choice
            new_specs = parse_specs(
                video.get("file_name") or "",
                video.get("relative_path") or "",
                video.get("size"),
                context=cand.title,
            )
            old_gb = round((primary.file_size or 0) / (1024**3), 2)
            new_gb = round(int(video.get("size") or 0) / (1024**3), 2)
            old_spec_str = f"{cur_specs['resolution']}|{cur_specs['source']}|{cur_specs['hdr']}"
            new_spec_str = f"{new_specs['resolution']}|{new_specs['source']}|{new_specs['hdr']}"
            reason = "纠偏错绑+升级" if is_mismatch else "画质升级"

            record = UpgradeRecord(
                rank=rank,
                title=item.title,
                year=item.year,
                media_item_id=item.id,
                media_file_id=primary.id,
                reason=reason,
                old_filename=primary.filename or "",
                old_spec=old_spec_str,
                old_gb=old_gb,
                new_filename=str(video.get("file_name") or ""),
                new_spec=new_spec_str,
                new_gb=new_gb,
                new_share_url=cand.share_url,
            )

            if not dry_run:
                # Skip if user is actively streaming this movie right now
                if redis is not None:
                    try:
                        if await redis.exists(f"playback:active:{primary.id}"):
                            skipped_playing += 1
                            print(f"[skip-playing] #{rank} {item.title} is currently playing", flush=True)
                            continue
                    except Exception:
                        pass

                try:
                    async with catalog_write():
                        async with factory() as wdb:
                            mf = (
                                await wdb.execute(
                                    select(MediaFile)
                                    .where(MediaFile.id == primary.id)
                                    .options(
                                        selectinload(MediaFile.sources),
                                        selectinload(MediaFile.copies),
                                    )
                                )
                            ).scalar_one()
                            # Demote old sources (or invalidate if clearly mismatched)
                            matched_existing_source = None
                            for src in mf.sources:
                                if (
                                    src.share_url == cand.share_url
                                    and src.share_file_id == video["fid"]
                                ):
                                    matched_existing_source = src
                                elif is_mismatch:
                                    src.status = SourceStatus.invalid
                                    src.priority = max(100, int(src.priority or 10) + 50)
                                else:
                                    if int(src.priority or 10) < 50:
                                        src.priority = int(src.priority or 10) + 50

                            if matched_existing_source is not None:
                                matched_existing_source.status = SourceStatus.available
                                matched_existing_source.priority = 1
                                matched_existing_source.share_parent_id = video.get("parent_id")
                                new_source = matched_existing_source
                            else:
                                new_source = MediaSource(
                                    media_file_id=mf.id,
                                    provider="quark",
                                    share_url=cand.share_url,
                                    share_id=_share_id(cand.share_url),
                                    share_file_id=str(video["fid"]),
                                    share_parent_id=str(video.get("parent_id") or "") or None,
                                    source_channel="top250-quality-upgrade",
                                    priority=1,
                                    status=SourceStatus.available,
                                )
                                wdb.add(new_source)
                                await wdb.flush()

                            mf.filename = str(video.get("file_name") or mf.filename)
                            if video.get("size"):
                                mf.file_size = int(video["size"])
                            mf.resolution = new_specs["resolution"]
                            mf.codec = new_specs["codec"]
                            mf.hdr_type = new_specs["hdr"]

                            # Retire old low-quality / mismatched personal copies so next playback transfers the new source
                            for copy in mf.copies:
                                if copy.status == CopyStatus.ready and copy.source_id != new_source.id:
                                    copy.status = CopyStatus.missing
                                    copy.cleanup_pending = True

                            await store_candidates(wdb, [cand])
                            await mark_index_verified(wdb, cand.share_url)
                            await wdb.commit()

                    if redis is not None:
                        try:
                            await redis.delete(f"playurl:{primary.id}")
                        except Exception:
                            pass
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"#{rank} {item.title}: {exc}")
                    print(f"[error] #{rank} {item.title}: {exc}", flush=True)
                    continue

            upgraded.append(record)
            print(
                f"[{'DRY' if dry_run else 'UPGRADED'}] #{rank:3d} {item.title} ({item.year}) [{reason}] "
                f"{old_spec_str} ({old_gb}GB) -> {new_spec_str} ({new_gb}GB) | {record.new_filename[:55]}",
                flush=True,
            )

        # Persist newly discovered remote candidates & confirmed dead URLs
        if not dry_run and (discovered_to_store or permanent_invalid_urls):
            async with catalog_write():
                async with factory() as wdb:
                    if discovered_to_store:
                        await store_candidates(wdb, discovered_to_store)
                    if permanent_invalid_urls:
                        await mark_index_invalid(wdb, permanent_invalid_urls)
                    await wdb.commit()

        # Republish STRM/NFO and notify Emby for upgraded items
        emby_result: dict[str, Any] = {"skipped": True}
        published_count = 0
        if not dry_run and upgraded:
            upgraded_item_ids = {r.media_item_id for r in upgraded}
            async with factory() as pdb:
                gen = CatalogGenerator(pdb, settings)
                gen_res = await gen.generate_all(item_ids=upgraded_item_ids)
                await pdb.commit()
                published_count = len(gen_res.paths)
            emby = EmbyClient(settings)
            if emby.enabled:
                try:
                    emby_result = await emby.notify_media_updated(gen_res.paths) if gen_res.paths else await emby.refresh_library()
                except Exception as exc:  # noqa: BLE001
                    emby_result = {"ok": False, "error": str(exc)}
            print(
                f"[publish] Republished {len(upgraded_item_ids)} items ({published_count} paths), Emby={emby_result}",
                flush=True,
            )
    finally:
        await quark.aclose()

    summary = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t_start, 1),
        "dry_run": dry_run,
        "total_scanned": len(top250),
        "already_uhd_original": skipped_already_best,
        "upgraded_count": len(upgraded),
        "mismatch_fixed_count": sum(1 for r in upgraded if r.reason.startswith("纠偏")),
        "unchanged_count": unchanged,
        "skipped_playing": skipped_playing,
        "unique_shares_checked": len(share_cache),
        "permanent_invalid_marked": len(permanent_invalid_urls),
        "rate_limit_hits": rate_limit_hits,
        "errors": errors,
        "upgraded": [r.__dict__ for r in upgraded],
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[done] elapsed={summary['elapsed_seconds']}s scanned={summary['total_scanned']} "
        f"already_4k_orig={skipped_already_best} upgraded={len(upgraded)} "
        f"(mismatch_fixed={summary['mismatch_fixed_count']}) unchanged={unchanged} "
        f"shares_checked={len(share_cache)} rate_limits={rate_limit_hits} errors={len(errors)}",
        flush=True,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Upgrade Douban Top 250 movies to highest verified quality")
    parser.add_argument("--dry-run", action="store_true", help="Scan and report without modifying DB")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of movies processed")
    parser.add_argument("--start-rank", type=int, default=1, help="Start Top 250 rank (inclusive)")
    parser.add_argument("--end-rank", type=int, default=250, help="End Top 250 rank (inclusive)")
    parser.add_argument("--no-remote", action="store_true", help="Only inspect local search index")
    parser.add_argument("--only-below-4k", action="store_true", help="Skip movies already >= 4K (unless mismatched)")
    parser.add_argument("--max-local-verify", type=int, default=10, help="Max local candidates verified per movie")
    parser.add_argument("--max-remote-verify", type=int, default=8, help="Max remote candidates verified per movie")
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("/data/logs/top250-upgrade-report.json"),
        help="Path to save JSON summary report",
    )
    args = parser.parse_args()
    asyncio.run(
        run_upgrade(
            dry_run=args.dry_run,
            limit=args.limit,
            start_rank=args.start_rank,
            end_rank=args.end_rank,
            remote_fallback=not args.no_remote,
            only_below_4k=args.only_below_4k,
            max_local_verify=args.max_local_verify,
            max_remote_verify=args.max_remote_verify,
            report_path=args.report,
        )
    )


if __name__ == "__main__":
    main()
