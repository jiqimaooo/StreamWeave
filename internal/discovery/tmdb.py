"""TMDB trending metadata and local Quark-share catalog matching."""

from __future__ import annotations

import json
import re
import asyncio
from dataclasses import dataclass
from datetime import date, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.paths import clean_media_title
from internal.config.settings import Settings
from internal.db.models import MediaItem, MediaType


def _key(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.lower())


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
    if current_season <= 0 or current_episode <= 0:
        return {}
    return {
        season_number: (
            current_episode
            if season_number == current_season
            else episode_count
        )
        for season_number, episode_count in seasons.items()
        if season_number <= current_season
    } or {current_season: current_episode}


def aired_episode_count(details: dict) -> int:
    """Count episodes that should exist now, excluding specials and future episodes."""
    if str(details.get("status") or "").lower() in {"ended", "canceled"}:
        return int(details.get("number_of_episodes") or 0)
    last = details.get("last_episode_to_air") or {}
    current_season = int(last.get("season_number") or 0)
    current_episode = int(last.get("episode_number") or 0)
    if current_season <= 0:
        return 0
    completed = sum(
        int(season.get("episode_count") or 0)
        for season in (details.get("seasons") or [])
        if 0 < int(season.get("season_number") or 0) < current_season
    )
    return completed + current_episode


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
    return {
        "country_codes": countries,
        "region": region,
        "metadata_hydrated": True,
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


def apply_tmdb_details(item: MediaItem, details: dict) -> None:
    media_type = "tv" if item.media_type == MediaType.anime else item.media_type.value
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

    def _movie_is_available(self, release_date: str, *, today: date | None = None) -> bool:
        """Exclude unreleased and current theatrical-window movies."""
        try:
            released = date.fromisoformat(release_date)
        except (TypeError, ValueError):
            return False
        cutoff = (today or date.today()) - timedelta(
            days=max(0, self.settings.tmdb_movie_release_delay_days)
        )
        return released <= cutoff

    @staticmethod
    def _tv_is_available(first_air_date: str, *, today: date | None = None) -> bool:
        try:
            first_aired = date.fromisoformat(first_air_date)
        except (TypeError, ValueError):
            return False
        return first_aired <= (today or date.today())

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
        params = {"language": self.settings.tmdb_language}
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
                    async with semaphore:
                        response = await client.get(
                            f"/{media_type}/{tmdb_id}", params=params
                        )
                    response.raise_for_status()
                    details = response.json()
                    if (
                        self.settings.tmdb_language.lower() != "en-us"
                        and needs_language_fallback(details)
                    ):
                        fallback_params = {**params, "language": "en-US"}
                        try:
                            async with semaphore:
                                fallback = await client.get(
                                    f"/{media_type}/{tmdb_id}",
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


async def match_trending_catalog(
    session: AsyncSession, client: TMDBClient, *, pages: int = 2
) -> MatchResult:
    trending = (await client.trending("movie", pages=pages)) + (
        await client.trending("tv", pages=pages)
    )
    lookup: dict[str, list[dict]] = {}
    for row in trending:
        for title in (row["title"], row.get("original_title")):
            if title:
                lookup.setdefault(_key(title), []).append(row)

    items = (await session.execute(select(MediaItem))).scalars().all()
    result = MatchResult(trending=len(trending))
    for item in items:
        if item.tmdb_id:
            continue
        candidates = lookup.get(_key(clean_media_title(item.title, item.year))) or []
        if item.year:
            candidates = [row for row in candidates if not row["year"] or row["year"] == item.year]
        if len(candidates) != 1:
            continue
        row = candidates[0]
        item.tmdb_id = row["tmdb_id"]
        item.title = row["title"]
        item.original_title = row.get("original_title")
        item.year = row.get("year") or item.year
        item.overview = row.get("overview") or item.overview
        item.media_type = MediaType(row["media_type"])
        result.matched += 1
    await session.flush()
    return result
