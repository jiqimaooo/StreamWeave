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
WISH_OWNERS_REDIS_KEY = "emby:proxy:wish_owners"
WISH_OWNER_TAG_PREFIX = "sw_wish_owner:"
DEFAULT_WISH_DISPLAY_NAME = "豆瓣想看"
BOXSETS_ROOT_ORDER_KIND = "emby_boxsets_root"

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

# Home-screen horizontal library preview rows (e.g. SenPlayer) query the
# top-level Collections ('boxsets') view with DateLastContentAdded descending.
_BOXSETS_HOME_ROW_SORT_BY = frozenset(
    {
        "datelastcontentadded",
        "datelastcontentadded,sortname",
        "datelastcontentadded,datecreated,sortname",
        "datecreated,datelastcontentadded,sortname",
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


def normalize_emby_user_id(user_id: str | None) -> str:
    return str(user_id or "").strip().lower()


@dataclass(slots=True)
class WishCollectionOwner:
    collection_id: str
    owner_user_id: str
    display_name: str = DEFAULT_WISH_DISPLAY_NAME
    updated_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "collection_id": str(self.collection_id).strip(),
            "owner_user_id": normalize_emby_user_id(self.owner_user_id),
            "display_name": str(self.display_name or "").strip() or DEFAULT_WISH_DISPLAY_NAME,
            "updated_at": int(self.updated_at or time.time()),
        }


def serialize_wish_owner(owner: WishCollectionOwner) -> str:
    return json.dumps(owner.to_dict(), ensure_ascii=False, separators=(",", ":"))


def parse_wish_owner(raw: Any) -> WishCollectionOwner | None:
    if isinstance(raw, WishCollectionOwner):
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
    owner_uid = normalize_emby_user_id(data.get("owner_user_id"))
    if not col_id or not owner_uid:
        return None
    display_name = str(data.get("display_name") or "").strip() or DEFAULT_WISH_DISPLAY_NAME
    try:
        updated_at = int(data.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated_at = 0
    return WishCollectionOwner(
        collection_id=col_id,
        owner_user_id=owner_uid,
        display_name=display_name,
        updated_at=updated_at,
    )


async def publish_wish_owners(
    owners: list[WishCollectionOwner],
    *,
    redis: Any = None,
) -> bool:
    """Replace the Redis map of per-user Douban Wish BoxSet owners atomically enough for proxy reads."""
    if redis is None:
        from internal.common.redis import get_redis_client

        redis = await get_redis_client()
    if redis is None:
        return False

    desired: dict[str, str] = {}
    for owner in owners:
        col_id = str(owner.collection_id or "").strip()
        owner_uid = normalize_emby_user_id(owner.owner_user_id)
        if not col_id or not owner_uid:
            continue
        desired[col_id] = serialize_wish_owner(
            WishCollectionOwner(
                collection_id=col_id,
                owner_user_id=owner_uid,
                display_name=owner.display_name or DEFAULT_WISH_DISPLAY_NAME,
                updated_at=owner.updated_at or int(time.time()),
            )
        )

    existing = await redis.hgetall(WISH_OWNERS_REDIS_KEY)
    existing_ids: set[str] = set()
    if isinstance(existing, dict):
        for field_id in existing.keys():
            fid = (
                field_id.decode("utf-8")
                if isinstance(field_id, (bytes, bytearray))
                else str(field_id)
            )
            if fid:
                existing_ids.add(fid)

    for col_id, payload in desired.items():
        await redis.hset(WISH_OWNERS_REDIS_KEY, col_id, payload)

    stale_ids = sorted(existing_ids - set(desired.keys()))
    if stale_ids:
        await redis.hdel(WISH_OWNERS_REDIS_KEY, *stale_ids)
    return True


async def load_all_wish_owners(*, redis: Any = None) -> dict[str, WishCollectionOwner]:
    """Load all published per-user Douban Wish BoxSet ownership records from Redis."""
    if redis is None:
        from internal.common.redis import get_redis_client

        redis = await get_redis_client()
    if redis is None:
        return {}
    raw_map = await redis.hgetall(WISH_OWNERS_REDIS_KEY)
    if not isinstance(raw_map, dict):
        return {}
    result: dict[str, WishCollectionOwner] = {}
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
            result[key] = parsed
    return result


def extract_wish_owner_from_item(item: Any) -> str | None:
    """Inspect an Emby item's Tags/TagItems for a sw_wish_owner:<user_id> ownership tag."""
    if not isinstance(item, dict):
        return None
    candidates: list[str] = []
    for raw in item.get("Tags") or []:
        if raw:
            candidates.append(str(raw))
    for tag_item in item.get("TagItems") or []:
        if isinstance(tag_item, dict) and tag_item.get("Name"):
            candidates.append(str(tag_item.get("Name")))
    for tag in candidates:
        cleaned = tag.strip()
        if cleaned.lower().startswith(WISH_OWNER_TAG_PREFIX):
            owner_uid = normalize_emby_user_id(cleaned[len(WISH_OWNER_TAG_PREFIX) :])
            if owner_uid:
                return owner_uid
    return None


def resolve_wish_owner(
    item: Any,
    wish_owners: dict[str, WishCollectionOwner],
) -> tuple[str | None, str]:
    """Return (owner_user_id, display_name) if item is a user-scoped Douban Wish collection."""
    if not isinstance(item, dict):
        return None, ""
    for key in ("Id", "ItemId"):
        col_id = str(item.get(key) or "").strip()
        if col_id and col_id in wish_owners:
            owner = wish_owners[col_id]
            return owner.owner_user_id, (owner.display_name or DEFAULT_WISH_DISPLAY_NAME)
    tag_owner = extract_wish_owner_from_item(item)
    if tag_owner:
        return tag_owner, DEFAULT_WISH_DISPLAY_NAME
    return None, ""


def _rewrite_wish_item_name(item: dict[str, Any], display_name: str) -> tuple[dict[str, Any], bool]:
    changed = False
    copied = dict(item)
    if str(copied.get("Name") or "") != display_name:
        copied["Name"] = display_name
        changed = True
    if "SortName" in copied and str(copied.get("SortName") or "") != display_name:
        copied["SortName"] = display_name
        changed = True
    if "ForcedSortName" in copied and str(copied.get("ForcedSortName") or "") != display_name:
        copied["ForcedSortName"] = display_name
        changed = True
    return (copied if changed else item), changed


def _filter_and_rewrite_item_list(
    items: list[Any],
    *,
    current_user_id: str,
    wish_owners: dict[str, WishCollectionOwner],
) -> tuple[list[Any], bool, int]:
    kept: list[Any] = []
    modified = False
    hidden = 0
    for item in items:
        owner_uid, display_name = resolve_wish_owner(item, wish_owners)
        if owner_uid is None:
            kept.append(item)
            continue
        if owner_uid != current_user_id:
            hidden += 1
            modified = True
            continue
        rewritten, renamed = _rewrite_wish_item_name(item, display_name)
        if renamed:
            modified = True
        kept.append(rewritten)
    return kept, modified, hidden


def filter_and_rewrite_wish_collections(
    payload: Any,
    *,
    current_user_id: str | None,
    wish_owners: dict[str, WishCollectionOwner],
) -> tuple[Any, bool, int]:
    """Hide other users' Douban Wish collections and normalize the current user's display name."""
    cur_uid = normalize_emby_user_id(current_user_id)
    if not cur_uid:
        return payload, False, 0

    if isinstance(payload, dict):
        for list_key in ("Items", "SearchHints"):
            raw_list = payload.get(list_key)
            if isinstance(raw_list, list):
                kept, modified, hidden = _filter_and_rewrite_item_list(
                    raw_list,
                    current_user_id=cur_uid,
                    wish_owners=wish_owners,
                )
                if not modified:
                    return payload, False, 0
                updated = dict(payload)
                updated[list_key] = kept
                total = updated.get("TotalRecordCount")
                if isinstance(total, int):
                    updated["TotalRecordCount"] = max(len(kept), total - hidden)
                return updated, True, hidden

        owner_uid, display_name = resolve_wish_owner(payload, wish_owners)
        if owner_uid is not None and owner_uid == cur_uid:
            rewritten, renamed = _rewrite_wish_item_name(payload, display_name)
            return rewritten, renamed, 0
        return payload, False, 0

    if isinstance(payload, list):
        kept, modified, hidden = _filter_and_rewrite_item_list(
            payload,
            current_user_id=cur_uid,
            wish_owners=wish_owners,
        )
        return (kept if modified else payload), modified, hidden

    return payload, False, 0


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


def should_apply_collection_reorder(
    query_params: list[tuple[str, str]],
    rule: OrderedCollectionRule,
    *,
    is_latest_endpoint: bool = False,
) -> bool:
    """Return True when proxy reordering should be applied for a collection listing request."""
    if rule.kind == BOXSETS_ROOT_ORDER_KIND:
        if is_latest_endpoint:
            return True
        if is_default_collection_sort(query_params):
            return True
        sort_order = normalize_sort_order(query_params)
        sort_by = normalize_sort_by(query_params)
        return sort_order == "descending" and sort_by in _BOXSETS_HOME_ROW_SORT_BY
    if is_latest_endpoint:
        return False
    return is_default_collection_sort(query_params)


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
