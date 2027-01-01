"""Bounded AniList discovery and strict TMDB TV matching for anime candidates."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.paths import atomic_write_text
from internal.config.settings import Settings
from internal.db.models import (
    AnimeCandidate,
    AnimeMatchStatus,
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
)
from internal.discovery.hot_targets import _set_collection_rank, _target_id
from internal.discovery.tmdb import TMDBClient
from internal.failures.registry import FailureRegistry

ANILIST_SEASONAL_COLLECTION = "anilist_seasonal"
ANILIST_CLASSIC_GLOBAL_COLLECTION = "anilist_classic_global"
ANILIST_CLASSIC_CN_COLLECTION = "anilist_classic_cn"
ANILIST_COLLECTIONS = (
    ANILIST_SEASONAL_COLLECTION,
    ANILIST_CLASSIC_GLOBAL_COLLECTION,
    ANILIST_CLASSIC_CN_COLLECTION,
)
ANILIST_CLASSIC_CN_PRIORITY_TITLES = (
    "时光代理人",
    "凡人修仙传",
    "灵笼",
    "雾山五行",
    "伍六七",
    "一人之下",
    "画江湖之不良人",
    "全职高手",
    "魔道祖师",
    "天官赐福",
    "斗破苍穹",
    "吞噬星空",
    "仙逆",
    "诡秘之主",
    "凸变英雄X",
    "中国奇谭",
    "大理寺日志",
    "罗小黑战记",
    "风灵玉秀",
    "星游记",
)

_EXCLUDED_TITLE_RE = re.compile(
    r"(?:\b(?:specials?|short(?:\s+film)?|music|pv|cm)\b|"
    r"特别篇|特別篇|短片|番外篇|总集篇|總集篇|音乐|音樂|宣传片|宣傳片)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AniListEntry:
    anilist_id: int
    title: str
    aliases: tuple[str, ...]
    season: str | None
    season_year: int | None
    status: str | None
    score: int | None
    popularity: int
    media_format: str | None
    episode_count: int | None
    duration: int | None
    country_of_origin: str | None
    relation_ids: tuple[int, ...] = ()
    relation_aliases: tuple[str, ...] = ()

    @property
    def franchise_key(self) -> int:
        return min((self.anilist_id, *self.relation_ids))


@dataclass
class AnimeSyncResult:
    fetched: int = 0
    candidates: int = 0
    resolved: int = 0
    created: int = 0
    reprioritized: int = 0
    already_matched: int = 0
    seasonal: int = 0
    classic_global: int = 0
    classic_cn: int = 0
    legacy_migration: list[dict] = field(default_factory=list)
    migration_report: str | None = None


def current_anilist_season(today: date | None = None) -> tuple[str, int]:
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    season = ("WINTER", "SPRING", "SUMMER", "FALL")[(today.month - 1) // 3]
    return season, today.year


def _title_key(value: str) -> str:
    return re.sub(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+", "", value.casefold())


def _title_keys(value: str) -> set[str]:
    keys = {_title_key(value)}
    base = re.sub(
        r"(?:\s*第[0-9一二三四五六七八九十]+(?:季|期)|"
        r"\s+(?:season\s*\d+|\d+(?:st|nd|rd|th)\s+season|part\s*\d+)|"
        r"\s*[ⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*$",
        "",
        value,
        flags=re.IGNORECASE,
    )
    keys.add(_title_key(base))
    return {key for key in keys if key}


_ANILIST_CLASSIC_CN_PRIORITY_KEYS = tuple(
    (rank, _title_keys(title))
    for rank, title in enumerate(ANILIST_CLASSIC_CN_PRIORITY_TITLES)
)


def _cn_priority_rank(entry: AniListEntry) -> int | None:
    entry_keys = {
        key for title in (*entry.aliases, *entry.relation_aliases) for key in _title_keys(title)
    }
    for rank, title_keys in _ANILIST_CLASSIC_CN_PRIORITY_KEYS:
        if entry_keys.intersection(title_keys) or any(
            title_key in entry_key
            for title_key in title_keys
            for entry_key in entry_keys
        ):
            return rank
    return None


def _prioritize_cn_classics(
    priority_rows: list[AniListEntry],
    dynamic_rows: list[AniListEntry],
) -> list[AniListEntry]:
    seen: set[int] = set()
    seen_priority_ranks: set[int] = set()
    rows: list[tuple[int | None, int, AniListEntry]] = []
    for index, entry in enumerate([*priority_rows, *dynamic_rows]):
        if entry.anilist_id in seen:
            continue
        seen.add(entry.anilist_id)
        priority_rank = _cn_priority_rank(entry)
        if priority_rank is not None:
            if priority_rank in seen_priority_ranks:
                continue
            seen_priority_ranks.add(priority_rank)
        rows.append((priority_rank, index, entry))
    rows.sort(key=lambda row: (row[0] is None, row[0] if row[0] is not None else 9999, row[1]))
    return [entry for _, _, entry in rows]


def _entry_from_raw(raw: dict) -> AniListEntry | None:
    titles = raw.get("title") or {}
    aliases = tuple(
        dict.fromkeys(
            str(value).strip()
            for value in (
                titles.get("native"),
                titles.get("english"),
                titles.get("romaji"),
                *(raw.get("synonyms") or []),
            )
            if str(value or "").strip()
        )
    )
    if not aliases:
        return None
    relation_ids: list[int] = []
    relation_aliases: list[str] = []
    for edge in (raw.get("relations") or {}).get("edges") or []:
        node = edge.get("node") or {}
        if (
            str(edge.get("relationType") or "") not in {"PREQUEL", "SEQUEL", "PARENT"}
            or node.get("type") != "ANIME"
            or node.get("format") not in {"TV", "ONA"}
            or not node.get("id")
        ):
            continue
        relation_ids.append(int(node["id"]))
        relation_title = node.get("title") or {}
        relation_aliases.extend(
            str(value).strip()
            for value in (
                relation_title.get("native"),
                relation_title.get("english"),
                relation_title.get("romaji"),
            )
            if str(value or "").strip()
        )
    return AniListEntry(
        anilist_id=int(raw["id"]),
        title=aliases[0],
        aliases=aliases,
        season=raw.get("season"),
        season_year=raw.get("seasonYear") or (raw.get("startDate") or {}).get("year"),
        status=raw.get("status"),
        score=int(raw["averageScore"]) if raw.get("averageScore") is not None else None,
        popularity=int(raw.get("popularity") or 0),
        media_format=raw.get("format"),
        episode_count=int(raw["episodes"]) if raw.get("episodes") is not None else None,
        duration=int(raw["duration"]) if raw.get("duration") is not None else None,
        country_of_origin=raw.get("countryOfOrigin"),
        relation_ids=tuple(relation_ids),
        relation_aliases=tuple(dict.fromkeys(relation_aliases)),
    )


def _is_series(entry: AniListEntry) -> bool:
    if entry.media_format not in {"TV", "ONA"}:
        return False
    if entry.episode_count is not None and entry.episode_count < 3:
        return False
    if entry.duration is not None and entry.duration < 8:
        return False
    return not any(_EXCLUDED_TITLE_RE.search(title) for title in entry.aliases)


class AniListClient:
    QUERY = """
    query AnimeCandidates(
      $page: Int!, $perPage: Int!,
      __SEARCH_VARIABLES__
      __SEASON_VARIABLES__
      __STATUS_VARIABLES__
      __COUNTRY_VARIABLES__
      $sort: [MediaSort]
    ) {
      Page(page: $page, perPage: $perPage) {
        pageInfo { hasNextPage }
        media(
          type: ANIME, format_in: [TV, ONA], isAdult: false,
          __SEARCH_FILTERS__
          __SEASON_FILTERS__
          __STATUS_FILTERS__
          __COUNTRY_FILTERS__
          sort: $sort
        ) {
          id title { romaji english native } synonyms season seasonYear status
          averageScore popularity format episodes duration countryOfOrigin
          startDate { year }
          relations {
            edges {
              relationType node { id type format title { romaji english native } }
            }
          }
        }
      }
    }
    """

    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.transport = transport
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def _page(self, variables: dict) -> tuple[list[AniListEntry], bool]:
        retries = max(0, self.settings.anilist_max_retries)
        request_variables = dict(variables)
        if request_variables.get("search"):
            search_variables = "$search: String, "
            search_filters = "search: $search, "
        else:
            search_variables = ""
            search_filters = ""
            request_variables.pop("search", None)
        if request_variables.get("season"):
            season_variables = "$season: MediaSeason, $seasonYear: Int, "
            season_filters = "season: $season, seasonYear: $seasonYear, "
        else:
            season_variables = ""
            season_filters = ""
            request_variables.pop("season", None)
            request_variables.pop("seasonYear", None)
        status = request_variables.get("status")
        statuses = request_variables.get("statuses")
        if statuses:
            status_variables = "$statuses: [MediaStatus], "
            status_filters = "status_in: $statuses, "
            request_variables.pop("status", None)
        elif status:
            status_variables = "$status: MediaStatus, "
            status_filters = "status: $status, "
            request_variables.pop("statuses", None)
        else:
            status_variables = ""
            status_filters = ""
            request_variables.pop("status", None)
            request_variables.pop("statuses", None)
        country = request_variables.get("country")
        country_not_in = request_variables.get("countryNotIn")
        if country:
            country_variables = "$country: CountryCode, "
            country_filters = "countryOfOrigin: $country, "
            request_variables.pop("countryNotIn", None)
        elif country_not_in:
            country_variables = "$countryNotIn: [CountryCode], "
            country_filters = "countryOfOrigin_not_in: $countryNotIn, "
            request_variables.pop("country", None)
        else:
            country_variables = ""
            country_filters = ""
            request_variables.pop("country", None)
            request_variables.pop("countryNotIn", None)
        query = self.QUERY.replace("__SEARCH_VARIABLES__", search_variables).replace(
            "__SEARCH_FILTERS__", search_filters
        )
        query = query.replace("__SEASON_VARIABLES__", season_variables).replace(
            "__SEASON_FILTERS__", season_filters
        )
        query = query.replace("__STATUS_VARIABLES__", status_variables).replace(
            "__STATUS_FILTERS__", status_filters
        )
        query = query.replace("__COUNTRY_VARIABLES__", country_variables).replace(
            "__COUNTRY_FILTERS__", country_filters
        )
        async with httpx.AsyncClient(
            timeout=self.settings.anilist_timeout_seconds,
            transport=self.transport,
        ) as client:
            for attempt in range(retries + 1):
                try:
                    async with self._request_lock:
                        elapsed = time.monotonic() - self._last_request_at
                        delay = max(
                            0.0,
                            self.settings.anilist_min_request_interval_seconds - elapsed,
                        )
                        if delay:
                            await asyncio.sleep(delay)
                        response = await client.post(
                            self.settings.anilist_api_url,
                            json={"query": query, "variables": request_variables},
                        )
                        self._last_request_at = time.monotonic()
                    if response.status_code == 429 or response.status_code >= 500:
                        if attempt >= retries:
                            response.raise_for_status()
                        retry_after = response.headers.get("Retry-After")
                        delay = float(retry_after) if retry_after else min(8, 2**attempt)
                        await asyncio.sleep(max(0.1, delay))
                        continue
                    response.raise_for_status()
                    payload = response.json()
                    if payload.get("errors"):
                        raise RuntimeError(
                            str(payload["errors"][0].get("message") or "AniList 查询失败")
                        )
                    page = (payload.get("data") or {}).get("Page") or {}
                    rows = [
                        entry
                        for raw in (page.get("media") or [])
                        if (entry := _entry_from_raw(raw)) is not None and _is_series(entry)
                    ]
                    return rows, bool((page.get("pageInfo") or {}).get("hasNextPage"))
                except (httpx.HTTPError, ValueError):
                    if attempt >= retries:
                        raise
                    await asyncio.sleep(min(8, 2**attempt))
        return [], False

    async def fetch_pool(
        self,
        *,
        limit: int,
        sort: list[str],
        season: str | None = None,
        season_year: int | None = None,
        status: str | None = None,
        statuses: list[str] | None = None,
        country: str | None = None,
        exclude_countries: list[str] | None = None,
        search: str | None = None,
    ) -> list[AniListEntry]:
        rows: list[AniListEntry] = []
        page = 1
        while len(rows) < limit and page <= 24:
            page_rows, has_next = await self._page(
                {
                    "page": page,
                    "perPage": 50,
                    "season": season,
                    "seasonYear": season_year,
                    "status": status,
                    "statuses": statuses,
                    "country": country,
                    "countryNotIn": exclude_countries,
                    "search": search,
                    "sort": sort,
                }
            )
            rows.extend(page_rows)
            if not has_next:
                break
            page += 1
        return rows[:limit]

    async def fetch_cn_priority_pool(self, dynamic_rows: list[AniListEntry]) -> list[AniListEntry]:
        keyed = {_title_key(alias) for row in dynamic_rows for alias in row.aliases}
        missing_titles = [
            title
            for title in ANILIST_CLASSIC_CN_PRIORITY_TITLES
            if not keyed.intersection(_title_keys(title))
        ]
        searched = await asyncio.gather(
            *(
                self.fetch_pool(
                    limit=3,
                    sort=["SEARCH_MATCH", "POPULARITY_DESC"],
                    statuses=["RELEASING", "FINISHED"],
                    country="CN",
                    search=title,
                )
                for title in missing_titles
            )
        )
        return _prioritize_cn_classics(
            [entry for rows in searched for entry in rows],
            dynamic_rows,
        )

    async def candidate_pools(self, today: date | None = None) -> dict[str, list[AniListEntry]]:
        season, year = current_anilist_season(today)
        seasonal, global_classics, dynamic_cn_classics = await asyncio.gather(
            self.fetch_pool(
                limit=100,
                sort=["POPULARITY_DESC"],
                season=season,
                season_year=year,
                status="RELEASING",
            ),
            self.fetch_pool(
                limit=140,
                sort=["SCORE_DESC", "POPULARITY_DESC"],
                status="FINISHED",
                exclude_countries=["CN"],
            ),
            self.fetch_pool(
                limit=100,
                sort=["SCORE_DESC", "POPULARITY_DESC"],
                statuses=["RELEASING", "FINISHED"],
                country="CN",
            ),
        )
        cn_classics = await self.fetch_cn_priority_pool(dynamic_cn_classics)
        return {
            ANILIST_SEASONAL_COLLECTION: seasonal,
            ANILIST_CLASSIC_GLOBAL_COLLECTION: global_classics,
            ANILIST_CLASSIC_CN_COLLECTION: cn_classics,
        }


async def _resolve_tmdb(tmdb: TMDBClient, entry: AniListEntry) -> dict | None:
    search_titles = tuple(dict.fromkeys((*entry.aliases, *entry.relation_aliases)))
    source_keys = {key for value in search_titles for key in _title_keys(value)}
    years = [entry.season_year, None] if entry.season_year else [None]
    for title in search_titles[:8]:
        for year in years:
            candidates = await tmdb.search("tv", title, year)
            exact = []
            for candidate in candidates:
                candidate_keys = _title_keys(str(candidate.get("name") or "")) | _title_keys(
                    str(candidate.get("original_name") or "")
                )
                if not source_keys.intersection(candidate_keys):
                    continue
                first_air_date = str(candidate.get("first_air_date") or "")
                candidate_year = int(first_air_date[:4]) if first_air_date[:4].isdigit() else None
                if (
                    year is not None
                    and entry.season_year
                    and candidate_year
                    and abs(entry.season_year - candidate_year) > 1
                ):
                    continue
                exact.append(candidate)
            if exact:
                candidate = max(exact, key=lambda row: float(row.get("popularity") or 0))
                first_air_date = str(candidate.get("first_air_date") or "")
                return {
                    "tmdb_id": str(candidate["id"]),
                    "title": candidate.get("name") or entry.title,
                    "year": int(first_air_date[:4])
                    if first_air_date[:4].isdigit()
                    else entry.season_year,
                }
    return None


def _candidate_collections(candidate: AnimeCandidate) -> dict[str, int]:
    try:
        raw = json.loads(candidate.collections or "{}")
    except (TypeError, ValueError):
        return {}
    return {str(key): int(value) for key, value in raw.items() if str(value).isdigit()}


def _franchise_keys(pools: dict[str, list[AniListEntry]]) -> dict[int, int]:
    parent: dict[int, int] = {}

    def find(value: int) -> int:
        parent.setdefault(value, value)
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root == right_root:
            return
        lower, upper = sorted((left_root, right_root))
        parent[upper] = lower

    entries = [entry for rows in pools.values() for entry in rows]
    for entry in entries:
        find(entry.anilist_id)
        for relation_id in entry.relation_ids:
            union(entry.anilist_id, relation_id)
    return {entry.anilist_id: find(entry.anilist_id) for entry in entries}


def write_anime_migration_dry_run(settings: Settings, entries: list[dict]) -> str | None:
    """Inventory legacy anime paths without moving or deleting anything."""
    if not entries:
        return None
    library_root = Path(settings.media_library_path).expanduser().resolve()
    detailed: list[dict] = []
    for entry in entries:
        old_roots: set[Path] = set()
        for value in entry.get("old_paths") or []:
            relative = Path(str(value))
            if len(relative.parts) >= 4 and relative.parts[:2] == ("STRM", "动漫"):
                old_roots.add(Path(*relative.parts[:4]))
        inventory = {
            "strm": [],
            "nfo": [],
            "images": [],
            "symlinks": [],
            "other_files": [],
            "empty_directories": [],
        }
        for relative_root in sorted(old_roots, key=str):
            absolute_root = library_root / relative_root
            if not absolute_root.is_dir():
                continue
            for path in absolute_root.rglob("*"):
                relative_path = str(path.relative_to(library_root))
                if path.is_symlink():
                    inventory["symlinks"].append(relative_path)
                    if path.suffix.lower() == ".strm":
                        inventory["strm"].append(relative_path)
                    elif path.suffix.lower() == ".nfo":
                        inventory["nfo"].append(relative_path)
                    elif path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                        inventory["images"].append(relative_path)
                elif path.is_dir():
                    try:
                        if not any(path.iterdir()):
                            inventory["empty_directories"].append(relative_path)
                    except OSError:
                        pass
                elif path.suffix.lower() == ".strm":
                    inventory["strm"].append(relative_path)
                elif path.suffix.lower() == ".nfo":
                    inventory["nfo"].append(relative_path)
                elif path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    inventory["images"].append(relative_path)
                elif path.is_file():
                    inventory["other_files"].append(relative_path)
        show_names = sorted({root.name for root in old_roots})
        detailed.append(
            {
                **entry,
                "old_roots": [str(path) for path in sorted(old_roots, key=str)],
                "new_paths": [f"{entry['new_root']}/{show_name}" for show_name in show_names],
                "inventory": inventory,
                "action": "dry-run，仅列出，不移动、不删除",
            }
        )
    report_path = Path(settings.catalog_path) / "anime-migration-dry-run.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        report_path,
        json.dumps(
            {
                "mode": "dry-run",
                "confirmed": False,
                "items": detailed,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    return str(report_path)


async def sync_anime_targets(
    session: AsyncSession,
    settings: Settings,
    tmdb: TMDBClient,
    client: AniListClient | None = None,
) -> AnimeSyncResult:
    """Refresh bounded candidate sets and create targets only after strict TMDB matching."""
    client = client or AniListClient(settings)
    pools = await client.candidate_pools()
    result = AnimeSyncResult(fetched=sum(len(rows) for rows in pools.values()))
    limits = {
        ANILIST_SEASONAL_COLLECTION: settings.anime_seasonal_limit,
        ANILIST_CLASSIC_GLOBAL_COLLECTION: settings.anime_classic_global_limit,
        ANILIST_CLASSIC_CN_COLLECTION: settings.anime_classic_cn_limit,
    }
    failures = FailureRegistry(settings)
    stored = {
        row.anilist_id: row for row in (await session.execute(select(AnimeCandidate))).scalars()
    }
    targets = list((await session.execute(select(CatalogTarget))).scalars())
    for target in targets:
        for collection in ANILIST_COLLECTIONS:
            _set_collection_rank(target, collection, None)
        if target.source in ANILIST_COLLECTIONS:
            target.source = "anilist_archive"
            target.source_rank = None
    for candidate in stored.values():
        candidate.collections = None

    existing_targets = {(row.media_type, row.tmdb_id): row for row in targets}
    existing_items = {
        (media_type, tmdb_id): item_id
        for media_type, tmdb_id, item_id in (
            await session.execute(
                select(MediaItem.media_type, MediaItem.tmdb_id, MediaItem.id)
                .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
                .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
                .where(
                    MediaItem.tmdb_id.is_not(None),
                    MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                    MediaSource.status == SourceStatus.available,
                    MediaSource.share_file_id.is_not(None),
                )
                .distinct()
            )
        ).all()
    }
    anime_paths: dict[str, list[str]] = {}
    for item_id, logical_path in (
        await session.execute(
            select(MediaItem.id, MediaFile.logical_path)
            .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
            .where(MediaItem.media_type == MediaType.anime)
        )
    ).all():
        if logical_path:
            anime_paths.setdefault(str(item_id), []).append(str(logical_path))
    franchise_keys = _franchise_keys(pools)
    used_franchises: set[int] = set()
    selected: list[tuple[str, int, AniListEntry]] = []
    for collection in ANILIST_COLLECTIONS:
        rank = 0
        for entry in pools[collection]:
            if rank >= limits[collection]:
                break
            franchise_key = franchise_keys[entry.anilist_id]
            if franchise_key in used_franchises:
                continue
            used_franchises.add(franchise_key)
            rank += 1
            selected.append((collection, rank, entry))
        if collection == ANILIST_SEASONAL_COLLECTION:
            result.seasonal = rank
        elif collection == ANILIST_CLASSIC_GLOBAL_COLLECTION:
            result.classic_global = rank
        else:
            result.classic_cn = rank

    prepared: list[tuple[str, int, AniListEntry, AnimeCandidate]] = []
    for collection, rank, entry in selected:
        candidate = stored.get(entry.anilist_id)
        if candidate is None:
            candidate = AnimeCandidate(anilist_id=entry.anilist_id, title=entry.title)
            session.add(candidate)
            stored[entry.anilist_id] = candidate
        candidate.title = entry.title
        candidate.aliases = json.dumps(list(entry.aliases), ensure_ascii=False)
        candidate.season = entry.season
        candidate.season_year = entry.season_year
        candidate.airing_status = entry.status
        candidate.score = entry.score
        candidate.popularity = entry.popularity
        candidate.media_format = entry.media_format
        candidate.episode_count = entry.episode_count
        candidate.country_of_origin = entry.country_of_origin
        candidate.match_status = AnimeMatchStatus.pending
        candidate.match_error = None
        values = _candidate_collections(candidate)
        values[collection] = rank
        candidate.collections = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        result.candidates += 1
        prepared.append((collection, rank, entry, candidate))

    semaphore = asyncio.Semaphore(6)

    async def resolve(entry: AniListEntry) -> tuple[dict | None, Exception | None]:
        try:
            async with semaphore:
                return await _resolve_tmdb(tmdb, entry), None
        except Exception as exc:  # noqa: BLE001
            return None, exc

    resolved_rows = await asyncio.gather(*(resolve(entry) for _, _, entry, _ in prepared))
    errors = [error for _, error in resolved_rows if error is not None]
    if prepared and len(errors) == len(prepared):
        raise RuntimeError(f"TMDB 动漫匹配暂时失败：{errors[0]}") from errors[0]
    for (collection, rank, entry, candidate), (matched, error) in zip(
        prepared, resolved_rows, strict=True
    ):
        if error is not None:
            candidate.match_status = AnimeMatchStatus.pending
            candidate.match_error = f"TMDB 匹配暂时失败：{type(error).__name__}"
            continue
        if not matched:
            candidate.match_status = AnimeMatchStatus.unmatched
            candidate.tmdb_id = None
            candidate.match_error = "无法与 TMDB 电视条目安全匹配"
            failures.record(
                "anime_search",
                f"anilist:{entry.anilist_id}",
                entry.title,
                candidate.match_error,
                detail={"anilist_id": entry.anilist_id, "collection": collection},
            )
            continue
        tmdb_id = str(matched["tmdb_id"])
        candidate.match_status = AnimeMatchStatus.matched
        candidate.tmdb_id = tmdb_id
        failures.resolve("anime_search", f"anilist:{entry.anilist_id}")

        key = (MediaType.anime, tmdb_id)
        item_id = existing_items.get(key) or existing_items.get((MediaType.tv, tmdb_id))
        target = existing_targets.get(key)
        if target is None and (MediaType.tv, tmdb_id) in existing_targets:
            # Reuse existing TV target identity rather than creating a second
            # duplicate library entry for the same TMDB show.
            target = existing_targets[(MediaType.tv, tmdb_id)]
            key = (target.media_type, tmdb_id)
        if target is None:
            target = CatalogTarget(
                id=_target_id(MediaType.anime, tmdb_id),
                source=collection,
                source_rank=rank,
                media_type=MediaType.anime,
                title=str(matched["title"]),
                year=matched.get("year"),
                tmdb_id=tmdb_id,
                status=CatalogTargetStatus.matched if item_id else CatalogTargetStatus.pending,
                matched_media_item_id=item_id,
            )
            session.add(target)
            existing_targets[key] = target
            result.created += 1
        else:
            if (
                collection == ANILIST_SEASONAL_COLLECTION
                or target.source != ANILIST_SEASONAL_COLLECTION
            ):
                target.source = collection
                target.source_rank = rank
            target.title = str(matched["title"])
            target.year = matched.get("year") or target.year
            if item_id:
                existing_meta = {}
                existing_item = await session.get(MediaItem, item_id)
                if existing_item is not None:
                    try:
                        parsed_meta = json.loads(existing_item.extra_meta or "{}")
                        if isinstance(parsed_meta, dict):
                            existing_meta = parsed_meta
                    except (TypeError, ValueError):
                        existing_meta = {}
                series_complete = existing_meta.get("series_complete")
                is_incomplete_or_ongoing = (
                    series_complete is False
                    or (
                        collection == ANILIST_SEASONAL_COLLECTION
                        and str(existing_meta.get("tmdb_status") or "").lower() not in {"ended", "canceled"}
                    )
                )
                target.matched_media_item_id = item_id
                if is_incomplete_or_ongoing and target.status != CatalogTargetStatus.skipped:
                    now_utc = datetime.now(timezone.utc)
                    target.status = CatalogTargetStatus.pending
                    if target.next_search_at is None or target.next_search_at.replace(tzinfo=timezone.utc) <= now_utc:
                        target.next_search_at = now_utc
                else:
                    target.status = CatalogTargetStatus.matched
                    target.next_search_at = None
                    result.already_matched += 1
            elif target.status not in {CatalogTargetStatus.matched, CatalogTargetStatus.skipped}:
                now_utc = datetime.now(timezone.utc)
                next_at = target.next_search_at
                if next_at is not None and next_at.tzinfo is None:
                    next_at = next_at.replace(tzinfo=timezone.utc)
                if not (
                    target.status == CatalogTargetStatus.not_found
                    and next_at is not None
                    and next_at > now_utc
                ):
                    target.status = CatalogTargetStatus.pending
                    target.next_search_at = None
            result.reprioritized += 1
        _set_collection_rank(target, collection, rank)
        if item_id:
            item = await session.get(MediaItem, item_id)
            if item is not None and item.media_type == MediaType.anime:
                try:
                    metadata = json.loads(item.extra_meta or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                paths = anime_paths.get(item_id, [])
                try:
                    target_collections = json.loads(target.collection_ranks or "{}")
                except (TypeError, ValueError):
                    target_collections = {}
                section = "新番" if ANILIST_SEASONAL_COLLECTION in target_collections else "经典"
                desired_prefix = f"STRM/动漫/{section}/"
                paths_match = bool(paths) and all(path.startswith(desired_prefix) for path in paths)
                if not paths or paths_match:
                    metadata["anime_directory_v1"] = True
                    metadata["anime_collection"] = section
                    item.extra_meta = json.dumps(
                        metadata, ensure_ascii=False, separators=(",", ":")
                    )
                else:
                    result.legacy_migration.append(
                        {
                            "media_item_id": item_id,
                            "title": item.title,
                            "old_paths": sorted(paths),
                            "new_root": f"STRM/动漫/{section}",
                        }
                    )
        result.resolved += 1

    result.migration_report = write_anime_migration_dry_run(settings, result.legacy_migration)
    await session.flush()
    return result
