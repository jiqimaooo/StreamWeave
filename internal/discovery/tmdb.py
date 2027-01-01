"""TMDB trending metadata and local Quark-share catalog matching."""

from __future__ import annotations

import json
import re
import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.paths import clean_media_title
from internal.discovery.resource_matching import normalize_resource_text
from internal.config.settings import Settings
from internal.db.models import (
    ItemStatus,
    MediaCredit,
    MediaEpisode,
    MediaItem,
    MediaPerson,
    MediaType,
)


FULL_METADATA_VERSION = 2
_BUSINESS_TZ = ZoneInfo("Asia/Shanghai")


def business_today() -> date:
    """Return today's business calendar date in Asia/Shanghai regardless of container TZ."""
    return datetime.now(_BUSINESS_TZ).date()


def _key(value: str) -> str:
    return normalize_resource_text(value)


def tmdb_media_type(value: MediaType | str, extra_meta: dict | str | None = None) -> str:
    """Map StreamWeave media categories to the two TMDB detail endpoints."""
    raw = value.value if isinstance(value, MediaType) else str(value)
    if raw in {MediaType.tv.value, MediaType.anime.value}:
        return "tv"
    if raw == MediaType.documentary.value:
        meta: dict = {}
        if isinstance(extra_meta, dict):
            meta = extra_meta
        elif isinstance(extra_meta, str) and extra_meta.strip():
            try:
                parsed = json.loads(extra_meta)
                if isinstance(parsed, dict):
                    meta = parsed
            except (TypeError, ValueError):
                meta = {}
        kind = str(meta.get("tmdb_kind") or "").strip().lower()
        if kind in {"movie", "tv"}:
            return kind
        return "movie"
    if raw == MediaType.movie.value:
        return "movie"
    raise ValueError(f"Unsupported media type: {raw}")


REGION_BY_COUNTRY = {
    "CN": "中国",
    "HK": "中国",
    "TW": "中国",
    "US": "美国",
    "JP": "日本",
    "KR": "韩国",
    "GB": "英国",
    "FR": "法国",
    "DE": "德国",
    "IN": "印度",
    "TH": "泰国",
    "CA": "加拿大",
    "AU": "澳大利亚",
    "ES": "西班牙",
    "IT": "意大利",
    "RU": "俄罗斯",
}


def tmdb_image_url(path: str | None, size: str = "original") -> str | None:
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return path
    return f"https://image.tmdb.org/t/p/{size}/{path.lstrip('/')}"


def merge_language_fallback(primary: dict, fallback: dict) -> dict:
    """Fill missing localized text without replacing preferred-language values."""
    merged = dict(primary)
    for key in ("title", "name", "overview", "tagline"):
        if not str(merged.get(key) or "").strip() and fallback.get(key):
            merged[key] = fallback[key]
    return merged


def needs_language_fallback(details: dict) -> bool:
    return not str(details.get("overview") or "").strip()


def merge_episode_language_fallback(primary: dict, fallback: dict) -> dict:
    """Fill missing localized episode fields without replacing preferred text."""
    merged = dict(primary)
    fallback_by_number = {
        int(row.get("episode_number") or 0): row
        for row in (fallback.get("episodes") or [])
        if int(row.get("episode_number") or 0) > 0
    }
    episodes = []
    for episode in primary.get("episodes") or []:
        merged_episode = dict(episode)
        fallback_episode = fallback_by_number.get(
            int(merged_episode.get("episode_number") or 0), {}
        )
        for key in ("name", "overview", "still_path", "air_date"):
            if not merged_episode.get(key) and fallback_episode.get(key):
                merged_episode[key] = fallback_episode[key]
        episodes.append(merged_episode)
    merged["episodes"] = episodes
    return merged


