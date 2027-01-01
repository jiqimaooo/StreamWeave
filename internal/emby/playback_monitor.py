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
DEFAULT_REPEAT_COOLDOWN_SECONDS = 600.0
_RECENT_EMBY_USER_WINDOW_SECONDS = 90.0

_LOCAL_DEDUP: dict[str, float] = {}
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


def _dedup_redis_key(scope: str, raw_key: str) -> str:
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    return f"playback:notify:{scope}:{digest}"


async def _is_recently_notified(keys: list[tuple[str, str]], *, cooldown: float, now_mono: float) -> bool:
    if len(_LOCAL_DEDUP) > 512:
        cutoff = now_mono - max(cooldown, 60.0)
        for k, ts in list(_LOCAL_DEDUP.items()):
            if ts < cutoff:
                _LOCAL_DEDUP.pop(k, None)
    for scope, raw_key in keys:
        if not raw_key:
            continue
        lk = f"{scope}:{raw_key}"
        ts = _LOCAL_DEDUP.get(lk)
        if ts is not None and (now_mono - ts) < cooldown:
            return True
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        for scope, raw_key in keys:
            if not raw_key:
                continue
            try:
                if await redis.exists(_dedup_redis_key(scope, raw_key)):
                    return True
            except Exception:  # noqa: BLE001
                pass
    return False


async def _mark_notified(keys: list[tuple[str, str]], *, cooldown: float, now_mono: float) -> None:
    ttl = max(30, int(cooldown))
    for scope, raw_key in keys:
        if not raw_key:
            continue
        _LOCAL_DEDUP[f"{scope}:{raw_key}"] = now_mono
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None
    if redis is not None:
        for scope, raw_key in keys:
            if not raw_key:
                continue
            try:
                await redis.set(_dedup_redis_key(scope, raw_key), "1", ex=ttl)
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


