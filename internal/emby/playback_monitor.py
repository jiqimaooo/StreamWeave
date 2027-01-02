"""Real-time playback activity monitor combining stream-start, Emby sessions, and Emby activity log."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.common.redis import get_redis_client
from internal.config.runtime import get_effective_settings
from internal.config.settings import Settings
from internal.db.base import get_session_factory
from internal.db.models import ItemStatus, MediaEpisode, MediaFile, MediaItem
from internal.emby.client import EmbyClient
from internal.incidents import (
    DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS,
    DEFAULT_PLAYBACK_START_SERIES_MODE,
    is_notification_configured,
    notification_config,
    send_playback_start_notification,
)

logger = get_logger("emby_playback_monitor")

_CN_TZ = timezone(timedelta(hours=8))
_GENERIC_EP_NAME_RE = re.compile(r"^(?:第\s*\d+\s*集|episode\s*\d+|ep\.?\s*\d+|\d+)$", re.I)
# Zh Emby ActivityLog: "admin 在 iPhone 上开始播放 新聊斋 - S1, Ep28 - 龙飞相公..."
_ACT_ZH_START_RE = re.compile(r"^(.+?)\s+在\s+(.+?)\s+上开始播放\s+(.+)$")
# En Emby ActivityLog: "admin is playing <title> on <device>" or "admin started playing <title> on <device>"
_ACT_EN_START_RE = re.compile(r"^(.+?)\s+(?:is|started)\s+playing\s+(.+)\s+on\s+(.+)$", re.I)
_ACT_EP_DASH_RE = re.compile(r"^(.+?)\s*-\s*S(\d+)\s*,\s*Ep(\d+)(?:\s*-\s*(.+))?$", re.I)
_EP_CODE_RE = re.compile(r"S(\d{1,2})E(\d{1,3})", re.I)

# Cooldown per (user, title+ep) or media_file_id to prevent duplicate pings across
# /api/v1/play, Emby /Sessions, and Emby ActivityLog.
DEFAULT_REPEAT_COOLDOWN_SECONDS = 3600.0
_CROSS_CHANNEL_TITLE_ANY_COOLDOWN_SECONDS = 60.0
_CLAIM_LEASE_SECONDS = 90
_ACTIVE_REFRESH_INTERVAL_SECONDS = 60.0
_SERIES_ACTIVE_REFRESH_INTERVAL_SECONDS = 20.0
_SERIES_CONTINUOUS_GRACE_SECONDS = 90.0
_STREAM_ONLY_SERIES_GRACE_SECONDS = 360.0
_REDIS_LOCAL_DEBOUNCE_SECONDS = 15.0
_STREAM_TOUCH_THROTTLE_SECONDS = 30.0
_RECENT_EMBY_USER_WINDOW_SECONDS = 90.0
_RANGE_START_RE = re.compile(r"^\s*bytes\s*=\s*(\d+)\s*-", re.I)

_LOCAL_DEDUP: dict[str, float] = {}
_LOCAL_DEDUP_TTL: dict[str, float] = {}
_EMBY_ITEM_TO_MF: dict[str, str] = {}
_MF_ACTIVE_SERIES: dict[str, tuple[list[tuple[str, str]], float, float]] = {}
_INFLIGHT_STREAM_TASKS: set[asyncio.Task] = set()
_INFLIGHT_MEDIA_FILE_IDS: set[str] = set()
_HARD_PROBE_UA_MARKERS = (
    "python-httpx",
    "httpx/",
    "curl/",
    "wget/",
    "streamweave",
    "ffprobe",
    "aiohttp",
    "python-urllib",
)
_AMBIGUOUS_PROBE_UA_MARKERS = ("lavf/", "ffmpeg")


def _is_non_initial_range(range_header: str | None) -> bool:
    """Return True for mid-file byte-range requests (proxy chunks, seeks, reconnects)."""
    if not range_header:
        return False
    match = _RANGE_START_RE.match(str(range_header))
    if not match:
        return False
    try:
        return int(match.group(1)) > 0
    except ValueError:
        return False


def _is_prewarm_suppressed(media_file_id: str, user_agent: str | None) -> bool:
    """Skip stream-start notifications caused by background next-episode prewarm probes."""
    try:
        from internal.playback.prewarm import is_prewarming_media_file
    except Exception:  # noqa: BLE001
        return False
    ua_low = str(user_agent or "").lower()
    is_probe_ua = any(
        marker in ua_low
        for marker in (*_HARD_PROBE_UA_MARKERS, *_AMBIGUOUS_PROBE_UA_MARKERS)
    )
    return is_prewarming_media_file(
        media_file_id,
        include_recent_probe=is_probe_ua,
    )


def _unique_dedup_keys(keys: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for scope, raw_key in keys:
        if not scope or not raw_key:
            continue
        pair = (scope, raw_key)
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


def _prune_local_dedup(now_mono: float, *, default_cooldown: float) -> None:
    if not _LOCAL_DEDUP:
        if _LOCAL_DEDUP_TTL:
            _LOCAL_DEDUP_TTL.clear()
        return
    if len(_LOCAL_DEDUP) <= 512:
        return
    for key, ts in list(_LOCAL_DEDUP.items()):
        ttl = _LOCAL_DEDUP_TTL.get(key, default_cooldown)
        if (now_mono - ts) >= max(ttl, 60.0):
            _LOCAL_DEDUP.pop(key, None)
            _LOCAL_DEDUP_TTL.pop(key, None)


def _local_key_is_active(scope: str, raw_key: str, *, cooldown: float, now_mono: float) -> bool:
    lk = f"{scope}:{raw_key}"
    ts = _LOCAL_DEDUP.get(lk)
    if ts is None:
        return False
    effective_ttl = min(cooldown, _LOCAL_DEDUP_TTL.get(lk, cooldown))
    if (now_mono - ts) < effective_ttl:
        return True
    _LOCAL_DEDUP.pop(lk, None)
    _LOCAL_DEDUP_TTL.pop(lk, None)
    return False


def _normalize_dedup_token(text: str) -> str:
    cleaned = re.sub(r"[《》()（）\s·\-_,，。:：!！?？'\"]+", "", str(text or "").lower())
    return cleaned[:120]


def _extract_title_ep_key(title: str, season: int | None = None, episode: int | None = None) -> str:
    base = _normalize_dedup_token(title)
    if season is not None and episode is not None:
        return f"{base}:s{int(season):02d}e{int(episode):02d}"
    if episode is not None:
        return f"{base}:e{int(episode):02d}"
    return base


def _series_policy(config: dict, *, has_live_session: bool) -> tuple[bool, int, float]:
    """Return (series_once_enabled, cooldown_seconds, effective_series_ttl)."""
    mode = str(
        config.get("playback_start_series_mode") or DEFAULT_PLAYBACK_START_SERIES_MODE
    ).strip().lower()
    series_once = mode == "series_once"
    try:
        cooldown_seconds = int(
            config.get(
                "playback_start_series_cooldown_seconds",
                DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS,
            )
            or 0
        )
    except (TypeError, ValueError):
        cooldown_seconds = DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS
    if not series_once:
        return False, max(0, cooldown_seconds), 0.0
    if cooldown_seconds > 0:
        return True, cooldown_seconds, float(cooldown_seconds)
    grace = _SERIES_CONTINUOUS_GRACE_SECONDS if has_live_session else _STREAM_ONLY_SERIES_GRACE_SECONDS
    return True, 0, grace


def _build_series_tokens(
    *,
    titles: list[str | None] | None = None,
    emby_series_id: str | None = None,
    media_item_id: str | None = None,
) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw_title in titles or ():
        norm = _normalize_dedup_token(raw_title or "")
        if norm:
            tok = f"name:{norm}"
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    sid = str(emby_series_id or "").strip()
    if sid:
        tok = f"emby:{sid}"
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    mid = str(media_item_id or "").strip()
    if mid:
        tok = f"mi:{mid}"
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def _dedup_redis_key(scope: str, raw_key: str) -> str:
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    return f"playback:notify:{scope}:{digest}"


def _item_mf_redis_key(emby_item_id: str) -> str:
    digest = hashlib.sha256(str(emby_item_id).encode("utf-8")).hexdigest()[:24]
    return f"playback:notify:item_mf:{digest}"


async def _record_emby_item_media_file(emby_item_id: str, media_file_id: str, *, ttl: float) -> None:
    eid = str(emby_item_id or "").strip()
    mfid = str(media_file_id or "").strip()
    if not eid or not mfid:
        return
    if len(_EMBY_ITEM_TO_MF) > 512:
        _EMBY_ITEM_TO_MF.clear()
    _EMBY_ITEM_TO_MF[eid] = mfid
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        try:
            await redis.set(_item_mf_redis_key(eid), mfid, ex=max(60, int(ttl)))
        except Exception:  # noqa: BLE001
            pass


async def _pop_emby_item_media_file(emby_item_id: str) -> str | None:
    eid = str(emby_item_id or "").strip()
    if not eid:
        return None
    mfid = _EMBY_ITEM_TO_MF.pop(eid, None)
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        rkey = _item_mf_redis_key(eid)
        try:
            if not mfid and hasattr(redis, "get"):
                raw = await redis.get(rkey)
                if raw:
                    mfid = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            await redis.delete(rkey)
        except Exception:  # noqa: BLE001
            pass
    return mfid


def _register_stream_series_activity(
    media_file_id: str,
    series_keys: list[tuple[str, str]],
    series_ttl: float,
    now_mono: float,
) -> None:
    if not media_file_id or not series_keys or series_ttl <= 0:
        return
    if len(_MF_ACTIVE_SERIES) > 256:
        _MF_ACTIVE_SERIES.clear()
    _MF_ACTIVE_SERIES[media_file_id] = (_unique_dedup_keys(series_keys), float(series_ttl), now_mono)


async def touch_stream_playback_activity(
    media_file_id: str,
    *,
    now_mono: float | None = None,
) -> bool:
    """Extend already-active series TTL when mid-file Range traffic proves playback continues."""
    entry = _MF_ACTIVE_SERIES.get(media_file_id)
    if not entry:
        return False
    series_keys, series_ttl, last_touched = entry
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    if (now_m - last_touched) < _STREAM_TOUCH_THROTTLE_SECONDS:
        return False

    ttl_int = max(30, int(series_ttl))
    touched = False
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None

    if redis is not None:
        for scope, raw_key in series_keys:
            rkey = _dedup_redis_key(scope, raw_key)
            try:
                if hasattr(redis, "expire"):
                    if await redis.expire(rkey, ttl_int):
                        touched = True
                elif await redis.exists(rkey):
                    await redis.set(rkey, "1", ex=ttl_int)
                    touched = True
            except Exception:  # noqa: BLE001
                pass
        if touched:
            local_ttl = min(float(ttl_int), _REDIS_LOCAL_DEBOUNCE_SECONDS)
            for scope, raw_key in series_keys:
                lk = f"{scope}:{raw_key}"
                if lk in _LOCAL_DEDUP:
                    _LOCAL_DEDUP[lk] = now_m
                    _LOCAL_DEDUP_TTL[lk] = local_ttl
    else:
        for scope, raw_key in series_keys:
            if _local_key_is_active(scope, raw_key, cooldown=series_ttl, now_mono=now_m):
                lk = f"{scope}:{raw_key}"
                _LOCAL_DEDUP[lk] = now_m
                _LOCAL_DEDUP_TTL[lk] = float(ttl_int)
                touched = True

    if touched:
        _MF_ACTIVE_SERIES[media_file_id] = (series_keys, series_ttl, now_m)
    else:
        _MF_ACTIVE_SERIES.pop(media_file_id, None)
    return touched


async def _is_recently_notified(
    keys: list[tuple[str, str]],
    *,
    cooldown: float,
    now_mono: float,
    short_keys: list[tuple[str, str]] | None = None,
    short_cooldown: float = _CROSS_CHANNEL_TITLE_ANY_COOLDOWN_SECONDS,
    series_keys: list[tuple[str, str]] | None = None,
    series_ttl: float = 0.0,
) -> bool:
    _prune_local_dedup(now_mono, default_cooldown=cooldown)
    primary = _unique_dedup_keys(keys)
    series_primary = _unique_dedup_keys(series_keys or []) if series_ttl > 0 else []
    secondary = _unique_dedup_keys(short_keys or [])
    for scope, raw_key in primary:
        if _local_key_is_active(scope, raw_key, cooldown=cooldown, now_mono=now_mono):
            return True
    for scope, raw_key in series_primary:
        if _local_key_is_active(scope, raw_key, cooldown=series_ttl, now_mono=now_mono):
            return True
    for scope, raw_key in secondary:
        if _local_key_is_active(scope, raw_key, cooldown=short_cooldown, now_mono=now_mono):
            return True
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        for scope, raw_key in [*primary, *series_primary, *secondary]:
            try:
                if await redis.exists(_dedup_redis_key(scope, raw_key)):
                    return True
            except Exception:  # noqa: BLE001
                pass
    return False


async def _mark_notified(
    keys: list[tuple[str, str]],
    *,
    cooldown: float,
    now_mono: float,
    short_keys: list[tuple[str, str]] | None = None,
    short_cooldown: float = _CROSS_CHANNEL_TITLE_ANY_COOLDOWN_SECONDS,
    series_keys: list[tuple[str, str]] | None = None,
    series_ttl: float = 0.0,
) -> None:
    ttl = max(30, int(cooldown))
    s_ttl = max(30, int(series_ttl)) if series_ttl > 0 else 0
    short_ttl = max(15, int(min(short_cooldown, cooldown)))
    primary = _unique_dedup_keys(keys)
    series_primary = _unique_dedup_keys(series_keys or []) if s_ttl > 0 else []
    secondary = _unique_dedup_keys(short_keys or [])
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    redis_ok = False
    if redis is not None:
        for scope, raw_key in primary:
            try:
                await redis.set(_dedup_redis_key(scope, raw_key), "1", ex=ttl)
                redis_ok = True
            except Exception:  # noqa: BLE001
                pass
        for scope, raw_key in series_primary:
            try:
                await redis.set(_dedup_redis_key(scope, raw_key), "1", ex=s_ttl)
                redis_ok = True
            except Exception:  # noqa: BLE001
                pass
        for scope, raw_key in secondary:
            try:
                await redis.set(_dedup_redis_key(scope, raw_key), "1", ex=short_ttl)
                redis_ok = True
            except Exception:  # noqa: BLE001
                pass

    # When Redis is healthy, keep in-process cache short so cross-process clears
    # (e.g. zero-cooldown playback stop cleared by worker) propagate immediately.
    local_primary_ttl = min(float(ttl), _REDIS_LOCAL_DEBOUNCE_SECONDS) if redis_ok else float(ttl)
    local_series_ttl = min(float(s_ttl), _REDIS_LOCAL_DEBOUNCE_SECONDS) if redis_ok else float(s_ttl)
    local_short_ttl = min(float(short_ttl), _REDIS_LOCAL_DEBOUNCE_SECONDS) if redis_ok else float(short_ttl)
    for scope, raw_key in primary:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP[lk] = now_mono
        _LOCAL_DEDUP_TTL[lk] = local_primary_ttl
    for scope, raw_key in series_primary:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP[lk] = now_mono
        _LOCAL_DEDUP_TTL[lk] = local_series_ttl
    for scope, raw_key in secondary:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP[lk] = now_mono
        _LOCAL_DEDUP_TTL[lk] = local_short_ttl


async def _clear_notified(keys: list[tuple[str, str]]) -> None:
    unique = _unique_dedup_keys(keys)
    if not unique:
        return
    for scope, raw_key in unique:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP.pop(lk, None)
        _LOCAL_DEDUP_TTL.pop(lk, None)
        if scope == "mf":
            _MF_ACTIVE_SERIES.pop(raw_key, None)
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        for scope, raw_key in unique:
            try:
                await redis.delete(_dedup_redis_key(scope, raw_key))
            except Exception:  # noqa: BLE001
                pass


async def _claim_notified(
    keys: list[tuple[str, str]],
    *,
    cooldown: float,
    now_mono: float,
    check_short_keys: list[tuple[str, str]] | None = None,
    write_short_keys: list[tuple[str, str]] | None = None,
    short_cooldown: float = _CROSS_CHANNEL_TITLE_ANY_COOLDOWN_SECONDS,
    series_keys: list[tuple[str, str]] | None = None,
    series_ttl: float = 0.0,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]], list[str]] | None:
    """Atomically claim notification keys before external I/O to eliminate cross-process races."""
    _prune_local_dedup(now_mono, default_cooldown=cooldown)
    primary = _unique_dedup_keys(keys)
    series_primary = _unique_dedup_keys(series_keys or []) if series_ttl > 0 else []
    check_short = _unique_dedup_keys(check_short_keys or [])
    write_short = _unique_dedup_keys(write_short_keys or [])
    # Only fallback keys require mutual exclusion; *_recent markers are shared advisory
    # markers so two distinct real users watching the same title/series never block each other.
    exclusive_scopes = {"title_fallback", "series_fallback"}
    exclusive_short = [(s, k) for s, k in write_short if s in exclusive_scopes]
    advisory_short = [(s, k) for s, k in write_short if s not in exclusive_scopes]

    for scope, raw_key in primary:
        if _local_key_is_active(scope, raw_key, cooldown=cooldown, now_mono=now_mono):
            return None
    for scope, raw_key in series_primary:
        if _local_key_is_active(scope, raw_key, cooldown=series_ttl, now_mono=now_mono):
            return None
    for scope, raw_key in _unique_dedup_keys([*check_short, *exclusive_short]):
        if _local_key_is_active(scope, raw_key, cooldown=short_cooldown, now_mono=now_mono):
            return None

    claim_ttl = max(30, min(int(cooldown), _CLAIM_LEASE_SECONDS))
    series_claim_ttl = max(30, min(int(series_ttl), _CLAIM_LEASE_SECONDS)) if series_primary else 0
    short_claim_ttl = max(15, min(int(short_cooldown), _CLAIM_LEASE_SECONDS))
    claimed_redis_keys: list[str] = []

    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None

    redis_ok = False
    if redis is not None:
        # Check cross-channel short keys first so a real-user event yields to a recent fallback ping.
        for scope, raw_key in check_short:
            try:
                if await redis.exists(_dedup_redis_key(scope, raw_key)):
                    return None
            except Exception:  # noqa: BLE001
                pass
        # Atomically claim primary + series + exclusive fallback keys via SET NX.
        claim_targets: list[tuple[str, int]] = (
            [(_dedup_redis_key(scope, raw_key), claim_ttl) for scope, raw_key in primary]
            + [(_dedup_redis_key(scope, raw_key), series_claim_ttl) for scope, raw_key in series_primary]
            + [(_dedup_redis_key(scope, raw_key), short_claim_ttl) for scope, raw_key in exclusive_short]
        )
        seen_rkeys: set[str] = set()
        for rkey, rttl in claim_targets:
            if rkey in seen_rkeys:
                continue
            seen_rkeys.add(rkey)
            try:
                acquired = await redis.set(rkey, "1", ex=rttl, nx=True)
                redis_ok = True
            except Exception:  # noqa: BLE001
                continue
            if not acquired:
                for prev in claimed_redis_keys:
                    try:
                        await redis.delete(prev)
                    except Exception:  # noqa: BLE001
                        pass
                return None
            claimed_redis_keys.append(rkey)
        # Double-check cross-channel short keys after acquiring our claim so a fallback
        # notification yields cleanly even under same-millisecond races with a real user.
        exclusive_short_set = set(exclusive_short)
        for scope, raw_key in check_short:
            if (scope, raw_key) in exclusive_short_set:
                continue
            try:
                if await redis.exists(_dedup_redis_key(scope, raw_key)):
                    for prev in claimed_redis_keys:
                        try:
                            await redis.delete(prev)
                        except Exception:  # noqa: BLE001
                            pass
                    return None
            except Exception:  # noqa: BLE001
                pass
        # Write advisory short keys (e.g. title_recent, series_recent) non-exclusively so
        # concurrent fallback pings immediately see a real user is already notifying.
        for scope, raw_key in advisory_short:
            try:
                await redis.set(_dedup_redis_key(scope, raw_key), "1", ex=short_claim_ttl)
            except Exception:  # noqa: BLE001
                pass

    # Mark in-process local claim immediately after Redis NX succeeds.
    local_claim_ttl = min(float(claim_ttl), _REDIS_LOCAL_DEBOUNCE_SECONDS) if redis_ok else float(claim_ttl)
    local_series_claim_ttl = (
        min(float(series_claim_ttl), _REDIS_LOCAL_DEBOUNCE_SECONDS) if redis_ok else float(series_claim_ttl)
    )
    local_short_claim_ttl = (
        min(float(short_claim_ttl), _REDIS_LOCAL_DEBOUNCE_SECONDS) if redis_ok else float(short_claim_ttl)
    )
    for scope, raw_key in primary:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP[lk] = now_mono
        _LOCAL_DEDUP_TTL[lk] = local_claim_ttl
    for scope, raw_key in series_primary:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP[lk] = now_mono
        _LOCAL_DEDUP_TTL[lk] = local_series_claim_ttl
    for scope, raw_key in write_short:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP[lk] = now_mono
        _LOCAL_DEDUP_TTL[lk] = local_short_claim_ttl
    return primary, series_primary, write_short, claimed_redis_keys


async def _release_claimed_notified(
    primary: list[tuple[str, str]],
    series_primary: list[tuple[str, str]],
    write_short: list[tuple[str, str]],
    claimed_redis_keys: list[str],
) -> None:
    for scope, raw_key in [*primary, *series_primary, *write_short]:
        lk = f"{scope}:{raw_key}"
        _LOCAL_DEDUP.pop(lk, None)
        _LOCAL_DEDUP_TTL.pop(lk, None)
    if not claimed_redis_keys:
        return
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        for rkey in claimed_redis_keys:
            try:
                await redis.delete(rkey)
            except Exception:  # noqa: BLE001
                pass


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Truncate >6 fractional digits (Emby often emits 7-digit .NET ticks)
    text = re.sub(r"\.(\d{6})\d+", r".\1", text)
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _normalize_media_rel_path(path: str | None) -> str:
    raw = str(path or "").replace("\\", "/").strip()
    if not raw:
        return ""
    marker = "/strm/"
    low = raw.lower()
    idx = low.find(marker)
    if idx != -1:
        return raw[idx + 1 :].lower()
    if low.startswith("strm/"):
        return raw.lower()
    if low.startswith("/media/"):
        return raw[len("/media/") :].lstrip("/").lower()
    return raw.lstrip("/").lower()


def _emby_path_matches(item_path: str | None, expected_logical_path: str | None) -> bool | None:
    """Compare an Emby NowPlayingItem.Path against MediaFile.logical_path.

    Returns True on match, False on definite mismatch, or None if either side lacks a path.
    """
    a = _normalize_media_rel_path(item_path)
    b = _normalize_media_rel_path(expected_logical_path)
    if not a or not b:
        return None
    if a == b:
        return True
    return a.rsplit("/", 1)[-1] == b.rsplit("/", 1)[-1]


def _pick_recent_emby_session(
    sessions: list[dict[str, Any]],
    *,
    expected_title: str = "",
    expected_season: int | None = None,
    expected_episode: int | None = None,
    expected_logical_path: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    """Find the active playing session or most recently active real user session in Emby."""
    now = now_utc or datetime.now(timezone.utc)
    norm_expected = _normalize_dedup_token(expected_title)

    # 1. Exact NowPlayingItem match only; never attribute someone else's unrelated movie
    # or a different episode of the same series (e.g. next-episode prewarm / pre-buffer).
    for sess in sessions:
        if not isinstance(sess, dict) or not sess.get("UserName"):
            continue
        item = sess.get("NowPlayingItem")
        if isinstance(item, dict):
            path_match = _emby_path_matches(item.get("Path"), expected_logical_path)
            if path_match is True:
                return sess
            if path_match is False:
                continue
            item_title = _normalize_dedup_token(str(item.get("SeriesName") or item.get("Name") or ""))
            if not (norm_expected and item_title and (norm_expected in item_title or item_title in norm_expected)):
                continue
            item_type = str(item.get("Type") or "").strip().lower()
            item_season = item.get("ParentIndexNumber")
            item_episode = item.get("IndexNumber")
            if expected_season is not None or expected_episode is not None:
                if item_type == "episode" or item_season is not None or item_episode is not None:
                    try:
                        if (
                            expected_season is not None
                            and item_season is not None
                            and int(item_season) != int(expected_season)
                        ):
                            continue
                        if (
                            expected_episode is not None
                            and item_episode is not None
                            and int(item_episode) != int(expected_episode)
                        ):
                            continue
                    except (TypeError, ValueError):
                        continue
            return sess

    # 2. Most recently active real user session within 90s without a conflicting NowPlayingItem
    # (e.g., iPhone SenPlayer which fetched PlaybackInfo right before opening /api/v1/play).
    best_sess: dict[str, Any] | None = None
    best_age = _RECENT_EMBY_USER_WINDOW_SECONDS + 1.0
    for sess in sessions:
        if not isinstance(sess, dict) or not sess.get("UserName"):
            continue
        if isinstance(sess.get("NowPlayingItem"), dict):
            continue
        last_dt = _parse_iso_utc(sess.get("LastActivityDate"))
        if last_dt is None:
            continue
        age = abs((now - last_dt).total_seconds())
        if age <= _RECENT_EMBY_USER_WINDOW_SECONDS and age < best_age:
            best_age = age
            best_sess = sess
    return best_sess


def _has_other_episode_playing_in_series(
    sessions: list[dict[str, Any]],
    *,
    expected_title: str,
    expected_season: int | None = None,
    expected_episode: int | None = None,
    expected_logical_path: str | None = None,
) -> bool:
    """Return True if an Emby session is actively playing a different episode of the same show."""
    norm_expected = _normalize_dedup_token(expected_title)
    if not norm_expected:
        return False
    for sess in sessions:
        if not isinstance(sess, dict) or not sess.get("UserName"):
            continue
        item = sess.get("NowPlayingItem")
        if not isinstance(item, dict):
            continue
        item_title = _normalize_dedup_token(str(item.get("SeriesName") or item.get("Name") or ""))
        if not (item_title and (norm_expected in item_title or item_title in norm_expected)):
            continue
        path_match = _emby_path_matches(item.get("Path"), expected_logical_path)
        if path_match is False:
            return True
        if path_match is True:
            continue
        item_season = item.get("ParentIndexNumber")
        item_episode = item.get("IndexNumber")
        try:
            if (
                expected_season is not None
                and item_season is not None
                and int(item_season) != int(expected_season)
            ):
                return True
            if (
                expected_episode is not None
                and item_episode is not None
                and int(item_episode) != int(expected_episode)
            ):
                return True
        except (TypeError, ValueError):
            continue
    return False


def format_emby_playing_item(item: dict[str, Any]) -> tuple[str, str]:
    """Return (media_label, video_spec_label) from an Emby NowPlayingItem payload."""
    item_type = str(item.get("Type") or "").strip().lower()
    name = str(item.get("Name") or "未知影片").strip()
    year = item.get("ProductionYear")
    year_part = f" ({year})" if year else ""

    if item_type == "episode":
        series_name = str(item.get("SeriesName") or "").strip()
        season_num = item.get("ParentIndexNumber")
        ep_num = item.get("IndexNumber")
        ep_code = ""
        if season_num is not None and ep_num is not None:
            ep_code = f" S{int(season_num):02d}E{int(ep_num):02d}"
        elif ep_num is not None:
            ep_code = f" E{int(ep_num):02d}"
        base = f"《{series_name}》{year_part}{ep_code}" if series_name else f"《{name}》{year_part}{ep_code}"
        if series_name and name and name != series_name and not _GENERIC_EP_NAME_RE.match(name):
            media_label = f"{base} · {name}"
        else:
            media_label = base
    else:
        media_label = f"《{name}》{year_part}"

    spec_parts: list[str] = []
    streams = item.get("MediaStreams") or []
    video_stream = next(
        (s for s in streams if isinstance(s, dict) and str(s.get("Type") or "").lower() == "video"),
        None,
    )
    if video_stream:
        height = int(video_stream.get("Height") or 0)
        width = int(video_stream.get("Width") or 0)
        if height >= 2000 or width >= 3500:
            spec_parts.append("4K")
        elif height >= 1000 or width >= 1800:
            spec_parts.append("1080p")
        elif height >= 700 or width >= 1200:
            spec_parts.append("720p")
        elif height > 0:
            spec_parts.append(f"{height}p")

        vrange = str(video_stream.get("VideoRangeType") or video_stream.get("VideoRange") or "").strip()
        vrange_upper = vrange.upper()
        if "DOVI" in vrange_upper or "DOLBY" in vrange_upper:
            spec_parts.append("Dolby Vision")
        elif "HDR10+" in vrange_upper:
            spec_parts.append("HDR10+")
        elif "HDR" in vrange_upper:
            spec_parts.append("HDR")
        elif "HLG" in vrange_upper:
            spec_parts.append("HLG")

        codec = str(video_stream.get("Codec") or "").strip().upper()
        if codec:
            if codec == "H265":
                codec = "HEVC"
            spec_parts.append(codec)

    return media_label, " · ".join(spec_parts)


def format_device_label(sess: dict[str, Any]) -> str:
    device = str(sess.get("DeviceName") or "").strip()
    client = str(sess.get("Client") or "").strip()
    if device and client and device.lower() != client.lower():
        return f"{device} · {client}"
    return device or client or "未知设备"


def parse_activity_playback_start(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Parse an Emby ActivityLog playback.start entry into structured notification fields."""
    if str(entry.get("Type") or "").strip().lower() != "playback.start":
        return None
    name = str(entry.get("Name") or "").strip()
    if not name:
        return None
    user_name = "未知用户"
    device_name = ""
    raw_media = name

    m_zh = _ACT_ZH_START_RE.match(name)
    if m_zh:
        user_name = m_zh.group(1).strip()
        device_name = m_zh.group(2).strip()
        raw_media = m_zh.group(3).strip()
    else:
        m_en = _ACT_EN_START_RE.match(name)
        if m_en:
            user_name = m_en.group(1).strip()
            raw_media = m_en.group(2).strip()
            device_name = m_en.group(3).strip()

    season_num: int | None = None
    ep_num: int | None = None
    base_title = raw_media
    media_label = f"《{raw_media}》"

    m_ep = _ACT_EP_DASH_RE.match(raw_media)
    if m_ep:
        base_title = m_ep.group(1).strip()
        season_num = int(m_ep.group(2))
        ep_num = int(m_ep.group(3))
        ep_title = (m_ep.group(4) or "").strip()
        ep_code = f"S{season_num:02d}E{ep_num:02d}"
        if ep_title and not _GENERIC_EP_NAME_RE.match(ep_title):
            media_label = f"《{base_title}》 {ep_code} · {ep_title}"
        else:
            media_label = f"《{base_title}》 {ep_code}"
    else:
        m_code = _EP_CODE_RE.search(raw_media)
        if m_code:
            season_num = int(m_code.group(1))
            ep_num = int(m_code.group(2))
            base_title = raw_media[: m_code.start()].strip(" -·") or raw_media

    dedup_title_key = _extract_title_ep_key(base_title, season_num, ep_num)
    return {
        "user_name": user_name,
        "device_label": device_name or "未知设备",
        "media_label": media_label,
        "title": base_title,
        "dedup_title_key": dedup_title_key,
        "item_id": str(entry.get("ItemId") or ""),
        "is_episode": season_num is not None or ep_num is not None,
    }