def aired_episode_limits(details: dict) -> dict[int, int]:
    """Return the highest aired episode number for each regular season."""
    seasons = {
        int(season.get("season_number") or 0): int(
            season.get("episode_count") or 0
        )
        for season in (details.get("seasons") or [])
        if int(season.get("season_number") or 0) > 0
        and int(season.get("episode_count") or 0) > 0
    }
    status = str(details.get("status") or "").lower()
    if status in {"ended", "canceled"}:
        if seasons:
            return seasons
        total = int(details.get("number_of_episodes") or 0)
        return {1: total} if total > 0 else {}

    last = details.get("last_episode_to_air") or {}
    current_season = int(last.get("season_number") or 0)
    current_episode = int(last.get("episode_number") or 0)
    if current_season <= 0:
        # When the latest aired item is missing or an S00 special, fall back to
        # regular seasons whose air_date is already in the past (or non-future).
        today_str = business_today().isoformat()
        raw_regular = [
            season
            for season in (details.get("seasons") or [])
            if int(season.get("season_number") or 0) > 0
            and int(season.get("episode_count") or 0) > 0
        ]
        aired_regular = {
            int(season.get("season_number") or 0): int(season.get("episode_count") or 0)
            for season in raw_regular
            if season.get("air_date") and str(season.get("air_date")) <= today_str
        }
        if aired_regular:
            return aired_regular
        if status in {"planned", "in production"}:
            return {}
        # Only fall back to seasons without air_date if none of the known seasons
        # are explicitly scheduled in the future.
        has_future_only = bool(raw_regular) and all(
            bool(season.get("air_date")) and str(season.get("air_date")) > today_str
            for season in raw_regular
        )
        if has_future_only:
            return {}
        undated_regular = {
            int(season.get("season_number") or 0): int(season.get("episode_count") or 0)
            for season in raw_regular
            if not season.get("air_date")
        }
        if undated_regular:
            return undated_regular
        total = int(details.get("number_of_episodes") or 0)
        return {1: total} if total > 0 and seasons else {}
    if current_episode <= 0:
        return {}
    limits = {
        season_number: (
            current_episode
            if season_number == current_season
            else episode_count
        )
        for season_number, episode_count in seasons.items()
        if season_number <= current_season
    }
    limits[current_season] = current_episode
    return limits


def aired_episode_count(details: dict) -> int:
    """Count episodes that should exist now, excluding specials and future episodes."""
    limits = aired_episode_limits(details)
    if limits:
        return sum(limits.values())
    if str(details.get("status") or "").lower() in {"ended", "canceled"}:
        return int(details.get("number_of_episodes") or 0)
    return 0


def _parse_date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _names(rows: list[dict], key: str = "name") -> list[str]:
    return list(
        dict.fromkeys(
            str(row.get(key) or "").strip()
            for row in rows
            if str(row.get(key) or "").strip()
        )
    )


def _certification(media_type: str, details: dict) -> str | None:
    key = "release_dates" if media_type == "movie" else "content_ratings"
    rows = (details.get(key) or {}).get("results") or []
    for country in ("CN", "US", "HK", "TW"):
        region = next((row for row in rows if row.get("iso_3166_1") == country), None)
        if not region:
            continue
        if media_type == "movie":
            values = region.get("release_dates") or []
            value = next(
                (
                    str(row.get("certification") or "").strip()
                    for row in values
                    if str(row.get("certification") or "").strip()
                ),
                "",
            )
        else:
            value = str(region.get("rating") or "").strip()
        if value:
            return value
    return None


