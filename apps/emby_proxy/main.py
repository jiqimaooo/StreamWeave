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
    COLLECTION_ORDERS_REDIS_KEY,
    OrderedCollectionRule,
    is_default_collection_sort,
    parse_collection_order,
    reorder_and_decorate_collection_payload,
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
_USER_ITEMS_PATH_RE = re.compile(r"^/(?:emby/)?users/[^/]+/items/?$", re.I)
_COLLECTION_ITEMS_PATH_RE = re.compile(r"^/(?:emby/)?(?:users/[^/]+/)?items/?$", re.I)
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
    if _USER_ITEMS_PATH_RE.match(path):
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
        sort_by = {
            token.strip().lower()
            for raw in params.get("sortby", [])
            for token in raw.split(",")
            if token.strip()
        }
        if "dateplayed" in sort_by:
            return True
    return False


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
) -> tuple[Any, int]:
    if isinstance(payload, dict) and isinstance(payload.get("Items"), list):
        deduped, removed = deduplicate_items(payload["Items"], limit=limit)
        if removed == 0 and (limit is None or len(payload["Items"]) <= limit):
            return payload, 0
        updated = dict(payload)
        updated["Items"] = deduped
        total = payload.get("TotalRecordCount")
        if isinstance(total, int):
            updated["TotalRecordCount"] = max(len(deduped), total - removed)
        return updated, removed
    if isinstance(payload, list):
        return deduplicate_items(payload, limit=limit)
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


def extract_collection_parent_id(
    method: str,
    path: str,
    query_params: list[tuple[str, str]],
) -> str | None:
    """Return the target ParentId for GET /Items collection listing requests."""
    if method.upper() != "GET":
        return None
    if not _COLLECTION_ITEMS_PATH_RE.match(path):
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

    updated: list[tuple[str, str]] = []
    has_fields = False
    for key, value in query_params:
        lower = key.lower()
        if apply_reorder and lower in {"startindex", "limit"}:
            continue
        if lower == "fields":
            has_fields = True
            existing = [part.strip() for part in value.split(",") if part.strip()]
            existing_ci = {part.lower() for part in existing}
            if "providerids" not in existing_ci:
                existing.append("ProviderIds")
            updated.append((key, ",".join(existing)))
        else:
            updated.append((key, value))

    if not has_fields:
        updated.append(("Fields", "ProviderIds"))
    if apply_reorder:
        fetch_limit = max(1000, len(rule.ranks) + 200)
        updated.append(("StartIndex", "0"))
        updated.append(("Limit", str(fetch_limit)))
    return updated, original_start, original_limit


class _CollectionOrderStore:
    """Short-TTL in-memory cache of ordered collection rules backed by Redis."""

    def __init__(
        self,
        *,
        redis_url: str | None = None,
        loader: Callable[[], Awaitable[dict[str, OrderedCollectionRule]]] | None = None,
        ttl_seconds: float = COLLECTION_ORDER_CACHE_TTL,
    ) -> None:
        self._redis_url = (redis_url or "").strip() or None
        self._loader = loader
        self._ttl = max(0.2, float(ttl_seconds))
        self._redis: Any = None
        self._rules: dict[str, OrderedCollectionRule] = {}
        self._loaded_at: float = 0.0
        self._last_error_log: float = 0.0
        self._lock = asyncio.Lock()

    async def _load_from_redis(self) -> dict[str, OrderedCollectionRule]:
        if not self._redis_url:
            return {}
        if self._redis is None:
            from redis.asyncio import Redis

            self._redis = Redis.from_url(
                self._redis_url,
                decode_responses=True,
                max_connections=8,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
            )
        raw_map = await self._redis.hgetall(COLLECTION_ORDERS_REDIS_KEY)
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

    async def get_rule(self, parent_id: str) -> OrderedCollectionRule | None:
        if not parent_id or (self._loader is None and not self._redis_url):
            return None
        now = time.monotonic()
        if self._loaded_at > 0 and (now - self._loaded_at) < self._ttl:
            return self._rules.get(parent_id)
        async with self._lock:
            now = time.monotonic()
            if self._loaded_at > 0 and (now - self._loaded_at) < self._ttl:
                return self._rules.get(parent_id)
            try:
                if self._loader is not None:
                    self._rules = dict(await self._loader())
                else:
                    self._rules = await self._load_from_redis()
                self._loaded_at = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                self._loaded_at = time.monotonic()
                if (now - self._last_error_log) >= 60.0:
                    self._last_error_log = now
                    logger.warning(
                        "Failed to load Emby collection order rules from Redis: %s",
                        exc,
                    )
            return self._rules.get(parent_id)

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
    collection_cache_ttl: float = COLLECTION_ORDER_CACHE_TTL,
) -> Starlette:
    base_url = (upstream_url or EMBY_UPSTREAM_URL).rstrip("/")
    effective_redis_url = (
        redis_url
        if redis_url is not None
        else (
            None
            if (
                collection_order_loader is not None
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
        query_params = list(request.query_params.multi_items())

        parent_id = extract_collection_parent_id(request.method, path, query_params)
        if parent_id:
            rule = await collection_orders.get_rule(parent_id)
            if rule is not None:
                apply_reorder = is_default_collection_sort(query_params)
                if apply_reorder or rule.title_prefix_template:
                    upstream_query, orig_start, orig_limit = (
                        prepare_collection_order_query(
                            query_params,
                            rule=rule,
                            apply_reorder=apply_reorder,
                        )
                    )
                    req_headers = _filter_request_headers(
                        request.headers, force_identity_encoding=True
                    )
                    try:
                        upstream_resp = await client.get(
                            upstream_path,
                            params=upstream_query,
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
                            transformed, modified = reorder_and_decorate_collection_payload(
                                data,
                                rule,
                                apply_reorder=apply_reorder,
                                start_index=orig_start,
                                limit=orig_limit,
                            )
                            if modified:
                                body = json.dumps(
                                    transformed,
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
                                "Failed to reorder/decorate Emby collection parent_id=%s; falling back to raw response",
                                parent_id,
                            )
                    return Response(
                        content=upstream_resp.content,
                        status_code=upstream_resp.status_code,
                        headers=_filter_response_headers(
                            upstream_resp.headers, strip_content_length=True
                        ),
                    )

        if should_deduplicate_request(request.method, path, query_params):
            upstream_query, original_limit = prepare_dedup_query(query_params)
            req_headers = _filter_request_headers(
                request.headers, force_identity_encoding=True
            )
            try:
                upstream_resp = await client.get(
                    upstream_path,
                    params=upstream_query,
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
                        data, limit=original_limit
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

        # Transparent streaming proxy for all other HTTP traffic.
        req_headers = _filter_request_headers(request.headers)
        body_bytes = await request.body() if request.method not in {"GET", "HEAD"} else None
        raw_query_bytes = request.scope.get("query_string")
        if isinstance(raw_query_bytes, (bytes, bytearray)) and raw_query_bytes:
            target_url = f"{upstream_path}?{raw_query_bytes.decode('latin-1')}"
            upstream_req = client.build_request(
                request.method,
                target_url,
                headers=req_headers,
                content=body_bytes,
            )
        else:
            upstream_req = client.build_request(
                request.method,
                upstream_path,
                params=query_params,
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