def _humanize_user_agent(user_agent: str | None, client_ip: str | None) -> str:
    ua = str(user_agent or "").strip()
    low = ua.lower()
    for name in ("SenPlayer", "Infuse", "VidHub", "VLC", "mpv", "PotPlayer", "Kodi", "Emby"):
        if name.lower() in low:
            return f"{name}" + (f" ({client_ip})" if client_ip and not client_ip.startswith("172.") else "")
    if "applecoremedia" in low or "cfnetwork" in low:
        return "Apple 媒体播放器"
    if ua and not any(m in low for m in _AMBIGUOUS_PROBE_UA_MARKERS):
        return ua.split(" ")[0][:40]
    return f"直连播放器 ({client_ip})" if client_ip and not client_ip.startswith("172.") else "播放器客户端"


async def notify_playback_started_from_stream(
    media_file_id: str,
    *,
    user_agent: str | None = None,
    client_ip: str | None = None,
    range_header: str | None = None,
    settle_delay: float = 1.5,
    emby_client: EmbyClient | None = None,
    notify_transport=None,
    now_mono: float | None = None,
    cooldown_seconds: float = DEFAULT_REPEAT_COOLDOWN_SECONDS,
) -> bool:
    """Fast-path playback-start push triggered by /api/v1/play GET success."""
    ua_low = str(user_agent or "").lower()
    if any(marker in ua_low for marker in _HARD_PROBE_UA_MARKERS):
        return False
    if _is_non_initial_range(range_header):
        return False
    if _is_prewarm_suppressed(media_file_id, user_agent):
        return False
    is_ambiguous_probe = any(marker in ua_low for marker in _AMBIGUOUS_PROBE_UA_MARKERS)

    now_m = time.monotonic() if now_mono is None else float(now_mono)
    if media_file_id in _INFLIGHT_MEDIA_FILE_IDS:
        return False
    if await _is_recently_notified([("mf", media_file_id)], cooldown=cooldown_seconds, now_mono=now_m):
        return False

    _INFLIGHT_MEDIA_FILE_IDS.add(media_file_id)
    try:
        if settle_delay > 0:
            await asyncio.sleep(settle_delay)
        if _is_prewarm_suppressed(media_file_id, user_agent):
            return False

        async with get_session_factory()() as db:
            config = await notification_config(db)
            if (
                not config.get("enabled")
                or not config.get("notify_on_playback_start")
                or not is_notification_configured(config)
            ):
                return False

            mf = await db.get(MediaFile, media_file_id)
            if mf is None:
                return False
            item = await db.get(MediaItem, mf.media_item_id) if mf.media_item_id else None
            ep = await db.get(MediaEpisode, mf.episode_id) if mf.episode_id else None
            title = (item.title if item else None) or mf.filename or "未知影片"
            year_part = f" ({item.year})" if item and item.year else ""
            ep_part = f" S{ep.season_number:02d}E{ep.episode_number:02d}" if ep is not None else ""
            media_label = f"《{title}》{year_part}{ep_part}"
            spec_parts = [p for p in (mf.resolution, mf.hdr_type, mf.codec) if p]
            spec_label = " · ".join(spec_parts)

            settings = await get_effective_settings(db)
            client = emby_client or EmbyClient(settings)
            sessions: list[dict[str, Any]] = []
            matched_session: dict[str, Any] | None = None
            if client.enabled:
                try:
                    sessions = await client.list_sessions()
                    matched_session = _pick_recent_emby_session(
                        sessions,
                        expected_title=title,
                        expected_season=ep.season_number if ep is not None else None,
                        expected_episode=ep.episode_number if ep is not None else None,
                        expected_logical_path=mf.logical_path,
                    )
                except Exception:  # noqa: BLE001
                    sessions = []
                    matched_session = None

            # Avoid false positives from Emby's background STRM ffprobe scans (Lavf/ffmpeg)
            # when no real Emby user has been active recently.
            if is_ambiguous_probe and matched_session is None:
                return False

            # When a player pre-buffers the next episode while Emby is still playing the
            # previous episode of the same show, defer cleanly to PlaybackSessionMonitor so
            # we neither misreport the previous episode nor emit a premature "直连观众" card.
            if matched_session is None and sessions and _has_other_episode_playing_in_series(
                sessions,
                expected_title=title,
                expected_season=ep.season_number if ep is not None else None,
                expected_episode=ep.episode_number if ep is not None else None,
                expected_logical_path=mf.logical_path,
            ):
                return False

            extra_emby_keys: list[tuple[str, str]] = []
            title_tokens: list[str] = []
            emby_item_id = ""
            emby_series_id = ""
            emby_series_name = ""
            has_live_now_playing = False
            now_item: dict[str, Any] | None = None
            if matched_session is not None:
                user_name = str(matched_session.get("UserName") or "未知用户").strip()
                device_label = format_device_label(matched_session)
                raw_now_item = matched_session.get("NowPlayingItem")
                if isinstance(raw_now_item, dict):
                    now_item = raw_now_item
                    has_live_now_playing = True
                    emby_label, emby_spec = format_emby_playing_item(now_item)
                    if emby_label:
                        media_label = emby_label
                    if emby_spec:
                        spec_label = emby_spec
                    emby_item_id = str(now_item.get("Id") or "").strip()
                    emby_series_id = str(now_item.get("SeriesId") or "").strip()
                    emby_series_name = str(now_item.get("SeriesName") or "").strip()
                    norm_user = _normalize_dedup_token(user_name)
                    if emby_item_id:
                        extra_emby_keys.append(("emby_item", f"{norm_user}:{emby_item_id}"))
                        extra_emby_keys.append(("session_item", f"{user_name}|{device_label}|{emby_item_id}"))
                    emby_title = str(now_item.get("SeriesName") or now_item.get("Name") or "").strip()
                    emby_is_ep = str(now_item.get("Type") or "").lower() == "episode"
                    emby_season = now_item.get("ParentIndexNumber") if emby_is_ep else None
                    emby_ep = now_item.get("IndexNumber") if emby_is_ep else None
                    if emby_title:
                        emby_title_key = _extract_title_ep_key(emby_title, emby_season, emby_ep)
                        extra_emby_keys.append(("title", f"{norm_user}:{emby_title_key}"))
                        title_tokens.append(emby_title_key)
            else:
                user_name = "直连观众"
                device_label = _humanize_user_agent(user_agent, client_ip)

            norm_user = _normalize_dedup_token(user_name)
            item_media_type = str(
                getattr(item.media_type, "value", item.media_type) if item is not None else ""
            ).strip().lower()
            is_episode = (
                ep is not None
                or item_media_type == "tv"
                or (isinstance(now_item, dict) and str(now_item.get("Type") or "").strip().lower() == "episode")
            )
            series_once_enabled, _, series_ttl = _series_policy(
                config, has_live_session=has_live_now_playing
            )
            series_tokens = (
                _build_series_tokens(
                    titles=[title, emby_series_name],
                    emby_series_id=emby_series_id,
                    media_item_id=item.id if item is not None else None,
                )
                if (series_once_enabled and is_episode)
                else []
            )
            series_keys = _unique_dedup_keys(
                [("series", f"{norm_user}:{tok}") for tok in series_tokens]
            )

            title_ep_key = _extract_title_ep_key(
                title,
                ep.season_number if ep is not None else None,
                ep.episode_number if ep is not None else None,
            )
            title_tokens.append(title_ep_key)
            dedup_keys = _unique_dedup_keys([
                ("mf", media_file_id),
                ("title", f"{norm_user}:{title_ep_key}"),
                *extra_emby_keys,
            ])
            fallback_short_keys = _unique_dedup_keys(
                [("title_fallback", tok) for tok in title_tokens]
                + [("series_fallback", tok) for tok in series_tokens]
            )
            recent_short_keys = _unique_dedup_keys(
                [("title_recent", tok) for tok in title_tokens]
                + [("series_recent", tok) for tok in series_tokens]
            )

            now_m2 = time.monotonic() if now_mono is None else float(now_mono)
            if matched_session is None:
                check_short = recent_short_keys
                write_short = fallback_short_keys
            else:
                check_short = fallback_short_keys
                write_short = recent_short_keys
            claimed = await _claim_notified(
                dedup_keys,
                cooldown=cooldown_seconds,
                now_mono=now_m2,
                check_short_keys=check_short,
                write_short_keys=write_short,
                series_keys=series_keys,
                series_ttl=series_ttl,
            )
            if claimed is None:
                # If suppressed because the user is binge-watching the next episode of the
                # same series, refresh the series lease and bind this media_file_id so
                # mid-file Range traffic keeps the binge session alive.
                if series_keys and series_ttl > 0 and await _is_recently_notified(
                    [],
                    cooldown=cooldown_seconds,
                    now_mono=now_m2,
                    series_keys=series_keys,
                    series_ttl=series_ttl,
                ):
                    await _mark_notified(
                        dedup_keys,
                        cooldown=cooldown_seconds,
                        now_mono=now_m2,
                        short_keys=write_short,
                        series_keys=series_keys,
                        series_ttl=series_ttl,
                    )
                    _register_stream_series_activity(media_file_id, series_keys, series_ttl, now_m2)
                    if emby_item_id:
                        await _record_emby_item_media_file(emby_item_id, media_file_id, ttl=cooldown_seconds)
                return False
            claimed_primary, claimed_series, claimed_short, claimed_rkeys = claimed

            started_str = datetime.now(_CN_TZ).strftime("%H:%M:%S")
            ok = False
            try:
                ok = await send_playback_start_notification(
                    db,
                    user_name=user_name,
                    media_label=media_label,
                    device_label=device_label,
                    spec_label=spec_label,
                    started_at_text=started_str,
                    context={
                        "media_file_id": media_file_id,
                        "media_item_id": item.id if item else None,
                        "poster_path": item.poster_path if item else None,
                        "user_name": user_name,
                        "device": device_label,
                        "title": title,
                    },
                    transport=notify_transport,
                )
            except Exception:
                await _release_claimed_notified(claimed_primary, claimed_series, claimed_short, claimed_rkeys)
                raise
            if ok:
                await _mark_notified(
                    claimed_primary,
                    cooldown=cooldown_seconds,
                    now_mono=now_m2,
                    short_keys=claimed_short,
                    series_keys=claimed_series,
                    series_ttl=series_ttl,
                )
                if claimed_series and series_ttl > 0:
                    _register_stream_series_activity(media_file_id, claimed_series, series_ttl, now_m2)
                if emby_item_id:
                    await _record_emby_item_media_file(emby_item_id, media_file_id, ttl=cooldown_seconds)
            else:
                await _release_claimed_notified(claimed_primary, claimed_series, claimed_short, claimed_rkeys)
            return ok
    finally:
        _INFLIGHT_MEDIA_FILE_IDS.discard(media_file_id)