def metadata_from_details(media_type: str, details: dict) -> dict:
    countries = [
        str(row.get("iso_3166_1") or "")
        for row in (details.get("production_countries") or [])
        if row.get("iso_3166_1")
    ]
    if media_type == "tv":
        countries = [
            str(code) for code in (details.get("origin_country") or []) if code
        ] or countries
    region = next(
        (REGION_BY_COUNTRY[code] for code in countries if code in REGION_BY_COUNTRY),
        "其他",
    )
    alt_titles_raw = details.get("alternative_titles") or {}
    alt_names = list(
        dict.fromkeys(
            str(row.get("title") or row.get("name") or "").strip()
            for row in (
                alt_titles_raw.get("titles") or alt_titles_raw.get("results") or []
            )
            if isinstance(row, dict)
            and str(row.get("title") or row.get("name") or "").strip()
        )
    )[:30]
    season_summaries = [
        {
            "season_number": int(season.get("season_number") or 0),
            "episode_count": int(season.get("episode_count") or 0),
            "air_date": season.get("air_date"),
        }
        for season in (details.get("seasons") or [])
        if isinstance(season, dict) and season.get("season_number") is not None
    ]
    metadata = {
        "country_codes": countries,
        "region": region,
        "metadata_hydrated": True,
        "metadata_schema_version": FULL_METADATA_VERSION,
        **(
            {"original_title": details.get("original_title")}
            if details.get("original_title")
            else {}
        ),
        **(
            {"original_name": details.get("original_name")}
            if details.get("original_name")
            else {}
        ),
        **({"aliases": alt_names} if alt_names else {}),
        **(
            {"first_air_date": details.get("first_air_date")}
            if details.get("first_air_date")
            else {}
        ),
        **(
            {"release_date": details.get("release_date")}
            if details.get("release_date")
            else {}
        ),
        **({"seasons": season_summaries} if season_summaries else {}),
        "keywords": [
            str(row.get("name") or "").strip()
            for row in (
                (details.get("keywords") or {}).get(
                    "keywords" if media_type == "movie" else "results"
                )
                or []
            )
            if str(row.get("name") or "").strip()
        ],
        "videos": [
            {
                "site": row.get("site"),
                "key": row.get("key"),
                "type": row.get("type"),
                "name": row.get("name"),
            }
            for row in ((details.get("videos") or {}).get("results") or [])
            if row.get("key")
        ],
        **(
            {
                "expected_episode_count": aired_episode_count(details),
                "season_episode_counts": {
                    str(season): count
                    for season, count in aired_episode_limits(details).items()
                },
                "series_status": details.get("status"),
            }
            if media_type == "tv"
            else {}
        ),
    }
    return metadata


