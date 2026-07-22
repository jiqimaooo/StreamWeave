"""TMDB trending metadata and local Quark-share catalog matching."""

from __future__ import annotations

import re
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
            return response.json()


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
