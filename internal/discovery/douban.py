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
        if media_type not in {"movie", "tv"}:
            raise ValueError("media_type must be movie or tv")
        requested = max(1, limit) if limit is not None else None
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
                    f"/rexxar/api/v2/subject/recent_hot/{media_type}",
                    params={
                        "start": start,
                        "limit": page_limit,
                        "category": "热门" if media_type == "movie" else "tv",
                        "type": "全部" if media_type == "movie" else "tv",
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
                    rows.append(
                        {
                            "douban_id": douban_id,
                            "media_type": media_type,
                            "title": title,
                            "year": int(year_match.group(1)) if year_match else None,
                            "rank": start + offset,
                            "rating": rating.get("value") or 0,
                            "poster": (raw.get("pic") or {}).get("large"),
                        }
                    )
                start += len(page)
                total = int(payload.get("total") or start)
                if not page or start >= total or (requested and start >= requested):
                    break
        return rows