def apply_tmdb_details(item: MediaItem, details: dict) -> None:
    media_type = tmdb_media_type(item.media_type)
    previous_artwork = (item.poster_path, item.backdrop_path)
    item.title = (
        details.get("title")
        or details.get("name")
        or item.title
    )
    item.original_title = (
        details.get("original_title")
        or details.get("original_name")
        or item.original_title
    )
    item.overview = details.get("overview") or item.overview
    item.tagline = str(details.get("tagline") or "").strip() or None
    item.premiere_date = _parse_date(
        details.get("release_date") or details.get("first_air_date")
    )
    if item.premiere_date:
        item.year = item.premiere_date.year
    item.genres = json.dumps(
        _names(details.get("genres") or []),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    country_rows = details.get("production_countries") or []
    country_names = _names(country_rows)
    if media_type == "tv" and not country_names:
        country_names = [
            str(code) for code in (details.get("origin_country") or []) if code
        ]
    item.countries = json.dumps(
        country_names, ensure_ascii=False, separators=(",", ":")
    )
    item.studios = json.dumps(
        _names(details.get("production_companies") or []),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    item.rating = (
        float(details["vote_average"])
        if details.get("vote_average") is not None
        else None
    )
    item.vote_count = (
        int(details["vote_count"])
        if details.get("vote_count") is not None
        else None
    )
    runtimes = [
        int(value)
        for value in (details.get("episode_run_time") or [])
        if int(value or 0) > 0
    ]
    runtime = int(details.get("runtime") or 0) or (runtimes[0] if runtimes else 0)
    item.runtime_minutes = runtime or None
    item.certification = _certification(media_type, details)
    item.original_language = str(details.get("original_language") or "").strip() or None
    external_ids = {
        str(key): value
        for key, value in (details.get("external_ids") or {}).items()
        if value not in (None, "")
    }
    item.external_ids = json.dumps(
        external_ids, ensure_ascii=False, separators=(",", ":")
    )
    item.poster_path = tmdb_image_url(details.get("poster_path")) or item.poster_path
    item.backdrop_path = (
        tmdb_image_url(details.get("backdrop_path")) or item.backdrop_path
    )
    raw_meta = {}
    if item.extra_meta:
        try:
            raw_meta = json.loads(item.extra_meta)
        except (TypeError, ValueError):
            raw_meta = {}
    raw_meta.update(metadata_from_details(media_type, details))
    raw_meta.pop("metadata_unavailable", None)
    if previous_artwork != (item.poster_path, item.backdrop_path):
        raw_meta["artwork_cached"] = False
    item.extra_meta = json.dumps(raw_meta, ensure_ascii=False, separators=(",", ":"))


def _person_payload(raw: dict) -> tuple[str, str, str | None, str | None] | None:
    person_id = raw.get("id")
    name = str(raw.get("name") or "").strip()
    if person_id is None or not name:
        return None
    return (
        str(person_id),
        name,
        str(raw.get("original_name") or "").strip() or None,
        str(raw.get("profile_path") or "").strip() or None,
    )


def _credit_signature_sort_key(row: tuple[object, ...]) -> tuple[str, ...]:
    """Sort credit signatures without comparing optional fields directly."""
    return tuple("" if value is None else str(value) for value in row)


async def _replace_credits(
    session: AsyncSession,
    *,
    owner: MediaItem | MediaEpisode,
    rows: list[tuple[dict, str, str | None, int]],
) -> None:
    if isinstance(owner, MediaItem):
        owner_filter = MediaCredit.media_item_id == owner.id
        owner_values = {"media_item_id": owner.id, "episode_id": None}
    else:
        owner_filter = MediaCredit.episode_id == owner.id
        owner_values = {"media_item_id": None, "episode_id": owner.id}

    seen: set[tuple[str, str, str | None]] = set()
    normalized: list[tuple[str, str, str | None, int, str, str | None, str | None]] = []
    for raw, credit_type, role_name, order in rows:
        person_payload = _person_payload(raw)
        if person_payload is None:
            continue
        person_id, name, original_name, profile_path = person_payload
        dedupe_key = (person_id, credit_type, role_name)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized.append(
            (
                person_id,
                credit_type,
                role_name,
                order,
                name,
                original_name,
                profile_path,
            )
        )

    existing = (
        await session.execute(
            select(MediaCredit, MediaPerson)
            .join(MediaPerson, MediaPerson.tmdb_id == MediaCredit.person_id)
            .where(owner_filter)
        )
    ).all()
    existing_signature = sorted(
        [
            (
                credit.person_id,
                credit.credit_type,
                credit.role_name,
                credit.display_order,
                person.name,
                person.original_name,
                person.profile_path,
            )
            for credit, person in existing
        ],
        key=_credit_signature_sort_key,
    )
    if existing_signature == sorted(normalized, key=_credit_signature_sort_key):
        return

    await session.execute(delete(MediaCredit).where(owner_filter))
    for (
        person_id,
        credit_type,
        role_name,
        order,
        name,
        original_name,
        profile_path,
    ) in normalized:
        person = await session.get(MediaPerson, person_id)
        if person is None:
            person = MediaPerson(tmdb_id=person_id, name=name)
            session.add(person)
        person.name = name
        person.original_name = original_name
        person.profile_path = profile_path
        session.add(
            MediaCredit(
                **owner_values,
                person_id=person_id,
                credit_type=credit_type,
                role_name=role_name,
                display_order=order,
            )
        )
    await session.flush()


def _item_credit_rows(details: dict) -> list[tuple[dict, str, str | None, int]]:
    credits = details.get("credits") or {}
    rows = [
        (raw, "cast", str(raw.get("character") or "").strip() or None, index)
        for index, raw in enumerate(credits.get("cast") or [])
    ]
    for index, raw in enumerate(credits.get("crew") or []):
        job = str(raw.get("job") or "")
        if job == "Director":
            rows.append((raw, "director", None, index))
        elif raw.get("department") == "Writing" or job in {
            "Writer",
            "Screenplay",
            "Teleplay",
            "Story",
        }:
            rows.append((raw, "writer", job, index))
    rows.extend(
        (raw, "writer", "Creator", index)
        for index, raw in enumerate(details.get("created_by") or [])
    )
    return rows


def _episode_credit_rows(details: dict) -> list[tuple[dict, str, str | None, int]]:
    rows = [
        (raw, "guest", str(raw.get("character") or "").strip() or None, index)
        for index, raw in enumerate(details.get("guest_stars") or [])
    ]
    for index, raw in enumerate(details.get("crew") or []):
        job = str(raw.get("job") or "")
        if job == "Director":
            rows.append((raw, "director", None, index))
        elif raw.get("department") == "Writing" or job in {
            "Writer",
            "Screenplay",
            "Teleplay",
            "Story",
        }:
            rows.append((raw, "writer", job, index))
    return rows


async def persist_tmdb_metadata(
    session: AsyncSession,
    item: MediaItem,
    details: dict,
) -> None:
    """Persist the complete reusable item metadata and structured credits."""
    apply_tmdb_details(item, details)
    await _replace_credits(session, owner=item, rows=_item_credit_rows(details))


async def persist_episode_metadata(
    session: AsyncSession,
    episode: MediaEpisode,
    details: dict,
) -> None:
    """Persist localized episode metadata and episode-scoped credits."""
    episode.title = details.get("name") or episode.title
    episode.overview = details.get("overview") or episode.overview
    episode.air_date = _parse_date(details.get("air_date"))
    episode.runtime_minutes = int(details.get("runtime") or 0) or None
    episode.rating = (
        float(details["vote_average"])
        if details.get("vote_average") is not None
        else None
    )
    episode.vote_count = (
        int(details["vote_count"])
        if details.get("vote_count") is not None
        else None
    )
    episode.still_path = details.get("still_path") or None
    episode.tmdb_id = str(details["id"]) if details.get("id") else None
    await _replace_credits(
        session, owner=episode, rows=_episode_credit_rows(details)
    )


async def clear_episode_metadata(
    session: AsyncSession,
    item: MediaItem,
) -> None:
    """Remove episode metadata tied to an obsolete series match."""
    episodes = list(
        (
            await session.execute(
                select(MediaEpisode).where(MediaEpisode.media_item_id == item.id)
            )
        ).scalars()
    )
    episode_ids = [episode.id for episode in episodes]
    if episode_ids:
        await session.execute(
            delete(MediaCredit).where(MediaCredit.episode_id.in_(episode_ids))
        )
    for episode in episodes:
        episode.title = None
        episode.overview = None
        episode.air_date = None
        episode.runtime_minutes = None
        episode.rating = None
        episode.vote_count = None
        episode.still_path = None
        episode.tmdb_id = None
    await session.flush()


async def clear_tmdb_metadata(session: AsyncSession, item: MediaItem) -> None:
    """Clear fields owned by an obsolete TMDB match while preserving local policy."""
    await session.execute(
        delete(MediaCredit).where(MediaCredit.media_item_id == item.id)
    )
    for field in (
        "original_title",
        "overview",
        "tagline",
        "premiere_date",
        "genres",
        "countries",
        "studios",
        "rating",
        "vote_count",
        "runtime_minutes",
        "certification",
        "original_language",
        "external_ids",
        "poster_path",
        "backdrop_path",
    ):
        setattr(item, field, None)
    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    for key in (
        "country_codes",
        "region",
        "metadata_hydrated",
        "metadata_schema_version",
        "metadata_unavailable",
        "keywords",
        "videos",
        "expected_episode_count",
        "season_episode_counts",
        "series_status",
        "series_complete",
        "aired_episode_count",
        "episode_metadata_schema_version",
        "aliases",
        "seasons",
        "first_air_date",
        "release_date",
        "tmdb_kind",
    ):
        metadata.pop(key, None)
    item.extra_meta = json.dumps(
        metadata, ensure_ascii=False, separators=(",", ":")
    )
    await clear_episode_metadata(session, item)


@dataclass
class MatchResult:
    trending: int = 0
    matched: int = 0


class TMDBClient:
    BASE = "https://api.themoviedb.org/3"

    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.settings.tmdb_read_access_token or self.settings.tmdb_api_key)

    @staticmethod
    def _append_to_response(media_type: str) -> str:
        if media_type == "movie":
            return "credits,external_ids,release_dates,alternative_titles,keywords,videos"
        if media_type == "tv":
            return "credits,external_ids,content_ratings,alternative_titles,keywords,videos"
        raise ValueError("media_type must be movie or tv")

    def _movie_is_available(self, release_date: str, *, today: date | None = None) -> bool:
        """Exclude unreleased and current theatrical-window movies."""
        try:
            released = date.fromisoformat(release_date)
        except (TypeError, ValueError):
            return False
        cutoff = (today or business_today()) - timedelta(
            days=max(0, self.settings.tmdb_movie_release_delay_days)
        )
        return released <= cutoff

    @staticmethod
    def _tv_is_available(first_air_date: str, *, today: date | None = None) -> bool:
        try:
            first_aired = date.fromisoformat(first_air_date)
        except (TypeError, ValueError):
            return False
        return first_aired <= (today or business_today())

    async def trending(self, media_type: str, *, pages: int = 1) -> list[dict]:
        if media_type not in {"movie", "tv"}:
            raise ValueError("media_type must be movie or tv")
        if not self.configured:
            raise RuntimeError("TMDB credentials are not configured")
        rows: list[dict] = []
        headers = {}
        if self.settings.tmdb_read_access_token:
            headers["Authorization"] = f"Bearer {self.settings.tmdb_read_access_token}"
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=20,
            transport=self.transport,
        ) as client:
            for page in range(1, max(1, min(pages, 10)) + 1):
                params = {"language": self.settings.tmdb_language, "page": page}
                if self.settings.tmdb_api_key:
                    params["api_key"] = self.settings.tmdb_api_key
                response = await client.get(
                    f"/trending/{media_type}/week",
                    params=params,
                )
                response.raise_for_status()
                for raw in response.json().get("results") or []:
                    date = raw.get("release_date") or raw.get("first_air_date") or ""
                    if media_type == "movie" and not self._movie_is_available(date):
                        continue
                    if media_type == "tv" and not self._tv_is_available(date):
                        continue
                    rows.append(
                        {
                            "tmdb_id": str(raw["id"]),
                            "media_type": media_type,
                            "title": raw.get("title") or raw.get("name") or "",
                            "original_title": raw.get("original_title")
                            or raw.get("original_name"),
                            "year": int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None,
                            "overview": raw.get("overview"),
                            "popularity": raw.get("popularity") or 0,
                            "rank": len(rows) + 1,
                        }
                    )
        return rows

    async def search(
        self, media_type: str, title: str, year: int | None = None
    ) -> list[dict]:
        if media_type not in {"movie", "tv"}:
            raise ValueError("media_type must be movie or tv")
        headers = {}
        if self.settings.tmdb_read_access_token:
            headers["Authorization"] = f"Bearer {self.settings.tmdb_read_access_token}"
        params: dict[str, object] = {
            "language": self.settings.tmdb_language,
            "query": title,
            "include_adult": "false",
        }
        if year:
            params["year" if media_type == "movie" else "first_air_date_year"] = year
        if self.settings.tmdb_api_key:
            params["api_key"] = self.settings.tmdb_api_key
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=20,
            transport=self.transport,
        ) as client:
            response = await client.get(f"/search/{media_type}", params=params)
            response.raise_for_status()
            return list(response.json().get("results") or [])

    async def details(self, media_type: str, tmdb_id: str) -> dict:
        if media_type not in {"movie", "tv"}:
            raise ValueError("media_type must be movie or tv")
        headers = {}
        if self.settings.tmdb_read_access_token:
            headers["Authorization"] = f"Bearer {self.settings.tmdb_read_access_token}"
        params = {
            "language": self.settings.tmdb_language,
            "append_to_response": self._append_to_response(media_type),
        }
        if self.settings.tmdb_api_key:
            params["api_key"] = self.settings.tmdb_api_key
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=20,
            transport=self.transport,
        ) as client:
            response = await client.get(f"/{media_type}/{tmdb_id}", params=params)
            response.raise_for_status()
            details = response.json()
            if (
                self.settings.tmdb_language.lower() != "en-us"
                and needs_language_fallback(details)
            ):
                fallback_params = {**params, "language": "en-US"}
                try:
                    fallback = await client.get(
                        f"/{media_type}/{tmdb_id}", params=fallback_params
                    )
                    fallback.raise_for_status()
                    details = merge_language_fallback(details, fallback.json())
                except httpx.HTTPError:
                    pass
            return details

    async def season_details(self, tmdb_id: str, season_number: int) -> dict:
        """Fetch localized episode metadata, filling missing text from English."""
        if not self.configured:
            raise RuntimeError("TMDB credentials are not configured")
        headers = {}
        if self.settings.tmdb_read_access_token:
            headers["Authorization"] = f"Bearer {self.settings.tmdb_read_access_token}"
        params = {"language": self.settings.tmdb_language}
        if self.settings.tmdb_api_key:
            params["api_key"] = self.settings.tmdb_api_key
        path = f"/tv/{tmdb_id}/season/{season_number}"
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=20,
            transport=self.transport,
        ) as client:
            response = await client.get(path, params=params)
            response.raise_for_status()
            details = response.json()
            episodes = details.get("episodes") or []
            needs_fallback = any(
                not str(row.get("name") or "").strip()
                or not str(row.get("overview") or "").strip()
                for row in episodes
            )
            if self.settings.tmdb_language.lower() != "en-us" and needs_fallback:
                fallback_params = {**params, "language": "en-US"}
                try:
                    fallback = await client.get(path, params=fallback_params)
                    fallback.raise_for_status()
                    details = merge_episode_language_fallback(
                        details, fallback.json()
                    )
                except httpx.HTTPError:
                    pass
            return details

    async def details_many(
        self,
        rows: list[tuple[str, str]],
        *,
        concurrency: int = 8,
    ) -> dict[tuple[str, str], dict | Exception]:
        """Fetch a metadata batch through one pooled client."""
        headers = {}
        if self.settings.tmdb_read_access_token:
            headers["Authorization"] = f"Bearer {self.settings.tmdb_read_access_token}"
        params = {"language": self.settings.tmdb_language}
        if self.settings.tmdb_api_key:
            params["api_key"] = self.settings.tmdb_api_key
        semaphore = asyncio.Semaphore(max(1, concurrency))
        results: dict[tuple[str, str], dict | Exception] = {}
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=20,
            transport=self.transport,
        ) as client:
            async def fetch(media_type: str, tmdb_id: str) -> None:
                key = (media_type, tmdb_id)
                try:
                    request_media_type = tmdb_media_type(media_type)
                    request_params = {
                        **params,
                        "append_to_response": self._append_to_response(
                            request_media_type
                        ),
                    }
                    async with semaphore:
                        response = await client.get(
                            f"/{request_media_type}/{tmdb_id}",
                            params=request_params,
                        )
                    response.raise_for_status()
                    details = response.json()
                    if (
                        self.settings.tmdb_language.lower() != "en-us"
                        and needs_language_fallback(details)
                    ):
                        fallback_params = {**request_params, "language": "en-US"}
                        try:
                            async with semaphore:
                                fallback = await client.get(
                                    f"/{request_media_type}/{tmdb_id}",
                                    params=fallback_params,
                                )
                            fallback.raise_for_status()
                            details = merge_language_fallback(
                                details, fallback.json()
                            )
                        except httpx.HTTPError:
                            pass
                    results[key] = details
                except Exception as exc:  # noqa: BLE001
                    results[key] = exc

            await asyncio.gather(*(fetch(*row) for row in rows))
        return results


