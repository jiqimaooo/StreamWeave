"""Read Douban's public recent-hot movie and TV lists."""

from __future__ import annotations

import re

import httpx

from internal.config.settings import Settings


class DoubanClient:
    BASE = "https://m.douban.com"

    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.transport = transport

    async def hot(self, media_type: str, *, limit: int | None = None) -> list[dict]:
        if media_type not in {"movie", "tv", "show"}:
            raise ValueError("media_type must be movie, tv, or show")
        requested = max(1, limit) if limit is not None else None
        endpoint_type = "movie" if media_type == "movie" else "tv"
        if media_type == "movie":
            category, query_type = "热门", "全部"
        elif media_type == "show":
            category, query_type = "show", "show"
        else:
            category, query_type = "tv", "tv"
        output_media_type = "movie" if media_type == "movie" else "tv"
        start = 0
        rows: list[dict] = []
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; StreamWeave/1.0)",
                "Referer": "https://m.douban.com/",
                "Accept": "application/json",
            },
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            while True:
                page_limit = min(50, requested - start) if requested else 50
                response = await client.get(
                    f"/rexxar/api/v2/subject/recent_hot/{endpoint_type}",
                    params={
                        "start": start,
                        "limit": page_limit,
                        "category": category,
                        "type": query_type,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                page = payload.get("items") or []
                for offset, raw in enumerate(page, start=1):
                    title = str(raw.get("title") or "").strip()
                    douban_id = str(raw.get("id") or "").strip()
                    if not title or not douban_id:
                        continue
                    subtitle = str(raw.get("card_subtitle") or "")
                    year_match = re.match(r"\s*((?:19|20)\d{2})\b", subtitle)
                    rating = raw.get("rating") or {}
                    row = {
                        "douban_id": douban_id,
                        "media_type": output_media_type,
                        "title": title,
                        "year": int(year_match.group(1)) if year_match else None,
                        "rank": start + offset,
                        "rating": rating.get("value") or 0,
                        "poster": (raw.get("pic") or {}).get("large"),
                    }
                    if media_type == "show":
                        row["content_kind"] = "variety"
                    rows.append(row)
                start += len(page)
                total = int(payload.get("total") or start)
                if not page or start >= total or (requested and start >= requested):
                    break
        return rows

    async def hot_variety(self, *, limit: int | None = None) -> list[dict]:
        """Read Douban's public recent-hot variety show list."""
        return await self.hot("show", limit=limit)

    async def top250(self, *, limit: int = 250) -> list[dict]:
        """Read Douban's official movie Top 250 collection in ranked order."""
        requested = max(1, min(limit, 250))
        start = 0
        rows: list[dict] = []
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; StreamWeave/1.0)",
                "Referer": "https://m.douban.com/",
                "Accept": "application/json",
            },
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            while start < requested:
                response = await client.get(
                    "/rexxar/api/v2/subject_collection/movie_top250/items",
                    params={
                        "start": start,
                        "count": min(50, requested - start),
                        "items_only": "1",
                    },
                )
                response.raise_for_status()
                payload = response.json()
                page = payload.get("subject_collection_items") or []
                for offset, raw in enumerate(page, start=1):
                    title = str(raw.get("title") or "").strip()
                    douban_id = str(raw.get("id") or "").strip()
                    if not title or not douban_id:
                        continue
                    subtitle = str(raw.get("card_subtitle") or "")
                    year_match = re.match(r"\s*((?:19|20)\d{2})\b", subtitle)
                    rating = raw.get("rating") or {}
                    rows.append(
                        {
                            "douban_id": douban_id,
                            "media_type": "movie",
                            "title": title,
                            "year": int(year_match.group(1)) if year_match else None,
                            "rank": int(raw.get("rank") or start + offset),
                            "rating": rating.get("value") or 0,
                            "poster": raw.get("cover_url")
                            or (raw.get("pic") or {}).get("large"),
                        }
                    )
                start += len(page)
                total = min(int(payload.get("total") or start), requested)
                if not page or start >= total:
                    break
        return rows

    async def aliases(self, douban_id: str, *, media_type: str = "movie") -> list[str]:
        """Return Douban-provided original and alternative titles."""
        endpoint = "tv" if media_type in {"tv", "show"} else "movie"
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; StreamWeave/1.0)",
                "Referer": "https://m.douban.com/",
                "Accept": "application/json",
            },
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            response = await client.get(f"/rexxar/api/v2/{endpoint}/{douban_id}")
            response.raise_for_status()
            payload = response.json()
        values = [payload.get("original_title"), *(payload.get("aka") or [])]
        return list(
            dict.fromkeys(
                str(value).strip() for value in values if str(value or "").strip()
            )
        )
