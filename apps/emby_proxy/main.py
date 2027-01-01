"""Transparent Emby reverse proxy that deduplicates cross-library playback records.

StreamWeave mirrors curated Douban charts (豆瓣电影Top250, 豆瓣热门电影/剧集/综艺)
alongside the primary libraries (电影, 电视剧, 综艺). Because Emby shares watch
progress by TMDB/IMDb ProviderIds across libraries, clients such as SenPlayer
display duplicate playback-history entries for the same movie or episode.

This lightweight proxy sits in front of Emby on port 8096, transparently streams
99.9% of HTTP and WebSocket traffic untouched, and deduplicates only global
playback-history/resume JSON endpoints while always preferring the primary
library item and preserving recency order.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode

import httpx
import websockets
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from internal.emby.collection_order import (
    BOXSETS_ROOT_ORDER_KIND,
    COLLECTION_ORDERS_REDIS_KEY,
    WISH_OWNERS_REDIS_KEY,
    OrderedCollectionRule,
    WishCollectionOwner,
    filter_and_rewrite_wish_collections,
    normalize_emby_user_id,
    parse_collection_order,
    parse_wish_owner,
    reorder_and_decorate_collection_payload,
    should_apply_collection_reorder,
)

logger = logging.getLogger("emby_proxy")
logging.basicConfig(
    level=os.environ.get("EMBY_PROXY_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

EMBY_UPSTREAM_URL = os.environ.get("EMBY_UPSTREAM_URL", "http://emby:8096").rstrip("/")
EMBY_PROXY_REDIS_URL = (
    os.environ.get("REDIS_URL")
    or os.environ.get("EMBY_PROXY_REDIS_URL")
    or "redis://redis:6379/0"
).strip()
COLLECTION_ORDER_CACHE_TTL = max(
    1.0, float(os.environ.get("EMBY_PROXY_COLLECTION_CACHE_TTL", "5"))
)
LOG_DEDUP = os.environ.get("EMBY_PROXY_LOG_DEDUP", "true").lower() in {"1", "true", "yes"}

FEATURED_CHART_SEGMENTS = (
    "/STRM/豆瓣电影Top250/",
    "/STRM/豆瓣热门电影/",
    "/STRM/豆瓣热门剧集/",
    "/STRM/豆瓣热门综艺/",
)

_RESUME_PATH_RE = re.compile(r"^/(?:emby/)?users/[^/]+/items/resume/?$", re.I)
_NEXTUP_PATH_RE = re.compile(r"^/(?:emby/)?shows/nextup/?$", re.I)
_USER_ITEMS_PATH_RE = re.compile(r"^/(?:emby/)?(?:users/[^/]+/)?items/?$", re.I)
_USER_ITEM_DETAIL_PATH_RE = re.compile(r"^/(?:emby/)?users/([^/]+)/items/([^/]+)/?$", re.I)
_USER_PATH_ID_RE = re.compile(r"^/(?:emby/)?users/([^/]+)(?:/|$)", re.I)
_SEARCH_HINTS_PATH_RE = re.compile(r"^/(?:emby/)?search/hints/?$", re.I)
_COLLECTION_ITEMS_PATH_RE = re.compile(r"^/(?:emby/)?(?:users/[^/]+/)?items/?$", re.I)
_COLLECTION_LATEST_PATH_RE = re.compile(r"^/(?:emby/)?users/[^/]+/items/latest/?$", re.I)
_DEDUP_WINDOW_MAX_END = 200
_DEDUP_WINDOW_MAX_FETCH = 500
_RESERVED_ITEM_SUBPATHS = frozenset({"latest", "resume", "counts", "filters", "filters2", "prefixes"})
_CHART_TITLE_PREFIX_RE = re.compile(r"^(?:Top\s*\d+\.\s*|\d{3}\.\s*)", re.I)
_SENSITIVE_QUERY_RE = re.compile(
    r"((?:api_key|x-emby-token|x-mediabrowser-token|token)\s*=\s*)[^&\s\"'<>]+",
    re.I,
)


def redact_sensitive_query(value: str) -> str:
    """Mask Emby API keys and tokens in log messages and access paths."""
    return _SENSITIVE_QUERY_RE.sub(r"\1REDACTED", value)


class _SecretQueryRedactingFilter(logging.Filter):
    @staticmethod
    def _redact_arg(arg: Any) -> Any:
        if isinstance(arg, str):
            return redact_sensitive_query(arg)
        if isinstance(arg, BaseException):
            return redact_sensitive_query(str(arg))
        return arg

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_query(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: self._redact_arg(v) for k, v in record.args.items()}
        return True


def _install_log_redaction() -> None:
    for name in ("uvicorn.access", "uvicorn.error", "httpx", "emby_proxy"):
        target = logging.getLogger(name)
        if not any(isinstance(f, _SecretQueryRedactingFilter) for f in target.filters):
            target.addFilter(_SecretQueryRedactingFilter())
    logging.getLogger("httpx").setLevel(logging.WARNING)


_install_log_redaction()

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)


def is_featured_chart_path(path: str | None) -> bool:
    """Return True if the Emby item path lives under a mirrored Douban chart root."""
    if not path:
        return False
    normalized = str(path).replace("\\", "/")
    return any(segment in normalized for segment in FEATURED_CHART_SEGMENTS)


def _query_dict_ci(query_params: list[tuple[str, str]]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for key, value in query_params:
        grouped.setdefault(key.lower(), []).append(value)
    return grouped


def _is_safe_upstream_path(path_value: str) -> bool:
    """Reject absolute URLs, protocol-relative //host paths, and control characters."""
    if not path_value or not path_value.startswith("/"):
        return False
    if path_value.startswith("//") or "://" in path_value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path_value):
        return False
    return True


def _build_upstream_url(
    base_url_obj: httpx.URL,
    upstream_path: str,
    *,
    query_params: list[tuple[str, str]] | None = None,
    raw_query: bytes | None = None,
) -> httpx.URL:
    if not _is_safe_upstream_path(upstream_path):
        raise ValueError(f"Unsafe upstream path rejected: {upstream_path!r}")
    base_prefix = base_url_obj.raw_path.split(b"?", 1)[0].rstrip(b"/")
    joined_raw_path = base_prefix + upstream_path.encode("latin-1")
    target = base_url_obj.copy_with(raw_path=joined_raw_path)
    if raw_query is not None:
        target = target.copy_with(query=raw_query)
    elif query_params:
        encoded = urlencode(query_params, doseq=True).encode("ascii")
        target = target.copy_with(query=encoded)
    else:
        target = target.copy_with(query=None)
    if (
        target.scheme != base_url_obj.scheme
        or target.host != base_url_obj.host
        or target.port != base_url_obj.port
    ):
        raise ValueError("Upstream URL origin mismatch")
    return target