def _pick_recent_emby_session(
    sessions: list[dict[str, Any]],
    *,
    expected_title: str = "",
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    """Find the active playing session or most recently active real user session in Emby."""
    now = now_utc or datetime.now(timezone.utc)
    norm_expected = _normalize_dedup_token(expected_title)

    # 1. Exact NowPlayingItem match only; never attribute someone else's unrelated movie.
    for sess in sessions:
        if not isinstance(sess, dict) or not sess.get("UserName"):
            continue
        item = sess.get("NowPlayingItem")
        if isinstance(item, dict):
            item_title = _normalize_dedup_token(str(item.get("SeriesName") or item.get("Name") or ""))
            if norm_expected and item_title and (norm_expected in item_title or item_title in norm_expected):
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
            matched_session: dict[str, Any] | None = None
            if client.enabled:
                try:
                    sessions = await client.list_sessions()
                    matched_session = _pick_recent_emby_session(sessions, expected_title=title)
                except Exception:  # noqa: BLE001
                    matched_session = None

            # Avoid false positives from Emby's background STRM ffprobe scans (Lavf/ffmpeg)
            # when no real Emby user has been active recently.
            if is_ambiguous_probe and matched_session is None:
                return False

            if matched_session is not None:
                user_name = str(matched_session.get("UserName") or "未知用户").strip()
                device_label = format_device_label(matched_session)
                now_item = matched_session.get("NowPlayingItem")
                if isinstance(now_item, dict):
                    emby_label, emby_spec = format_emby_playing_item(now_item)
                    if emby_label:
                        media_label = emby_label
                    if emby_spec:
                        spec_label = emby_spec
            else:
                user_name = "直连观众"
                device_label = _humanize_user_agent(user_agent, client_ip)

            title_ep_key = _extract_title_ep_key(
                title,
                ep.season_number if ep is not None else None,
                ep.episode_number if ep is not None else None,
            )
            dedup_keys = [
                ("mf", media_file_id),
                ("title", f"{_normalize_dedup_token(user_name)}:{title_ep_key}"),
            ]
            now_m2 = time.monotonic() if now_mono is None else float(now_mono)
            if await _is_recently_notified(dedup_keys, cooldown=cooldown_seconds, now_mono=now_m2):
                return False

            started_str = datetime.now(_CN_TZ).strftime("%H:%M:%S")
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
            if ok:
                await _mark_notified(dedup_keys, cooldown=cooldown_seconds, now_mono=now_m2)
            return ok
    finally:
        _INFLIGHT_MEDIA_FILE_IDS.discard(media_file_id)


def schedule_stream_playback_notification(
    media_file_id: str,
    *,
    user_agent: str | None = None,
    client_ip: str | None = None,
) -> None:
    """Fire-and-forget non-blocking stream playback notification hook for /api/v1/play."""
    ua_low = str(user_agent or "").lower()
    if any(marker in ua_low for marker in _HARD_PROBE_UA_MARKERS):
        return
    # Fast local short-circuit for hot Range requests.
    if media_file_id in _INFLIGHT_MEDIA_FILE_IDS:
        return
    now_m = time.monotonic()
    local_ts = _LOCAL_DEDUP.get(f"mf:{media_file_id}")
    if local_ts is not None and (now_m - local_ts) < DEFAULT_REPEAT_COOLDOWN_SECONDS:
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
        self._last_activity_id: int | None = None

    def reset(self) -> None:
        self._seeded = False
        self._active.clear()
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
        current_active: dict[str, str] = {}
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

            title = str(item.get("SeriesName") or item.get("Name") or "")
            season_num = item.get("ParentIndexNumber") if str(item.get("Type") or "").lower() == "episode" else None
            ep_num = item.get("IndexNumber") if str(item.get("Type") or "").lower() == "episode" else None
            dedup_keys = [
                ("session_item", f"{user_name}|{device_label}|{item_id}"),
                ("title", f"{_normalize_dedup_token(user_name)}:{_extract_title_ep_key(title, season_num, ep_num)}"),
            ]

            if not self._seeded:
                await _mark_notified(dedup_keys, cooldown=self._repeat_cooldown, now_mono=now_m)
                continue

            if self._active.get(sess_key) == item_id:
                continue

            if await _is_recently_notified(dedup_keys, cooldown=self._repeat_cooldown, now_mono=now_m):
                continue

            media_label, spec_label = format_emby_playing_item(item)
            new_events.append(
                {
                    "user_name": user_name,
                    "media_label": media_label,
                    "device_label": device_label,
                    "spec_label": spec_label,
                    "dedup_keys": dedup_keys,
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
            dedup_keys = [
                ("title", f"{_normalize_dedup_token(user_name)}:{parsed['dedup_title_key']}"),
            ]
            if parsed.get("item_id"):
                dedup_keys.append(("emby_item", f"{_normalize_dedup_token(user_name)}:{parsed['item_id']}"))
            if await _is_recently_notified(dedup_keys, cooldown=self._repeat_cooldown, now_mono=now_m):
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
                    "activity_id": act_id,
                    "context": {
                        "emby_item_id": parsed.get("item_id") or "",
                        "user_name": user_name,
                        "device": dev,
                        "title": parsed["title"],
                    },
                }
            )

        self._active = current_active
        was_seeded = self._seeded
        self._seeded = True

        sent_count = 0
        failed_activity_id: int | None = None
        started_str = datetime.now(_CN_TZ).strftime("%H:%M:%S")
        for ev in new_events:
            if await _is_recently_notified(ev["dedup_keys"], cooldown=self._repeat_cooldown, now_mono=now_m):
                continue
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
            if ok:
                await _mark_notified(ev["dedup_keys"], cooldown=self._repeat_cooldown, now_mono=now_m)
                sent_count += 1
            elif ev.get("activity_id") is not None and failed_activity_id is None:
                failed_activity_id = int(ev["activity_id"])
        if max_seen_id > 0:
            if not was_seeded or failed_activity_id is None:
                self._last_activity_id = max_seen_id
            else:
                self._last_activity_id = max(self._last_activity_id or 0, failed_activity_id - 1)
        return sent_count