async def persist_existing_episode_metadata(
    session: AsyncSession,
    client: TMDBClient,
    item: MediaItem,
) -> list[str]:
    """Fetch and persist metadata for every episode already owned by an item."""
    if tmdb_media_type(item.media_type) != "tv" or not item.tmdb_id:
        return []

    episodes = list(
        (
            await session.execute(
                select(MediaEpisode)
                .where(MediaEpisode.media_item_id == item.id)
                .order_by(
                    MediaEpisode.season_number,
                    MediaEpisode.episode_number,
                )
            )
        ).scalars()
    )
    by_season: dict[int, list[MediaEpisode]] = {}
    for episode in episodes:
        by_season.setdefault(episode.season_number, []).append(episode)

    try:
        metadata = json.loads(item.extra_meta or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}

    now_utc = datetime.now(timezone.utc)
    previously_missing: set[str] = set()
    checked_at_raw = metadata.get("missing_tmdb_episodes_checked_at")
    if checked_at_raw:
        try:
            checked_at = datetime.fromisoformat(str(checked_at_raw))
            if checked_at.tzinfo is None:
                checked_at = checked_at.replace(tzinfo=timezone.utc)
            if now_utc - checked_at < timedelta(days=7):
                previously_missing = {
                    str(code)
                    for code in (metadata.get("missing_tmdb_episodes") or [])
                    if code
                }
        except ValueError:
            previously_missing = set()

    errors: list[str] = []
    network_errors: list[str] = []
    observed_missing: set[str] = set()
    for season_number, season_episodes in by_season.items():
        pending_episodes = [
            ep
            for ep in season_episodes
            if f"S{season_number:02d}E{ep.episode_number:02d}" not in previously_missing
        ]
        if not pending_episodes:
            observed_missing.update(
                f"S{season_number:02d}E{ep.episode_number:02d}"
                for ep in season_episodes
            )
            continue
        try:
            season_details = await client.season_details(
                str(item.tmdb_id), season_number
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"S{season_number:02d}: {str(exc).strip() or type(exc).__name__}"
            errors.append(msg)
            network_errors.append(msg)
            continue
        details_by_number = {
            int(raw.get("episode_number") or 0): raw
            for raw in (season_details.get("episodes") or [])
            if int(raw.get("episode_number") or 0) > 0
        }
        for episode in season_episodes:
            code = f"S{season_number:02d}E{episode.episode_number:02d}"
            details = details_by_number.get(episode.episode_number)
            if details is None:
                observed_missing.add(code)
                if code not in previously_missing:
                    errors.append(f"{code}: TMDB 暂未收录该集信息（多为新集尚未更新，已保留本地文件）")
                continue
            await persist_episode_metadata(session, episode, details)

    if observed_missing:
        metadata["missing_tmdb_episodes"] = sorted(observed_missing)[:200]
        if not previously_missing or not observed_missing.issubset(previously_missing):
            metadata["missing_tmdb_episodes_checked_at"] = now_utc.isoformat()
    else:
        metadata.pop("missing_tmdb_episodes", None)
        metadata.pop("missing_tmdb_episodes_checked_at", None)

    if network_errors or errors:
        metadata.pop("episode_metadata_schema_version", None)
    else:
        metadata["episode_metadata_schema_version"] = FULL_METADATA_VERSION
    item.extra_meta = json.dumps(
        metadata, ensure_ascii=False, separators=(",", ":")
    )
    await session.flush()
    return errors


async def hydrate_tmdb_metadata(
    session: AsyncSession,
    client: TMDBClient,
    item: MediaItem,
    *,
    details: dict | None = None,
) -> list[str]:
    """Apply one reusable full-metadata workflow to item and episode records."""
    if not item.tmdb_id:
        raise ValueError("Media item has no TMDB ID")
    resolved = details or await client.details(
        tmdb_media_type(item.media_type), str(item.tmdb_id)
    )
    await persist_tmdb_metadata(session, item, resolved)
    return await persist_existing_episode_metadata(session, client, item)


async def match_trending_catalog(
    session: AsyncSession, client: TMDBClient, *, pages: int = 2
) -> MatchResult:
    trending = (await client.trending("movie", pages=pages)) + (
        await client.trending("tv", pages=pages)
    )
    lookup: dict[str, list[dict]] = {}
    for row in trending:
        for title in (row["title"], row.get("original_title")):
            if title and _key(title):
                lookup.setdefault(_key(title), []).append(row)

    items = (
        await session.execute(
            select(MediaItem).where(
                MediaItem.tmdb_id.is_(None),
                MediaItem.status != ItemStatus.invalid,
            )
        )
    ).scalars().all()
    result = MatchResult(trending=len(trending))
    matched_items: list[MediaItem] = []
    for item in items:
        candidates = lookup.get(_key(clean_media_title(item.title, item.year))) or []
        candidates = [row for row in candidates
                      if tmdb_media_type(row["media_type"]) == tmdb_media_type(item.media_type)]
        if item.year:
            candidates = [row for row in candidates if row.get("year") == item.year]
        candidates = list({str(row["tmdb_id"]): row for row in candidates}.values())
        if len(candidates) != 1:
            continue
        row = candidates[0]
        item.tmdb_id = row["tmdb_id"]
        item.title = row["title"]
        item.original_title = row.get("original_title")
        item.year = row.get("year") or item.year
        item.overview = row.get("overview") or item.overview
        matched_items.append(item)

    if matched_items:
        prefetched: dict[tuple[str, str], dict | Exception] = {}
        details_many_fn = getattr(client, "details_many", None)
        if callable(details_many_fn):
            unique_keys = list(
                dict.fromkeys(
                    (tmdb_media_type(item.media_type), str(item.tmdb_id))
                    for item in matched_items
                )
            )
            prefetched = await details_many_fn(unique_keys, concurrency=8)
        for item in matched_items:
            dkey = (tmdb_media_type(item.media_type), str(item.tmdb_id))
            resolved = prefetched.get(dkey)
            if isinstance(resolved, dict) and resolved:
                await hydrate_tmdb_metadata(session, client, item, details=resolved)
            elif not isinstance(resolved, Exception):
                await hydrate_tmdb_metadata(session, client, item)
            result.matched += 1
    await session.flush()
    return result
