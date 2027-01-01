"""Read Douban's public lists and personal wish lists."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import json
import re
import secrets
import string
from typing import Any
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from internal.config.settings import Settings

_DOUBAN_TZ = ZoneInfo("Asia/Shanghai")
_DOUBAN_UID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DOUBAN_PEOPLE_PATH_RE = re.compile(r"/people/([^/?#]+)", re.I)
_SUBJECT_ID_RE = re.compile(r"movie\.douban\.com/subject/(\d+)", re.I)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_TV_HINT_RE = re.compile(
    r"(?:第\s*[0-9一二两三四五六七八九十百]+\s*[季部辑]|全\s*\d+\s*集|更新至\d+集|\bSeason\s*\d+\b)",
    re.I,
)
_WEB_TOTAL_RE = re.compile(r"想看的电影\s*[\(（]\s*(\d+)\s*[\)）]")


def normalize_douban_user_id(raw: str | None) -> str:
    """Extract and validate a clean Douban user ID from a raw UID or profile URL."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" in text or "douban.com/" in text.lower():
        parsed = urlsplit(text if "://" in text else f"https://{text}")
        match = _DOUBAN_PEOPLE_PATH_RE.search(parsed.path or "")
        if not match:
            raise ValueError("无法从豆瓣个人主页链接中解析用户 ID，请填写纯 ID 或类似 https://www.douban.com/people/你的ID/")
        text = match.group(1).strip()
    else:
        text = text.strip("/")
    if not _DOUBAN_UID_RE.fullmatch(text) or text in {".", ".."}:
        raise ValueError("豆瓣用户 ID 格式无效，仅支持字母、数字、点、下划线与连字符")
    return text


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_aka(raw: Any) -> list[str]:
    """Normalize Douban 'aka' field safely without iterating strings character by character."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(v).strip() for v in raw if str(v or "").strip()]
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split("/") if p.strip()]
        return parts or ([raw.strip()] if raw.strip() else [])
    return []


def _is_within_wish_ghost_tolerance(fetched_count: int, total: int) -> bool:
    """Allow small Douban ghost/removed-item shortfall (<=5 items and <=5%) when end-of-list is reached."""
    if total < 0:
        return False
    if total == 0:
        return fetched_count == 0
    if fetched_count >= total:
        return True
    if fetched_count <= 0:
        return False
    max_gap = min(5, max(1, int(total * 0.05)))
    return (total - fetched_count) <= max_gap


def _parse_douban_datetime(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=_DOUBAN_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _random_bid() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(11))


def _normalize_cookie_header(cookie: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", str(cookie or "")).strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    return cleaned


@dataclass(frozen=True)
class DoubanWishEntry:
    douban_id: str
    title: str
    original_title: str | None = None
    year: int | None = None
    douban_type: str = "unknown"  # movie | tv | unknown
    douban_url: str | None = None
    poster_url: str | None = None
    wish_at: datetime | None = None


@dataclass
class DoubanWishFetchResult:
    items: list[DoubanWishEntry] = field(default_factory=list)
    total: int | None = None
    channel: str = ""
    is_complete_snapshot: bool = False
    auth_required: bool = False
    warnings: list[str] = field(default_factory=list)


class DoubanAuthError(RuntimeError):
    """Raised when Douban requires login or rejects an expired cookie."""


class DoubanClient:
    BASE = "https://m.douban.com"
    WEB_MOVIE_BASE = "https://movie.douban.com"
    WEB_BASE = "https://www.douban.com"

    def __init__(self, settings: Settings, transport=None, *, page_delay_seconds: float | None = None):
        self.settings = settings
        self.transport = transport
        if page_delay_seconds is not None:
            self.page_delay_seconds = max(0.0, float(page_delay_seconds))
        elif settings.app_env.strip().lower() == "test" or transport is not None:
            self.page_delay_seconds = 0.0
        else:
            self.page_delay_seconds = 0.45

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
                try:
                    payload = response.json()
                except ValueError:
                    if rows:
                        break
                    raise RuntimeError("豆瓣热门榜单返回非 JSON 响应，可能触发了反爬限制") from None
                if not isinstance(payload, dict):
                    if rows:
                        break
                    raise RuntimeError("豆瓣热门榜单返回结构异常")
                page = payload.get("items") or []
                if not isinstance(page, list):
                    break
                for offset, raw in enumerate(page, start=1):
                    if not isinstance(raw, dict):
                        continue
                    title = str(raw.get("title") or "").strip()
                    douban_id = str(raw.get("id") or "").strip()
                    if not title or not douban_id:
                        continue
                    subtitle = str(raw.get("card_subtitle") or "")
                    year_match = re.match(r"\s*((?:19|20)\d{2})\b", subtitle)
                    raw_rating = raw.get("rating")
                    if isinstance(raw_rating, dict):
                        rating_val = raw_rating.get("value") or 0
                    elif isinstance(raw_rating, (int, float)):
                        rating_val = raw_rating
                    else:
                        rating_val = 0
                    raw_pic = raw.get("pic")
                    if isinstance(raw_pic, dict):
                        poster_val = raw_pic.get("large") or raw_pic.get("normal")
                    elif isinstance(raw_pic, str):
                        poster_val = raw_pic.strip() or None
                    else:
                        poster_val = None
                    row = {
                        "douban_id": douban_id,
                        "media_type": output_media_type,
                        "title": title,
                        "year": int(year_match.group(1)) if year_match else None,
                        "rank": start + offset,
                        "rating": rating_val,
                        "poster": poster_val,
                    }
                    if media_type == "show":
                        row["content_kind"] = "variety"
                    rows.append(row)
                start += len(page)
                total = _safe_int(payload.get("total"), start) if payload.get("total") is not None else start
                if not page or start >= total or (requested and start >= requested):
                    break
        return rows

    async def hot_variety(self, *, limit: int | None = None) -> list[dict]:
        """Read Douban's public recent-hot variety show list."""
        return await self.hot("show", limit=limit)

    async def top250(self, *, limit: int = 250) -> list[dict]:
        """Read Douban's official movie Top 250 collection in ranked order."""
        return await self.subject_collection("movie_top250", media_type="movie", limit=min(limit, 250))

    async def subject_collection(
        self,
        collection_id: str,
        *,
        media_type: str = "movie",
        limit: int = 50,
    ) -> list[dict]:
        """Read a public Douban Rexxar subject_collection in ranked order."""
        cid = str(collection_id or "").strip()
        if not cid:
            raise ValueError("collection_id is required")
        default_media_type = "tv" if media_type in {"tv", "show"} else "movie"
        requested = max(1, min(int(limit), 250))
        start = 0
        rows: list[dict] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
                ),
                "Referer": "https://m.douban.com/",
                "Accept": "application/json",
            },
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            while start < requested:
                response = await client.get(
                    f"/rexxar/api/v2/subject_collection/{cid}/items",
                    params={
                        "start": start,
                        "count": min(50, requested - start),
                        "items_only": "1",
                    },
                )
                response.raise_for_status()
                try:
                    payload = response.json()
                except ValueError:
                    if rows:
                        break
                    raise RuntimeError(f"豆瓣榜单 {cid} 返回非 JSON 响应，可能触发了反爬限制") from None
                if not isinstance(payload, dict):
                    if rows:
                        break
                    raise RuntimeError(f"豆瓣榜单 {cid} 返回结构异常")
                page = payload.get("subject_collection_items") or []
                if not page:
                    break
                for offset, raw in enumerate(page, start=1):
                    if not isinstance(raw, dict):
                        continue
                    title = str(raw.get("title") or "").strip()
                    douban_id = str(raw.get("id") or "").strip()
                    if not title or not douban_id or douban_id in seen:
                        continue
                    seen.add(douban_id)
                    raw_type = str(raw.get("type") or "").strip().lower()
                    item_media_type = (
                        "tv"
                        if (bool(raw.get("is_tv")) or raw_type == "tv")
                        else ("movie" if raw_type == "movie" else default_media_type)
                    )
                    year: int | None = None
                    year_raw = str(raw.get("year") or "").strip()
                    if year_raw.isdigit() and len(year_raw) == 4:
                        year = int(year_raw)
                    else:
                        subtitle = str(raw.get("card_subtitle") or "")
                        year_match = _YEAR_RE.search(subtitle)
                        if year_match:
                            year = int(year_match.group(1))
                    rating = raw.get("rating") or {}
                    try:
                        rating_value = float(rating.get("value") or 0) if isinstance(rating, dict) else 0.0
                    except (TypeError, ValueError):
                        rating_value = 0.0
                    pic = raw.get("pic") or {}
                    poster = raw.get("cover_url") or (
                        (pic.get("large") or pic.get("normal")) if isinstance(pic, dict) else None
                    )
                    try:
                        rank = int(raw.get("rank") or (start + offset))
                    except (TypeError, ValueError):
                        rank = start + offset
                    rows.append(
                        {
                            "douban_id": douban_id,
                            "media_type": item_media_type,
                            "title": title,
                            "year": year,
                            "rank": rank,
                            "rating": rating_value,
                            "poster": str(poster).strip() if poster else None,
                        }
                    )
                start += len(page)
                raw_total = _safe_int(payload.get("total"), start) if payload.get("total") is not None else start
                total = min(raw_total, requested)
                if start >= total:
                    break
                if start < requested and self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)
        return rows

    async def recommend_high_score(
        self,
        media_type: str,
        *,
        selected_categories: dict[str, str],
        tags: str = "",
        limit: int = 30,
        min_score: int = 8,
        sort: str = "T",
    ) -> list[dict]:
        """Read high-score Douban movie/TV recommendations for curated genre/region charts."""
        endpoint = "tv" if media_type in {"tv", "show"} else "movie"
        output_media_type = "tv" if endpoint == "tv" else "movie"
        requested = max(1, min(int(limit), 200))
        start = 0
        rows: list[dict] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
                ),
                "Referer": "https://m.douban.com/",
                "Accept": "application/json",
            },
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            while len(rows) < requested:
                page_count = min(50, max(20, requested - len(rows) + 10))
                params: dict[str, Any] = {
                    "refresh": 0,
                    "start": start,
                    "count": page_count,
                    "selected_categories": json.dumps(selected_categories, ensure_ascii=False),
                    "sort": sort,
                    "score_range": f"{int(min_score)},10",
                }
                if tags:
                    params["tags"] = tags
                response = await client.get(
                    f"/rexxar/api/v2/{endpoint}/recommend",
                    params=params,
                )
                response.raise_for_status()
                try:
                    payload = response.json()
                except ValueError:
                    if rows:
                        break
                    raise RuntimeError("豆瓣高分推荐接口返回非 JSON 响应，可能触发了反爬限制") from None
                if not isinstance(payload, dict):
                    if rows:
                        break
                    raise RuntimeError("豆瓣高分推荐接口返回结构异常")
                page = payload.get("items") or []
                if not page:
                    break
                for raw in page:
                    if not isinstance(raw, dict):
                        continue
                    if str(raw.get("type") or "").strip().lower() == "playlist":
                        continue
                    rating = raw.get("rating")
                    if not isinstance(rating, dict):
                        continue
                    title = str(raw.get("title") or "").strip()
                    douban_id = str(raw.get("id") or "").strip()
                    if not title or not douban_id or douban_id in seen:
                        continue
                    seen.add(douban_id)
                    year: int | None = None
                    year_raw = str(raw.get("year") or "").strip()
                    if year_raw.isdigit() and len(year_raw) == 4:
                        year = int(year_raw)
                    else:
                        subtitle = str(raw.get("card_subtitle") or "")
                        year_match = _YEAR_RE.search(subtitle)
                        if year_match:
                            year = int(year_match.group(1))
                    try:
                        rating_value = float(rating.get("value") or 0)
                    except (TypeError, ValueError):
                        rating_value = 0.0
                    pic = raw.get("pic") or {}
                    poster = raw.get("cover_url") or (
                        (pic.get("large") or pic.get("normal")) if isinstance(pic, dict) else None
                    )
                    rows.append(
                        {
                            "douban_id": douban_id,
                            "media_type": output_media_type,
                            "title": title,
                            "year": year,
                            "rank": len(rows) + 1,
                            "rating": rating_value,
                            "poster": str(poster).strip() if poster else None,
                        }
                    )
                    if len(rows) >= requested:
                        break
                start += len(page)
                total = _safe_int(payload.get("total"), start) if payload.get("total") is not None else start
                if start >= total or len(rows) >= requested:
                    break
                if self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)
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
            try:
                payload = response.json()
            except ValueError:
                return []
        if not isinstance(payload, dict):
            return []
        values = [payload.get("original_title"), *_normalize_aka(payload.get("aka"))]
        return list(
            dict.fromkeys(
                str(value).strip() for value in values if str(value or "").strip()
            )
        )

    async def subject_info(self, douban_id: str, *, cookie: str = "") -> dict | None:
        """Fetch lightweight subject metadata (media type, original title, aliases, year)."""
        cleaned_id = str(douban_id or "").strip()
        if not cleaned_id.isdigit():
            return None
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
            ),
            "Referer": f"https://m.douban.com/movie/subject/{cleaned_id}/",
            "Accept": "application/json",
        }
        cookie_header = _normalize_cookie_header(cookie)
        if cookie_header:
            headers["Cookie"] = cookie_header
        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=15,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            for endpoint in ("movie", "tv"):
                try:
                    response = await client.get(f"/rexxar/api/v2/{endpoint}/{cleaned_id}")
                    if response.status_code >= 400:
                        continue
                    payload = response.json()
                except (httpx.HTTPError, ValueError):
                    continue
                if not isinstance(payload, dict) or not payload.get("id"):
                    continue
                raw_type = str(payload.get("type") or endpoint).strip().lower()
                is_tv = (
                    bool(payload.get("is_tv"))
                    or raw_type == "tv"
                    or bool(str(payload.get("episodes_info") or "").strip())
                )
                year_raw = str(payload.get("year") or "").strip()
                year = int(year_raw) if year_raw.isdigit() and len(year_raw) == 4 else None
                aliases = list(
                    dict.fromkeys(
                        str(value).strip()
                        for value in [
                            payload.get("original_title"),
                            *_normalize_aka(payload.get("aka")),
                        ]
                        if str(value or "").strip()
                    )
                )
                return {
                    "douban_id": cleaned_id,
                    "media_type": "tv" if is_tv else "movie",
                    "title": str(payload.get("title") or "").strip(),
                    "original_title": str(payload.get("original_title") or "").strip() or None,
                    "year": year,
                    "aliases": aliases,
                }
        return None

    async def _fetch_wish_rexxar(
        self,
        uid: str,
        *,
        cookie: str = "",
        limit: int = 500,
    ) -> DoubanWishFetchResult:
        requested = max(1, min(int(limit), 2000))
        cookie_header = _normalize_cookie_header(cookie)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
            ),
            "Referer": f"https://m.douban.com/people/{uid}/interests",
            "Accept": "application/json",
        }
        if cookie_header:
            headers["Cookie"] = cookie_header

        channel = "rexxar_cookie" if cookie_header else "rexxar_public"
        items: list[DoubanWishEntry] = []
        seen: set[str] = set()
        start = 0
        total: int | None = None
        completed_naturally = False
        incomplete_reason: str | None = None

        async with httpx.AsyncClient(
            base_url=self.BASE,
            headers=headers,
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            while start < requested:
                page_count = min(50, requested - start)
                response = await client.get(
                    f"/rexxar/api/v2/user/{uid}/interests",
                    params={
                        "type": "movie",
                        "status": "mark",
                        "start": start,
                        "count": page_count,
                        "for_mobile": "1",
                    },
                )
                if response.status_code in {401, 403}:
                    if items:
                        return DoubanWishFetchResult(
                            items=items,
                            total=total,
                            channel=channel,
                            is_complete_snapshot=False,
                            auth_required=False,
                            warnings=[f"Rexxar 接口翻页时返回 HTTP {response.status_code}，仅保留已拉取部分"],
                        )
                    raise DoubanAuthError(f"豆瓣 Rexxar 接口拒绝访问（HTTP {response.status_code}）")
                response.raise_for_status()
                try:
                    payload = response.json()
                except ValueError as exc:
                    if items:
                        return DoubanWishFetchResult(
                            items=items,
                            total=total,
                            channel=channel,
                            is_complete_snapshot=False,
                            warnings=["Rexxar 接口翻页返回非 JSON，已停止后续分页"],
                        )
                    raise RuntimeError("豆瓣 Rexxar 接口返回非 JSON 响应") from exc

                if not isinstance(payload, dict):
                    raise RuntimeError("豆瓣 Rexxar 接口返回结构异常")
                # Rexxar returns {"code": ..., "msg": ...} on auth/privacy/rate-limit errors.
                if payload.get("code") and "interests" not in payload:
                    msg = str(payload.get("localized_message") or payload.get("msg") or "接口拒绝访问")
                    code_str = str(payload.get("code") or "").strip()
                    if code_str in {"103", "106", "111", "112", "113", "129", "1000", "1001", "1002"}:
                        raise DoubanAuthError(f"豆瓣接口返回错误：{msg}")
                    raise RuntimeError(f"豆瓣接口返回错误：{msg}")

                if payload.get("total") is not None:
                    try:
                        total = int(payload["total"])
                    except (TypeError, ValueError):
                        pass

                has_interests_key = "interests" in payload
                page = payload.get("interests") or []
                if not isinstance(page, list):
                    raise RuntimeError("豆瓣 Rexxar 接口 interests 字段格式异常")
                if not page:
                    if total == 0 and start == 0 and has_interests_key:
                        completed_naturally = True
                    elif total is not None and start > 0 and _is_within_wish_ghost_tolerance(start, total):
                        completed_naturally = True
                    else:
                        completed_naturally = False
                        incomplete_reason = (
                            f"豆瓣 Rexxar 分页提前返回空列表（已拉取 {start}，声明总数 {total}），"
                            "为防止误移出已标记为不完整快照"
                        )
                    break

                for entry in page:
                    if not isinstance(entry, dict):
                        continue
                    subject = entry.get("subject") or {}
                    if not isinstance(subject, dict):
                        continue
                    douban_id = str(subject.get("id") or "").strip()
                    title = str(subject.get("title") or "").strip()
                    if not douban_id or not title or douban_id in seen:
                        continue
                    seen.add(douban_id)
                    raw_type = str(subject.get("type") or "").strip().lower()
                    is_tv = (
                        bool(subject.get("is_tv"))
                        or raw_type == "tv"
                        or bool(str(subject.get("episodes_info") or "").strip())
                    )
                    douban_type = "tv" if is_tv else ("movie" if raw_type == "movie" else "unknown")
                    year_raw = str(subject.get("year") or "").strip()
                    year: int | None = None
                    if year_raw.isdigit() and len(year_raw) == 4:
                        year = int(year_raw)
                    else:
                        subtitle = str(subject.get("card_subtitle") or "")
                        year_match = _YEAR_RE.search(subtitle)
                        if year_match:
                            year = int(year_match.group(1))
                    pic = subject.get("pic") or {}
                    poster_url = None
                    if isinstance(pic, dict):
                        poster_url = str(pic.get("large") or pic.get("normal") or "").strip() or None
                    if not poster_url:
                        poster_url = str(subject.get("cover_url") or "").strip() or None
                    original_title = str(subject.get("original_title") or "").strip() or None
                    if original_title == title:
                        original_title = None
                    items.append(
                        DoubanWishEntry(
                            douban_id=douban_id,
                            title=title,
                            original_title=original_title,
                            year=year,
                            douban_type=douban_type,
                            douban_url=str(subject.get("url") or f"https://movie.douban.com/subject/{douban_id}/"),
                            poster_url=poster_url,
                            wish_at=_parse_douban_datetime(entry.get("create_time")),
                        )
                    )

                start += len(page)
                if total is not None:
                    if start >= total:
                        completed_naturally = True
                        break
                elif len(page) < page_count:
                    completed_naturally = False
                    incomplete_reason = "豆瓣 Rexxar 响应未返回总数字段，已跳过差集清理"
                    break
                if start < requested and self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)

        is_complete = (
            completed_naturally
            and total is not None
            and total <= requested
            and _is_within_wish_ghost_tolerance(start, total)
        )
        warnings: list[str] = []
        if incomplete_reason and not is_complete:
            warnings.append(incomplete_reason)
        if total is not None and total > requested and not is_complete:
            warnings.append(
                f"账号共有 {total} 部想看，本次已按上限拉取最新 {len(items)} 部（为防止误移出，已跳过差集清理）"
            )
        return DoubanWishFetchResult(
            items=items,
            total=total if total is not None else len(items),
            channel=channel,
            is_complete_snapshot=is_complete,
            auth_required=False,
            warnings=warnings,
        )

    @staticmethod
    def _parse_web_wish_page(
        page_html: str,
        *,
        current_start: int = 0,
    ) -> tuple[list[DoubanWishEntry], int | None, bool]:
        total: int | None = None
        total_match = _WEB_TOTAL_RE.search(page_html)
        if total_match:
            total = int(total_match.group(1))
        has_next = bool(
            re.search(r'<span[^>]+class="[^"]*\bnext\b[^"]*"[^>]*>\s*<link[^>]*>?\s*<a\b', page_html, re.I | re.S)
            or re.search(r'<span[^>]+class="[^"]*\bnext\b[^"]*"[^>]*>.*?<a\s+href=', page_html, re.I | re.S)
            or re.search(r'<link[^>]+rel=["\']next["\'][^>]*href=', page_html, re.I)
            or re.search(r'<a[^>]+rel=["\']next["\'][^>]*href=', page_html, re.I)
        )
        if not has_next:
            for start_match in re.finditer(r'href=["\'][^"\']*[?&]start=(\d+)', page_html, re.I):
                if int(start_match.group(1)) > current_start:
                    has_next = True
                    break
        blocks = re.split(r'<div\s+class="item(?:\s+[^"]*)?"', page_html)[1:]
        entries: list[DoubanWishEntry] = []
        for block in blocks:
            # Bound each item block conservatively so regex stays linear.
            snippet = block[:8000]
            subj = _SUBJECT_ID_RE.search(snippet)
            if not subj:
                continue
            douban_id = subj.group(1)
            title_li = re.search(r'<li[^>]+class="[^"]*\btitle\b[^"]*"[^>]*>(.*?)</li>', snippet, re.I | re.S)
            title_block = title_li.group(1) if title_li else snippet
            em_match = re.search(r"<em>(.*?)</em>", title_block, re.I | re.S)
            raw_title_text = html.unescape(re.sub(r"<[^>]+>", " ", em_match.group(1) if em_match else title_block))
            raw_title_text = re.sub(r"\s+", " ", raw_title_text).strip()
            parts = [part.strip() for part in raw_title_text.split("/") if part.strip()]
            title = parts[0] if parts else ""
            if not title:
                continue
            original_title = parts[1] if len(parts) > 1 and parts[1] != title else None
            if not original_title and em_match:
                after_em = title_block[em_match.end() :]
                after_text = html.unescape(re.sub(r"<[^>]+>", " ", after_em))
                after_parts = [p.strip() for p in after_text.split("/") if p.strip()]
                if after_parts and after_parts[0] != title:
                    original_title = after_parts[0]

            intro_match = re.search(r'<li[^>]+class="[^"]*\bintro\b[^"]*"[^>]*>(.*?)</li>', snippet, re.I | re.S)
            intro_text = (
                html.unescape(re.sub(r"<[^>]+>", " ", intro_match.group(1))).strip()
                if intro_match
                else ""
            )
            year_match = _YEAR_RE.search(intro_text) or _YEAR_RE.search(raw_title_text)
            year = int(year_match.group(1)) if year_match else None

            date_match = re.search(r'<span[^>]+class="[^"]*\bdate\b[^"]*"[^>]*>\s*([^<]+?)\s*</span>', snippet, re.I)
            wish_at = _parse_douban_datetime(date_match.group(1)) if date_match else None

            img_match = re.search(r'<img[^>]+src="([^"]+)"', snippet, re.I)
            poster_url = html.unescape(img_match.group(1)).strip() if img_match else None

            douban_type = "tv" if (_TV_HINT_RE.search(title) or _TV_HINT_RE.search(intro_text)) else "unknown"
            entries.append(
                DoubanWishEntry(
                    douban_id=douban_id,
                    title=title,
                    original_title=original_title,
                    year=year,
                    douban_type=douban_type,
                    douban_url=f"https://movie.douban.com/subject/{douban_id}/",
                    poster_url=poster_url,
                    wish_at=wish_at,
                )
            )
        return entries, total, has_next

    async def _fetch_wish_web(
        self,
        uid: str,
        *,
        cookie: str = "",
        limit: int = 500,
    ) -> DoubanWishFetchResult:
        requested = max(1, min(int(limit), 2000))
        cookie_header = _normalize_cookie_header(cookie)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Referer": "https://movie.douban.com/",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cookie": cookie_header or f"bid={_random_bid()}",
        }
        items: list[DoubanWishEntry] = []
        seen: set[str] = set()
        start = 0
        total: int | None = None
        completed_naturally = False
        incomplete_reason: str | None = None

        async with httpx.AsyncClient(
            base_url=self.WEB_MOVIE_BASE,
            headers=headers,
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            while len(items) < requested:
                response = await client.get(
                    f"/people/{uid}/wish",
                    params={
                        "start": start,
                        "sort": "time",
                        "rating": "all",
                        "filter": "all",
                        "mode": "grid",
                    },
                )
                final_url = str(response.url)
                if response.status_code in {401, 403} or "accounts.douban.com" in final_url or "sec.douban.com" in final_url:
                    if items:
                        return DoubanWishFetchResult(
                            items=items,
                            total=total,
                            channel="web_html",
                            is_complete_snapshot=False,
                            warnings=["豆瓣网页端翻页触发验证或登录限制，仅保留已拉取部分"],
                        )
                    raise DoubanAuthError("豆瓣网页端需要登录或触发风控验证，请配置有效的豆瓣 Cookie")
                response.raise_for_status()
                body = response.text
                if (
                    ("accounts.douban.com/passport/login" in body or "检测到有异常请求" in body)
                    and 'class="item' not in body
                    and not _WEB_TOTAL_RE.search(body)
                ):
                    if items:
                        return DoubanWishFetchResult(
                            items=items,
                            total=total,
                            channel="web_html",
                            is_complete_snapshot=False,
                            warnings=["豆瓣网页端后续分页触发风控验证，已停止翻页"],
                        )
                    raise DoubanAuthError("豆瓣网页端返回登录墙或异常请求验证，请更新豆瓣 Cookie")

                page_entries, page_total, has_next = self._parse_web_wish_page(
                    body, current_start=start
                )
                if page_total is not None:
                    total = page_total
                if not page_entries:
                    if total == 0 and start == 0:
                        completed_naturally = True
                    elif total is not None and start > 0 and _is_within_wish_ghost_tolerance(start, total):
                        completed_naturally = True
                    else:
                        completed_naturally = False
                        incomplete_reason = (
                            f"豆瓣网页端未解析到条目（已拉取 {start}，声明总数 {total}），"
                            "为防止误移出已跳过差集清理"
                        )
                    break
                for entry in page_entries:
                    if entry.douban_id in seen:
                        continue
                    seen.add(entry.douban_id)
                    items.append(entry)
                    if len(items) >= requested:
                        break
                start += len(page_entries)
                if not has_next or (total is not None and start >= total):
                    if total is not None and _is_within_wish_ghost_tolerance(start, total):
                        completed_naturally = True
                    else:
                        completed_naturally = False
                        incomplete_reason = (
                            f"豆瓣网页端分页提前终止（已拉取 {start}，声明总数 {total}），"
                            "为防止误移出已跳过差集清理"
                        )
                    break
                if len(items) < requested and self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)

        is_complete = (
            completed_naturally
            and total is not None
            and total <= requested
            and _is_within_wish_ghost_tolerance(start, total)
        )
        warnings: list[str] = []
        if incomplete_reason and not is_complete:
            warnings.append(incomplete_reason)
        if total is not None and total > requested and not is_complete:
            warnings.append(
                f"账号共有 {total} 部想看，本次已按上限拉取最新 {len(items)} 部（为防止误移出，已跳过差集清理）"
            )
        return DoubanWishFetchResult(
            items=items,
            total=total if total is not None else len(items),
            channel="web_html",
            is_complete_snapshot=is_complete,
            auth_required=False,
            warnings=warnings,
        )

    async def _fetch_wish_rss(self, uid: str) -> DoubanWishFetchResult:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "application/rss+xml,application/xml,text/xml,*/*",
        }
        async with httpx.AsyncClient(
            base_url=self.WEB_BASE,
            headers=headers,
            timeout=20,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            response = await client.get(f"/feed/people/{uid}/interests")
            if response.status_code in {401, 403}:
                raise DoubanAuthError(f"豆瓣公开 RSS 返回 HTTP {response.status_code}")
            response.raise_for_status()
            xml_text = response.text
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise RuntimeError("豆瓣公开 RSS 返回非 XML 响应") from exc
        items: list[DoubanWishEntry] = []
        seen: set[str] = set()
        for node in root.findall(".//item"):
            raw_title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            if not raw_title.startswith("想看"):
                continue
            subj = _SUBJECT_ID_RE.search(link)
            if not subj:
                continue
            douban_id = subj.group(1)
            if douban_id in seen:
                continue
            seen.add(douban_id)
            title = raw_title[2:].strip()
            if not title:
                continue
            pub_date = _parse_douban_datetime(node.findtext("pubDate"))
            desc = node.findtext("description") or ""
            img_match = re.search(r'<img[^>]+src="([^"]+)"', desc, re.I)
            poster_url = html.unescape(img_match.group(1)).strip() if img_match else None
            items.append(
                DoubanWishEntry(
                    douban_id=douban_id,
                    title=title,
                    douban_type="unknown",
                    douban_url=f"https://movie.douban.com/subject/{douban_id}/",
                    poster_url=poster_url,
                    wish_at=pub_date,
                )
            )
        return DoubanWishFetchResult(
            items=items,
            total=len(items),
            channel="rss",
            is_complete_snapshot=False,
            auth_required=False,
            warnings=["当前通过公开 RSS 获取最近想看动态（最多约 10 条），未执行取消想看移出检测；建议配置豆瓣 Cookie 以全量同步"],
        )

    async def user_wish_list(
        self,
        user_id: str,
        *,
        cookie: str = "",
        limit: int = 500,
    ) -> DoubanWishFetchResult:
        """Fetch a user's Douban 'wish' movies/TV with automatic channel fallback."""
        uid = normalize_douban_user_id(user_id)
        if not uid:
            raise ValueError("未配置豆瓣用户 ID")
        errors: list[str] = []
        auth_failed = False

        try:
            return await self._fetch_wish_rexxar(uid, cookie=cookie, limit=limit)
        except DoubanAuthError as exc:
            auth_failed = True
            errors.append(str(exc))
        except (httpx.HTTPError, RuntimeError) as exc:
            errors.append(f"Rexxar: {exc}")

        try:
            result = await self._fetch_wish_web(uid, cookie=cookie, limit=limit)
            if errors:
                result.warnings.insert(0, f"Rexxar 接口不可用，已自动切换网页端（{errors[0]}）")
            return result
        except DoubanAuthError as exc:
            auth_failed = True
            errors.append(str(exc))
        except (httpx.HTTPError, RuntimeError) as exc:
            errors.append(f"网页端: {exc}")

        if not _normalize_cookie_header(cookie):
            try:
                rss_result = await self._fetch_wish_rss(uid)
                rss_result.warnings = [*errors[:1], *rss_result.warnings]
                return rss_result
            except (DoubanAuthError, httpx.HTTPError, RuntimeError) as exc:
                errors.append(f"RSS: {exc}")

        if auth_failed:
            raise DoubanAuthError("；".join(errors))
        raise RuntimeError("豆瓣想看拉取失败：" + "；".join(errors))