def schedule_stream_playback_notification(
    media_file_id: str,
    *,
    user_agent: str | None = None,
    client_ip: str | None = None,
    range_header: str | None = None,
) -> None:
    """Fire-and-forget non-blocking stream playback notification hook for /api/v1/play."""
    ua_low = str(user_agent or "").lower()
    if any(marker in ua_low for marker in _HARD_PROBE_UA_MARKERS):
        return
    if _is_prewarm_suppressed(media_file_id, user_agent):
        return
    if _is_non_initial_range(range_header):
        entry = _MF_ACTIVE_SERIES.get(media_file_id)
        if entry is not None:
            now_m = time.monotonic()
            if (now_m - entry[2]) >= _STREAM_TOUCH_THROTTLE_SECONDS:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return

                async def _touch_runner() -> None:
                    try:
                        await touch_stream_playback_activity(media_file_id)
                    except Exception:  # noqa: BLE001
                        logger.debug("stream series keepalive failed mf=%s", media_file_id, exc_info=True)

                task = loop.create_task(_touch_runner())
                _INFLIGHT_STREAM_TASKS.add(task)
                task.add_done_callback(_INFLIGHT_STREAM_TASKS.discard)
        return
    # Fast local short-circuit for hot Range requests.
    if media_file_id in _INFLIGHT_MEDIA_FILE_IDS:
        return
    now_m = time.monotonic()
    if _local_key_is_active("mf", media_file_id, cooldown=DEFAULT_REPEAT_COOLDOWN_SECONDS, now_mono=now_m):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _runner() -> None:
        try:
            await notify_playback_started_from_stream(
                media_file_id,
                user_agent=user_agent,
                client_ip=client_ip,
                range_header=range_header,
            )
        except Exception:  # noqa: BLE001
            logger.debug("stream playback notification failed mf=%s", media_file_id, exc_info=True)

    task = loop.create_task(_runner())
    _INFLIGHT_STREAM_TASKS.add(task)
    task.add_done_callback(_INFLIGHT_STREAM_TASKS.discard)