def should_deduplicate_request(
    method: str,
    path: str,
    query_params: list[tuple[str, str]],
) -> bool:
    """Only intercept global playback-history / resume / next-up GET queries."""
    if method.upper() != "GET":
        return False
    if _RESUME_PATH_RE.match(path):
        return True
    if _NEXTUP_PATH_RE.match(path):
        return True
    if _USER_ITEMS_PATH_RE.match(path) or _COLLECTION_LATEST_PATH_RE.match(path):
        params = _query_dict_ci(query_params)
        # Never alter browsing inside a single specific library/folder.
        if any(v.strip() for v in params.get("parentid", [])):
            return False
        filters = {
            token.strip().lower()
            for raw in params.get("filters", [])
            for token in raw.split(",")
            if token.strip()
        }
        if filters & {"isresumable", "isplayed"}:
            return True
        if any(v.strip().lower() == "true" for v in params.get("isresumable", [])):
            return True
        if _USER_ITEMS_PATH_RE.match(path):
            sort_by = {
                token.strip().lower()
                for raw in params.get("sortby", [])
                for token in raw.split(",")
                if token.strip()
            }
            if "dateplayed" in sort_by:
                return True
    return False


def _prepare_dedup_window_query(
    query_params: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], int, int | None, bool]:
    """Prepare a stateless deduplication window query for page 0 and bounded StartIndex > 0 pages."""
    start_index = 0
    original_limit: int | None = None
    for key, value in query_params:
        lower = key.lower()
        if lower == "startindex":
            try:
                start_index = max(0, int(value))
            except ValueError:
                start_index = 0
        elif lower == "limit":
            try:
                parsed = int(value)
                if parsed > 0:
                    original_limit = parsed
            except ValueError:
                pass

    if start_index == 0:
        updated, orig_limit = prepare_dedup_query(query_params)
        return updated, 0, orig_limit, True

    if original_limit is None or (start_index + original_limit) > _DEDUP_WINDOW_MAX_END:
        return list(query_params), start_index, original_limit, False

    window_fetch = min(
        max((start_index + original_limit) * 2 + 10, 200),
        _DEDUP_WINDOW_MAX_FETCH,
    )
    updated: list[tuple[str, str]] = []
    has_fields = False
    for key, value in query_params:
        lower = key.lower()
        if lower == "startindex":
            updated.append((key, "0"))
        elif lower == "limit":
            updated.append((key, str(window_fetch)))
        elif lower == "fields":
            has_fields = True
            existing = [part.strip() for part in value.split(",") if part.strip()]
            existing_ci = {part.lower() for part in existing}
            for needed in ("ProviderIds", "Path"):
                if needed.lower() not in existing_ci:
                    existing.append(needed)
            updated.append((key, ",".join(existing)))
        else:
            updated.append((key, value))
    if not has_fields:
        updated.append(("Fields", "ProviderIds,Path"))
    return updated, start_index, original_limit, True


def prepare_dedup_query(
    query_params: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], int | None]:
    """Ensure ProviderIds & Path are returned and over-fetch first-page limits."""
    updated: list[tuple[str, str]] = []
    has_fields = False
    original_limit: int | None = None
    start_index = 0

    for key, value in query_params:
        if key.lower() == "startindex":
            try:
                start_index = int(value)
            except ValueError:
                start_index = 0

    for key, value in query_params:
        lower = key.lower()
        if lower == "fields":
            has_fields = True
            existing = [part.strip() for part in value.split(",") if part.strip()]
            existing_ci = {part.lower() for part in existing}
            for needed in ("ProviderIds", "Path"):
                if needed.lower() not in existing_ci:
                    existing.append(needed)
            updated.append((key, ",".join(existing)))
        elif lower == "limit":
            try:
                parsed = int(value)
            except ValueError:
                updated.append((key, value))
                continue
            if 0 < parsed <= 100 and start_index == 0:
                original_limit = parsed
                boosted = min(parsed * 2 + 10, 200)
                updated.append((key, str(boosted)))
            else:
                updated.append((key, value))
        else:
            updated.append((key, value))

    if not has_fields:
        updated.append(("Fields", "ProviderIds,Path"))
    return updated, original_limit


def _item_dedup_key(item: dict[str, Any]) -> tuple[Any, ...] | None:
    """Compute a stable cross-library identity key for a movie, episode, or series."""
    item_type = str(item.get("Type") or "").strip().lower()
    raw_pids = item.get("ProviderIds") or {}
    pids = (
        {str(k).strip().lower(): str(v).strip() for k, v in raw_pids.items() if v}
        if isinstance(raw_pids, dict)
        else {}
    )
    if pids.get("streamweave"):
        return (item_type, "sw", pids["streamweave"])
    if pids.get("tmdb"):
        return (item_type, "tmdb", pids["tmdb"])
    if pids.get("imdb"):
        return (item_type, "imdb", pids["imdb"])

    # Fallback when ProviderIds are absent on a local-only entry.
    if item_type == "episode":
        series_name = _CHART_TITLE_PREFIX_RE.sub(
            "", str(item.get("SeriesName") or "").strip()
        ).strip().lower()
        season = item.get("ParentIndexNumber")
        episode = item.get("IndexNumber")
        if series_name and season is not None and episode is not None:
            return ("episode", "fallback", series_name, int(season), int(episode))
    elif item_type == "movie":
        name = _CHART_TITLE_PREFIX_RE.sub(
            "", str(item.get("Name") or "").strip()
        ).strip().lower()
        year = item.get("ProductionYear")
        if name and year:
            return ("movie", "fallback", name, int(year))
    return None


