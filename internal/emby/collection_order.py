"""Shared ordered Emby collection metadata and payload ranking helpers.

This module intentionally avoids database/ORM dependencies so both the
background worker (publisher) and the lightweight ``sw-emby-proxy`` service
(consumer) can share the exact same schema and ranking logic.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

COLLECTION_ORDERS_REDIS_KEY = "emby:proxy:collection_orders"

_EXISTING_TOP_PREFIX_RE = re.compile(r"^Top\s*\d+\s*[\.。、:\- ]?\s*", re.I)

_DEFAULT_COLLECTION_SORT_BY = frozenset(
    {
        "",
        "default",
        "listorder",
        "sortname",
        "premieredate",
        "premieredate,sortname",
        "premieredate,productionyear,sortname",
        "productionyear,premieredate,sortname",
        "sortname,productionyear",
    }
)


@dataclass(slots=True)
class OrderedCollectionRule:
    collection_id: str
    collection_name: str
    kind: str
    title_prefix_template: str = ""
    ranks: dict[str, int] = field(default_factory=dict)
    tmdb_ranks: dict[str, int] = field(default_factory=dict)
    updated_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "collection_id": str(self.collection_id),
            "collection_name": str(self.collection_name),
            "kind": str(self.kind),
            "title_prefix_template": str(self.title_prefix_template or ""),
            "ranks": {str(k): int(v) for k, v in self.ranks.items() if str(k).strip() and int(v) > 0},
            "tmdb_ranks": {
                str(k): int(v) for k, v in self.tmdb_ranks.items() if str(k).strip() and int(v) > 0
            },
            "updated_at": int(self.updated_at or time.time()),
        }


def serialize_collection_order(rule: OrderedCollectionRule) -> str:
    return json.dumps(rule.to_dict(), ensure_ascii=False, separators=(",", ":"))


def parse_collection_order(raw: Any) -> OrderedCollectionRule | None:
    if isinstance(raw, OrderedCollectionRule):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
    elif isinstance(raw, dict):
        data = raw
    else:
        return None
    if not isinstance(data, dict):
        return None

    col_id = str(data.get("collection_id") or "").strip()
    if not col_id:
        return None
    raw_ranks = data.get("ranks") or {}
    raw_tmdb = data.get("tmdb_ranks") or {}
    ranks: dict[str, int] = {}
    if isinstance(raw_ranks, dict):
        for k, v in raw_ranks.items():
            key = str(k or "").strip()
            try:
                rank = int(v)
            except (TypeError, ValueError):
                continue
            if key and rank > 0:
                ranks[key] = rank
    tmdb_ranks: dict[str, int] = {}
    if isinstance(raw_tmdb, dict):
        for k, v in raw_tmdb.items():
            key = str(k or "").strip().lower()
            try:
                rank = int(v)
            except (TypeError, ValueError):
                continue
            if key and rank > 0:
                tmdb_ranks[key] = rank
    try:
        updated_at = int(data.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated_at = 0
    return OrderedCollectionRule(
        collection_id=col_id,
        collection_name=str(data.get("collection_name") or ""),
        kind=str(data.get("kind") or ""),
        title_prefix_template=str(data.get("title_prefix_template") or ""),
        ranks=ranks,
        tmdb_ranks=tmdb_ranks,
        updated_at=updated_at,
    )


async def publish_collection_order(
    rule: OrderedCollectionRule,
    *,
    redis: Any = None,
) -> bool:
    """Persist an ordered collection rule in Redis and prune stale IDs of the same kind."""
    if redis is None:
        from internal.common.redis import get_redis_client

        redis = await get_redis_client()
    if redis is None:
        return False

    payload = serialize_collection_order(rule)
    existing = await redis.hgetall(COLLECTION_ORDERS_REDIS_KEY)
    stale_ids: list[str] = []
    if rule.kind and isinstance(existing, dict):
        for field_id, raw_val in existing.items():
            fid = field_id.decode("utf-8") if isinstance(field_id, (bytes, bytearray)) else str(field_id)
            if fid == rule.collection_id:
                continue
            parsed = parse_collection_order(raw_val)
            if parsed is not None and parsed.kind == rule.kind:
                stale_ids.append(fid)

    await redis.hset(COLLECTION_ORDERS_REDIS_KEY, rule.collection_id, payload)
    if stale_ids:
        await redis.hdel(COLLECTION_ORDERS_REDIS_KEY, *stale_ids)
    return True


async def remove_collection_order(
    *,
    collection_id: str | None = None,
    kind: str | None = None,
    redis: Any = None,
) -> int:
    """Remove published ordered collection rules by collection_id and/or kind."""
    if redis is None:
        from internal.common.redis import get_redis_client

        redis = await get_redis_client()
    if redis is None:
        return 0

    targets: set[str] = set()
    cleaned_id = str(collection_id or "").strip()
    if cleaned_id:
        targets.add(cleaned_id)
    cleaned_kind = str(kind or "").strip()
    if cleaned_kind:
        existing = await redis.hgetall(COLLECTION_ORDERS_REDIS_KEY)
        if isinstance(existing, dict):
            for field_id, raw_val in existing.items():
                fid = (
                    field_id.decode("utf-8")
                    if isinstance(field_id, (bytes, bytearray))
                    else str(field_id)
                )
                parsed = parse_collection_order(raw_val)
                if parsed is not None and parsed.kind == cleaned_kind and fid:
                    targets.add(fid)

    if not targets:
        return 0
    return int(await redis.hdel(COLLECTION_ORDERS_REDIS_KEY, *sorted(targets)) or 0)


async def load_all_collection_orders(*, redis: Any = None) -> dict[str, OrderedCollectionRule]:
    """Load all published ordered collection rules from Redis."""
    if redis is None:
        from internal.common.redis import get_redis_client

        redis = await get_redis_client()
    if redis is None:
        return {}
    raw_map = await redis.hgetall(COLLECTION_ORDERS_REDIS_KEY)
    if not isinstance(raw_map, dict):
        return {}
    result: dict[str, OrderedCollectionRule] = {}
    for field_id, raw_val in raw_map.items():
        parsed = parse_collection_order(raw_val)
        if parsed is None:
            continue
        fid = field_id.decode("utf-8") if isinstance(field_id, (bytes, bytearray)) else str(field_id)
        key = parsed.collection_id or fid
        if key:
            result[key] = parsed
    return result


def normalize_sort_by(query_params: list[tuple[str, str]]) -> str:
    tokens: list[str] = []
    seen: set[str] = set()
    for key, value in query_params:
        if key.lower() != "sortby":
            continue
        for raw_token in value.split(","):
            token = raw_token.strip().lower()
            if token and token not in seen:
                seen.add(token)
                tokens.append(token)
    return ",".join(tokens)


def normalize_sort_order(query_params: list[tuple[str, str]]) -> str:
    for key, value in query_params:
        if key.lower() == "sortorder":
            cleaned = value.strip().lower()
            if cleaned:
                return cleaned
    return ""


def is_default_collection_sort(query_params: list[tuple[str, str]]) -> bool:
    """Return True when the client is using default BoxSet ordering rather than a custom sort."""
    sort_order = normalize_sort_order(query_params)
    if sort_order not in {"", "ascending"}:
        return False
    sort_by = normalize_sort_by(query_params)
    return sort_by in _DEFAULT_COLLECTION_SORT_BY


def resolve_item_rank(item: dict[str, Any], rule: OrderedCollectionRule) -> int | None:
    """Resolve an Emby item's 1-based rank by Emby ItemId, falling back to TMDB ProviderId."""
    item_id = str(item.get("Id") or "").strip()
    if item_id and item_id in rule.ranks:
        return rule.ranks[item_id]

    if not rule.tmdb_ranks:
        return None
    raw_pids = item.get("ProviderIds") or {}
    if not isinstance(raw_pids, dict):
        return None
    tmdb_id = ""
    for key, val in raw_pids.items():
        if str(key).strip().lower() == "tmdb" and val:
            tmdb_id = str(val).strip()
            break
    if not tmdb_id:
        return None

    item_type = str(item.get("Type") or "").strip().lower()
    if item_type == "movie":
        return rule.tmdb_ranks.get(f"movie:{tmdb_id}")
    if item_type == "series":
        return rule.tmdb_ranks.get(f"tv:{tmdb_id}")
    return rule.tmdb_ranks.get(f"movie:{tmdb_id}") or rule.tmdb_ranks.get(f"tv:{tmdb_id}")