class PlaybackSessionMonitor:
    """Tracks Emby Sessions & ActivityLog playback.start events and sends notifications."""

    def __init__(self, *, repeat_cooldown_seconds: float = DEFAULT_REPEAT_COOLDOWN_SECONDS) -> None:
        self._repeat_cooldown = float(repeat_cooldown_seconds)
        self._seeded = False
        self._active: dict[str, str] = {}
        self._active_meta: dict[str, dict[str, Any]] = {}
        self._active_refreshed_at: dict[str, float] = {}
        self._stopped_sessions: dict[str, dict[str, Any]] = {}
        self._last_activity_id: int | None = None

    def reset(self) -> None:
        self._seeded = False
        self._active.clear()
        self._active_meta.clear()
        self._active_refreshed_at.clear()
        self._stopped_sessions.clear()
        self._last_activity_id = None

    async def poll_once(
        self,
        db: AsyncSession,
        settings: Settings,
        *,
        emby_client: EmbyClient | None = None,
        notify_transport=None,
        now_mono: float | None = None,
    ) -> int:
        config = await notification_config(db)
        if (
            not config.get("enabled")
            or not config.get("notify_on_playback_start")
            or not is_notification_configured(config)
        ):
            self.reset()
            return 0

        client = emby_client or EmbyClient(settings)
        if not client.enabled:
            self.reset()
            return 0

        sessions = await client.list_sessions()
        activities: list[dict[str, Any]] = []
        if hasattr(client, "list_activity_log"):
            try:
                activities = await client.list_activity_log(limit=15)
            except Exception:  # noqa: BLE001
                activities = []

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        series_once_enabled, series_cooldown_seconds, live_series_ttl = _series_policy(
            config, has_live_session=True
        )
        _, _, stream_series_ttl = _series_policy(config, has_live_session=False)

        # Pre-collect live series keys per session so expired stop cleanup never clears
        # a series that the same user is still actively watching on another device.
        live_series_by_sess: dict[str, set[tuple[str, str]]] = {}
        for sess in sessions:
            if not isinstance(sess, dict):
                continue
            item = sess.get("NowPlayingItem")
            if not isinstance(item, dict):
                continue
            if str(item.get("Type") or "").strip().lower() != "episode":
                continue
            u_name = str(sess.get("UserName") or "未知用户").strip()
            dev_lbl = format_device_label(sess)
            s_key = str(sess.get("Id") or f"{u_name}|{dev_lbl}").strip()
            s_tokens = _build_series_tokens(
                titles=[str(item.get("SeriesName") or item.get("Name") or "")],
                emby_series_id=str(item.get("SeriesId") or ""),
            )
            norm_u = _normalize_dedup_token(u_name)
            live_series_by_sess[s_key] = {("series", f"{norm_u}:{tok}") for tok in s_tokens}

        # 0. In zero-cooldown mode, release dedup/series keys once a stopped episode session
        # stays idle past the continuous-watch grace window, so resuming later notifies again.
        for stopped_key, stopped_info in list(self._stopped_sessions.items()):
            stopped_age = now_m - float(stopped_info.get("stopped_at") or 0.0)
            if series_once_enabled and series_cooldown_seconds == 0 and stopped_info.get("is_episode"):
                if stopped_age >= _SERIES_CONTINUOUS_GRACE_SECONDS:
                    other_live_series: set[tuple[str, str]] = set()
                    for other_sess_key, skeys in live_series_by_sess.items():
                        if other_sess_key != stopped_key:
                            other_live_series.update(skeys)
                    clear_targets: list[tuple[str, str]] = list(stopped_info.get("dedup_keys") or [])
                    for pair in stopped_info.get("series_keys") or []:
                        if pair not in other_live_series:
                            clear_targets.append(pair)
                    stopped_item_id = str(stopped_info.get("item_id") or "").strip()
                    stopped_norm_user = _normalize_dedup_token(str(stopped_info.get("user_name") or ""))
                    if stopped_item_id:
                        linked_mf = await _pop_emby_item_media_file(stopped_item_id)
                        if linked_mf:
                            clear_targets.append(("mf", linked_mf))
                            try:
                                mf_row = await db.get(MediaFile, linked_mf)
                                if mf_row is not None and mf_row.media_item_id and stopped_norm_user:
                                    mi_row = await db.get(MediaItem, mf_row.media_item_id)
                                    extra_tokens = _build_series_tokens(
                                        titles=[mi_row.title if mi_row is not None else None],
                                        media_item_id=mf_row.media_item_id,
                                    )
                                    for tok in extra_tokens:
                                        pair = ("series", f"{stopped_norm_user}:{tok}")
                                        if pair not in other_live_series:
                                            clear_targets.append(pair)
                            except Exception:  # noqa: BLE001
                                pass
                    await _clear_notified(clear_targets)
                    self._stopped_sessions.pop(stopped_key, None)
            elif stopped_age >= 600.0:
                self._stopped_sessions.pop(stopped_key, None)

        current_active: dict[str, str] = {}
        current_active_meta: dict[str, dict[str, Any]] = {}
        new_events: list[dict[str, Any]] = []

        # 1. Inspect live Emby /Sessions NowPlayingItem
        for sess in sessions:
            if not isinstance(sess, dict):
                continue
            item = sess.get("NowPlayingItem")
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("Id") or item.get("Path") or item.get("Name") or "").strip()
            if not item_id:
                continue
            user_name = str(sess.get("UserName") or "未知用户").strip()
            device_label = format_device_label(sess)
            sess_key = str(sess.get("Id") or f"{user_name}|{device_label}").strip()
            current_active[sess_key] = item_id
            self._stopped_sessions.pop(sess_key, None)

            is_episode = str(item.get("Type") or "").strip().lower() == "episode"
            title = str(item.get("SeriesName") or item.get("Name") or "")
            season_num = item.get("ParentIndexNumber") if is_episode else None
            ep_num = item.get("IndexNumber") if is_episode else None
            norm_user = _normalize_dedup_token(user_name)
            title_ep_key = _extract_title_ep_key(title, season_num, ep_num)
            dedup_keys = _unique_dedup_keys([
                ("session_item", f"{user_name}|{device_label}|{item_id}"),
                ("emby_item", f"{norm_user}:{item_id}"),
                ("title", f"{norm_user}:{title_ep_key}"),
            ])
            series_tokens = (
                _build_series_tokens(
                    titles=[title],
                    emby_series_id=str(item.get("SeriesId") or ""),
                )
                if (series_once_enabled and is_episode)
                else []
            )
            series_keys = _unique_dedup_keys(
                [("series", f"{norm_user}:{tok}") for tok in series_tokens]
            )
            series_ttl = live_series_ttl if series_keys else 0.0
            check_short_keys = _unique_dedup_keys(
                [("title_fallback", title_ep_key)]
                + [("series_fallback", tok) for tok in series_tokens]
            )
            write_short_keys = _unique_dedup_keys(
                [("title_recent", title_ep_key)]
                + [("series_recent", tok) for tok in series_tokens]
            )
            current_active_meta[sess_key] = {
                "item_id": item_id,
                "user_name": user_name,
                "is_episode": is_episode,
                "dedup_keys": dedup_keys,
                "series_keys": series_keys,
                "write_short_keys": write_short_keys,
            }

            if not self._seeded:
                await _mark_notified(
                    dedup_keys,
                    cooldown=self._repeat_cooldown,
                    now_mono=now_m,
                    short_keys=write_short_keys,
                    series_keys=series_keys,
                    series_ttl=series_ttl,
                )
                self._active_refreshed_at[sess_key] = now_m
                continue

            if self._active.get(sess_key) == item_id:
                refresh_interval = (
                    _SERIES_ACTIVE_REFRESH_INTERVAL_SECONDS
                    if (series_keys and series_cooldown_seconds == 0)
                    else _ACTIVE_REFRESH_INTERVAL_SECONDS
                )
                last_ref = self._active_refreshed_at.get(sess_key, 0.0)
                if (now_m - last_ref) >= refresh_interval:
                    await _mark_notified(
                        dedup_keys,
                        cooldown=self._repeat_cooldown,
                        now_mono=now_m,
                        short_keys=write_short_keys,
                        series_keys=series_keys,
                        series_ttl=series_ttl,
                    )
                    self._active_refreshed_at[sess_key] = now_m
                continue

            if await _is_recently_notified(
                dedup_keys,
                cooldown=self._repeat_cooldown,
                now_mono=now_m,
                short_keys=check_short_keys,
                series_keys=series_keys,
                series_ttl=series_ttl,
            ):
                # Refresh dedup/series leases when seamlessly advancing to the next episode
                # under series_once so ActivityLog and subsequent episodes stay suppressed.
                if series_keys and series_ttl > 0:
                    await _mark_notified(
                        dedup_keys,
                        cooldown=self._repeat_cooldown,
                        now_mono=now_m,
                        short_keys=write_short_keys,
                        series_keys=series_keys,
                        series_ttl=series_ttl,
                    )
                self._active_refreshed_at[sess_key] = now_m
                continue

            media_label, spec_label = format_emby_playing_item(item)
            new_events.append(
                {
                    "user_name": user_name,
                    "media_label": media_label,
                    "device_label": device_label,
                    "spec_label": spec_label,
                    "dedup_keys": dedup_keys,
                    "series_keys": series_keys,
                    "series_ttl": series_ttl,
                    "check_short_keys": check_short_keys,
                    "write_short_keys": write_short_keys,
                    "sess_key": sess_key,
                    "context": {
                        "emby_item_id": item_id,
                        "user_name": user_name,
                        "device": device_label,
                        "title": title,
                    },
                }
            )

        # 2. Inspect Emby ActivityLog for brief playback.start events (e.g. 73ms SenPlayer sync)
        max_seen_id = self._last_activity_id or 0
        parsed_acts: list[tuple[int, dict[str, Any]]] = []
        for entry in activities:
            if not isinstance(entry, dict) or entry.get("Id") is None:
                continue
            try:
                parsed_acts.append((int(entry["Id"]), entry))
            except (TypeError, ValueError):
                continue
        parsed_acts.sort(key=lambda pair: pair[0])
        for act_id, entry in parsed_acts:
            if act_id > max_seen_id:
                max_seen_id = act_id
            if not self._seeded or self._last_activity_id is None:
                continue
            if act_id <= self._last_activity_id:
                continue
            parsed = parse_activity_playback_start(entry)
            if not parsed:
                continue
            user_name = parsed["user_name"]
            norm_user = _normalize_dedup_token(user_name)
            dedup_keys = [
                ("title", f"{norm_user}:{parsed['dedup_title_key']}"),
            ]
            if parsed.get("item_id"):
                dedup_keys.append(("emby_item", f"{norm_user}:{parsed['item_id']}"))
            dedup_keys = _unique_dedup_keys(dedup_keys)
            act_series_tokens = (
                _build_series_tokens(titles=[parsed["title"]])
                if (series_once_enabled and parsed.get("is_episode"))
                else []
            )
            act_series_keys = _unique_dedup_keys(
                [("series", f"{norm_user}:{tok}") for tok in act_series_tokens]
            )
            act_series_ttl = stream_series_ttl if act_series_keys else 0.0
            check_short_keys = _unique_dedup_keys(
                [("title_fallback", parsed["dedup_title_key"])]
                + [("series_fallback", tok) for tok in act_series_tokens]
            )
            write_short_keys = _unique_dedup_keys(
                [("title_recent", parsed["dedup_title_key"])]
                + [("series_recent", tok) for tok in act_series_tokens]
            )
            if await _is_recently_notified(
                dedup_keys,
                cooldown=self._repeat_cooldown,
                now_mono=now_m,
                short_keys=check_short_keys,
                series_keys=act_series_keys,
                series_ttl=act_series_ttl,
            ):
                if act_series_keys and act_series_ttl > 0 and await _is_recently_notified(
                    [],
                    cooldown=self._repeat_cooldown,
                    now_mono=now_m,
                    series_keys=act_series_keys,
                    series_ttl=act_series_ttl,
                ):
                    await _mark_notified(
                        dedup_keys,
                        cooldown=self._repeat_cooldown,
                        now_mono=now_m,
                        short_keys=write_short_keys,
                        series_keys=act_series_keys,
                        series_ttl=act_series_ttl,
                    )
                continue
            # Also match DeviceName with a Session Client name if available (e.g. iPhone -> iPhone · SenPlayer)
            dev = parsed["device_label"]
            for s in sessions:
                if (
                    isinstance(s, dict)
                    and str(s.get("UserName") or "").strip() == user_name
                    and str(s.get("DeviceName") or "").strip() == dev
                ):
                    dev = format_device_label(s)
                    break
            new_events.append(
                {
                    "user_name": user_name,
                    "media_label": parsed["media_label"],
                    "device_label": dev,
                    "spec_label": "",
                    "dedup_keys": dedup_keys,
                    "series_keys": act_series_keys,
                    "series_ttl": act_series_ttl,
                    "check_short_keys": check_short_keys,
                    "write_short_keys": write_short_keys,
                    "activity_id": act_id,
                    "context": {
                        "emby_item_id": parsed.get("item_id") or "",
                        "user_name": user_name,
                        "device": dev,
                        "title": parsed["title"],
                    },
                }
            )

        # Track sessions that just stopped playing so zero-cooldown mode can release
        # their dedup keys once they stay idle past the episode-transition grace window.
        for prev_key, prev_meta in self._active_meta.items():
            if prev_key not in current_active and prev_key not in self._stopped_sessions:
                self._stopped_sessions[prev_key] = {
                    **prev_meta,
                    "stopped_at": now_m,
                }

        self._active = current_active
        self._active_meta = current_active_meta
        for stale_key in list(self._active_refreshed_at):
            if stale_key not in current_active:
                self._active_refreshed_at.pop(stale_key, None)
        was_seeded = self._seeded
        self._seeded = True

        sent_count = 0
        failed_activity_id: int | None = None
        started_str = datetime.now(_CN_TZ).strftime("%H:%M:%S")
        for ev in new_events:
            ev_series_keys = ev.get("series_keys") or []
            ev_series_ttl = float(ev.get("series_ttl") or 0.0)
            claimed = await _claim_notified(
                ev["dedup_keys"],
                cooldown=self._repeat_cooldown,
                now_mono=now_m,
                check_short_keys=ev.get("check_short_keys") or [],
                write_short_keys=ev.get("write_short_keys") or [],
                series_keys=ev_series_keys,
                series_ttl=ev_series_ttl,
            )
            if claimed is None:
                continue
            claimed_primary, claimed_series, claimed_short, claimed_rkeys = claimed
            ev_ctx = dict(ev["context"])
            ev_title = str(ev_ctx.get("title") or "").strip()
            if ev_title and not ev_ctx.get("media_item_id"):
                try:
                    matched_mi = (
                        await db.execute(
                            select(MediaItem)
                            .where(
                                MediaItem.status == ItemStatus.active,
                                MediaItem.title == ev_title,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if matched_mi is not None:
                        ev_ctx["media_item_id"] = matched_mi.id
                        if matched_mi.poster_path:
                            ev_ctx["poster_path"] = matched_mi.poster_path
                except Exception:  # noqa: BLE001
                    pass
            ok = False
            try:
                ok = await send_playback_start_notification(
                    db,
                    user_name=ev["user_name"],
                    media_label=ev["media_label"],
                    device_label=ev["device_label"],
                    spec_label=ev["spec_label"],
                    started_at_text=started_str,
                    context=ev_ctx,
                    transport=notify_transport,
                )
            except Exception:
                await _release_claimed_notified(claimed_primary, claimed_series, claimed_short, claimed_rkeys)
                raise
            if ok:
                await _mark_notified(
                    claimed_primary,
                    cooldown=self._repeat_cooldown,
                    now_mono=now_m,
                    short_keys=claimed_short,
                    series_keys=claimed_series,
                    series_ttl=ev_series_ttl,
                )
                if ev.get("sess_key"):
                    self._active_refreshed_at[str(ev["sess_key"])] = now_m
                sent_count += 1
            else:
                await _release_claimed_notified(claimed_primary, claimed_series, claimed_short, claimed_rkeys)
                if ev.get("activity_id") is not None and failed_activity_id is None:
                    failed_activity_id = int(ev["activity_id"])
        if max_seen_id > 0:
            if not was_seeded or failed_activity_id is None:
                self._last_activity_id = max_seen_id
            else:
                self._last_activity_id = max(self._last_activity_id or 0, failed_activity_id - 1)
        return sent_count