def deduplicate_items(
    items: list[dict[str, Any]],
    *,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate items while preserving recency order and preferring primary libraries."""
    result: list[dict[str, Any]] = []
    slot_by_key: dict[tuple[Any, ...], tuple[int, int]] = {}
    removed = 0

    for item in items:
        if not isinstance(item, dict):
            result.append(item)
            continue
        key = _item_dedup_key(item)
        priority = 1 if is_featured_chart_path(item.get("Path")) else 0
        if key is None:
            result.append(item)
            continue
        existing = slot_by_key.get(key)
        if existing is None:
            slot_by_key[key] = (len(result), priority)
            result.append(item)
            continue
        removed += 1
        existing_idx, existing_priority = existing
        if priority < existing_priority:
            # Primary library beats mirrored chart item in-place so recency order stays intact.
            result[existing_idx] = item
            slot_by_key[key] = (existing_idx, priority)

    if limit is not None and len(result) > limit:
        result = result[:limit]
    return result, removed


def deduplicate_emby_payload(
    payload: Any,
    *,
    limit: int | None = None,
    start_index: int = 0,
) -> tuple[Any, int]:
    start = max(0, int(start_index or 0))
    if isinstance(payload, dict) and isinstance(payload.get("Items"), list):
        raw_items = payload["Items"]
        all_deduped, removed = deduplicate_items(raw_items, limit=None)
        sliced = all_deduped[start : start + limit] if limit is not None else all_deduped[start:]
        if start == 0 and removed == 0 and (limit is None or len(raw_items) <= limit):
            return payload, 0
        updated = dict(payload)
        updated["Items"] = sliced
        if start > 0:
            updated["StartIndex"] = start
        total = payload.get("TotalRecordCount")
        if isinstance(total, int):
            if len(raw_items) >= total:
                updated["TotalRecordCount"] = len(all_deduped)
            else:
                updated["TotalRecordCount"] = max(len(all_deduped), total - removed)
        return updated, removed
    if isinstance(payload, list):
        all_deduped, removed = deduplicate_items(payload, limit=None)
        sliced = all_deduped[start : start + limit] if limit is not None else all_deduped[start:]
        return sliced, removed
    return payload, 0


def _filter_request_headers(
    headers: Any,
    *,
    force_identity_encoding: bool = False,
) -> dict[str, str]:
    filtered: dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower in _HOP_BY_HOP_HEADERS:
            continue
        if force_identity_encoding and lower == "accept-encoding":
            continue
        filtered[key] = value
    if force_identity_encoding:
        filtered["Accept-Encoding"] = "identity"
    return filtered


def _filter_response_headers(
    headers: httpx.Headers,
    *,
    strip_content_length: bool = False,
) -> dict[str, str]:
    filtered: dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower in _HOP_BY_HOP_HEADERS:
            continue
        if strip_content_length and lower in {"content-length", "content-encoding"}:
            continue
        filtered[key] = value
    return filtered


class _SafeStreamingResponse(StreamingResponse):
    def __init__(self, content, upstream_resp: httpx.Response, **kwargs):
        super().__init__(content, **kwargs)
        self._upstream_resp = upstream_resp

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._upstream_resp.aclose()
            except Exception:  # noqa: BLE001
                pass


def is_collection_latest_path(path: str) -> bool:
    return bool(_COLLECTION_LATEST_PATH_RE.match(path))


def extract_request_user_id(
    path: str,
    query_params: list[tuple[str, str]],
) -> str:
    """Extract normalized Emby user ID from /Users/{userId}/... path or ?UserId=... query."""
    match = _USER_PATH_ID_RE.match(path)
    if match:
        uid = normalize_emby_user_id(match.group(1))
        if uid:
            return uid
    params = _query_dict_ci(query_params)
    for value in params.get("userid", []):
        uid = normalize_emby_user_id(value)
        if uid:
            return uid
    return ""


def extract_user_item_detail_id(method: str, path: str) -> str | None:
    """Return target ItemId for GET /Users/{userId}/Items/{itemId} detail requests."""
    if method.upper() != "GET":
        return None
    match = _USER_ITEM_DETAIL_PATH_RE.match(path)
    if not match:
        return None
    item_id = str(match.group(2) or "").strip()
    if not item_id or item_id.lower() in _RESERVED_ITEM_SUBPATHS:
        return None
    return item_id


def is_search_hints_request(method: str, path: str) -> bool:
    return method.upper() == "GET" and bool(_SEARCH_HINTS_PATH_RE.match(path))


def should_filter_wish_items_request(
    method: str,
    path: str,
    query_params: list[tuple[str, str]],
    wish_owners: dict[str, WishCollectionOwner],
) -> bool:
    """Return True when a non-ParentId /Items query may return BoxSet collections."""
    if method.upper() != "GET" or not wish_owners:
        return False
    if not _COLLECTION_ITEMS_PATH_RE.match(path):
        return False
    params = _query_dict_ci(query_params)
    if any(v.strip() for v in params.get("parentid", [])):
        return False
    for raw_ids in params.get("ids", []):
        for token in raw_ids.split(","):
            if token.strip() in wish_owners:
                return True
    if any(v.strip() for v in params.get("searchterm", [])):
        return True
    include_types = {
        token.strip().lower()
        for raw in params.get("includeitemtypes", [])
        for token in raw.split(",")
        if token.strip()
    }
    return "boxset" in include_types


def _prepare_wish_filter_query(
    query_params: list[tuple[str, str]],
    *,
    extra_fetch: int,
) -> tuple[list[tuple[str, str]], int | None]:
    """Ensure Tags is requested and slightly over-fetch page 0 so hiding other users' items keeps page size."""
    updated: list[tuple[str, str]] = []
    has_fields = False
    original_limit: int | None = None
    start_index = 0
    for key, value in query_params:
        if key.lower() == "startindex":
            try:
                start_index = max(0, int(value))
            except ValueError:
                start_index = 0
    for key, value in query_params:
        lower = key.lower()
        if lower == "fields":
            has_fields = True
            existing = [part.strip() for part in value.split(",") if part.strip()]
            existing_ci = {part.lower() for part in existing}
            if "tags" not in existing_ci:
                existing.append("Tags")
            updated.append((key, ",".join(existing)))
        elif lower == "limit":
            try:
                parsed = int(value)
            except ValueError:
                updated.append((key, value))
                continue
            if parsed > 0 and start_index == 0 and extra_fetch > 0:
                original_limit = parsed
                updated.append((key, str(min(parsed + extra_fetch, 500))))
            else:
                updated.append((key, value))
        else:
            updated.append((key, value))
    if not has_fields:
        updated.append(("Fields", "Tags"))
    return updated, original_limit


_NARROWING_QUERY_KEYS = frozenset(
    {
        "searchterm",
        "ids",
        "namestartswith",
        "namestartswithorgreater",
        "nameless",
        "genres",
        "genreids",
        "years",
        "isfavorite",
        "filters",
        "tags",
        "officialratings",
        "studios",
        "studioids",
        "personids",
        "person",
    }
)
_AUTH_QUERY_KEYS = frozenset({"api_key", "x-emby-token", "x-mediabrowser-token"})
_INJECTED_BOXSET_FIELDS = (
    "Name",
    "ServerId",
    "Id",
    "DateCreated",
    "CanDelete",
    "CanDownload",
    "SortName",
    "Type",
    "IsFolder",
    "ChildCount",
    "ImageTags",
    "BackdropImageTags",
    "PrimaryImageAspectRatio",
    "UserData",
    "LocationType",
    "Overview",
    "ProviderIds",
)


def _extract_raw_request_user_id(
    path: str,
    query_params: list[tuple[str, str]],
) -> str | None:
    match = _USER_PATH_ID_RE.match(path)
    if match:
        return match.group(1).strip() or None
    params = _query_dict_ci(query_params)
    for value in params.get("userid", []):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def _find_user_own_wish_owner(
    current_user_id: str | None,
    wish_owners: dict[str, WishCollectionOwner],
) -> WishCollectionOwner | None:
    uid = normalize_emby_user_id(current_user_id)
    if not uid or not wish_owners:
        return None
    for owner in wish_owners.values():
        if owner.owner_user_id == uid and owner.collection_id:
            return owner
    return None


def _should_inject_missing_own_wish(query_params: list[tuple[str, str]]) -> bool:
    for key, value in query_params:
        if key.lower() in _NARROWING_QUERY_KEYS and value.strip():
            return False
    return True


def _payload_has_item_id(payload: Any, item_id: str) -> bool:
    target = str(item_id or "").strip()
    if not target:
        return False
    rows = (
        payload.get("Items")
        if isinstance(payload, dict) and isinstance(payload.get("Items"), list)
        else payload
        if isinstance(payload, list)
        else None
    )
    if not isinstance(rows, list):
        return False
    return any(isinstance(row, dict) and str(row.get("Id") or "").strip() == target for row in rows)


async def _fetch_missing_own_wish_boxset(
    client: httpx.AsyncClient,
    *,
    raw_user_id: str,
    own_owner: WishCollectionOwner,
    incoming_headers: dict[str, str],
    incoming_query_params: list[tuple[str, str]],
) -> dict[str, Any] | None:
    """Fetch a user's own empty Wish BoxSet detail when Emby 4.9.x omits ChildCount == 0 BoxSets from listings."""
    auth_params = [
        (k, v) for k, v in incoming_query_params if k.lower() in _AUTH_QUERY_KEYS and v.strip()
    ]
    detail_path = f"/Users/{raw_user_id}/Items/{own_owner.collection_id}"
    try:
        resp = await client.get(
            detail_path,
            params=auth_params or None,
            headers=incoming_headers,
            timeout=5.0,
        )
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code != 200 or "json" not in resp.headers.get("content-type", "").lower():
        return None
    try:
        raw = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    if str(raw.get("Id") or "").strip() != own_owner.collection_id:
        return None
    if str(raw.get("Type") or "").strip().lower() != "boxset":
        return None

    item: dict[str, Any] = {
        key: raw[key] for key in _INJECTED_BOXSET_FIELDS if key in raw and raw[key] is not None
    }
    item["Id"] = own_owner.collection_id
    item["Type"] = "BoxSet"
    item["IsFolder"] = True
    item["Name"] = own_owner.display_name
    if "SortName" in item or "SortName" in raw:
        item["SortName"] = own_owner.display_name
    item.setdefault("ChildCount", 0)
    item.setdefault("ImageTags", {})
    item.setdefault("BackdropImageTags", [])
    return item


def _prepend_item_to_payload(payload: Any, item: dict[str, Any]) -> Any:
    if isinstance(payload, dict) and isinstance(payload.get("Items"), list):
        updated = dict(payload)
        updated["Items"] = [item, *payload["Items"]]
        if isinstance(updated.get("TotalRecordCount"), int):
            updated["TotalRecordCount"] = updated["TotalRecordCount"] + 1
        return updated
    if isinstance(payload, list):
        return [item, *payload]
    return payload


def _slice_collection_payload(
    payload: Any,
    *,
    start_index: int = 0,
    limit: int | None = None,
) -> Any:
    safe_start = max(0, int(start_index or 0))
    if isinstance(payload, dict) and isinstance(payload.get("Items"), list):
        items = payload["Items"]
        total = len(items)
        sliced = (
            items[safe_start : safe_start + limit]
            if (limit is not None and limit >= 0)
            else items[safe_start:]
        )
        updated = dict(payload)
        updated["Items"] = sliced
        updated["TotalRecordCount"] = total
        if "StartIndex" in updated:
            updated["StartIndex"] = safe_start
        return updated
    if isinstance(payload, list):
        return (
            payload[safe_start : safe_start + limit]
            if (limit is not None and limit >= 0)
            else payload[safe_start:]
        )
    return payload


def extract_collection_parent_id(
    method: str,
    path: str,
    query_params: list[tuple[str, str]],
) -> str | None:
    """Return the target ParentId for GET /Items or /Items/Latest collection listing requests."""
    if method.upper() != "GET":
        return None
    if not (_COLLECTION_ITEMS_PATH_RE.match(path) or _COLLECTION_LATEST_PATH_RE.match(path)):
        return None
    params = _query_dict_ci(query_params)
    if any(v.strip() for v in params.get("ids", [])):
        return None
    for value in params.get("parentid", []):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def prepare_collection_order_query(
    query_params: list[tuple[str, str]],
    *,
    rule: OrderedCollectionRule,
    apply_reorder: bool,
    is_latest_endpoint: bool = False,
    fetch_all: bool = False,
    include_tags: bool = False,
) -> tuple[list[tuple[str, str]], int, int | None]:
    """Prepare upstream query parameters for ordered or rank-decorated collections."""
    original_start = 0
    original_limit: int | None = None
    for key, value in query_params:
        lower = key.lower()
        if lower == "startindex":
            try:
                original_start = max(0, int(value))
            except ValueError:
                original_start = 0
        elif lower == "limit":
            try:
                parsed = int(value)
                if parsed >= 0:
                    original_limit = parsed
            except ValueError:
                pass

    should_fetch_all = apply_reorder or fetch_all
    needed_fields = ["ProviderIds"]
    if include_tags:
        needed_fields.append("Tags")

    updated: list[tuple[str, str]] = []
    has_fields = False
    for key, value in query_params:
        lower = key.lower()
        if should_fetch_all and lower in {"startindex", "limit"}:
            continue
        if lower == "fields":
            has_fields = True
            existing = [part.strip() for part in value.split(",") if part.strip()]
            existing_ci = {part.lower() for part in existing}
            for needed in needed_fields:
                if needed.lower() not in existing_ci:
                    existing.append(needed)
            updated.append((key, ",".join(existing)))
        else:
            updated.append((key, value))

    if not has_fields:
        updated.append(("Fields", ",".join(needed_fields)))
    if should_fetch_all:
        fetch_limit = max(1000, len(rule.ranks) + 200)
        if not is_latest_endpoint:
            updated.append(("StartIndex", "0"))
        updated.append(("Limit", str(fetch_limit)))
    return updated, original_start, original_limit


class _CollectionOrderStore:
    """Short-TTL in-memory cache of ordered collection rules and wish collection owners backed by Redis."""

    def __init__(
        self,
        *,
        redis_url: str | None = None,
        loader: Callable[[], Awaitable[dict[str, OrderedCollectionRule]]] | None = None,
        wish_owner_loader: Callable[[], Awaitable[dict[str, WishCollectionOwner]]] | None = None,
        ttl_seconds: float = COLLECTION_ORDER_CACHE_TTL,
    ) -> None:
        self._redis_url = (redis_url or "").strip() or None
        self._loader = loader
        self._wish_owner_loader = wish_owner_loader
        self._ttl = max(0.2, float(ttl_seconds))
        self._redis: Any = None
        self._rules: dict[str, OrderedCollectionRule] = {}
        self._wish_owners: dict[str, WishCollectionOwner] = {}
        self._loaded_at: float = 0.0
        self._last_error_log: float = 0.0
        self._lock = asyncio.Lock()

    async def _ensure_redis(self) -> Any:
        if not self._redis_url:
            return None
        if self._redis is None:
            from redis.asyncio import Redis

            self._redis = Redis.from_url(
                self._redis_url,
                decode_responses=True,
                max_connections=8,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
            )
        return self._redis

    async def _load_rules_from_redis(self) -> dict[str, OrderedCollectionRule]:
        redis = await self._ensure_redis()
        if redis is None:
            return {}
        raw_map = await redis.hgetall(COLLECTION_ORDERS_REDIS_KEY)
        if not isinstance(raw_map, dict):
            return {}
        parsed_rules: dict[str, OrderedCollectionRule] = {}
        for field_id, raw_val in raw_map.items():
            parsed = parse_collection_order(raw_val)
            if parsed is None:
                continue
            fid = (
                field_id.decode("utf-8")
                if isinstance(field_id, (bytes, bytearray))
                else str(field_id)
            )
            key = parsed.collection_id or fid
            if key:
                parsed_rules[key] = parsed
        return parsed_rules

    async def _load_wish_owners_from_redis(self) -> dict[str, WishCollectionOwner]:
        redis = await self._ensure_redis()
        if redis is None:
            return {}
        raw_map = await redis.hgetall(WISH_OWNERS_REDIS_KEY)
        if not isinstance(raw_map, dict):
            return {}
        parsed_owners: dict[str, WishCollectionOwner] = {}
        for field_id, raw_val in raw_map.items():
            parsed = parse_wish_owner(raw_val)
            if parsed is None:
                continue
            fid = (
                field_id.decode("utf-8")
                if isinstance(field_id, (bytes, bytearray))
                else str(field_id)
            )
            key = parsed.collection_id or fid
            if key:
                parsed_owners[key] = parsed
        return parsed_owners

    async def _ensure_loaded(self) -> None:
        if (
            self._loader is None
            and self._wish_owner_loader is None
            and not self._redis_url
        ):
            return
        now = time.monotonic()
        if self._loaded_at > 0 and (now - self._loaded_at) < self._ttl:
            return
        async with self._lock:
            now = time.monotonic()
            if self._loaded_at > 0 and (now - self._loaded_at) < self._ttl:
                return
            try:
                if self._loader is not None:
                    self._rules = dict(await self._loader())
                elif self._redis_url:
                    self._rules = await self._load_rules_from_redis()
                if self._wish_owner_loader is not None:
                    self._wish_owners = dict(await self._wish_owner_loader())
                elif self._redis_url:
                    self._wish_owners = await self._load_wish_owners_from_redis()
                self._loaded_at = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                self._loaded_at = time.monotonic()
                if (now - self._last_error_log) >= 60.0:
                    self._last_error_log = now
                    logger.warning(
                        "Failed to load Emby collection metadata from Redis: %s",
                        exc,
                    )

    async def get_rule(self, parent_id: str) -> OrderedCollectionRule | None:
        if not parent_id:
            return None
        await self._ensure_loaded()
        return self._rules.get(parent_id)

    async def get_wish_owners(self) -> dict[str, WishCollectionOwner]:
        await self._ensure_loaded()
        return self._wish_owners

    async def aclose(self) -> None:
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._redis = None


def create_app(
    *,
    upstream_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    redis_url: str | None = None,
    collection_order_loader: Callable[[], Awaitable[dict[str, OrderedCollectionRule]]] | None = None,
    wish_owner_loader: Callable[[], Awaitable[dict[str, WishCollectionOwner]]] | None = None,
    collection_cache_ttl: float = COLLECTION_ORDER_CACHE_TTL,
) -> Starlette:
    base_url = (upstream_url or EMBY_UPSTREAM_URL).rstrip("/")
    base_url_obj = httpx.URL(base_url)
    effective_redis_url = (
        redis_url
        if redis_url is not None
        else (
            None
            if (
                collection_order_loader is not None
                or wish_owner_loader is not None
                or transport is not None
                or os.environ.get("APP_ENV") == "test"
            )
            else EMBY_PROXY_REDIS_URL
        )
    )

    @asynccontextmanager
    async def lifespan(app: Starlette):
        _install_log_redaction()
        app.state.client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(connect=10.0, read=None, write=60.0, pool=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
            follow_redirects=False,
            transport=transport,
        )
        app.state.collection_orders = _CollectionOrderStore(
            redis_url=effective_redis_url,
            loader=collection_order_loader,
            wish_owner_loader=wish_owner_loader,
            ttl_seconds=collection_cache_ttl,
        )
        try:
            yield
        finally:
            await app.state.collection_orders.aclose()
            await app.state.client.aclose()

    async def proxy_http(request: Request) -> Response:
        client: httpx.AsyncClient = request.app.state.client
        collection_orders: _CollectionOrderStore = request.app.state.collection_orders
        path = request.url.path or "/"
        raw_path_bytes = request.scope.get("raw_path")
        upstream_path = (
            raw_path_bytes.decode("latin-1")
            if isinstance(raw_path_bytes, (bytes, bytearray)) and raw_path_bytes
            else path
        )
        if not _is_safe_upstream_path(path) or not _is_safe_upstream_path(upstream_path):
            return Response(content=b"Invalid request path", status_code=400)
        query_params = list(request.query_params.multi_items())
        current_user_id = extract_request_user_id(path, query_params)

        # 1. User-scoped Douban Wish collection detail isolation & display-name normalization.
        detail_item_id = extract_user_item_detail_id(request.method, path)
        if detail_item_id and current_user_id:
            wish_owners = await collection_orders.get_wish_owners()
            owner = wish_owners.get(detail_item_id)
            if owner is not None:
                if owner.owner_user_id != current_user_id:
                    return Response(
                        content=b'{"message":"Item not found"}',
                        status_code=404,
                        media_type="application/json; charset=utf-8",
                    )
                req_headers = _filter_request_headers(
                    request.headers, force_identity_encoding=True
                )
                try:
                    upstream_resp = await client.get(
                        _build_upstream_url(
                            base_url_obj, upstream_path, query_params=query_params
                        ),
                        headers=req_headers,
                    )
                except httpx.TimeoutException:
                    return Response(content=b"Upstream Emby timeout", status_code=504)
                except httpx.HTTPError:
                    return Response(content=b"Upstream Emby unavailable", status_code=502)
                content_type = upstream_resp.headers.get("content-type", "")
                if upstream_resp.status_code == 200 and "json" in content_type.lower():
                    try:
                        data = upstream_resp.json()
                        transformed, modified, _ = filter_and_rewrite_wish_collections(
                            data,
                            current_user_id=current_user_id,
                            wish_owners=wish_owners,
                        )
                        if modified:
                            body = json.dumps(
                                transformed,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ).encode("utf-8")
                            return Response(
                                content=body,
                                status_code=upstream_resp.status_code,
                                headers=_filter_response_headers(
                                    upstream_resp.headers, strip_content_length=True
                                ),
                                media_type="application/json; charset=utf-8",
                            )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "Failed to rewrite Emby wish collection detail item_id=%s",
                            detail_item_id,
                        )
                return Response(
                    content=upstream_resp.content,
                    status_code=upstream_resp.status_code,
                    headers=_filter_response_headers(
                        upstream_resp.headers, strip_content_length=True
                    ),
                )

        # 2. Collection listing / top-level BoxSets row / /Items/Latest endpoints.
        parent_id = extract_collection_parent_id(request.method, path, query_params)
        if parent_id:
            wish_owners = await collection_orders.get_wish_owners()
            latest_endpoint = is_collection_latest_path(path)
            parent_owner = wish_owners.get(parent_id)
            if (
                parent_owner is not None
                and current_user_id
                and parent_owner.owner_user_id != current_user_id
            ):
                empty_body = b"[]" if latest_endpoint else b'{"Items":[],"TotalRecordCount":0,"StartIndex":0}'
                return Response(
                    content=empty_body,
                    status_code=200,
                    media_type="application/json; charset=utf-8",
                )

            rule = await collection_orders.get_rule(parent_id)
            if rule is not None:
                is_boxsets_root = rule.kind == BOXSETS_ROOT_ORDER_KIND
                apply_reorder = should_apply_collection_reorder(
                    query_params,
                    rule,
                    is_latest_endpoint=latest_endpoint,
                )
                apply_wish_filter = bool(
                    is_boxsets_root and current_user_id and wish_owners
                )
                if (
                    apply_reorder
                    or apply_wish_filter
                    or (rule.title_prefix_template and not latest_endpoint)
                ):
                    upstream_query, orig_start, orig_limit = (
                        prepare_collection_order_query(
                            query_params,
                            rule=rule,
                            apply_reorder=apply_reorder,
                            is_latest_endpoint=latest_endpoint,
                            fetch_all=apply_wish_filter,
                            include_tags=is_boxsets_root,
                        )
                    )
                    req_headers = _filter_request_headers(
                        request.headers, force_identity_encoding=True
                    )
                    try:
                        upstream_resp = await client.get(
                            _build_upstream_url(
                                base_url_obj, upstream_path, query_params=upstream_query
                            ),
                            headers=req_headers,
                        )
                    except httpx.TimeoutException:
                        return Response(content=b"Upstream Emby timeout", status_code=504)
                    except httpx.HTTPError:
                        return Response(content=b"Upstream Emby unavailable", status_code=502)
                    content_type = upstream_resp.headers.get("content-type", "")
                    if upstream_resp.status_code == 200 and "json" in content_type.lower():
                        try:
                            data = upstream_resp.json()
                            modified = False
                            effective_rule = rule
                            if apply_wish_filter or (is_boxsets_root and current_user_id):
                                data, wish_modified, _ = filter_and_rewrite_wish_collections(
                                    data,
                                    current_user_id=current_user_id,
                                    wish_owners=wish_owners,
                                )
                                modified = modified or wish_modified
                                # Emby 4.9.x hides empty (ChildCount == 0) BoxSets from /Items listings;
                                # transparently inject the user's own empty personal Wish BoxSet so it
                                # always appears at position 1 with its default emerald cover.
                                own_owner = _find_user_own_wish_owner(current_user_id, wish_owners)
                                raw_uid = _extract_raw_request_user_id(path, query_params)
                                can_inject_here = (
                                    own_owner is not None
                                    and raw_uid is not None
                                    and _should_inject_missing_own_wish(query_params)
                                    and not _payload_has_item_id(data, own_owner.collection_id)
                                    and (not latest_endpoint or (isinstance(data, list) and len(data) > 0))
                                )
                                if can_inject_here:
                                    injected = await _fetch_missing_own_wish_boxset(
                                        client,
                                        raw_user_id=raw_uid,
                                        own_owner=own_owner,
                                        incoming_headers=req_headers,
                                        incoming_query_params=query_params,
                                    )
                                    if injected is not None:
                                        data = _prepend_item_to_payload(data, injected)
                                        modified = True
                                        if own_owner.collection_id not in effective_rule.ranks:
                                            effective_rule = OrderedCollectionRule(
                                                collection_id=effective_rule.collection_id,
                                                collection_name=effective_rule.collection_name,
                                                kind=effective_rule.kind,
                                                title_prefix_template=effective_rule.title_prefix_template,
                                                ranks={**effective_rule.ranks, own_owner.collection_id: 1},
                                                tmdb_ranks=effective_rule.tmdb_ranks,
                                                updated_at=effective_rule.updated_at,
                                            )
                            if apply_reorder or (effective_rule.title_prefix_template and not latest_endpoint):
                                data, order_modified = reorder_and_decorate_collection_payload(
                                    data,
                                    effective_rule,
                                    apply_reorder=apply_reorder,
                                    start_index=orig_start,
                                    limit=orig_limit,
                                )
                                modified = modified or order_modified
                            elif apply_wish_filter:
                                data = _slice_collection_payload(
                                    data,
                                    start_index=orig_start,
                                    limit=orig_limit,
                                )
                                modified = True
                            if modified:
                                body = json.dumps(
                                    data,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ).encode("utf-8")
                                resp_headers = _filter_response_headers(
                                    upstream_resp.headers, strip_content_length=True
                                )
                                return Response(
                                    content=body,
                                    status_code=upstream_resp.status_code,
                                    headers=resp_headers,
                                    media_type="application/json; charset=utf-8",
                                )
                        except Exception:  # noqa: BLE001
                            logger.exception(
                                "Failed to reorder/filter Emby collection parent_id=%s; falling back to raw response",
                                parent_id,
                            )
                    return Response(
                        content=upstream_resp.content,
                        status_code=upstream_resp.status_code,
                        headers=_filter_response_headers(
                            upstream_resp.headers, strip_content_length=True
                        ),
                    )

        # 3. Search hints isolation (/Search/Hints).
        if is_search_hints_request(request.method, path) and current_user_id:
            wish_owners = await collection_orders.get_wish_owners()
            if wish_owners:
                req_headers = _filter_request_headers(
                    request.headers, force_identity_encoding=True
                )
                try:
                    upstream_resp = await client.get(
                        _build_upstream_url(
                            base_url_obj, upstream_path, query_params=query_params
                        ),
                        headers=req_headers,
                    )
                except httpx.TimeoutException:
                    return Response(content=b"Upstream Emby timeout", status_code=504)
                except httpx.HTTPError:
                    return Response(content=b"Upstream Emby unavailable", status_code=502)
                content_type = upstream_resp.headers.get("content-type", "")
                if upstream_resp.status_code == 200 and "json" in content_type.lower():
                    try:
                        data = upstream_resp.json()
                        transformed, modified, _ = filter_and_rewrite_wish_collections(
                            data,
                            current_user_id=current_user_id,
                            wish_owners=wish_owners,
                        )
                        if modified:
                            body = json.dumps(
                                transformed,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ).encode("utf-8")
                            return Response(
                                content=body,
                                status_code=upstream_resp.status_code,
                                headers=_filter_response_headers(
                                    upstream_resp.headers, strip_content_length=True
                                ),
                                media_type="application/json; charset=utf-8",
                            )
                    except Exception:  # noqa: BLE001
                        logger.exception("Failed to filter Emby search hints")
                return Response(
                    content=upstream_resp.content,
                    status_code=upstream_resp.status_code,
                    headers=_filter_response_headers(
                        upstream_resp.headers, strip_content_length=True
                    ),
                )

        # 4. Playback history / resume / next-up deduplication.
        if should_deduplicate_request(request.method, path, query_params):
            upstream_query, orig_start, original_limit, apply_dedup = (
                _prepare_dedup_window_query(query_params)
            )
            if apply_dedup:
                req_headers = _filter_request_headers(
                    request.headers, force_identity_encoding=True
                )
                try:
                    upstream_resp = await client.get(
                        _build_upstream_url(
                            base_url_obj, upstream_path, query_params=upstream_query
                        ),
                        headers=req_headers,
                    )
                except httpx.TimeoutException:
                    return Response(content=b"Upstream Emby timeout", status_code=504)
                except httpx.HTTPError:
                    return Response(content=b"Upstream Emby unavailable", status_code=502)
                content_type = upstream_resp.headers.get("content-type", "")
                if upstream_resp.status_code == 200 and "json" in content_type.lower():
                    try:
                        data = upstream_resp.json()
                        deduped, removed = deduplicate_emby_payload(
                            data,
                            limit=original_limit,
                            start_index=orig_start,
                        )
                        if current_user_id:
                            wish_owners = await collection_orders.get_wish_owners()
                            if wish_owners:
                                deduped, _, _ = filter_and_rewrite_wish_collections(
                                    deduped,
                                    current_user_id=current_user_id,
                                    wish_owners=wish_owners,
                                )
                        if LOG_DEDUP and removed > 0:
                            logger.info(
                                "Deduplicated Emby response path=%s removed=%d returned=%d",
                                path,
                                removed,
                                len(deduped.get("Items", []))
                                if isinstance(deduped, dict)
                                else len(deduped),
                            )
                        body = json.dumps(
                            deduped, ensure_ascii=False, separators=(",", ":")
                        ).encode("utf-8")
                        resp_headers = _filter_response_headers(
                            upstream_resp.headers, strip_content_length=True
                        )
                        return Response(
                            content=body,
                            status_code=upstream_resp.status_code,
                            headers=resp_headers,
                            media_type="application/json; charset=utf-8",
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "Failed to deduplicate Emby JSON response path=%s; falling back to raw response",
                            path,
                        )
                return Response(
                    content=upstream_resp.content,
                    status_code=upstream_resp.status_code,
                    headers=_filter_response_headers(
                        upstream_resp.headers, strip_content_length=True
                    ),
                )

        # 5. General /Items queries that may return BoxSets (IncludeItemTypes=BoxSet, SearchTerm, or Ids).
        if current_user_id and request.method.upper() == "GET":
            wish_owners = await collection_orders.get_wish_owners()
            if should_filter_wish_items_request(request.method, path, query_params, wish_owners):
                upstream_query, orig_limit = _prepare_wish_filter_query(
                    query_params,
                    extra_fetch=len(wish_owners),
                )
                req_headers = _filter_request_headers(
                    request.headers, force_identity_encoding=True
                )
                try:
                    upstream_resp = await client.get(
                        _build_upstream_url(
                            base_url_obj, upstream_path, query_params=upstream_query
                        ),
                        headers=req_headers,
                    )
                except httpx.TimeoutException:
                    return Response(content=b"Upstream Emby timeout", status_code=504)
                except httpx.HTTPError:
                    return Response(content=b"Upstream Emby unavailable", status_code=502)
                content_type = upstream_resp.headers.get("content-type", "")
                if upstream_resp.status_code == 200 and "json" in content_type.lower():
                    try:
                        data = upstream_resp.json()
                        transformed, modified, _ = filter_and_rewrite_wish_collections(
                            data,
                            current_user_id=current_user_id,
                            wish_owners=wish_owners,
                        )
                        # Inject user's own empty personal Wish BoxSet on unfiltered global BoxSet page 0 queries.
                        params_ci = _query_dict_ci(query_params)
                        start_idx = 0
                        for sv in params_ci.get("startindex", []):
                            try:
                                start_idx = max(0, int(sv))
                            except ValueError:
                                start_idx = 0
                        include_types_ci = {
                            tok.strip().lower()
                            for raw_v in params_ci.get("includeitemtypes", [])
                            for tok in raw_v.split(",")
                            if tok.strip()
                        }
                        own_owner = _find_user_own_wish_owner(current_user_id, wish_owners)
                        raw_uid = _extract_raw_request_user_id(path, query_params)
                        if (
                            "boxset" in include_types_ci
                            and start_idx == 0
                            and own_owner is not None
                            and raw_uid is not None
                            and _should_inject_missing_own_wish(query_params)
                            and not _payload_has_item_id(transformed, own_owner.collection_id)
                        ):
                            injected = await _fetch_missing_own_wish_boxset(
                                client,
                                raw_user_id=raw_uid,
                                own_owner=own_owner,
                                incoming_headers=req_headers,
                                incoming_query_params=query_params,
                            )
                            if injected is not None:
                                transformed = _prepend_item_to_payload(transformed, injected)
                                modified = True
                        if orig_limit is not None:
                            if isinstance(transformed, dict) and isinstance(transformed.get("Items"), list):
                                if len(transformed["Items"]) > orig_limit:
                                    transformed = dict(transformed)
                                    transformed["Items"] = transformed["Items"][:orig_limit]
                                    modified = True
                            elif isinstance(transformed, list) and len(transformed) > orig_limit:
                                transformed = transformed[:orig_limit]
                                modified = True
                        if modified:
                            body = json.dumps(
                                transformed,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ).encode("utf-8")
                            return Response(
                                content=body,
                                status_code=upstream_resp.status_code,
                                headers=_filter_response_headers(
                                    upstream_resp.headers, strip_content_length=True
                                ),
                                media_type="application/json; charset=utf-8",
                            )
                    except Exception:  # noqa: BLE001
                        logger.exception("Failed to filter Emby BoxSet items query path=%s", path)
                return Response(
                    content=upstream_resp.content,
                    status_code=upstream_resp.status_code,
                    headers=_filter_response_headers(
                        upstream_resp.headers, strip_content_length=True
                    ),
                )

        # Transparent streaming proxy for all other HTTP traffic.
        req_headers = _filter_request_headers(request.headers)
        body_bytes = await request.body() if request.method not in {"GET", "HEAD"} else None
        raw_query_bytes = request.scope.get("query_string")
        if isinstance(raw_query_bytes, (bytes, bytearray)) and raw_query_bytes:
            upstream_target = _build_upstream_url(
                base_url_obj,
                upstream_path,
                raw_query=bytes(raw_query_bytes),
            )
        else:
            upstream_target = _build_upstream_url(
                base_url_obj,
                upstream_path,
                query_params=query_params,
            )
        upstream_req = client.build_request(
            request.method,
            upstream_target,
            headers=req_headers,
            content=body_bytes,
        )
        try:
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.TimeoutException:
            return Response(content=b"Upstream Emby timeout", status_code=504)
        except httpx.HTTPError:
            return Response(content=b"Upstream Emby unavailable", status_code=502)
        resp_headers = _filter_response_headers(upstream_resp.headers)
        if request.method == "HEAD":
            await upstream_resp.aclose()
            return Response(
                content=None,
                status_code=upstream_resp.status_code,
                headers=resp_headers,
            )

        async def _stream_body():
            try:
                if upstream_resp.is_stream_consumed:
                    if upstream_resp.content:
                        yield upstream_resp.content
                    return
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            finally:
                await upstream_resp.aclose()

        return _SafeStreamingResponse(
            _stream_body(),
            upstream_resp,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
        )

    async def proxy_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        ws_base = base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        query_str = urlencode(websocket.query_params.multi_items())
        target_url = f"{ws_base}{websocket.url.path}"
        if query_str:
            target_url = f"{target_url}?{query_str}"

        extra_headers = {}
        for key, value in websocket.headers.items():
            lower = key.lower()
            if lower in {
                "x-emby-authorization",
                "x-emby-token",
                "x-mediabrowser-token",
                "authorization",
                "user-agent",
                "cookie",
            }:
                extra_headers[key] = value

        try:
            async with websockets.connect(
                target_url,
                additional_headers=extra_headers,
                max_size=None,
            ) as upstream_ws:
                async def client_to_upstream() -> None:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("text") is not None:
                            await upstream_ws.send(msg["text"])
                        elif msg.get("bytes") is not None:
                            await upstream_ws.send(msg["bytes"])

                async def upstream_to_client() -> None:
                    async for msg in upstream_ws:
                        if isinstance(msg, bytes):
                            await websocket.send_bytes(msg)
                        else:
                            await websocket.send_text(msg)

                tasks = [
                    asyncio.create_task(client_to_upstream()),
                    asyncio.create_task(upstream_to_client()),
                ]
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc and not isinstance(
                            exc, (WebSocketDisconnect, websockets.ConnectionClosed)
                        ):
                            logger.debug("WebSocket proxy task ended: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("WebSocket proxy closed: %s", exc)
        finally:
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass

    routes = [
        WebSocketRoute("/embywebsocket", proxy_ws),
        WebSocketRoute("/socket", proxy_ws),
        WebSocketRoute("/emby/embywebsocket", proxy_ws),
        WebSocketRoute("/emby/socket", proxy_ws),
        Route(
            "/{path:path}",
            proxy_http,
            methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
        ),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


app = create_app()