def format_ranked_title(name: str, rank: int, template: str) -> str:
    if not template or not name or rank <= 0:
        return name
    if _EXISTING_TOP_PREFIX_RE.match(name.strip()):
        return name
    prefix = template.format(rank=rank)
    return f"{prefix}{name}"


def _decorate_item(item: Any, rule: OrderedCollectionRule) -> Any:
    if not isinstance(item, dict) or not rule.title_prefix_template:
        return item
    rank = resolve_item_rank(item, rule)
    if rank is None:
        return item
    original_name = str(item.get("Name") or "")
    new_name = format_ranked_title(original_name, rank, rule.title_prefix_template)
    if new_name == original_name:
        return item
    copied = dict(item)
    copied["Name"] = new_name
    return copied


def reorder_and_decorate_collection_payload(
    payload: Any,
    rule: OrderedCollectionRule,
    *,
    apply_reorder: bool,
    start_index: int = 0,
    limit: int | None = None,
) -> tuple[Any, bool]:
    """Reorder and/or title-decorate an Emby collection items JSON payload."""
    if isinstance(payload, dict) and isinstance(payload.get("Items"), list):
        raw_items: list[Any] = payload["Items"]
        if apply_reorder:
            indexed = list(enumerate(raw_items))
            indexed.sort(
                key=lambda pair: (
                    0 if (rank := resolve_item_rank(pair[1], rule) if isinstance(pair[1], dict) else None) is not None else 1,
                    rank if rank is not None else 0,
                    pair[0],
                )
            )
            ordered = [pair[1] for pair in indexed]
            total = len(ordered)
            safe_start = max(0, int(start_index or 0))
            if limit is not None and limit >= 0:
                sliced = ordered[safe_start : safe_start + limit]
            else:
                sliced = ordered[safe_start:]
            decorated = [_decorate_item(item, rule) for item in sliced]
            updated = dict(payload)
            updated["Items"] = decorated
            updated["TotalRecordCount"] = total
            if "StartIndex" in updated:
                updated["StartIndex"] = safe_start
            return updated, True

        if not rule.title_prefix_template:
            return payload, False
        decorated = [_decorate_item(item, rule) for item in raw_items]
        updated = dict(payload)
        updated["Items"] = decorated
        return updated, True

    if isinstance(payload, list):
        if apply_reorder:
            indexed = list(enumerate(payload))
            indexed.sort(
                key=lambda pair: (
                    0 if (rank := resolve_item_rank(pair[1], rule) if isinstance(pair[1], dict) else None) is not None else 1,
                    rank if rank is not None else 0,
                    pair[0],
                )
            )
            ordered = [pair[1] for pair in indexed]
            safe_start = max(0, int(start_index or 0))
            if limit is not None and limit >= 0:
                sliced = ordered[safe_start : safe_start + limit]
            else:
                sliced = ordered[safe_start:]
            return [_decorate_item(item, rule) for item in sliced], True
        if not rule.title_prefix_template:
            return payload, False
        return [_decorate_item(item, rule) for item in payload], True

    return payload, False
