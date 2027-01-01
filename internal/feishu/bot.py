"""Bidirectional Feishu Card 2.0 interactive bot for StreamWeave.

Supports:
- Single-card in-place control dashboard (Home / Status / Playing / Incidents / Repairs / Watchlist / Tasks)
- Embedded Card 2.0 search form, filter dropdowns, pagination, and native confirm dialogs
- Poster artwork cards with local-first resolution, Redis img_key caching, and permission circuit breaker
- Bot custom bottom menu events (application.bot.menu_v6)
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import math
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx
from sqlalchemy import desc, func, or_, select

from internal.catalog.coordination import catalog_transaction
from internal.common.error_messages import (
    humanize_error_message,
    translate_notification_text,
    translate_status_label,
)
from internal.common.logging import get_logger, redact_text
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DirectedSearchApplication,
    DirectedSearchJob,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    DirectedSearchResultStatus,
    DoubanWishItem,
    Incident,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaType,
    PlaybackRepairJob,
    SystemSetting,
    TaskState,
    WatchlistEntry,
)
from internal.discovery.directed_application import enqueue_application, run_application
from internal.discovery.directed_search import run_directed_search_job
from internal.discovery.douban import (
    DoubanAuthError,
    DoubanClient,
    normalize_douban_user_id,
)
from internal.discovery.douban_qr import DOUBAN_QR_TTL_SECONDS, douban_qr_manager
from internal.discovery.douban_wish import (
    _load_playable_media_maps,
    _preferred_media_type,
    _resolve_wish_to_tmdb,
    _wish_state_label,
    bind_douban_wish_tmdb,
    reconcile_douban_wish_emby_collection,
    serialize_wish_item,
)
from internal.discovery.media_quality import video_quality_rank
from internal.discovery.tmdb import TMDBClient, tmdb_media_type
from internal.emby.client import EmbyClient
from internal.emby.playback_monitor import format_device_label, format_emby_playing_item
from internal.feishu.cards import (
    fmt_size,
    render_already_in_library_card,
    render_douban_qr_card,
    render_douban_wish_config_panel,
    render_douban_wish_items_panel,
    render_douban_wish_panel,
    render_home_panel,
    render_incidents_panel,
    render_media_candidates_card,
    render_playing_panel,
    render_push_incident_handled_card,
    render_repairs_panel,
    render_search_empty_card,
    render_search_guest_welcome_card,
    render_search_results_card,
    render_settings_panel,
    render_status_panel,
    render_tasks_panel,
    render_watchlist_panel,
)
from internal.feishu.client import (
    DEFAULT_FEISHU_API_BASE,
    FeishuAppClient,
    FeishuPermissionError,
    build_card_v2,
    build_interactive_card,
    v2_button,
    v2_button_row,
    v2_hr,
    v2_markdown,
)
from internal.feishu.media import resolve_and_upload_poster_key, upload_qr_image_key
from internal.incidents import (
    add_feishu_search_only_member,
    bind_feishu_receive_target,
    consume_feishu_bind_code,
    consume_feishu_member_invite_code,
    feishu_member_invite_code_expires_at,
    incident_payload,
    issue_feishu_member_invite_code,
    notification_config,
    resolve_incident,
)
from internal.monitoring import (
    SCHEDULED_TASK_KEYS,
    TASK_DEFINITIONS,
    add_event,
    ensure_task_states,
    request_task_run,
    task_next_run_at,
)
from internal.playback.repair import (
    _describe_media_entry,
    _humanize_playback_reason,
    enqueue_playback_repair,
)
from internal.security.audit import record_audit_log
from internal.security.auth import encrypt_secret
from internal.watchlist import request_search as request_watchlist_search
from internal.watchlist import subscribe as subscribe_watchlist
from internal.watchlist import unsubscribe as unsubscribe_watchlist
from internal.watchlist import watchlist_payload

logger = get_logger("feishu_bot")

_AT_TAG_RE = re.compile(r"@_user_\d+\s*")
_SEARCH_PREFIX_RE = re.compile(r"^(?:/search|搜片|搜索|搜|找片|找)\s+(.+)$", re.I)
_REPAIR_PREFIX_RE = re.compile(r"^(?:/repair|修复|重修|修)\s+(.+)$", re.I)
_BIND_CMD_RE = re.compile(r"^(?:绑定|bind|/bind|绑定通知)(?:\s+([A-Za-z0-9_-]{4,32}))?$", re.I)
_JOIN_CMD_RE = re.compile(r"^(?:加入|join|/join|加入搜片)(?:\s+([A-Za-z0-9_-]{4,32}))?$", re.I)
_BARE_INVITE_CODE_RE = re.compile(r"^[A-Za-z0-9]{8}$")

_ADMIN_ONLY_TEXT_KEYWORDS = {
    "面板", "首页", "/home", "控制台", "控制面板", "菜单", "/menu",
    "状态", "status", "/status", "概览",
    "在播", "正在播放", "播放", "playing", "/playing",
    "报错", "告警", "错误", "incidents", "/incidents",
    "修复队列", "队列", "repairs", "/repairs",
    "想看", "追更", "订阅", "清单", "watchlist", "/watchlist",
    "任务", "定时任务", "tasks", "/tasks",
    "设置", "settings", "/settings",
    "口令", "邀请口令", "获取口令", "邀请", "/invite",
    "豆瓣", "豆瓣想看", "douban", "/douban", "豆瓣同步", "豆瓣扫码", "豆瓣登录",
}
_HELP_TEXT_KEYWORDS = {"帮助", "help", "/help", "?", "？", "你好", "hi", "hello"}
_SEARCH_ONLY_CARD_ACTIONS = {
    "noop",
    "form_search",
    "media_candidates_view",
    "select_media",
    "search_results_view",
    "apply_result",
    "confirm_partial_apply",
    "cancel_card",
}

_INCIDENTS_PAGE_SIZE = 4
_REPAIRS_PAGE_SIZE = 4
_WATCHLIST_PAGE_SIZE = 5
_DOUBAN_WISH_PAGE_SIZE = 5
_SEARCH_RESULTS_PAGE_SIZE = 3
_MEDIA_CANDIDATES_PAGE_SIZE = 6
_MEDIA_CANDIDATES_MAX = 10
_DOUBAN_WISH_VALID_FILTERS = {"all", "synced", "pending_emby", "watching", "unmatched", "removed"}


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _safe_int(value: Any, default: int = 1, *, minimum: int = 1) -> int:
    try:
        parsed = int(value)
        return max(minimum, parsed)
    except (TypeError, ValueError):
        return default


def _candidate_year(cand: dict[str, Any]) -> int | None:
    raw = cand.get("year")
    if raw is not None:
        text = str(raw).strip()
        if text.isdigit() and len(text) == 4:
            return int(text)
    for field in ("release_date", "first_air_date"):
        val = str(cand.get(field) or "").strip()
        if len(val) >= 4 and val[:4].isdigit():
            return int(val[:4])
    return None


def _clean_text_content(raw_content: str) -> str:
    try:
        parsed = json.loads(raw_content or "{}")
        if isinstance(parsed, dict):
            text = str(parsed.get("text") or "")
        else:
            text = str(parsed or "")
    except (TypeError, ValueError):
        text = str(raw_content or "")
    text = _AT_TAG_RE.sub("", text)
    return text.strip()


def _parse_allowed_open_ids(config: dict[str, Any]) -> set[str]:
    raw = str(config.get("feishu_allowed_open_ids") or "").strip()
    if not raw:
        return set()
    return {part.strip() for part in raw.replace("，", ",").split(",") if part.strip()}


def _parse_search_only_open_ids(config: dict[str, Any]) -> set[str]:
    raw = str(config.get("feishu_search_only_open_ids") or "").strip()
    if not raw:
        return set()
    return {part.strip() for part in raw.replace("，", ",").split(",") if part.strip()}


async def _find_active_library_item(
    db,
    *,
    media_item_id: str | None = None,
    tmdb_id: str | None = None,
    media_type: MediaType | None = None,
) -> MediaItem | None:
    """Return an active MediaItem already in the library matching id or (tmdb_id, movie/series)."""
    if media_item_id:
        item = await db.get(MediaItem, media_item_id)
        if item is not None and item.status == ItemStatus.active:
            return item
    clean_tmdb = str(tmdb_id or "").strip()
    if not clean_tmdb:
        return None
    rows = (
        await db.execute(
            select(MediaItem).where(
                MediaItem.tmdb_id == clean_tmdb,
                MediaItem.status == ItemStatus.active,
            )
        )
    ).scalars().all()
    if not rows:
        return None
    if media_type is None:
        return rows[0]
    is_movie = media_type == MediaType.movie
    return next((r for r in rows if (r.media_type == MediaType.movie) == is_movie), None)


def _format_emby_progress(sess: dict[str, Any], item: dict[str, Any]) -> str:
    play_state = sess.get("PlayState") or {}
    pos = play_state.get("PositionTicks")
    dur = item.get("RunTimeTicks")
    if isinstance(pos, (int, float)) and isinstance(dur, (int, float)) and dur > 0:
        pct = min(100, max(0, int(round((pos / dur) * 100))))
        pos_min = int(pos // 600_000_000)
        dur_min = int(dur // 600_000_000)
        return f"{pct}%（{pos_min}/{dur_min} 分钟）"
    return ""


def _extract_result_cov(row: DirectedSearchResult) -> dict[str, Any]:
    try:
        parsed = json.loads(row.coverage_detail or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _extract_result_specs(row: DirectedSearchResult) -> dict[str, Any]:
    try:
        parsed = json.loads(row.parsed_specs or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _is_4k_result(row: DirectedSearchResult, specs: dict[str, Any]) -> bool:
    res = str(specs.get("resolution") or "").lower()
    fname = f"{row.filename or ''} {row.candidate_title or ''}".lower()
    return any(tok in res or tok in fname for tok in ("2160", "4k", "uhd"))


class FeishuBotDispatcher:
    """Routes Feishu WebSocket messages, bottom menu clicks, and Card 2.0 callbacks."""

    def __init__(
        self,
        *,
        transport=None,
        emby_client_factory=None,
        douban_client_factory=None,
        douban_qr_mgr=None,
        douban_qr_poll_interval: float = 2.5,
    ) -> None:
        self._transport = transport
        self._emby_client_factory = emby_client_factory
        self._douban_client_factory = douban_client_factory
        self._douban_qr_mgr = douban_qr_mgr
        self._douban_qr_poll_interval = max(0.01, float(douban_qr_poll_interval))
        self._seen_events: OrderedDict[str, float] = OrderedDict()
        self._background_tasks: set[asyncio.Task] = set()
        self._douban_qr_tasks: dict[str, asyncio.Task] = {}

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)

        def _done(completed: asyncio.Task) -> None:
            self._background_tasks.discard(completed)
            if completed.cancelled():
                return
            exc = completed.exception()
            if exc is not None:
                logger.error("Feishu bot background task failed: %s", redact_text(str(exc)), exc_info=exc)

        task.add_done_callback(_done)
        return task

    _SEEN_EVENT_TTL_SECONDS = 600.0
    _SEEN_EVENT_MAX = 512

    def _is_duplicate(self, dedup_id: str) -> bool:
        if not dedup_id:
            return False
        now = time.monotonic()
        cutoff = now - self._SEEN_EVENT_TTL_SECONDS
        while self._seen_events:
            _, first_ts = next(iter(self._seen_events.items()))
            if first_ts <= cutoff:
                self._seen_events.popitem(last=False)
            else:
                break
        if dedup_id in self._seen_events:
            return True
        self._seen_events[dedup_id] = now
        while len(self._seen_events) > self._SEEN_EVENT_MAX:
            self._seen_events.popitem(last=False)
        return False

    async def shutdown(self) -> None:
        tasks = list(self._background_tasks) + list(self._douban_qr_tasks.values())
        self._douban_qr_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _load_config_and_client(self) -> tuple[dict[str, Any], FeishuAppClient]:
        async with get_session_factory()() as db:
            cfg = await notification_config(db)
        client = FeishuAppClient(
            cfg.get("feishu_app_id") or "",
            cfg.get("feishu_app_secret") or "",
            api_base=cfg.get("feishu_api_base") or DEFAULT_FEISHU_API_BASE,
            transport=self._transport,
            timeout=12.0,
        )
        return cfg, client

    def _make_emby_client(self, settings) -> EmbyClient:
        if self._emby_client_factory is not None:
            return self._emby_client_factory(settings)
        return EmbyClient(settings)

    def _make_douban_client(self, settings) -> DoubanClient:
        if self._douban_client_factory is not None:
            return self._douban_client_factory(settings)
        return DoubanClient(settings)

    def _get_douban_qr_manager(self):
        return self._douban_qr_mgr if self._douban_qr_mgr is not None else douban_qr_manager

    def _cancel_douban_qr_task(self, key: str) -> None:
        if not key:
            return
        existing = self._douban_qr_tasks.pop(key, None)
        if existing is not None and not existing.done():
            existing.cancel()

    def _register_douban_qr_task(self, key: str, coro) -> asyncio.Task:
        self._cancel_douban_qr_task(key)
        task = self._spawn(coro)
        if key:
            self._douban_qr_tasks[key] = task

            def _cleanup(completed: asyncio.Task) -> None:
                if self._douban_qr_tasks.get(key) is completed:
                    self._douban_qr_tasks.pop(key, None)

            task.add_done_callback(_cleanup)
        return task

    @staticmethod
    def _resolve_role(config: dict[str, Any], operator_open_id: str) -> Literal["admin", "search_only", "none"]:
        uid = str(operator_open_id or "").strip()
        if not uid:
            return "none"
        if uid in _parse_allowed_open_ids(config):
            return "admin"
        if uid in _parse_search_only_open_ids(config):
            return "search_only"
        return "none"

    @classmethod
    def _is_authorized(cls, config: dict[str, Any], operator_open_id: str) -> bool:
        return cls._resolve_role(config, operator_open_id) == "admin"

    # -----------------------------------------------------------------------
    # Top-level WS event dispatcher
    # -----------------------------------------------------------------------

    async def handle_ws_event(self, message_type: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        header = payload.get("header") or {}
        event_type = str(header.get("event_type") or "").strip()
        event_id = str(header.get("event_id") or "").strip()

        # Interactive card button / select / form callback
        if event_type == "card.action.trigger" or message_type == "card":
            return await self._handle_card_callback(payload)

        # Bot custom bottom menu event
        if event_type == "application.bot.menu_v6":
            if self._is_duplicate(event_id):
                return None
            event = payload.get("event") or {}
            event_key = str(event.get("event_key") or "").strip()
            operator = event.get("operator") or {}
            operator_id = operator.get("operator_id") or {}
            sender_open_id = str(
                operator_id.get("open_id") or operator.get("open_id") or ""
            ).strip()
            if not sender_open_id:
                return None
            self._spawn(
                self._handle_menu_event(
                    event_key=event_key,
                    sender_open_id=sender_open_id,
                )
            )
            return None

        # Incoming user text message
        if event_type == "im.message.receive_v1":
            if self._is_duplicate(event_id):
                return None
            event = payload.get("event") or {}
            message = event.get("message") or {}
            msg_id = str(message.get("message_id") or "")
            if msg_id and self._is_duplicate(f"msg:{msg_id}"):
                return None
            if message.get("message_type") != "text":
                return None
            sender = event.get("sender") or {}
            if sender.get("sender_type") == "app":
                return None
            sender_open_id = str((sender.get("sender_id") or {}).get("open_id") or "").strip()
            chat_id = str(message.get("chat_id") or "").strip()
            chat_type = str(message.get("chat_type") or "p2p").strip()
            text = _clean_text_content(str(message.get("content") or ""))
            if not text:
                return None
            self._spawn(
                self._handle_text_command(
                    text=text,
                    sender_open_id=sender_open_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    message_id=msg_id,
                )
            )
            return None

        return None

    async def _send_reply(
        self,
        client: FeishuAppClient,
        *,
        chat_id: str,
        sender_open_id: str,
        card: dict[str, Any],
        reply_to_message_id: str | None = None,
    ) -> str | None:
        if reply_to_message_id:
            try:
                return await client.reply_card(reply_to_message_id, card)
            except Exception:  # noqa: BLE001
                pass
        target = chat_id or sender_open_id
        if not target:
            return None
        return await client.send_card(target, card)

    async def _send_unauth_card(
        self,
        client: FeishuAppClient,
        *,
        cfg: dict[str, Any],
        chat_id: str,
        sender_open_id: str,
        message_id: str | None = None,
    ) -> None:
        allowed = _parse_allowed_open_ids(cfg)
        unauth_msg = (
            "当前尚未配置允许操作的管理员白名单（默认拒绝未授权访问）。\n\n"
            "请登录 StreamWeave 后台「系统设置 → 消息通知」：\n"
            "1. 点击 **「生成一次性绑定口令」**，并在本对话发送 **`绑定 <口令>`** 完成首次管理员绑定；\n"
            "2. 或直接在后台填写你的飞书 Open ID 到管理员白名单中。"
            if not allowed
            else (
                "你的飞书账号尚未获得 StreamWeave 使用权限。\n\n"
                "如需使用 **搜片入库** 功能，请联系管理员生成「普通用户邀请口令」，并在本对话发送 **`加入 <口令>`**。"
            )
        )
        await self._send_reply(
            client,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            reply_to_message_id=message_id,
            card=build_interactive_card(
                title="⛔ 无权操作",
                template="red",
                sections=[v2_markdown(unauth_msg)],
            ),
        )

    # -----------------------------------------------------------------------
    # Bot bottom menu event handler (application.bot.menu_v6)
    # -----------------------------------------------------------------------

    async def _handle_menu_event(
        self,
        *,
        event_key: str,
        sender_open_id: str,
    ) -> None:
        try:
            cfg, client = await self._load_config_and_client()
            role = self._resolve_role(cfg, sender_open_id)
            if role == "none":
                await self._send_unauth_card(
                    client,
                    cfg=cfg,
                    chat_id="",
                    sender_open_id=sender_open_id,
                )
                return
            if role == "search_only":
                await self._send_reply(
                    client,
                    chat_id="",
                    sender_open_id=sender_open_id,
                    card=render_search_guest_welcome_card(),
                )
                return

            key = event_key.lower().strip()
            panel_map = {
                "menu_home": "home",
                "menu_help": "home",
                "menu_search": "home",
                "menu_status": "status",
                "menu_playing": "playing",
                "menu_incidents": "incidents",
                "menu_repairs": "repairs",
                "menu_watchlist": "watchlist",
                "menu_tasks": "tasks",
                "menu_settings": "settings",
                "menu_douban_wish": "douban_wish",
            }
            panel = panel_map.get(key, "home")
            card = await self._build_panel_card(client, cfg=cfg, panel=panel, page=1)
            await self._send_reply(client, chat_id="", sender_open_id=sender_open_id, card=card)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Feishu bot menu event failed key=%s: %s", event_key, exc)

    # -----------------------------------------------------------------------
    # Text command handler
    # -----------------------------------------------------------------------

    async def _handle_text_command(
        self,
        *,
        text: str,
        sender_open_id: str,
        chat_id: str,
        chat_type: str,
        message_id: str,
    ) -> None:
        try:
            cfg, client = await self._load_config_and_client()
            low = text.lower().strip()
            bind_match = _BIND_CMD_RE.match(text.strip())
            join_match = _JOIN_CMD_RE.match(text.strip())
            role = self._resolve_role(cfg, sender_open_id)

            if role == "none":
                # Path 1: Redeem one-time search-only member invite code (`加入 <口令>` or bare 8-char code).
                # Strictly isolated from admin bind codes and can NEVER grant admin access.
                explicit_join_code = join_match.group(1).strip() if (join_match and join_match.group(1)) else ""
                bare_join_code = (
                    text.strip()
                    if (not explicit_join_code and not bind_match and _BARE_INVITE_CODE_RE.match(text.strip()))
                    else ""
                )
                candidate_invite_code = explicit_join_code or bare_join_code
                if candidate_invite_code and sender_open_id:
                    async with get_session_factory()() as db:
                        ok = await consume_feishu_member_invite_code(db, candidate_invite_code)
                        if ok:
                            await add_feishu_search_only_member(db, sender_open_id)
                            await record_audit_log(
                                db,
                                actor=f"feishu:{sender_open_id}",
                                action="feishu.member_joined",
                                detail={"open_id": sender_open_id, "role": "search_only"},
                            )
                            await db.commit()
                    if ok:
                        await self._send_reply(
                            client,
                            chat_id=chat_id,
                            sender_open_id=sender_open_id,
                            reply_to_message_id=message_id,
                            card=render_search_guest_welcome_card(just_joined=True),
                        )
                        return
                    if explicit_join_code:
                        await self._send_reply(
                            client,
                            chat_id=chat_id,
                            sender_open_id=sender_open_id,
                            reply_to_message_id=message_id,
                            card=build_interactive_card(
                                title="⛔ 邀请口令无效或已过期",
                                template="red",
                                sections=[
                                    v2_markdown(
                                        "该普通用户邀请口令无效、已被使用或已过期。\n请联系管理员重新生成邀请口令，然后发送 **`加入 <口令>`**。"
                                    )
                                ],
                            ),
                        )
                        return

                # Path 2: First-time admin ownership bootstrap (`绑定 <口令>`), ONLY when admin whitelist is empty.
                allowed = _parse_allowed_open_ids(cfg)
                if not allowed and bind_match and bind_match.group(1) and sender_open_id:
                    bind_code = bind_match.group(1).strip()
                    async with get_session_factory()() as db:
                        ok = await consume_feishu_bind_code(db, bind_code)
                        if ok:
                            await db.commit()
                    if ok:
                        await self._bind_target(
                            client,
                            chat_id=chat_id,
                            chat_type=chat_type,
                            sender_open_id=sender_open_id,
                            message_id=message_id,
                        )
                        return
                    await self._send_reply(
                        client,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        reply_to_message_id=message_id,
                        card=build_interactive_card(
                            title="⛔ 绑定口令无效或已过期",
                            template="red",
                            sections=[
                                v2_markdown(
                                    "请在 StreamWeave 后台「系统设置 → 消息通知」重新生成一次性绑定口令（有效期 5 分钟），然后发送 **`绑定 <口令>`** 完成首次管理员绑定。"
                                )
                            ],
                        ),
                    )
                    return

                await self._send_unauth_card(
                    client,
                    cfg=cfg,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    message_id=message_id,
                )
                return

            # Ordinary member: strictly search-and-ingest ONLY
            if role == "search_only":
                if join_match or low in _HELP_TEXT_KEYWORDS:
                    await self._send_reply(
                        client,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        card=render_search_guest_welcome_card(),
                        reply_to_message_id=message_id,
                    )
                    return

                if bind_match or _REPAIR_PREFIX_RE.match(text) or low in _ADMIN_ONLY_TEXT_KEYWORDS:
                    await self._send_reply(
                        client,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        reply_to_message_id=message_id,
                        card=build_interactive_card(
                            title="⛔ 权限不足",
                            template="red",
                            sections=[
                                v2_markdown(
                                    "当前账号为 **普通用户（仅搜片入库）**，无权访问控制台、告警、播放动态、想看清单、后台任务或执行修复/绑定操作。\n\n"
                                    "如需搜索新片并入库，请直接发送片名即可（如 `沙丘`）。"
                                )
                            ],
                        ),
                    )
                    return

                search_match = _SEARCH_PREFIX_RE.match(text)
                if search_match:
                    query = search_match.group(1).strip()
                    await self._start_search(
                        client,
                        title_query=query,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        message_id=message_id,
                        is_admin=False,
                    )
                    return

                if chat_type == "p2p" and 1 < len(text) <= 40 and not text.startswith("/"):
                    await self._start_search(
                        client,
                        title_query=text,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        message_id=message_id,
                        is_admin=False,
                    )
                    return

                await self._send_reply(
                    client,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    card=render_search_guest_welcome_card(),
                    reply_to_message_id=message_id,
                )
                return

            # Admin full capabilities
            if join_match:
                await self._send_reply(
                    client,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    reply_to_message_id=message_id,
                    card=build_interactive_card(
                        title="ℹ️ 你已是管理员",
                        template="blue",
                        sections=[
                            v2_markdown(
                                "你当前已是 StreamWeave 管理员，已拥有全部权限，无需使用普通用户邀请口令（本次操作未消耗邀请口令）。"
                            )
                        ],
                    ),
                )
                return

            if low in {
                "帮助", "help", "/help", "?", "？", "你好", "hi", "hello",
                "菜单", "/menu", "面板", "首页", "/home", "控制台", "控制面板",
            }:
                card = await self._build_panel_card(client, cfg=cfg, panel="home")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if bind_match:
                await self._bind_target(
                    client,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    sender_open_id=sender_open_id,
                    message_id=message_id,
                )
                return

            if low in {"状态", "status", "/status", "概览"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="status")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"在播", "正在播放", "播放", "playing", "/playing"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="playing")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"报错", "告警", "错误", "incidents", "/incidents"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="incidents", page=1, status_filter="open")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"修复队列", "队列", "repairs", "/repairs"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="repairs", page=1)
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"想看", "追更", "订阅", "清单", "watchlist", "/watchlist"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="watchlist", page=1)
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"任务", "定时任务", "tasks", "/tasks"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="tasks")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"设置", "settings", "/settings"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="settings")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"豆瓣", "豆瓣想看", "douban", "/douban", "豆瓣同步"}:
                card = await self._build_panel_card(client, cfg=cfg, panel="douban_wish")
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                return

            if low in {"豆瓣扫码", "豆瓣登录"}:
                await self._start_douban_qr_from_text(
                    client,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    reply_to_message_id=message_id,
                )
                return

            if low in {"口令", "邀请口令", "获取口令", "邀请", "/invite"}:
                card, issued_code = await self._issue_member_invite_and_build_settings_card(
                    cfg=cfg,
                    operator_open_id=sender_open_id,
                )
                await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
                await self._send_invite_copy_text(
                    client,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    code=issued_code,
                )
                return

            repair_match = _REPAIR_PREFIX_RE.match(text)
            if repair_match:
                query = repair_match.group(1).strip()
                await self._trigger_repair_by_title(
                    client,
                    title_query=query,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    message_id=message_id,
                )
                return

            search_match = _SEARCH_PREFIX_RE.match(text)
            if search_match:
                query = search_match.group(1).strip()
                await self._start_search(
                    client,
                    title_query=query,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    message_id=message_id,
                )
                return

            # In 1-on-1 direct chat, treat a short direct phrase as a quick media search.
            if chat_type == "p2p" and 1 < len(text) <= 40 and not text.startswith("/"):
                await self._start_search(
                    client,
                    title_query=text,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    message_id=message_id,
                )
                return

            card = await self._build_panel_card(client, cfg=cfg, panel="home")
            await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Feishu bot text command failed: %s", exc)

    # -----------------------------------------------------------------------
    # Card 2.0 callback handler (in-place update first)
    # -----------------------------------------------------------------------

    async def _handle_card_callback(self, payload: dict[str, Any]) -> dict[str, Any]:
        header = payload.get("header") or {}
        event_id = str(header.get("event_id") or "").strip()
        callback_token = str(payload.get("token") or (payload.get("event") or {}).get("token") or "").strip()
        dedup_token = event_id or callback_token
        if dedup_token and self._is_duplicate(f"card:{dedup_token}"):
            return {"toast": {"type": "info", "content": "该操作已受理，请勿重复点击"}}

        event = payload.get("event") or payload
        operator = event.get("operator") or {}
        operator_open_id = str(operator.get("open_id") or payload.get("open_id") or "").strip()
        context = event.get("context") or {}
        chat_id = str(context.get("open_chat_id") or payload.get("open_chat_id") or "").strip()
        open_message_id = str(context.get("open_message_id") or payload.get("open_message_id") or "").strip()
        action_obj = event.get("action") or {}
        raw_value = action_obj.get("value")
        if isinstance(raw_value, str):
            try:
                raw_value = json.loads(raw_value)
            except (TypeError, ValueError):
                raw_value = {}
        value: dict[str, Any] = raw_value if isinstance(raw_value, dict) else {}
        form_value = action_obj.get("form_value")
        if not isinstance(form_value, dict):
            form_value = {}
        selected_option = action_obj.get("option")
        action_name = str(action_obj.get("name") or "").strip()

        cfg, client = await self._load_config_and_client()
        role = self._resolve_role(cfg, operator_open_id)
        if role == "none":
            allowed = _parse_allowed_open_ids(cfg)
            return {
                "toast": {
                    "type": "error",
                    "content": "请先在后台生成一次性绑定口令并发送「绑定 口令」完成管理员授权"
                    if not allowed
                    else "当前账号未获得使用权限，请联系管理员获取普通用户邀请口令",
                }
            }
        is_admin = role == "admin"

        action = str(value.get("action") or "").strip()
        # Card 2.0 form submit buttons may send form_value + action.name without action.value
        if not action and (action_name == "quick_search_submit" or "query" in form_value):
            action = "form_search"
        if not action and (
            action_name == "douban_wish_config_submit"
            or any(k in form_value for k in ("douban_user_id", "collection_name", "max_items"))
        ):
            action = "douban_wish_save_config"

        if not is_admin and action not in _SEARCH_ONLY_CARD_ACTIONS:
            return {
                "toast": {
                    "type": "error",
                    "content": "普通用户仅支持搜索新片并入库，无权执行管理操作",
                }
            }

        if action == "noop":
            return {"toast": {"type": "info", "content": "当前页"}}

        # 1. Single-card in-place navigation (Home / Status / Playing / Incidents / Repairs / Watchlist / Tasks / Settings / Douban Wish)
        if action in {"nav_panel", "show_status", "show_help"}:
            panel = (
                "status"
                if action == "show_status"
                else "home"
                if action == "show_help"
                else str(value.get("panel") or "home").strip()
            )
            self._cancel_douban_qr_task(open_message_id or operator_open_id)
            page = _safe_int(value.get("page"), 1)
            status_filter = str(value.get("status_filter") or ("all" if panel == "douban_wish_items" else "open")).strip()
            if panel == "incidents" and selected_option in {"open", "acknowledged"}:
                status_filter = str(selected_option)
                page = 1
            elif panel == "douban_wish_items":
                if selected_option in _DOUBAN_WISH_VALID_FILTERS:
                    status_filter = str(selected_option)
                    page = 1
                elif status_filter not in _DOUBAN_WISH_VALID_FILTERS:
                    status_filter = "all"
            try:
                async with asyncio.timeout(1.8):
                    card = await self._build_panel_card(
                        client,
                        cfg=cfg,
                        panel=panel,
                        page=page,
                        status_filter=status_filter,
                    )
                return {
                    "toast": {"type": "info", "content": "已更新视图"},
                    "card": {"type": "raw", "data": card},
                }
            except TimeoutError:
                self._spawn(
                    self._async_refresh_panel(
                        client,
                        cfg=cfg,
                        panel=panel,
                        page=page,
                        status_filter=status_filter,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        sender_open_id=operator_open_id,
                    )
                )
                return {"toast": {"type": "info", "content": "正在拉取最新数据…"}}

        # 2. Embedded Card 2.0 search form submission
        if action == "form_search":
            query = str(form_value.get("query") or value.get("query") or "").strip()
            media_type_raw = str(form_value.get("media_type") or value.get("media_type") or "auto").strip().lower()
            if not query:
                return {"toast": {"type": "warning", "content": "请输入要搜索的片名"}}
            media_type_hint = media_type_raw if media_type_raw in {"movie", "tv", "anime"} else None
            self._spawn(
                self._start_search(
                    client,
                    title_query=query,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                    message_id=None,
                    media_type_hint=media_type_hint,
                    is_admin=is_admin,
                )
            )
            return {"toast": {"type": "info", "content": f"正在全网搜索《{query[:20]}》…"}}

        # 3. Search results in-place pagination & filter dropdown
        if action == "search_results_view":
            job_id = str(value.get("job_id") or "").strip()
            if not job_id:
                return {"toast": {"type": "warning", "content": "缺少搜索任务标识"}}
            page = _safe_int(value.get("page"), 1)
            filter_mode = str(value.get("filter_mode") or "all").strip()
            if selected_option in {"all", "complete", "4k"}:
                filter_mode = str(selected_option)
                page = 1
            card = await self._render_search_results_by_job(
                client,
                job_id=job_id,
                page=page,
                filter_mode=filter_mode,
                is_admin=is_admin,
            )
            if card is None:
                return {"toast": {"type": "warning", "content": "该搜索任务已过期，请重新搜索"}}
            return {
                "toast": {"type": "info", "content": "已切换筛选 / 分页"},
                "card": {"type": "raw", "data": card},
            }

        # 3b. Media disambiguation candidates in-place pagination (6 posters per page)
        if action == "media_candidates_view":
            job_id = str(value.get("job_id") or "").strip()
            if not job_id:
                return {"toast": {"type": "warning", "content": "缺少搜索任务标识"}}
            page = _safe_int(value.get("page"), 1)
            try:
                card = await asyncio.wait_for(
                    self._render_media_candidates_by_job(
                        client,
                        job_id=job_id,
                        page=page,
                        poster_timeout=1.6,
                        is_admin=is_admin,
                    ),
                    timeout=1.8,
                )
            except TimeoutError:
                self._spawn(
                    self._async_refresh_media_candidates(
                        client,
                        job_id=job_id,
                        page=page,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        sender_open_id=operator_open_id,
                        is_admin=is_admin,
                    )
                )
                return {"toast": {"type": "info", "content": "正在加载本页海报…"}}
            if card is None:
                return {"toast": {"type": "warning", "content": "该搜索任务已过期，请重新搜索"}}
            return {
                "toast": {"type": "info", "content": f"已切换到第 {page} 页"},
                "card": {"type": "raw", "data": card},
            }

        # 4. Incident single resolve / acknowledge (in-place update for both panel & push card)
        if action == "incident_action":
            incident_id = str(value.get("incident_id") or "").strip()
            op = str(value.get("op") or "resolve").strip()
            from_card = str(value.get("from_card") or "panel").strip()
            page = _safe_int(value.get("page"), 1)
            status_filter = str(value.get("status_filter") or "open").strip()
            if not incident_id or op not in {"resolve", "acknowledge"}:
                return {"toast": {"type": "warning", "content": "参数无效"}}
            title_text = await self._apply_incident_op(incident_id, op=op)
            if title_text is None:
                return {"toast": {"type": "warning", "content": "该告警记录不存在或已被清理"}}
            toast_msg = "已标记为已解决" if op == "resolve" else "已标记为忽略/已读"
            if from_card == "push":
                handled_card = render_push_incident_handled_card(
                    title=title_text,
                    action_label="✅ 已标记解决" if op == "resolve" else "👁️ 已标记忽略",
                    detail=(
                        f"该告警已完成处理，后续不再重试推送通知。"
                        if op == "resolve"
                        else "该告警已标记为忽略并停止重试推送，仍可在告警中心「已确认/忽略」中查看。"
                    ),
                    template="green" if op == "resolve" else "grey",
                )
                return {
                    "toast": {"type": "success", "content": toast_msg},
                    "card": {"type": "raw", "data": handled_card},
                }
            card = await self._build_panel_card(
                client,
                cfg=cfg,
                panel="incidents",
                page=page,
                status_filter=status_filter,
            )
            return {
                "toast": {"type": "success", "content": toast_msg},
                "card": {"type": "raw", "data": card},
            }

        # 5. Acknowledge / resolve all open incidents (triggered after native confirm dialog)
        if action == "incidents_acknowledge_all":
            count = await self._acknowledge_all_open_incidents()
            card = await self._build_panel_card(
                client,
                cfg=cfg,
                panel="incidents",
                page=1,
                status_filter="open",
            )
            return {
                "toast": {"type": "success", "content": f"已将 {count} 条未处理告警全部移入「已确认 / 忽略」"},
                "card": {"type": "raw", "data": card},
            }

        if action == "incidents_resolve_all":
            count = await self._resolve_all_open_incidents()
            card = await self._build_panel_card(
                client,
                cfg=cfg,
                panel="incidents",
                page=1,
                status_filter="open",
            )
            return {
                "toast": {"type": "success", "content": f"已将 {count} 条未处理告警全部标为已解决"},
                "card": {"type": "raw", "data": card},
            }

        # 6. Watchlist item actions (search_now / pause / resume / remove)
        if action == "watchlist_action":
            entry_id = str(value.get("entry_id") or "").strip()
            op = str(value.get("op") or "").strip()
            page = _safe_int(value.get("page"), 1)
            if not entry_id or op not in {"search_now", "pause", "resume", "remove"}:
                return {"toast": {"type": "warning", "content": "参数无效"}}
            ok, msg = await self._apply_watchlist_op(entry_id, op=op)
            card = await self._build_panel_card(client, cfg=cfg, panel="watchlist", page=page)
            return {
                "toast": {"type": "success" if ok else "warning", "content": msg},
                "card": {"type": "raw", "data": card},
            }

        # 7. Add title to watchlist (from search empty/partial card)
        if action == "watchlist_add":
            tmdb_id = str(value.get("tmdb_id") or "").strip()
            media_type_raw = str(value.get("media_type") or "").strip()
            title = str(value.get("title") or "").strip()
            if not tmdb_id or media_type_raw not in {"movie", "tv", "anime"}:
                return {"toast": {"type": "warning", "content": "缺少完整的作品标识，无法加入想看清单"}}
            self._spawn(
                self._add_to_watchlist_bg(
                    client,
                    tmdb_id=tmdb_id,
                    media_type_raw=media_type_raw,
                    title=title,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                )
            )
            return {"toast": {"type": "success", "content": f"正在将《{title or tmdb_id}》加入想看清单…"}}

        # 8. Trigger scheduled background task (after native confirm dialog)
        if action == "run_task":
            task_key = str(value.get("task_key") or "").strip()
            if task_key not in SCHEDULED_TASK_KEYS:
                return {"toast": {"type": "warning", "content": "不支持触发该任务"}}
            ok, msg = await self._trigger_scheduled_task(task_key, operator_open_id=operator_open_id)
            card = await self._build_panel_card(client, cfg=cfg, panel="tasks")
            return {
                "toast": {"type": "success" if ok else "warning", "content": msg},
                "card": {"type": "raw", "data": card},
            }

        # 9. Bind current chat/p2p as push target
        if action == "bind_here":
            raw_chat_type = str(context.get("chat_type") or value.get("chat_type") or "").strip().lower()
            chat_type = "group" if raw_chat_type == "group" else "p2p"
            self._spawn(
                self._bind_target(
                    client,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    sender_open_id=operator_open_id,
                    message_id=None,
                )
            )
            return {"toast": {"type": "success", "content": "正在绑定当前会话接收告警通知…"}}

        # 10. Issue one-time search-only member invite code in-place on Settings panel (admin only)
        if action == "issue_member_invite_code":
            card, issued_code = await self._issue_member_invite_and_build_settings_card(
                cfg=cfg,
                operator_open_id=operator_open_id,
            )
            self._spawn(
                self._send_invite_copy_text(
                    client,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                    code=issued_code,
                )
            )
            return {
                "toast": {"type": "success", "content": "已生成普通用户邀请口令，并单独发送便于复制"},
                "card": {"type": "raw", "data": card},
            }

        # 10b. Douban App QR code login (start + upload PNG + background status polling)
        if action == "douban_qr_start":
            qr_key = open_message_id or operator_open_id
            self._cancel_douban_qr_task(qr_key)
            try:
                async with asyncio.timeout(1.8):
                    qr_card, qr_session, qr_img_key = await self._prepare_douban_qr_session(client)
                self._register_douban_qr_task(
                    qr_key,
                    self._poll_douban_qr_loop(
                        client,
                        session_id=qr_session.session_id,
                        expires_at=qr_session.expires_at,
                        qr_img_key=qr_img_key,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        operator_open_id=operator_open_id,
                    ),
                )
                return {
                    "toast": {"type": "info", "content": "请用手机豆瓣 App 扫描二维码"},
                    "card": {"type": "raw", "data": qr_card},
                }
            except TimeoutError:
                loading_card = render_douban_qr_card(
                    status="loading",
                    message="正在向豆瓣申请登录二维码并上传图片，请稍候 1~2 秒…",
                )
                self._register_douban_qr_task(
                    qr_key,
                    self._async_start_and_poll_douban_qr(
                        client,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        operator_open_id=operator_open_id,
                    ),
                )
                return {
                    "toast": {"type": "info", "content": "正在生成豆瓣登录二维码…"},
                    "card": {"type": "raw", "data": loading_card},
                }
            except FeishuPermissionError:
                err_card = render_douban_qr_card(
                    status="error",
                    message="缺少飞书图片上传权限（`im:resource`），请前往飞书开放平台开通并发布应用版本后重试。",
                )
                return {
                    "toast": {"type": "error", "content": "缺少飞书图片上传权限（im:resource）"},
                    "card": {"type": "raw", "data": err_card},
                }
            except Exception as exc:  # noqa: BLE001
                err_msg = humanize_error_message(exc, max_length=180)
                err_card = render_douban_qr_card(
                    status="error",
                    message=f"获取豆瓣登录二维码失败：{err_msg}",
                )
                return {
                    "toast": {"type": "error", "content": "获取豆瓣二维码失败"},
                    "card": {"type": "raw", "data": err_card},
                }

        # 10c. Douban Wish boolean toggles (task_enabled / auto_subscribe / sync_removals)
        if action == "douban_wish_toggle":
            key = str(value.get("key") or "").strip()
            ok, msg = await self._toggle_douban_wish_setting(
                key=key,
                operator_open_id=operator_open_id,
            )
            card = await self._load_douban_wish_card(
                feedback_message=msg,
                feedback_tone="success" if ok else "warning",
            )
            return {
                "toast": {"type": "success" if ok else "warning", "content": msg[:60]},
                "card": {"type": "raw", "data": card},
            }

        # 10d. Douban Wish target Emby user dropdown switch
        if action == "douban_wish_set_emby_user":
            raw_opt = str(selected_option if selected_option is not None else value.get("user_id") or "").strip()
            target_uid = "" if raw_opt in {"", "__auto__"} else raw_opt
            msg = await self._set_douban_wish_emby_user(
                emby_user_id=target_uid,
                operator_open_id=operator_open_id,
            )
            card = await self._load_douban_wish_card(
                feedback_message=msg,
                feedback_tone="success",
            )
            return {
                "toast": {"type": "success", "content": msg[:60]},
                "card": {"type": "raw", "data": card},
            }

        # 10e. Douban Wish form save (douban_user_id / collection_name / max_items)
        if action == "douban_wish_save_config":
            ok, msg = await self._save_douban_wish_config(
                form_value=form_value,
                operator_open_id=operator_open_id,
            )
            if not ok:
                err_card = await self._load_douban_wish_config_card(error_message=msg)
                return {
                    "toast": {"type": "error", "content": msg[:60]},
                    "card": {"type": "raw", "data": err_card},
                }
            card = await self._load_douban_wish_card(
                feedback_message=msg,
                feedback_tone="success",
            )
            return {
                "toast": {"type": "success", "content": msg[:60]},
                "card": {"type": "raw", "data": card},
            }

        # 10f. Douban Wish clear stored Cookie (after native confirm popup)
        if action == "douban_wish_clear_cookie":
            msg = await self._clear_douban_cookie(operator_open_id=operator_open_id)
            card = await self._load_douban_wish_card(
                feedback_message=msg,
                feedback_tone="warning",
            )
            return {
                "toast": {"type": "success", "content": "已清空豆瓣 Cookie"},
                "card": {"type": "raw", "data": card},
            }

        # 10g. Trigger full Douban wish sync job
        if action == "douban_wish_sync_now":
            ok, msg = await self._trigger_douban_wish_sync_now(operator_open_id=operator_open_id)
            card = await self._load_douban_wish_card(
                feedback_message=msg,
                feedback_tone="success" if ok else "warning",
            )
            return {
                "toast": {"type": "success" if ok else "warning", "content": msg[:60]},
                "card": {"type": "raw", "data": card},
            }

        # 10h. Reconcile Emby BoxSet collection only
        if action == "douban_wish_sync_emby":
            try:
                async with asyncio.timeout(1.8):
                    ok, msg = await self._run_douban_wish_emby_sync(operator_open_id=operator_open_id)
                card = await self._load_douban_wish_card(
                    feedback_message=msg,
                    feedback_tone="success" if ok else "error",
                )
                return {
                    "toast": {"type": "success" if ok else "error", "content": msg[:60]},
                    "card": {"type": "raw", "data": card},
                }
            except TimeoutError:
                self._spawn(
                    self._async_douban_wish_emby_sync(
                        client,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        operator_open_id=operator_open_id,
                    )
                )
                return {"toast": {"type": "info", "content": "正在对账 Emby 合集，完成后将自动更新卡片…"}}

        # 10i. Test Douban wish & Emby target user connection
        if action == "douban_wish_test":
            try:
                async with asyncio.timeout(1.8):
                    ok, msg = await self._test_douban_wish_connection()
                card = await self._load_douban_wish_card(
                    feedback_message=msg,
                    feedback_tone="success" if ok else "error",
                )
                return {
                    "toast": {"type": "success" if ok else "error", "content": msg[:60]},
                    "card": {"type": "raw", "data": card},
                }
            except TimeoutError:
                self._spawn(
                    self._async_douban_wish_test(
                        client,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        operator_open_id=operator_open_id,
                    )
                )
                return {"toast": {"type": "info", "content": "正在测试豆瓣想看与 Emby 连接…"}}

        # 10j. Retry TMDB matching for an unmatched DoubanWishItem
        if action == "douban_wish_retry_match":
            wish_id = str(value.get("wish_id") or "").strip()
            page = _safe_int(value.get("page"), 1)
            status_filter = str(value.get("status_filter") or "all").strip()
            if status_filter not in _DOUBAN_WISH_VALID_FILTERS:
                status_filter = "all"
            if not wish_id:
                return {"toast": {"type": "warning", "content": "缺少想看条目标识"}}
            try:
                async with asyncio.timeout(1.8):
                    ok, msg = await self._retry_douban_wish_match(wish_id)
                card = await self._load_douban_wish_items_card(
                    page=page,
                    status_filter=status_filter,
                    feedback_message=msg,
                    feedback_tone="success" if ok else "warning",
                )
                return {
                    "toast": {"type": "success" if ok else "warning", "content": msg[:60]},
                    "card": {"type": "raw", "data": card},
                }
            except TimeoutError:
                self._spawn(
                    self._async_retry_douban_wish_match(
                        client,
                        wish_id=wish_id,
                        page=page,
                        status_filter=status_filter,
                        card_message_id=open_message_id or None,
                        chat_id=chat_id,
                        operator_open_id=operator_open_id,
                    )
                )
                return {"toast": {"type": "info", "content": "正在重新匹配 TMDB，完成后将更新列表…"}}

        # 11. Retry playback repair
        if action == "retry_repair":
            media_file_id = str(value.get("media_file_id") or "").strip()
            from_panel = str(value.get("from_panel") or "").strip()
            page = _safe_int(value.get("page"), 1)
            if not media_file_id:
                return {"toast": {"type": "warning", "content": "缺少文件标识"}}
            if from_panel in {"repairs", "status", "incidents"}:
                label = await self._reset_repair_job_sync(media_file_id)
                if label is None:
                    return {"toast": {"type": "warning", "content": "对应的媒体文件已不存在"}}
                card = await self._build_panel_card(client, cfg=cfg, panel=from_panel, page=page)
                return {
                    "toast": {"type": "success", "content": f"已将《{label[:20]}》重新加入高优修复队列"},
                    "card": {"type": "raw", "data": card},
                }
            self._spawn(
                self._retry_repair_file(
                    client,
                    media_file_id=media_file_id,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                    card_message_id=open_message_id or None,
                )
            )
            return {"toast": {"type": "success", "content": "已立即重新加入自动修复队列，完成后会推送结果"}}

        # 12. Search alternative sources by title
        if action == "search_title":
            title = str(value.get("title") or "").strip()
            media_item_id = str(value.get("media_item_id") or "").strip() or None
            if not title:
                return {"toast": {"type": "warning", "content": "缺少片名"}}
            self._spawn(
                self._start_search(
                    client,
                    title_query=title,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                    message_id=None,
                    media_item_id=media_item_id,
                )
            )
            return {"toast": {"type": "info", "content": f"正在搜索《{title}》可用替代源…"}}

        # 13. Select TMDB candidate from disambiguation card
        if action == "select_media":
            job_id = str(value.get("job_id") or "").strip()
            tmdb_id = str(value.get("tmdb_id") or "").strip()
            media_type = str(value.get("media_type") or "").strip() or None
            poster_path_hint = str(value.get("poster_path") or "").strip() or None
            if not job_id or not tmdb_id:
                return {"toast": {"type": "warning", "content": "候选参数不完整"}}
            # Guard 1 for search-only members: block immediately if the selected title is already in library
            if not is_admin:
                mt_enum = MediaType(media_type) if media_type in {"movie", "tv", "anime", "documentary"} else None
                async with get_session_factory()() as db:
                    existing = await _find_active_library_item(
                        db,
                        tmdb_id=tmdb_id,
                        media_type=mt_enum,
                    )
                if existing is not None:
                    already_card = await self._build_already_in_library_card(
                        client,
                        item=existing,
                        poster_path_fallback=poster_path_hint,
                        is_admin=False,
                        timeout=1.4,
                    )
                    return {
                        "toast": {"type": "info", "content": "媒体库中已有该作品，可直接去 Emby 观看"},
                        "card": {"type": "raw", "data": already_card},
                    }
            self._spawn(
                self._select_media_and_search(
                    client,
                    job_id=job_id,
                    tmdb_id=tmdb_id,
                    media_type=media_type,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                    card_message_id=open_message_id or None,
                    is_admin=is_admin,
                )
            )
            return {"toast": {"type": "info", "content": "已选定作品，正在全网检索可用夸克资源…"}}

        # 14. Legacy partial apply second-step confirmation (kept for older cards)
        if action == "confirm_partial_apply":
            job_id = str(value.get("job_id") or "").strip()
            result_id = str(value.get("result_id") or "").strip()
            if not job_id or not result_id:
                return {"toast": {"type": "warning", "content": "缺少资源标识"}}
            if not is_admin:
                existing_card = await self._check_member_existing_item_card(client, job_id=job_id)
                if existing_card is not None:
                    return {
                        "toast": {"type": "warning", "content": "媒体库中已有该作品，普通用户不支持替换已有片源"},
                        "card": {"type": "raw", "data": existing_card},
                    }
            self._spawn(
                self._prompt_partial_apply_confirm(
                    client,
                    job_id=job_id,
                    result_id=result_id,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                )
            )
            return {"toast": {"type": "info", "content": "请查看缺集明细并点击确认入库"}}

        # 15. Cancel card in-place
        if action == "cancel_card":
            cancel_elements: list[dict[str, Any]] = [
                v2_markdown("本次操作已取消，未对媒体库做任何修改。"),
                v2_hr(),
            ]
            if is_admin:
                cancel_elements.extend(
                    v2_button_row(
                        [v2_button("打开控制台", {"action": "nav_panel", "panel": "home"})],
                        max_per_row=1,
                    )
                )
            else:
                cancel_elements.append(
                    v2_markdown(
                        "<font color='grey'>💡 如需继续搜片，直接发送片名即可。</font>",
                        text_size="notation",
                    )
                )
            cancelled_card = build_card_v2(
                title="已取消操作",
                template="grey",
                elements=cancel_elements,
            )
            return {
                "toast": {"type": "info", "content": "已取消本次操作"},
                "card": {"type": "raw", "data": cancelled_card},
            }

        # 16. Apply selected search result (immediately lock card in-place to prevent duplicate clicks)
        if action == "apply_result":
            job_id = str(value.get("job_id") or "").strip()
            result_id = str(value.get("result_id") or "").strip()
            allow_partial = _parse_bool_flag(value.get("allow_partial"))
            if not job_id or not result_id:
                return {"toast": {"type": "warning", "content": "缺少资源标识"}}
            # Guard 3 (sync check): search-only members cannot overwrite/upgrade an existing library title
            if not is_admin:
                existing_card = await self._check_member_existing_item_card(client, job_id=job_id)
                if existing_card is not None:
                    return {
                        "toast": {"type": "warning", "content": "媒体库中已有该作品，普通用户不支持替换已有片源"},
                        "card": {"type": "raw", "data": existing_card},
                    }
            self._spawn(
                self._apply_search_result(
                    client,
                    job_id=job_id,
                    result_id=result_id,
                    allow_partial=allow_partial,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                    card_message_id=open_message_id or None,
                    is_admin=is_admin,
                )
            )
            pending_card = build_card_v2(
                title="⏳ 正在执行缺集先入库…" if allow_partial else ("⏳ 正在执行入库 / 换源…" if is_admin else "⏳ 正在执行新片入库…"),
                template="blue",
                elements=[
                    v2_markdown(
                        "已提交应用任务，正在生成 STRM 目录并通知 Emby 刷新，完成后本卡片会自动更新为结果。"
                    )
                ],
            )
            return {
                "toast": {
                    "type": "info",
                    "content": "已提交缺集先入库任务，完成后会更新结果…"
                    if allow_partial
                    else ("已提交入库/替换任务，完成后会更新结果…" if is_admin else "已提交入库任务，完成后会更新结果…"),
                },
                "card": {"type": "raw", "data": pending_card},
            }

        return {"toast": {"type": "warning", "content": f"暂不支持的操作：{action}"}}

    # -----------------------------------------------------------------------
    # Panel data loaders & renderers
    # -----------------------------------------------------------------------

    async def _async_refresh_panel(
        self,
        client: FeishuAppClient,
        *,
        cfg: dict[str, Any],
        panel: str,
        page: int,
        status_filter: str,
        card_message_id: str | None,
        chat_id: str,
        sender_open_id: str,
    ) -> None:
        card = await self._build_panel_card(
            client,
            cfg=cfg,
            panel=panel,
            page=page,
            status_filter=status_filter,
        )
        await self._update_or_send(
            client,
            card=card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
        )

    async def _build_panel_card(
        self,
        client: FeishuAppClient,
        *,
        cfg: dict[str, Any],
        panel: str,
        page: int = 1,
        status_filter: str = "open",
    ) -> dict[str, Any]:
        if panel == "status":
            return await self._load_status_card()
        if panel == "playing":
            return await self._load_playing_card(client)
        if panel == "incidents":
            return await self._load_incidents_card(page=page, status_filter=status_filter)
        if panel == "repairs":
            return await self._load_repairs_card(page=page)
        if panel == "watchlist":
            return await self._load_watchlist_card(page=page)
        if panel == "tasks":
            return await self._load_tasks_card()
        if panel == "settings":
            return await self._load_settings_card(cfg=cfg)
        if panel == "douban_wish":
            return await self._load_douban_wish_card()
        if panel == "douban_wish_config":
            return await self._load_douban_wish_config_card()
        if panel == "douban_wish_items":
            return await self._load_douban_wish_items_card(
                page=page,
                status_filter=status_filter if status_filter in _DOUBAN_WISH_VALID_FILTERS else "all",
            )
        return await self._load_home_card(cfg=cfg)

    async def _query_overview_counts(self, db) -> dict[str, Any]:
        type_counts = dict(
            (
                await db.execute(
                    select(MediaItem.media_type, func.count(MediaItem.id))
                    .where(MediaItem.status == ItemStatus.active)
                    .group_by(MediaItem.media_type)
                )
            ).all()
        )
        open_incidents = int(
            (await db.execute(select(func.count(Incident.id)).where(Incident.status == "open"))).scalar_one()
        )
        repair_pending = int(
            (
                await db.execute(
                    select(func.count(PlaybackRepairJob.id)).where(
                        PlaybackRepairJob.status.in_(["queued", "running", "retry", "stopped"])
                    )
                )
            ).scalar_one()
        )
        watchlist_waiting = int(
            (
                await db.execute(
                    select(func.count(WatchlistEntry.id))
                    .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                    .where(
                        WatchlistEntry.paused.is_(False),
                        CatalogTarget.status != CatalogTargetStatus.matched,
                    )
                )
            ).scalar_one()
        )
        quark_inc = (
            await db.execute(
                select(Incident.id).where(
                    Incident.dedup_key == "quark:cookie_expired",
                    Incident.status == "open",
                )
            )
        ).scalar_one_or_none()
        return {
            "movie_count": int(type_counts.get(MediaType.movie, 0)),
            "tv_count": int(type_counts.get(MediaType.tv, 0)),
            "anime_count": int(type_counts.get(MediaType.anime, 0)),
            "doc_count": int(type_counts.get(MediaType.documentary, 0)),
            "open_incidents": open_incidents,
            "repair_pending": repair_pending,
            "watchlist_waiting": watchlist_waiting,
            "quark_expired": quark_inc is not None,
        }

    async def _quick_playing_count(self, settings) -> int | None:
        emby = self._make_emby_client(settings)
        if not emby.enabled:
            return None
        try:
            async with asyncio.timeout(1.0):
                sessions = await emby.list_sessions()
            return sum(1 for s in sessions if isinstance(s, dict) and isinstance(s.get("NowPlayingItem"), dict))
        except Exception:  # noqa: BLE001
            return None

    async def _load_home_card(self, *, cfg: dict[str, Any]) -> dict[str, Any]:
        async with get_session_factory()() as db:
            counts = await self._query_overview_counts(db)
            settings = await get_effective_settings(db)
        playing_count = await self._quick_playing_count(settings)
        return render_home_panel(
            **counts,
            playing_count=playing_count,
            bound_receive_id=str(cfg.get("feishu_receive_id") or "").strip(),
        )

    async def _load_status_card(self) -> dict[str, Any]:
        async with get_session_factory()() as db:
            counts = await self._query_overview_counts(db)
            settings = await get_effective_settings(db)
            repairs_rows = (
                await db.execute(
                    select(PlaybackRepairJob)
                    .where(PlaybackRepairJob.status.in_(["queued", "running", "retry", "stopped"]))
                    .order_by(desc(PlaybackRepairJob.updated_at))
                    .limit(5)
                )
            ).scalars().all()
            repairs: list[dict[str, Any]] = []
            for job in repairs_rows:
                mf = await db.get(MediaFile, job.media_file_id)
                label, item_id, title, _ = await _describe_media_entry(db, mf)
                repairs.append(
                    {
                        "media_file_id": job.media_file_id,
                        "media_item_id": item_id,
                        "title": title,
                        "label": label,
                        "status": job.status,
                        "status_zh": translate_status_label(job.status),
                        "attempts": job.attempts,
                        "reason": _humanize_playback_reason(job.error) if job.error else "排队中",
                    }
                )
        playing_count = await self._quick_playing_count(settings)
        return render_status_panel(
            movie_count=counts["movie_count"],
            tv_count=counts["tv_count"],
            anime_count=counts["anime_count"],
            doc_count=counts["doc_count"],
            open_incidents=counts["open_incidents"],
            playing_count=playing_count,
            watchlist_waiting=counts["watchlist_waiting"],
            quark_expired=counts["quark_expired"],
            repairs=repairs,
        )

    async def _load_playing_card(self, client: FeishuAppClient) -> dict[str, Any]:
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            emby = self._make_emby_client(settings)
            if not emby.enabled:
                return render_playing_panel(emby_enabled=False, sessions=[])
            try:
                raw_sessions = await emby.list_sessions()
            except Exception as exc:  # noqa: BLE001
                return render_playing_panel(
                    emby_enabled=True,
                    sessions=[],
                    error_message=humanize_error_message(exc, max_length=160),
                )

            playing: list[dict[str, Any]] = []
            lead_item: MediaItem | None = None
            for sess in raw_sessions:
                if not isinstance(sess, dict):
                    continue
                item = sess.get("NowPlayingItem")
                if not isinstance(item, dict):
                    continue
                media_label, spec_label = format_emby_playing_item(item)
                title = str(item.get("SeriesName") or item.get("Name") or "").strip()
                play_state = sess.get("PlayState") or {}
                playing.append(
                    {
                        "user_name": str(sess.get("UserName") or "未知用户").strip(),
                        "media_label": media_label,
                        "device_label": format_device_label(sess),
                        "spec_label": spec_label,
                        "progress_text": _format_emby_progress(sess, item),
                        "is_paused": bool(play_state.get("IsPaused")),
                        "title": title,
                    }
                )
                if lead_item is None and title:
                    lead_item = (
                        await db.execute(
                            select(MediaItem)
                            .where(MediaItem.status == ItemStatus.active, MediaItem.title == title)
                            .limit(1)
                        )
                    ).scalar_one_or_none()

            lead_poster_key: str | None = None
            if lead_item is not None:
                lead_poster_key = await resolve_and_upload_poster_key(
                    client,
                    db=db,
                    settings=settings,
                    media_item=lead_item,
                    timeout=1.5,
                    image_transport=self._transport,
                )
        return render_playing_panel(
            emby_enabled=True,
            sessions=playing,
            lead_poster_img_key=lead_poster_key,
        )

    async def _load_incidents_card(self, *, page: int = 1, status_filter: str = "open") -> dict[str, Any]:
        eff_status = status_filter if status_filter in {"open", "acknowledged"} else "open"
        async with get_session_factory()() as db:
            total_count = int(
                (
                    await db.execute(
                        select(func.count(Incident.id)).where(Incident.status == eff_status)
                    )
                ).scalar_one()
            )
            total_pages = max(1, math.ceil(total_count / _INCIDENTS_PAGE_SIZE))
            eff_page = max(1, min(page, total_pages))
            rows = (
                await db.execute(
                    select(Incident)
                    .where(Incident.status == eff_status)
                    .order_by(desc(Incident.last_seen_at), Incident.id)
                    .offset((eff_page - 1) * _INCIDENTS_PAGE_SIZE)
                    .limit(_INCIDENTS_PAGE_SIZE)
                )
            ).scalars().all()
            items = [incident_payload(r) for r in rows]
        return render_incidents_panel(
            items=items,
            page=eff_page,
            total_pages=total_pages,
            total_count=total_count,
            status_filter=eff_status,
        )

    async def _load_repairs_card(self, *, page: int = 1) -> dict[str, Any]:
        active_statuses = ["queued", "running", "retry", "stopped"]
        async with get_session_factory()() as db:
            total_count = int(
                (
                    await db.execute(
                        select(func.count(PlaybackRepairJob.id)).where(
                            PlaybackRepairJob.status.in_(active_statuses)
                        )
                    )
                ).scalar_one()
            )
            total_pages = max(1, math.ceil(total_count / _REPAIRS_PAGE_SIZE))
            eff_page = max(1, min(page, total_pages))
            rows = (
                await db.execute(
                    select(PlaybackRepairJob)
                    .where(PlaybackRepairJob.status.in_(active_statuses))
                    .order_by(desc(PlaybackRepairJob.updated_at), PlaybackRepairJob.id)
                    .offset((eff_page - 1) * _REPAIRS_PAGE_SIZE)
                    .limit(_REPAIRS_PAGE_SIZE)
                )
            ).scalars().all()
            items: list[dict[str, Any]] = []
            for job in rows:
                mf = await db.get(MediaFile, job.media_file_id)
                label, item_id, title, _ = await _describe_media_entry(db, mf)
                items.append(
                    {
                        "media_file_id": job.media_file_id,
                        "media_item_id": item_id,
                        "title": title,
                        "label": label,
                        "status": job.status,
                        "status_zh": translate_status_label(job.status),
                        "attempts": job.attempts,
                        "reason": _humanize_playback_reason(job.error) if job.error else "排队中",
                    }
                )
        return render_repairs_panel(
            items=items,
            page=eff_page,
            total_pages=total_pages,
            total_count=total_count,
        )

    async def _load_watchlist_card(self, *, page: int = 1) -> dict[str, Any]:
        async with get_session_factory()() as db:
            total_count = int(
                (await db.execute(select(func.count(WatchlistEntry.id)))).scalar_one()
            )
            total_pages = max(1, math.ceil(total_count / _WATCHLIST_PAGE_SIZE))
            eff_page = max(1, min(page, total_pages))
            rows = (
                await db.execute(
                    select(WatchlistEntry, CatalogTarget)
                    .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                    .order_by(desc(WatchlistEntry.created_at), WatchlistEntry.id)
                    .offset((eff_page - 1) * _WATCHLIST_PAGE_SIZE)
                    .limit(_WATCHLIST_PAGE_SIZE)
                )
            ).all()
            items = [watchlist_payload(entry, target) for entry, target in rows]
        return render_watchlist_panel(
            items=items,
            page=eff_page,
            total_pages=total_pages,
            total_count=total_count,
        )

    async def _load_tasks_card(self) -> dict[str, Any]:
        async with get_session_factory()() as db:
            await ensure_task_states(db)
            await db.commit()
            tasks: list[dict[str, Any]] = []
            for key in SCHEDULED_TASK_KEYS:
                row = await db.get(TaskState, key)
                defn = TASK_DEFINITIONS[key]
                status = row.status if row else "idle"
                tasks.append(
                    {
                        "key": key,
                        "label": defn.label,
                        "status": status,
                        "status_zh": translate_status_label(status),
                        "paused": bool(row.paused) if row else defn.default_paused,
                        "run_requested": bool(row.run_requested) if row else False,
                        "phase": (row.phase or "") if row else "",
                        "last_finished_at": row.last_finished_at if row else None,
                    }
                )
        return render_tasks_panel(tasks=tasks)

    async def _load_settings_card(
        self,
        *,
        cfg: dict[str, Any],
        issued_invite_code: str | None = None,
        issued_invite_expires_at: str | None = None,
    ) -> dict[str, Any]:
        async with get_session_factory()() as db:
            latest_cfg = await notification_config(db)
            settings = await get_effective_settings(db)
            active_exp = (
                issued_invite_expires_at
                if issued_invite_expires_at
                else await feishu_member_invite_code_expires_at(db)
            )
        effective_cfg = latest_cfg or cfg
        uid = str(settings.douban_user_id or "").strip()
        if uid:
            cookie_part = "Cookie 已保存" if settings.douban_cookie else "未配 Cookie"
            douban_status_text = f"已绑定 `{uid}`（{cookie_part}）"
        else:
            douban_status_text = "尚未绑定（点击下方「🎬 豆瓣想看」扫码接入）"
        return render_settings_panel(
            admin_count=len(_parse_allowed_open_ids(effective_cfg)),
            search_only_count=len(_parse_search_only_open_ids(effective_cfg)),
            bound_receive_id=str(effective_cfg.get("feishu_receive_id") or "").strip(),
            active_invite_expires_at=active_exp,
            issued_invite_code=issued_invite_code,
            issued_invite_expires_at=issued_invite_expires_at,
            douban_status_text=douban_status_text,
        )

    async def _quick_list_emby_users(self, settings) -> tuple[bool, list[dict[str, Any]]]:
        emby = self._make_emby_client(settings)
        if not emby.enabled:
            return False, []
        try:
            async with asyncio.timeout(1.0):
                users = await emby.list_users()
            return True, users if isinstance(users, list) else []
        except Exception:  # noqa: BLE001
            return True, []

    async def _load_douban_wish_card(
        self,
        *,
        feedback_message: str | None = None,
        feedback_tone: str = "info",
    ) -> dict[str, Any]:
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            await ensure_task_states(db)
            task = await db.get(TaskState, "douban_wish_sync")
            raw_uid = str(settings.douban_user_id or "").strip()
            uid = ""
            if raw_uid:
                try:
                    uid = normalize_douban_user_id(raw_uid)
                except ValueError:
                    uid = raw_uid

            rows: list[DoubanWishItem] = []
            if uid:
                rows = list(
                    (
                        await db.execute(
                            select(DoubanWishItem).where(DoubanWishItem.douban_user_id == uid)
                        )
                    ).scalars().all()
                )
            auth_inc = (
                await db.execute(
                    select(Incident.id).where(
                        Incident.dedup_key == "douban:auth_failed",
                        Incident.status == "open",
                    )
                )
            ).scalar_one_or_none()
            await db.commit()

        counts = {
            "total": len(rows),
            "active": 0,
            "synced": 0,
            "pending_emby": 0,
            "watching": 0,
            "unmatched": 0,
            "removed": 0,
        }
        for row in rows:
            state = _wish_state_label(row)
            counts[state] = counts.get(state, 0) + 1
            if row.status == "active":
                counts["active"] += 1

        emby_enabled, emby_users = await self._quick_list_emby_users(settings)
        preferred_uid = str(settings.douban_wish_emby_user_id or "").strip()
        if not preferred_uid:
            emby_user_label = "自动选择（首个管理员）"
        else:
            matched_u = next((u for u in emby_users if str(u.get("id") or "") == preferred_uid), None)
            emby_user_label = str(matched_u["name"]) if matched_u else f"已配置 ({preferred_uid[:12]})"

        task_defn = TASK_DEFINITIONS["douban_wish_sync"]
        task_enabled = not bool(task.paused) if task else not task_defn.default_paused
        task_status = task.status if task else "idle"
        task_status_zh = "空闲" if task_status == "idle" else translate_status_label(task_status)
        task_cron = (task.cron_expression if task and task.cron_expression else task_defn.default_cron_expression) or "*/30 * * * *"

        return render_douban_wish_panel(
            douban_user_id=uid,
            cookie_configured=bool(settings.douban_cookie),
            collection_name=str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看",
            emby_user_id=preferred_uid,
            emby_user_label=emby_user_label,
            emby_users=emby_users,
            emby_enabled=emby_enabled,
            auto_subscribe=bool(settings.douban_wish_auto_subscribe),
            sync_removals=bool(settings.douban_wish_sync_removals),
            max_items=int(settings.douban_wish_max_items or 500),
            task_enabled=task_enabled,
            task_status_zh=task_status_zh,
            task_cron=task_cron,
            task_next_run_at=task.next_run_at if task else None,
            task_last_finished_at=task.last_finished_at if task else None,
            task_last_error=task.last_error if task else None,
            auth_incident_open=auth_inc is not None,
            counts=counts,
            feedback_message=feedback_message,
            feedback_tone=feedback_tone,
        )

    async def _load_douban_wish_config_card(
        self,
        *,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
        return render_douban_wish_config_panel(
            douban_user_id=str(settings.douban_user_id or "").strip(),
            cookie_configured=bool(settings.douban_cookie),
            collection_name=str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看",
            max_items=int(settings.douban_wish_max_items or 500),
            error_message=error_message,
        )

    async def _load_douban_wish_items_card(
        self,
        *,
        page: int = 1,
        status_filter: str = "all",
        feedback_message: str | None = None,
        feedback_tone: str = "info",
    ) -> dict[str, Any]:
        eff_filter = status_filter if status_filter in _DOUBAN_WISH_VALID_FILTERS else "all"
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            collection_name = str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看"
            raw_uid = str(settings.douban_user_id or "").strip()
            uid = ""
            if raw_uid:
                try:
                    uid = normalize_douban_user_id(raw_uid)
                except ValueError:
                    uid = raw_uid

            filtered: list[DoubanWishItem] = []
            if uid:
                rows = list(
                    (
                        await db.execute(
                            select(DoubanWishItem)
                            .where(DoubanWishItem.douban_user_id == uid)
                            .order_by(DoubanWishItem.wish_at.desc().nullslast(), DoubanWishItem.created_at.desc())
                        )
                    ).scalars().all()
                )
                for row in rows:
                    if eff_filter != "all" and _wish_state_label(row) != eff_filter:
                        continue
                    filtered.append(row)

            total_count = len(filtered)
            total_pages = max(1, math.ceil(total_count / _DOUBAN_WISH_PAGE_SIZE))
            eff_page = max(1, min(page, total_pages))
            page_rows = filtered[(eff_page - 1) * _DOUBAN_WISH_PAGE_SIZE : eff_page * _DOUBAN_WISH_PAGE_SIZE]

            media_ids = {r.media_item_id for r in page_rows if r.media_item_id}
            watch_ids = {r.watchlist_entry_id for r in page_rows if r.watchlist_entry_id}
            media_map: dict[str, MediaItem] = {}
            if media_ids:
                media_map = {
                    item.id: item
                    for item in (
                        await db.execute(select(MediaItem).where(MediaItem.id.in_(media_ids)))
                    ).scalars().all()
                }
            watch_map: dict[str, WatchlistEntry] = {}
            target_map: dict[str, CatalogTarget] = {}
            if watch_ids:
                watch_rows = (
                    await db.execute(
                        select(WatchlistEntry, CatalogTarget)
                        .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                        .where(WatchlistEntry.id.in_(watch_ids))
                    )
                ).all()
                for entry, target in watch_rows:
                    watch_map[entry.id] = entry
                    target_map[entry.id] = target

            items = [
                serialize_wish_item(
                    row,
                    media_item=media_map.get(row.media_item_id or ""),
                    watchlist_entry=watch_map.get(row.watchlist_entry_id or ""),
                    target=target_map.get(row.watchlist_entry_id or ""),
                )
                for row in page_rows
            ]

        return render_douban_wish_items_panel(
            items=items,
            page=eff_page,
            total_pages=total_pages,
            total_count=total_count,
            status_filter=eff_filter,
            collection_name=collection_name,
            feedback_message=feedback_message,
            feedback_tone=feedback_tone,
        )

    # -----------------------------------------------------------------------
    # Douban Wish QR login & settings mutation helpers
    # -----------------------------------------------------------------------

    async def _prepare_douban_qr_session(
        self,
        client: FeishuAppClient,
    ) -> tuple[dict[str, Any], Any, str]:
        qr_mgr = self._get_douban_qr_manager()
        qr_session = await qr_mgr.start_session()
        qr_img_key = await upload_qr_image_key(client, qr_session.login_url, timeout=8.0)
        remaining = max(1, int(qr_session.expires_at - time.monotonic()))
        card = render_douban_qr_card(
            status="pending",
            message="请使用手机 **豆瓣 App** 扫描上方二维码并确认登录。",
            qr_img_key=qr_img_key,
            remaining_seconds=remaining,
        )
        return card, qr_session, qr_img_key

    async def _start_douban_qr_from_text(
        self,
        client: FeishuAppClient,
        *,
        chat_id: str,
        sender_open_id: str,
        reply_to_message_id: str | None = None,
    ) -> None:
        try:
            qr_card, qr_session, qr_img_key = await self._prepare_douban_qr_session(client)
        except FeishuPermissionError:
            err_card = render_douban_qr_card(
                status="error",
                message="缺少飞书图片上传权限（`im:resource`），请前往飞书开放平台开通并发布应用版本后重试。",
            )
            await self._send_reply(
                client,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
                card=err_card,
                reply_to_message_id=reply_to_message_id,
            )
            return
        except Exception as exc:  # noqa: BLE001
            err_card = render_douban_qr_card(
                status="error",
                message=f"获取豆瓣登录二维码失败：{humanize_error_message(exc, max_length=180)}",
            )
            await self._send_reply(
                client,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
                card=err_card,
                reply_to_message_id=reply_to_message_id,
            )
            return

        msg_id = await self._send_reply(
            client,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            card=qr_card,
            reply_to_message_id=reply_to_message_id,
        )
        qr_key = msg_id or sender_open_id
        self._register_douban_qr_task(
            qr_key,
            self._poll_douban_qr_loop(
                client,
                session_id=qr_session.session_id,
                expires_at=qr_session.expires_at,
                qr_img_key=qr_img_key,
                card_message_id=msg_id,
                chat_id=chat_id,
                operator_open_id=sender_open_id,
            ),
        )

    async def _async_start_and_poll_douban_qr(
        self,
        client: FeishuAppClient,
        *,
        card_message_id: str | None,
        chat_id: str,
        operator_open_id: str,
    ) -> None:
        try:
            qr_card, qr_session, qr_img_key = await self._prepare_douban_qr_session(client)
        except FeishuPermissionError:
            err_card = render_douban_qr_card(
                status="error",
                message="缺少飞书图片上传权限（`im:resource`），请前往飞书开放平台开通并发布应用版本后重试。",
            )
            await self._update_or_send(
                client,
                card=err_card,
                card_message_id=card_message_id,
                chat_id=chat_id,
                sender_open_id=operator_open_id,
            )
            return
        except Exception as exc:  # noqa: BLE001
            err_card = render_douban_qr_card(
                status="error",
                message=f"获取豆瓣登录二维码失败：{humanize_error_message(exc, max_length=180)}",
            )
            await self._update_or_send(
                client,
                card=err_card,
                card_message_id=card_message_id,
                chat_id=chat_id,
                sender_open_id=operator_open_id,
            )
            return

        effective_msg_id = await self._update_or_send(
            client,
            card=qr_card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=operator_open_id,
        )
        await self._poll_douban_qr_loop(
            client,
            session_id=qr_session.session_id,
            expires_at=qr_session.expires_at,
            qr_img_key=qr_img_key,
            card_message_id=effective_msg_id,
            chat_id=chat_id,
            operator_open_id=operator_open_id,
        )

    async def _poll_douban_qr_loop(
        self,
        client: FeishuAppClient,
        *,
        session_id: str,
        expires_at: float,
        qr_img_key: str,
        card_message_id: str | None,
        chat_id: str,
        operator_open_id: str,
    ) -> None:
        qr_mgr = self._get_douban_qr_manager()
        deadline = max(expires_at, time.monotonic() + 5.0)
        last_status = "pending"
        last_countdown_refresh = time.monotonic()
        max_rounds = max(10, int(DOUBAN_QR_TTL_SECONDS / max(self._douban_qr_poll_interval, 0.5)) + 10)

        try:
            for _ in range(max_rounds):
                await asyncio.sleep(self._douban_qr_poll_interval)
                try:
                    poll = await qr_mgr.poll_session(session_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    err_card = render_douban_qr_card(
                        status="error",
                        message=f"轮询豆瓣扫码状态失败：{humanize_error_message(exc, max_length=160)}",
                    )
                    await self._update_or_send(
                        client,
                        card=err_card,
                        card_message_id=card_message_id,
                        chat_id=chat_id,
                        sender_open_id=operator_open_id,
                    )
                    return

                now = time.monotonic()
                remaining = max(0, int(deadline - now))

                if poll.status == "pending":
                    if card_message_id and now - last_countdown_refresh >= 30.0 and remaining > 0:
                        last_countdown_refresh = now
                        card = render_douban_qr_card(
                            status="pending",
                            message=poll.message or "请使用手机 **豆瓣 App** 扫描上方二维码并确认登录。",
                            qr_img_key=qr_img_key,
                            remaining_seconds=remaining,
                        )
                        await self._update_or_send(
                            client,
                            card=card,
                            card_message_id=card_message_id,
                            chat_id=chat_id,
                            sender_open_id=operator_open_id,
                        )
                    if now >= deadline:
                        exp_card = render_douban_qr_card(
                            status="expired",
                            message="二维码已过期，请点击下方「重新生成二维码」重新扫码。",
                        )
                        await self._update_or_send(
                            client,
                            card=exp_card,
                            card_message_id=card_message_id,
                            chat_id=chat_id,
                            sender_open_id=operator_open_id,
                        )
                        return
                    continue

                if poll.status == "scanned":
                    if last_status != "scanned":
                        last_status = "scanned"
                        card = render_douban_qr_card(
                            status="scanned",
                            message="📲 手机已扫码，请在 **豆瓣 App** 中点击「确认登录」。",
                            qr_img_key=qr_img_key,
                            remaining_seconds=remaining,
                        )
                        await self._update_or_send(
                            client,
                            card=card,
                            card_message_id=card_message_id,
                            chat_id=chat_id,
                            sender_open_id=operator_open_id,
                        )
                    continue

                if poll.status == "confirmed" and poll.cookie:
                    actor = f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin"
                    async with get_session_factory()() as db:
                        cookie_row = await db.get(SystemSetting, "douban_cookie")
                        if cookie_row is None:
                            cookie_row = SystemSetting(key="douban_cookie")
                            db.add(cookie_row)
                        cookie_row.is_secret = True
                        cookie_row.value = encrypt_secret(poll.cookie)

                        if poll.user_id:
                            uid_row = await db.get(SystemSetting, "douban_user_id")
                            if uid_row is None:
                                uid_row = SystemSetting(key="douban_user_id")
                                db.add(uid_row)
                            uid_row.is_secret = False
                            uid_row.value = poll.user_id

                        await resolve_incident(db, "douban:auth_failed", reset_fingerprint=True)
                        detail = {
                            **({"user_id": poll.user_id} if poll.user_id else {}),
                            **({"nickname": poll.nickname} if poll.nickname else {}),
                            "via": "feishu",
                        }
                        await record_audit_log(
                            db,
                            actor=actor,
                            action="douban.qr_login_succeeded",
                            detail=detail,
                        )
                        await add_event(
                            db,
                            level="info",
                            module="settings",
                            event_type="douban.qr_login_succeeded",
                            message=(
                                f"通过飞书豆瓣 App 扫码登录并更新账号凭据（{poll.nickname or poll.user_id}）"
                                if (poll.nickname or poll.user_id)
                                else "通过飞书豆瓣 App 扫码登录并更新账号凭据"
                            ),
                            detail=detail,
                        )
                        await db.commit()

                    success_card = await self._load_douban_wish_card(
                        feedback_message=poll.message or "豆瓣扫码登录成功，账号 ID 与 Cookie 已加密保存！",
                        feedback_tone="success",
                    )
                    await self._update_or_send(
                        client,
                        card=success_card,
                        card_message_id=card_message_id,
                        chat_id=chat_id,
                        sender_open_id=operator_open_id,
                    )
                    return

                # Terminal non-success status: expired | cancelled | error
                term_status = poll.status if poll.status in {"expired", "cancelled", "error"} else "error"
                term_card = render_douban_qr_card(
                    status=term_status,
                    message=poll.message or "二维码已失效，请点击下方重新生成。",
                )
                await self._update_or_send(
                    client,
                    card=term_card,
                    card_message_id=card_message_id,
                    chat_id=chat_id,
                    sender_open_id=operator_open_id,
                )
                return
        except asyncio.CancelledError:
            return

    async def _toggle_douban_wish_setting(
        self,
        *,
        key: str,
        operator_open_id: str,
    ) -> tuple[bool, str]:
        actor = f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin"
        if key == "task_enabled":
            async with get_session_factory()() as db:
                await ensure_task_states(db)
                task = (
                    await db.execute(
                        select(TaskState).where(TaskState.key == "douban_wish_sync").with_for_update()
                    )
                ).scalar_one_or_none()
                if task is None:
                    return False, "未找到豆瓣想看定时任务状态"
                enabling = bool(task.paused)
                task.paused = not enabling
                if enabling:
                    try:
                        task.next_run_at = task_next_run_at(task)
                    except ValueError:
                        task.next_run_at = datetime.now(timezone.utc) + timedelta(minutes=30)
                else:
                    task.next_run_at = None
                await record_audit_log(
                    db,
                    actor=actor,
                    action="tasks.updated",
                    detail={"task_key": "douban_wish_sync", "paused": task.paused},
                )
                await add_event(
                    db,
                    level="info",
                    module="douban_wish",
                    event_type="tasks.updated",
                    task_key="douban_wish_sync",
                    message="已启用豆瓣想看定时同步" if enabling else "已暂停豆瓣想看定时同步",
                )
                await db.commit()
            return True, ("已启用豆瓣想看定时同步" if enabling else "已暂停豆瓣想看定时同步")

        if key in {"douban_wish_auto_subscribe", "douban_wish_sync_removals"}:
            async with get_session_factory()() as db:
                settings = await get_effective_settings(db)
                current = bool(getattr(settings, key))
                new_val = not current
                row = await db.get(SystemSetting, key)
                if row is None:
                    row = SystemSetting(key=key)
                    db.add(row)
                row.is_secret = False
                row.value = str(new_val)
                await record_audit_log(
                    db,
                    actor=actor,
                    action="settings.updated",
                    detail={"keys": [key], "value": new_val},
                )
                await add_event(
                    db,
                    level="info",
                    module="settings",
                    event_type="settings.updated",
                    message=f"通过飞书更新了配置项 {key}={new_val}",
                    detail={"keys": [key]},
                )
                await db.commit()
            label = "未入库自动加入追更并搜源" if key == "douban_wish_auto_subscribe" else "取消想看自动移出 Emby 合集"
            return True, f"已{'开启' if new_val else '关闭'}「{label}」"

        return False, f"不支持切换该配置：{key}"

    async def _set_douban_wish_emby_user(
        self,
        *,
        emby_user_id: str,
        operator_open_id: str,
    ) -> str:
        actor = f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin"
        clean_uid = str(emby_user_id or "").strip()
        async with get_session_factory()() as db:
            row = await db.get(SystemSetting, "douban_wish_emby_user_id")
            if row is None:
                row = SystemSetting(key="douban_wish_emby_user_id")
                db.add(row)
            row.is_secret = False
            row.value = clean_uid
            await record_audit_log(
                db,
                actor=actor,
                action="settings.updated",
                detail={"keys": ["douban_wish_emby_user_id"]},
            )
            await add_event(
                db,
                level="info",
                module="settings",
                event_type="settings.updated",
                message="通过飞书切换了豆瓣想看 Emby 目标用户",
                detail={"keys": ["douban_wish_emby_user_id"]},
            )
            await db.commit()
        return (
            "已切换 Emby 目标用户为：自动选择（首个管理员）"
            if not clean_uid
            else f"已更新 Emby 目标用户（ID: {clean_uid[:16]}）"
        )

    async def _save_douban_wish_config(
        self,
        *,
        form_value: dict[str, Any],
        operator_open_id: str,
    ) -> tuple[bool, str]:
        actor = f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin"
        async with get_session_factory()() as db:
            existing = await get_effective_settings(db)
            raw_uid = (
                str(form_value.get("douban_user_id") or "").strip()
                if "douban_user_id" in form_value
                else str(existing.douban_user_id or "").strip()
            )
            raw_col = (
                str(form_value.get("collection_name") or "").strip()
                if "collection_name" in form_value
                else str(existing.douban_wish_collection_name or "").strip()
            )
            raw_max = (
                str(form_value.get("max_items") or "").strip()
                if "max_items" in form_value
                else str(existing.douban_wish_max_items or 500)
            )

            uid = ""
            if raw_uid:
                try:
                    uid = normalize_douban_user_id(raw_uid)
                except ValueError as exc:
                    return False, str(exc)

            col_name = raw_col or "豆瓣想看"
            if raw_max:
                try:
                    max_items = int(raw_max)
                except ValueError:
                    return False, "单次同步上限必须是整数（10 ~ 2000）"
                if not 10 <= max_items <= 2000:
                    return False, "单次同步上限必须在 10 ~ 2000 之间"
            else:
                max_items = 500

            updates = {
                "douban_user_id": uid,
                "douban_wish_collection_name": col_name,
                "douban_wish_max_items": str(max_items),
            }
            for k, val in updates.items():
                row = await db.get(SystemSetting, k)
                if row is None:
                    row = SystemSetting(key=k)
                    db.add(row)
                row.is_secret = False
                row.value = val
            if uid:
                await resolve_incident(db, "douban:auth_failed", reset_fingerprint=True)
            changed = sorted(updates.keys())
            await record_audit_log(
                db,
                actor=actor,
                action="settings.updated",
                detail={"keys": changed},
            )
            await add_event(
                db,
                level="info",
                module="settings",
                event_type="settings.updated",
                message="通过飞书更新了豆瓣想看合集与同步参数",
                detail={"keys": changed},
            )
            await db.commit()
        return True, f"已保存豆瓣想看参数（合集《{col_name}》，上限 {max_items} 部）"

    async def _clear_douban_cookie(self, *, operator_open_id: str) -> str:
        actor = f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin"
        async with get_session_factory()() as db:
            row = await db.get(SystemSetting, "douban_cookie")
            if row is None:
                row = SystemSetting(key="douban_cookie")
                db.add(row)
            row.is_secret = True
            row.value = ""
            await record_audit_log(
                db,
                actor=actor,
                action="settings.updated",
                detail={"keys": ["douban_cookie"], "cleared": ["douban_cookie"]},
            )
            await add_event(
                db,
                level="info",
                module="settings",
                event_type="settings.updated",
                message="通过飞书清空了已保存的豆瓣 Cookie",
                detail={"keys": ["douban_cookie"]},
            )
            await db.commit()
        return "已清空已保存的豆瓣 Cookie，如需完整同步可随时点击「扫码登录 / 更新」重新写入。"

    async def _trigger_douban_wish_sync_now(self, *, operator_open_id: str) -> tuple[bool, str]:
        actor = f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin"
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            if not str(settings.douban_user_id or "").strip():
                return False, "尚未绑定豆瓣账号，请先点击「扫码登录 / 更新」或填写豆瓣用户 ID。"
            await ensure_task_states(db)
            await request_task_run(db, "douban_wish_sync")
            await record_audit_log(
                db,
                actor=actor,
                action="tasks.triggered",
                detail={"task_key": "douban_wish_sync"},
            )
            await add_event(
                db,
                level="info",
                module="douban_wish",
                event_type="task.run",
                task_key="douban_wish_sync",
                message="通过飞书手动触发了豆瓣想看同步任务",
            )
            await db.commit()
        return True, "已提交豆瓣想看同步任务，Worker 正在后台抓取清单并同步 Emby 合集。"

    async def _run_douban_wish_emby_sync(self, *, operator_open_id: str) -> tuple[bool, str]:
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            if not str(settings.douban_user_id or "").strip():
                return False, "尚未绑定豆瓣账号，请先扫码登录或填写豆瓣用户 ID。"
            emby = self._make_emby_client(settings)
            async with catalog_transaction(db):
                res = await reconcile_douban_wish_emby_collection(
                    db,
                    settings,
                    emby=emby,
                    only_if_dirty=False,
                    notify_new_ready=False,
                )
            ok = bool(res.get("ok") or res.get("skipped"))
            msg = str(res.get("message") or ("Emby 合集同步完成" if ok else "Emby 合集同步失败"))
            if ok:
                await add_event(
                    db,
                    level="info",
                    module="douban_wish",
                    event_type="douban_wish.emby_reconciled",
                    task_key="douban_wish_sync",
                    message=msg,
                )
            await db.commit()
        return ok, msg

    async def _async_douban_wish_emby_sync(
        self,
        client: FeishuAppClient,
        *,
        card_message_id: str | None,
        chat_id: str,
        operator_open_id: str,
    ) -> None:
        try:
            ok, msg = await self._run_douban_wish_emby_sync(operator_open_id=operator_open_id)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, f"Emby 合集同步失败：{humanize_error_message(exc, max_length=160)}"
        card = await self._load_douban_wish_card(
            feedback_message=msg,
            feedback_tone="success" if ok else "error",
        )
        await self._update_or_send(
            client,
            card=card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=operator_open_id,
        )

    async def _test_douban_wish_connection(self) -> tuple[bool, str]:
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
        raw_uid = str(settings.douban_user_id or "").strip()
        if not raw_uid:
            return False, "请先通过「扫码登录 / 更新」或编辑参数配置豆瓣用户 ID。"
        try:
            uid = normalize_douban_user_id(raw_uid)
        except ValueError as exc:
            return False, str(exc)

        douban = self._make_douban_client(settings)
        try:
            fetched = await douban.user_wish_list(uid, cookie=settings.douban_cookie, limit=50)
        except DoubanAuthError as exc:
            return False, f"豆瓣认证或抓取受限：{redact_text(str(exc))[:180]}"
        except Exception as exc:  # noqa: BLE001
            return False, f"豆瓣连接测试失败：{humanize_error_message(exc, max_length=180)}"

        channel_labels = {
            "rexxar_cookie": "Rexxar（带 Cookie）",
            "rexxar_public": "Rexxar（公开）",
            "web_html": "网页端",
            "rss": "公开 RSS（仅最近动态）",
        }
        channel_text = channel_labels.get(fetched.channel, fetched.channel)
        count_text = f"{fetched.total} 部" if fetched.total is not None else f"{len(fetched.items)} 部"
        parts = [f"豆瓣想看连通正常（{channel_text}，检测到 {count_text} 想看）"]

        emby = self._make_emby_client(settings)
        if emby.enabled:
            try:
                user = await emby.resolve_target_user(settings.douban_wish_emby_user_id)
            except Exception as exc:  # noqa: BLE001
                return False, f"{parts[0]}；但 Emby 用户检查失败：{humanize_error_message(exc, max_length=120)}"
            if (
                settings.douban_wish_emby_user_id
                and settings.douban_wish_emby_user_id != "__all__"
                and user is None
            ):
                return False, f"豆瓣连通正常，但指定的 Emby 用户不存在：{settings.douban_wish_emby_user_id}"
            if user:
                parts.append(f"Emby 目标用户：{user['name']}")
            else:
                parts.append("Emby 未读取到可用用户")
        else:
            parts.append("Emby 尚未配置")

        if fetched.warnings:
            parts.append(fetched.warnings[0])
        return True, "；".join(parts)

    async def _async_douban_wish_test(
        self,
        client: FeishuAppClient,
        *,
        card_message_id: str | None,
        chat_id: str,
        operator_open_id: str,
    ) -> None:
        try:
            ok, msg = await self._test_douban_wish_connection()
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, f"连接测试异常：{humanize_error_message(exc, max_length=160)}"
        card = await self._load_douban_wish_card(
            feedback_message=msg,
            feedback_tone="success" if ok else "error",
        )
        await self._update_or_send(
            client,
            card=card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=operator_open_id,
        )

    async def _retry_douban_wish_match(self, wish_id: str) -> tuple[bool, str]:
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            wish = await db.get(DoubanWishItem, wish_id)
            if wish is None:
                return False, "该豆瓣想看条目已不存在"
            tmdb = TMDBClient(settings)
            if not tmdb.configured:
                return False, "请先在系统设置中配置 TMDB 凭据"
            douban = self._make_douban_client(settings)
            matched, inferred_type, err = await _resolve_wish_to_tmdb(
                tmdb,
                douban,
                wish,
                cookie=settings.douban_cookie,
            )
            title = wish.title
            async with catalog_transaction(db):
                if inferred_type in {"movie", "tv"} and wish.douban_type == "unknown":
                    wish.douban_type = inferred_type
                if not matched:
                    wish.match_status = "unmatched"
                    wish.match_error = err or "未找到匹配的 TMDB 条目"
                    wish.next_match_at = None
                    await db.flush()
                    return False, f"《{title}》仍未匹配到 TMDB：{wish.match_error}"

                _, playable_by_tmdb = await _load_playable_media_maps(db)
                preferred_type = await _preferred_media_type(
                    db,
                    tmdb_kind=str(matched["media_type"]),
                    tmdb_id=str(matched["tmdb_id"]),
                    playable_by_tmdb=playable_by_tmdb,
                )
                details: dict[str, Any] = {"title": wish.title, "name": wish.title}
                if wish.year:
                    details["release_date"] = f"{wish.year}-01-01"
                    details["first_air_date"] = f"{wish.year}-01-01"
                try:
                    fetched_details = await tmdb.details(
                        tmdb_media_type(preferred_type), str(matched["tmdb_id"])
                    )
                    if isinstance(fetched_details, dict) and fetched_details:
                        details = fetched_details
                except httpx.HTTPError:
                    pass
                await bind_douban_wish_tmdb(
                    db,
                    settings,
                    wish,
                    tmdb_id=str(matched["tmdb_id"]),
                    media_type=preferred_type,
                    details=details,
                )
            await db.commit()
            return True, f"✅ 《{title}》已成功匹配 TMDB #{matched['tmdb_id']}"

    async def _async_retry_douban_wish_match(
        self,
        client: FeishuAppClient,
        *,
        wish_id: str,
        page: int,
        status_filter: str,
        card_message_id: str | None,
        chat_id: str,
        operator_open_id: str,
    ) -> None:
        try:
            ok, msg = await self._retry_douban_wish_match(wish_id)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, f"重试匹配失败：{humanize_error_message(exc, max_length=160)}"
        card = await self._load_douban_wish_items_card(
            page=page,
            status_filter=status_filter,
            feedback_message=msg,
            feedback_tone="success" if ok else "warning",
        )
        await self._update_or_send(
            client,
            card=card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=operator_open_id,
        )

    async def _send_invite_copy_text(
        self,
        client: FeishuAppClient,
        *,
        chat_id: str,
        sender_open_id: str,
        code: str,
    ) -> None:
        target = chat_id or sender_open_id
        if not target or not code:
            return
        try:
            await client.send_text(target, f"加入 {code}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu standalone invite text send failed: %s", redact_text(str(exc)))

    async def _issue_member_invite_and_build_settings_card(
        self,
        *,
        cfg: dict[str, Any],
        operator_open_id: str,
    ) -> tuple[dict[str, Any], str]:
        async with get_session_factory()() as db:
            issued = await issue_feishu_member_invite_code(db)
            await record_audit_log(
                db,
                actor=f"feishu:{operator_open_id}" if operator_open_id else "feishu:admin",
                action="feishu.member_invite_code_issued",
                detail={"expires_at": issued["expires_at"]},
            )
            await db.commit()
        card = await self._load_settings_card(
            cfg=cfg,
            issued_invite_code=issued["code"],
            issued_invite_expires_at=issued["expires_at"],
        )
        return card, str(issued["code"])

    # -----------------------------------------------------------------------
    # Mutation helpers (incidents / watchlist / tasks / quark QR / bind / repair)
    # -----------------------------------------------------------------------

    async def _apply_incident_op(self, incident_id: str, *, op: str) -> str | None:
        async with get_session_factory()() as db:
            row = (
                await db.execute(
                    select(Incident).where(Incident.id == incident_id).with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            title_text = row.title
            if op == "resolve":
                row.status = "resolved"
                row.resolved_at = datetime.now(timezone.utc)
            else:
                if row.status != "resolved":
                    row.status = "acknowledged"
            if row.notification_status in {"pending", "retry"}:
                row.notification_status = "cancelled"
            await db.commit()
            return title_text

    async def _acknowledge_all_open_incidents(self) -> int:
        async with get_session_factory()() as db:
            rows = (
                await db.execute(
                    select(Incident).where(Incident.status == "open").with_for_update()
                )
            ).scalars().all()
            for row in rows:
                row.status = "acknowledged"
                if row.notification_status in {"pending", "retry"}:
                    row.notification_status = "cancelled"
            await db.commit()
            return len(rows)

    async def _resolve_all_open_incidents(self) -> int:
        async with get_session_factory()() as db:
            rows = (
                await db.execute(
                    select(Incident).where(Incident.status == "open").with_for_update()
                )
            ).scalars().all()
            now = datetime.now(timezone.utc)
            for row in rows:
                row.status = "resolved"
                row.resolved_at = now
                if row.notification_status in {"pending", "retry"}:
                    row.notification_status = "cancelled"
            await db.commit()
            return len(rows)

    async def _apply_watchlist_op(self, entry_id: str, *, op: str) -> tuple[bool, str]:
        async with get_session_factory()() as db:
            async with catalog_transaction(db):
                pair = (
                    await db.execute(
                        select(WatchlistEntry, CatalogTarget)
                        .join(CatalogTarget, WatchlistEntry.target_id == CatalogTarget.id)
                        .where(WatchlistEntry.id == entry_id)
                    )
                ).one_or_none()
                if pair is None:
                    return False, "该想看条目已不存在"
                entry, target = pair
                if op == "pause":
                    entry.paused = True
                    return True, f"已暂停《{target.title}》自动搜索"
                if op == "resume":
                    entry.paused = False
                    if target.status != CatalogTargetStatus.matched:
                        await resolve_incident(db, f"catalog_failure:{target.id}", reset_fingerprint=True)
                        target.status = CatalogTargetStatus.pending
                        target.next_search_at = datetime.now(timezone.utc)
                    return True, f"已恢复《{target.title}》持续搜索"
                if op == "search_now":
                    try:
                        await request_watchlist_search(db, entry, target)
                    except ValueError as exc:
                        return False, str(exc)
                    return True, f"已立即触发《{target.title}》后台补库搜索"
                if op == "remove":
                    title = target.title
                    await unsubscribe_watchlist(db, entry, target)
                    return True, f"已将《{title}》移出想看清单"
        return False, "不支持的操作"

    async def _add_to_watchlist_bg(
        self,
        client: FeishuAppClient,
        *,
        tmdb_id: str,
        media_type_raw: str,
        title: str,
        chat_id: str,
        sender_open_id: str,
    ) -> None:
        try:
            mt = MediaType(media_type_raw)
            async with get_session_factory()() as db:
                settings = await get_effective_settings(db)
                tmdb = TMDBClient(settings)
                details: dict[str, Any] = {"id": tmdb_id, "title": title or tmdb_id, "name": title or tmdb_id}
                if tmdb.configured:
                    try:
                        fetched = await tmdb.details(tmdb_media_type(mt), tmdb_id)
                        if isinstance(fetched, dict) and str(fetched.get("id") or "") == tmdb_id:
                            details = fetched
                    except Exception:  # noqa: BLE001
                        pass
                async with catalog_transaction(db):
                    _, target = await subscribe_watchlist(db, tmdb_id=tmdb_id, media_type=mt, details=details)
                    saved_title = target.title
            card = build_card_v2(
                title=f"⭐ 已加入想看清单：《{saved_title}》",
                template="green",
                elements=[
                    v2_markdown(
                        f"**《{saved_title}》** 已加入想看与追更清单。\n"
                        "后台将持续定时全网检索可用夸克资源，找到入库后会通知你。"
                    ),
                    v2_hr(),
                    *v2_button_row(
                        [
                            v2_button("查看想看清单", {"action": "nav_panel", "panel": "watchlist", "page": 1}, type="primary"),
                            v2_button("打开控制台", {"action": "nav_panel", "panel": "home"}),
                        ],
                        max_per_row=2,
                    ),
                ],
            )
        except Exception as exc:  # noqa: BLE001
            card = build_card_v2(
                title="⚠️ 加入想看清单失败",
                template="orange",
                elements=[v2_markdown(f"原因：{humanize_error_message(exc, max_length=200)}")],
            )
        await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card)

    async def _trigger_scheduled_task(self, task_key: str, *, operator_open_id: str) -> tuple[bool, str]:
        async with get_session_factory()() as db:
            await ensure_task_states(db)
            row = (
                await db.execute(select(TaskState).where(TaskState.key == task_key).with_for_update())
            ).scalar_one_or_none()
            if row is None:
                return False, "任务不存在"
            label = TASK_DEFINITIONS[task_key].label
            if row.status == "running" or row.run_requested:
                return False, f"「{label}」已在运行或排队中"
            row.run_requested = True
            row.cancel_requested = False
            await record_audit_log(
                db,
                actor=f"feishu:{operator_open_id}",
                action="tasks.feishu_manual_run",
                detail={"task_key": task_key},
            )
            await db.commit()
            return True, f"已将「{label}」排入执行队列"

    async def _bind_target(
        self,
        client: FeishuAppClient,
        *,
        chat_id: str,
        chat_type: str,
        sender_open_id: str,
        message_id: str | None,
    ) -> None:
        target_id = chat_id if chat_type == "group" and chat_id else (sender_open_id or chat_id)
        if not target_id:
            return
        async with get_session_factory()() as db:
            await bind_feishu_receive_target(db, target_id, operator_open_id=sender_open_id or None)
            await db.commit()
        target_desc = f"当前群聊 (`{target_id}`)" if target_id.startswith("oc_") else f"当前私聊 (`{target_id}`)"
        card = build_card_v2(
            title="✅ 推送目标绑定成功",
            template="green",
            elements=[
                v2_markdown(
                    f"已将 **{target_desc}** 设为 StreamWeave 主动通知接收目标。\n\n"
                    "后续发生以下事件时，将自动推送图文交互卡片到这里：\n"
                    "• 播放失败（带具体错误原因、一键重修/换源/已处理按钮）\n"
                    "• 自动替换修复结果与 Emby 观影动态\n"
                    "• 夸克凭据过期与系统任务异常提醒"
                ),
                v2_hr(),
                *v2_button_row(
                    [v2_button("打开控制台", {"action": "nav_panel", "panel": "home"}, type="primary_filled")],
                    max_per_row=1,
                ),
            ],
        )
        await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card, reply_to_message_id=message_id)

    async def _reset_repair_job_sync(self, media_file_id: str) -> str | None:
        async with get_session_factory()() as db:
            mf = await db.get(MediaFile, media_file_id)
            if mf is None:
                return None
            label, _, _, _ = await _describe_media_entry(db, mf)
            now = datetime.now(timezone.utc)
            job = await db.scalar(select(PlaybackRepairJob).where(PlaybackRepairJob.media_file_id == media_file_id))
            if job is not None:
                job.status = "queued"
                job.phase = "current"
                job.attempts = 0
                job.search_job_id = None
                job.next_retry_at = now
                job.run_owner = None
                job.updated_at = now
                await db.commit()
            else:
                await db.commit()
                await enqueue_playback_repair(media_file_id, "飞书机器人手动触发重新修复")
            return label

    async def _retry_repair_file(
        self,
        client: FeishuAppClient,
        *,
        media_file_id: str,
        chat_id: str,
        sender_open_id: str,
        card_message_id: str | None = None,
    ) -> None:
        async with get_session_factory()() as db:
            mf = await db.get(MediaFile, media_file_id)
            if mf is None:
                await self._send_reply(
                    client,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    card=build_card_v2(
                        title="⚠️ 找不到该媒体文件",
                        template="orange",
                        elements=[v2_markdown("对应的播放文件可能已被删除或替换。")],
                    ),
                )
                return
            label, _, title, _ = await _describe_media_entry(db, mf)
            now = datetime.now(timezone.utc)
            job = await db.scalar(select(PlaybackRepairJob).where(PlaybackRepairJob.media_file_id == media_file_id))
            if job is not None:
                job.status = "queued"
                job.phase = "current"
                job.attempts = 0
                job.search_job_id = None
                job.next_retry_at = now
                job.run_owner = None
                job.updated_at = now
                await db.commit()
            else:
                await db.commit()
                await enqueue_playback_repair(media_file_id, "飞书机器人手动触发重新修复")

        card = build_card_v2(
            title=f"🔄 已重新触发修复：{label}",
            template="blue",
            elements=[
                v2_markdown(
                    f"已重置 **{label}** 的自动修复任务并立即排入高优队列。\n"
                    "后台找到有效新源并校验可播后，将第一时间在这里推送修复结果。"
                ),
                v2_hr(),
                *v2_button_row(
                    [
                        v2_button("查看修复队列", {"action": "nav_panel", "panel": "repairs", "page": 1}),
                        v2_button("打开控制台", {"action": "nav_panel", "panel": "home"}),
                    ],
                    max_per_row=2,
                ),
            ],
            note=f"如果想手动挑版本，也可以直接回复：搜 {title}" if title else None,
        )
        await self._update_or_send(
            client,
            card=card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
        )

    async def _trigger_repair_by_title(
        self,
        client: FeishuAppClient,
        *,
        title_query: str,
        chat_id: str,
        sender_open_id: str,
        message_id: str | None,
    ) -> None:
        async with get_session_factory()() as db:
            items = (
                await db.execute(
                    select(MediaItem)
                    .where(
                        MediaItem.status == ItemStatus.active,
                        or_(
                            MediaItem.title.ilike(f"%{title_query}%"),
                            MediaItem.original_title.ilike(f"%{title_query}%"),
                        ),
                    )
                    .order_by(desc(MediaItem.updated_at))
                    .limit(5)
                )
            ).scalars().all()
            if not items:
                await self._send_reply(
                    client,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    reply_to_message_id=message_id,
                    card=build_card_v2(
                        title=f"未在媒体库找到《{title_query}》",
                        template="orange",
                        elements=[
                            v2_markdown(
                                f"当前媒体库中没有匹配「{title_query}」的作品。\n你可以点击下方按钮直接全网搜索入库。"
                            ),
                            v2_hr(),
                            *v2_button_row(
                                [
                                    v2_button(
                                        f"全网搜《{title_query[:12]}》",
                                        {"action": "search_title", "title": title_query},
                                        type="primary_filled",
                                    ),
                                    v2_button("打开控制台", {"action": "nav_panel", "panel": "home"}),
                                ],
                                max_per_row=2,
                            ),
                        ],
                    ),
                )
                return

            item = items[0]
            existing_job = await db.scalar(
                select(PlaybackRepairJob)
                .join(MediaFile, MediaFile.id == PlaybackRepairJob.media_file_id)
                .where(MediaFile.media_item_id == item.id)
                .order_by(desc(PlaybackRepairJob.updated_at))
                .limit(1)
            )
            if existing_job is not None:
                target_file_id = existing_job.media_file_id
            else:
                first_file = await db.scalar(
                    select(MediaFile)
                    .where(MediaFile.media_item_id == item.id, MediaFile.status == ItemStatus.active)
                    .order_by(MediaFile.created_at.asc())
                    .limit(1)
                )
                target_file_id = first_file.id if first_file else None

        if not target_file_id:
            await self._send_reply(
                client,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
                reply_to_message_id=message_id,
                card=build_card_v2(
                    title=f"《{item.title}》暂无活跃播放文件",
                    template="orange",
                    elements=[
                        v2_markdown(f"请直接搜索《{item.title}》的可用夸克源入库。"),
                        v2_hr(),
                        *v2_button_row(
                            [
                                v2_button(
                                    f"🔍 搜《{item.title[:12]}》",
                                    {"action": "search_title", "title": item.title, "media_item_id": item.id},
                                    type="primary",
                                )
                            ],
                            max_per_row=1,
                        ),
                    ],
                ),
            )
            return

        await self._retry_repair_file(
            client,
            media_file_id=target_file_id,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
        )

    # -----------------------------------------------------------------------
    # Directed search flow (with poster, filter dropdown, pagination & native confirm)
    # -----------------------------------------------------------------------

    async def _build_already_in_library_card(
        self,
        client: FeishuAppClient,
        *,
        item: MediaItem,
        poster_path_fallback: str | None = None,
        is_admin: bool = False,
        timeout: float = 1.5,
    ) -> dict[str, Any]:
        poster_img_key: str | None = None
        poster_path = item.poster_path or poster_path_fallback
        if poster_path or item.id:
            try:
                async with get_session_factory()() as db:
                    settings = await get_effective_settings(db)
                    poster_img_key = await resolve_and_upload_poster_key(
                        client,
                        db=db,
                        settings=settings,
                        media_item=item,
                        poster_path=poster_path,
                        timeout=timeout,
                        image_transport=self._transport,
                    )
            except Exception:  # noqa: BLE001
                poster_img_key = None
        return render_already_in_library_card(
            title=item.title,
            year=item.year,
            media_type_value=item.media_type.value if item.media_type else None,
            poster_img_key=poster_img_key,
            is_admin=is_admin,
        )

    async def _check_member_existing_item_card(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
    ) -> dict[str, Any] | None:
        """If job targets an existing active library item (or upgrade mode), return a blocking card."""
        async with get_session_factory()() as db:
            job = await db.get(DirectedSearchJob, job_id)
            if job is None:
                return None
            existing = await _find_active_library_item(
                db,
                media_item_id=job.media_item_id,
                tmdb_id=job.tmdb_id,
                media_type=job.media_type,
            )
            is_upgrade = job.mode == "upgrade"
            job_title = job.title
            job_year = job.year
            job_mt = job.media_type.value if job.media_type else None
        if existing is not None:
            return await self._build_already_in_library_card(
                client,
                item=existing,
                is_admin=False,
                timeout=1.4,
            )
        if is_upgrade:
            return render_already_in_library_card(
                title=job_title,
                year=job_year,
                media_type_value=job_mt,
                poster_img_key=None,
                is_admin=False,
            )
        return None

    async def _start_search(
        self,
        client: FeishuAppClient,
        *,
        title_query: str,
        chat_id: str,
        sender_open_id: str,
        message_id: str | None,
        media_item_id: str | None = None,
        media_type_hint: str | None = None,
        is_admin: bool = True,
    ) -> None:
        progress_card = build_card_v2(
            title=f"🔍 正在搜索：《{title_query}》",
            template="blue",
            elements=[
                v2_markdown("正在匹配作品元数据并检索可用夸克片源，请稍候约 10–30 秒…"),
            ],
        )
        progress_msg_id = await self._send_reply(
            client,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            card=progress_card,
            reply_to_message_id=message_id,
        )

        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            item = await db.get(MediaItem, media_item_id) if (media_item_id and is_admin) else None
            mt = item.media_type if item else (MediaType(media_type_hint) if media_type_hint in {"movie", "tv", "anime"} else None)
            job = DirectedSearchJob(
                title=item.title if item else title_query[:512],
                media_type=mt,
                year=item.year if item else None,
                media_item_id=item.id if item else None,
                tmdb_id=item.tmdb_id if item else None,
                mode="upgrade" if item else "new",
                scope="item",
                status=DirectedSearchJobStatus.queued,
                phase="飞书机器人发起搜索",
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
            )
            db.add(job)
            await db.commit()
            job_id = job.id

        await self._execute_search_and_render(
            client,
            job_id=job_id,
            settings=settings,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            card_message_id=progress_msg_id,
            is_admin=is_admin,
        )

    async def _select_media_and_search(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        tmdb_id: str,
        media_type: str | None,
        chat_id: str,
        sender_open_id: str,
        card_message_id: str | None,
        is_admin: bool = True,
    ) -> None:
        existing_block_item: MediaItem | None = None
        selected_poster_path: str | None = None
        async with get_session_factory()() as db:
            settings = await get_effective_settings(db)
            job = (
                await db.execute(
                    select(DirectedSearchJob)
                    .where(DirectedSearchJob.id == job_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if job is None:
                return
            if job.status in {DirectedSearchJobStatus.running, DirectedSearchJobStatus.success}:
                if job.tmdb_id:
                    await self._send_reply(
                        client,
                        chat_id=chat_id,
                        sender_open_id=sender_open_id,
                        card=build_card_v2(
                            title="ℹ️ 该搜索任务已锁定作品",
                            template="blue",
                            elements=[
                                v2_markdown(
                                    f"当前任务已锁定为 **《{job.title}》**，请勿重复选择其他候选；如需搜索另一部作品请重新发送片名。"
                                )
                            ],
                        ),
                    )
                    return
            try:
                candidates = json.loads(job.metadata_candidates or "[]")
            except (TypeError, ValueError):
                candidates = []
            selected = next(
                (
                    row
                    for row in candidates
                    if str(row.get("id")) == tmdb_id
                    and (media_type is None or row.get("media_type") in {None, media_type})
                ),
                None,
            )
            if selected is None:
                return
            selected_poster_path = str(selected.get("poster_path") or "").strip() or None
            eff_mt = job.media_type
            if eff_mt is None and selected.get("media_type") in {"movie", "tv", "anime"}:
                eff_mt = MediaType(selected["media_type"])
            existing = await _find_active_library_item(
                db,
                media_item_id=job.media_item_id,
                tmdb_id=tmdb_id,
                media_type=eff_mt,
            )
            # Guard 1 (defense-in-depth): search-only members stop here if title already exists
            if not is_admin and existing is not None:
                existing_block_item = existing
            else:
                if job.media_type is None and eff_mt is not None:
                    job.media_type = eff_mt
                job.tmdb_id = tmdb_id
                sel_title = str(selected.get("title") or selected.get("name") or "").strip()
                if sel_title:
                    job.title = sel_title[:512]
                cand_year = _candidate_year(selected)
                if cand_year is not None:
                    job.year = cand_year
                if not job.media_item_id and existing is not None:
                    job.media_item_id = existing.id
                    job.mode = "upgrade"
                job.status = DirectedSearchJobStatus.queued
                job.phase = "正在检索夸克片源"
                job.error = None
                await db.commit()
                title_now = job.title

        if existing_block_item is not None:
            already_card = await self._build_already_in_library_card(
                client,
                item=existing_block_item,
                poster_path_fallback=selected_poster_path,
                is_admin=False,
                timeout=1.8,
            )
            await self._update_or_send(
                client,
                card=already_card,
                card_message_id=card_message_id,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
            )
            return

        if card_message_id:
            try:
                await client.update_card(
                    card_message_id,
                    build_card_v2(
                        title=f"🔍 正在检索《{title_now}》片源…",
                        template="blue",
                        elements=[v2_markdown("已锁定作品身份，正在全网搜索并校验夸克分享链接，请稍候…")],
                    ),
                )
            except Exception:  # noqa: BLE001
                card_message_id = None

        await self._execute_search_and_render(
            client,
            job_id=job_id,
            settings=settings,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            card_message_id=card_message_id,
            is_admin=is_admin,
        )

    async def _execute_search_and_render(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        settings,
        chat_id: str,
        sender_open_id: str,
        card_message_id: str | None,
        is_admin: bool = True,
    ) -> None:
        progress_task: asyncio.Task | None = None
        if card_message_id:
            progress_task = asyncio.create_task(
                self._search_progress_loop(client, job_id=job_id, card_message_id=card_message_id)
            )
        try:
            await self._execute_search_and_render_inner(
                client,
                job_id=job_id,
                settings=settings,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
                card_message_id=card_message_id,
                progress_task=progress_task,
                is_admin=is_admin,
            )
        finally:
            if progress_task is not None and not progress_task.done():
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)

    async def _search_progress_loop(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        card_message_id: str,
    ) -> None:
        started = asyncio.get_running_loop().time()
        last_text = ""
        await asyncio.sleep(4)
        while True:
            try:
                async with get_session_factory()() as db:
                    job = await db.get(DirectedSearchJob, job_id)
                    if job is None or job.status not in {
                        DirectedSearchJobStatus.queued,
                        DirectedSearchJobStatus.running,
                    }:
                        return
                    title = job.title or ""
                    phase = job.phase or "正在搜索"
                    done = int(job.completed or 0)
                    total = int(job.total or 0)
                elapsed = int(asyncio.get_running_loop().time() - started)
                progress = f"（已处理 {done}/{total} 个候选分享）" if total else ""
                text = (
                    f"**当前阶段**：{phase}{progress}\n"
                    f"**已用时**：约 {elapsed} 秒\n\n"
                    "多季合集或候选较多时需要逐个校验分享内容，通常 1–3 分钟完成，完成后这张卡片会自动变成结果。"
                )
                if text != last_text:
                    await client.update_card(
                        card_message_id,
                        build_card_v2(
                            title=f"🔍 正在检索《{title}》片源…",
                            template="blue",
                            elements=[v2_markdown(text)],
                        ),
                    )
                    last_text = text
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("feishu search progress update failed: %s", exc)
            await asyncio.sleep(8)

    async def _execute_search_and_render_inner(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        settings,
        chat_id: str,
        sender_open_id: str,
        card_message_id: str | None,
        progress_task: asyncio.Task | None,
        is_admin: bool = True,
    ) -> None:
        async def _stop_progress() -> None:
            if progress_task is not None and not progress_task.done():
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)

        try:
            async with asyncio.timeout(200):
                await run_directed_search_job(job_id, settings)
        except TimeoutError:
            await _stop_progress()
            card = build_card_v2(
                title="⏳ 搜索超时",
                template="orange",
                elements=[v2_markdown("搜索候选夸克源超过 180 秒，可能受上游风控限流影响，请稍后再试。")],
            )
            await self._update_or_send(client, card=card, card_message_id=card_message_id, chat_id=chat_id, sender_open_id=sender_open_id)
            return
        except Exception as exc:  # noqa: BLE001
            await _stop_progress()
            card = build_card_v2(
                title="❌ 搜索执行异常",
                template="red",
                elements=[v2_markdown(f"错误原因：{humanize_error_message(exc, max_length=280)}")],
            )
            await self._update_or_send(client, card=card, card_message_id=card_message_id, chat_id=chat_id, sender_open_id=sender_open_id)
            return

        wait_deadline = asyncio.get_running_loop().time() + 180
        job = None
        candidates: list[dict[str, Any]] = []
        while True:
            async with get_session_factory()() as db:
                job = await db.get(DirectedSearchJob, job_id)
                if job is None:
                    return
                if job.status not in {DirectedSearchJobStatus.queued, DirectedSearchJobStatus.running}:
                    try:
                        candidates = json.loads(job.metadata_candidates or "[]")
                    except (TypeError, ValueError):
                        candidates = []
                    break
            if asyncio.get_running_loop().time() >= wait_deadline:
                await _stop_progress()
                card = build_card_v2(
                    title="⏳ 搜索超时",
                    template="orange",
                    elements=[v2_markdown("后台搜索候选夸克源超过 180 秒，请稍后再试或到网页端查看进度。")],
                )
                await self._update_or_send(client, card=card, card_message_id=card_message_id, chat_id=chat_id, sender_open_id=sender_open_id)
                return
            await asyncio.sleep(1.5)

        await _stop_progress()

        # Case 1: Multiple metadata matches — ask user to pick one (6 posters per page)
        if not job.tmdb_id and candidates:
            card = await self._render_media_candidates_by_job(
                client,
                job_id=job.id,
                page=1,
                poster_timeout=3.5,
                is_admin=is_admin,
            )
            if card is not None:
                await self._update_or_send(
                    client,
                    card=card,
                    card_message_id=card_message_id,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                )
            return

        # Case 2: Search finished with or without results
        card = await self._render_search_results_by_job(
            client,
            job_id=job_id,
            page=1,
            filter_mode="all",
            is_admin=is_admin,
        )
        if card is not None:
            await self._update_or_send(client, card=card, card_message_id=card_message_id, chat_id=chat_id, sender_open_id=sender_open_id)

    async def _async_refresh_media_candidates(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        page: int,
        card_message_id: str | None,
        chat_id: str,
        sender_open_id: str,
        is_admin: bool = True,
    ) -> None:
        card = await self._render_media_candidates_by_job(
            client,
            job_id=job_id,
            page=page,
            poster_timeout=3.0,
            is_admin=is_admin,
        )
        if card is not None:
            await self._update_or_send(
                client,
                card=card,
                card_message_id=card_message_id,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
            )

    async def _render_media_candidates_by_job(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        page: int = 1,
        poster_timeout: float = 2.5,
        is_admin: bool = True,
    ) -> dict[str, Any] | None:
        async with get_session_factory()() as db:
            job = await db.get(DirectedSearchJob, job_id)
            if job is None:
                return None
            query_title = job.title
            raw_metadata = job.metadata_candidates or "[]"

            try:
                parsed = json.loads(raw_metadata)
            except (TypeError, ValueError):
                parsed = []
            all_candidates = [c for c in parsed if isinstance(c, dict)][:_MEDIA_CANDIDATES_MAX]
            if not all_candidates:
                return None

            total_count = len(all_candidates)
            total_pages = max(1, math.ceil(total_count / _MEDIA_CANDIDATES_PAGE_SIZE))
            eff_page = max(1, min(page, total_pages))
            start = (eff_page - 1) * _MEDIA_CANDIDATES_PAGE_SIZE
            page_slice = all_candidates[start : start + _MEDIA_CANDIDATES_PAGE_SIZE]

            page_tmdb_ids = [str(c.get("id") or "").strip() for c in page_slice if str(c.get("id") or "").strip()]
            active_lib_keys: set[tuple[str, bool]] = set()
            if page_tmdb_ids:
                lib_rows = (
                    await db.execute(
                        select(MediaItem.tmdb_id, MediaItem.media_type).where(
                            MediaItem.tmdb_id.in_(page_tmdb_ids),
                            MediaItem.status == ItemStatus.active,
                        )
                    )
                ).all()
                active_lib_keys = {
                    (str(tid), mtype == MediaType.movie)
                    for tid, mtype in lib_rows
                    if tid
                }

        page_candidates: list[dict[str, Any]] = []
        for offset, cand in enumerate(page_slice):
            row = dict(cand)
            row["_rank"] = start + offset + 1
            row["_parsed_year"] = _candidate_year(cand)
            cid = str(cand.get("id") or "").strip()
            ctype = str(cand.get("media_type") or "").strip()
            row["_in_library"] = (
                bool(cid)
                and (
                    (cid, ctype == "movie") in active_lib_keys
                    if ctype
                    else any(k[0] == cid for k in active_lib_keys)
                )
            )
            page_candidates.append(row)

        async def _upload_one(cand: dict[str, Any]) -> str | None:
            p_path = str(cand.get("poster_path") or "").strip()
            if not p_path:
                return None
            return await resolve_and_upload_poster_key(
                client,
                poster_path=p_path,
                timeout=poster_timeout,
                image_transport=self._transport,
            )

        poster_keys = await asyncio.gather(
            *(_upload_one(c) for c in page_candidates),
            return_exceptions=True,
        )
        for cand, img_key in zip(page_candidates, poster_keys):
            cand["_poster_img_key"] = img_key if isinstance(img_key, str) and img_key else None

        return render_media_candidates_card(
            job_id=job_id,
            query_title=query_title,
            candidates=page_candidates,
            page=eff_page,
            total_pages=total_pages,
            total_count=total_count,
            is_admin=is_admin,
        )

    async def _render_search_results_by_job(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        page: int = 1,
        filter_mode: str = "all",
        is_admin: bool = True,
    ) -> dict[str, Any] | None:
        async with get_session_factory()() as db:
            job = await db.get(DirectedSearchJob, job_id)
            if job is None:
                return None
            results = list(
                (
                    await db.execute(select(DirectedSearchResult).where(DirectedSearchResult.job_id == job_id))
                ).scalars().all()
            )
            active_existing = await _find_active_library_item(
                db,
                media_item_id=job.media_item_id,
                tmdb_id=job.tmdb_id,
                media_type=job.media_type,
            )
            media_item = active_existing or (await db.get(MediaItem, job.media_item_id) if job.media_item_id else None)
            if media_item is None and job.tmdb_id:
                media_item = (
                    await db.execute(select(MediaItem).where(MediaItem.tmdb_id == job.tmdb_id).limit(1))
                ).scalar_one_or_none()
            poster_path = media_item.poster_path if media_item else None
            if not poster_path:
                try:
                    cands = json.loads(job.metadata_candidates or "[]")
                    matched = next(
                        (c for c in cands if str(c.get("id") or "") == str(job.tmdb_id or "")),
                        cands[0] if cands else None,
                    )
                    if isinstance(matched, dict):
                        poster_path = str(matched.get("poster_path") or "").strip() or None
                except (TypeError, ValueError):
                    poster_path = None
            settings = await get_effective_settings(db)
            poster_img_key: str | None = None
            if media_item is not None or poster_path:
                poster_img_key = await resolve_and_upload_poster_key(
                    client,
                    db=db,
                    settings=settings,
                    media_item=media_item,
                    poster_path=poster_path,
                    timeout=2.0,
                    image_transport=self._transport,
                )

        # Guard 2: search-only members see a friendly "already in library" card instead of upgrade options
        if not is_admin and (active_existing is not None or job.mode == "upgrade"):
            return render_already_in_library_card(
                title=active_existing.title if active_existing is not None else job.title,
                year=active_existing.year if active_existing is not None else job.year,
                media_type_value=(
                    active_existing.media_type.value
                    if active_existing is not None and active_existing.media_type
                    else (job.media_type.value if job.media_type else None)
                ),
                poster_img_key=poster_img_key,
                is_admin=False,
            )

        usable = [r for r in results if r.status != DirectedSearchResultStatus.invalid]
        usable.sort(
            key=lambda r: (
                r.coverage_status == "complete",
                float(_extract_result_cov(r).get("coverage_percent") or 0),
                int(_extract_result_cov(r).get("found_total") or 0),
                r.status == DirectedSearchResultStatus.verified,
                video_quality_rank({"filename": r.filename, "relative_path": r.relative_path, "size": r.file_size}),
                r.semantic_score,
            ),
            reverse=True,
        )

        media_type_val = job.media_type.value if job.media_type else None
        if not usable:
            reason = humanize_error_message(job.error or job.phase, fallback="暂未检索到通过校验的夸克资源", max_length=280)
            return render_search_empty_card(
                title=job.title,
                year=job.year,
                reason=reason,
                tmdb_id=job.tmdb_id,
                media_type_value=media_type_val,
                poster_img_key=poster_img_key,
                is_admin=is_admin,
            )

        is_series_job = job.media_type in {MediaType.tv, MediaType.anime} and job.scope == "item"
        ranked_entries: list[dict[str, Any]] = []
        has_complete = False
        for idx, row in enumerate(usable, start=1):
            specs = _extract_result_specs(row)
            cov = _extract_result_cov(row)
            res_tag = specs.get("resolution") or "未知分辨率"
            hdr_tag = specs.get("hdr") or ""
            found_total = int(cov.get("found_total") or 0)
            expected_total = int(cov.get("expected_total") or 0)
            missing_total = int(cov.get("missing_total") or 0)
            cov_pct = cov.get("coverage_percent")
            missing_ranges = cov.get("missing_ranges") or []
            cov_text = ""
            if found_total and expected_total:
                pct_str = f" ({cov_pct}%)" if cov_pct is not None else ""
                cov_text = f" · 集数 {found_total}/{expected_total}{pct_str}"
            elif found_total:
                cov_text = f" · 共 {found_total} 集"

            is_complete = (
                row.coverage_status == "complete"
                and row.status in {DirectedSearchResultStatus.verified, DirectedSearchResultStatus.applied}
            )
            if is_complete:
                has_complete = True
            can_partial_apply = is_series_job and not is_complete and found_total > 0
            miss_preview = "、".join(str(x) for x in missing_ranges[:3])
            if len(missing_ranges) > 3:
                miss_preview += " 等"
            if is_complete:
                badge = "✅ 完整可入库"
            elif can_partial_apply and missing_total:
                badge = (
                    f"⚠️ 缺 {missing_total} 集（{miss_preview}）· 支持确认先入库"
                    if miss_preview
                    else f"⚠️ 缺 {missing_total} 集 · 支持确认先入库"
                )
            elif can_partial_apply:
                badge = "⚠️ 剧集不完整 · 支持确认先入库"
            else:
                badge = "⚠️ 未通过完整性校验"

            ep_hint = f"{found_total}/{expected_total}集" if expected_total else f"{found_total}集"
            miss_detail = f"（缺 {miss_preview}）" if miss_preview else (f"（缺 {missing_total} 集）" if missing_total else "")

            ranked_entries.append(
                {
                    "id": row.id,
                    "rank": idx,
                    "res_tag": res_tag,
                    "qual": " ".join(p for p in (res_tag, hdr_tag) if p),
                    "filename": row.filename or "",
                    "source_title": row.candidate_title or row.filename or "",
                    "size_text": fmt_size(row.file_size),
                    "cov_text": cov_text,
                    "badge": badge,
                    "is_complete": is_complete,
                    "can_partial_apply": can_partial_apply,
                    "ep_hint": ep_hint,
                    "miss_detail": miss_detail,
                    "is_4k": _is_4k_result(row, specs),
                }
            )

        eff_filter = filter_mode if filter_mode in {"all", "complete", "4k"} else "all"
        if eff_filter == "complete":
            filtered = [e for e in ranked_entries if e["is_complete"]]
        elif eff_filter == "4k":
            filtered = [e for e in ranked_entries if e["is_4k"]]
        else:
            filtered = ranked_entries

        total_pages = max(1, math.ceil(len(filtered) / _SEARCH_RESULTS_PAGE_SIZE))
        eff_page = max(1, min(page, total_pages))
        start = (eff_page - 1) * _SEARCH_RESULTS_PAGE_SIZE
        page_items = filtered[start : start + _SEARCH_RESULTS_PAGE_SIZE]
        mode_label = "替换/升级现有源" if job.mode == "upgrade" or job.media_item_id else "新片入库"

        return render_search_results_card(
            job_id=job.id,
            title=job.title,
            year=job.year,
            mode_label=mode_label,
            media_type_value=media_type_val,
            tmdb_id=job.tmdb_id,
            poster_img_key=poster_img_key,
            page_items=page_items,
            total_all=len(ranked_entries),
            total_filtered=len(filtered),
            page=eff_page,
            total_pages=total_pages,
            filter_mode=eff_filter,
            has_complete=has_complete,
            is_admin=is_admin,
        )

    async def _prompt_partial_apply_confirm(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        result_id: str,
        chat_id: str,
        sender_open_id: str,
    ) -> None:
        async with get_session_factory()() as db:
            job = await db.get(DirectedSearchJob, job_id)
            row = await db.get(DirectedSearchResult, result_id)
        if job is None or row is None or row.job_id != job_id:
            await self._send_reply(
                client,
                chat_id=chat_id,
                sender_open_id=sender_open_id,
                card=build_card_v2(
                    title="⚠️ 搜索结果已过期",
                    template="orange",
                    elements=[v2_markdown("该候选已不存在或过期，请重新发送片名搜索。")],
                ),
            )
            return
        cov = _extract_result_cov(row)
        found_total = int(cov.get("found_total") or 0)
        expected_total = int(cov.get("expected_total") or 0)
        missing_total = int(cov.get("missing_total") or 0)
        pct = cov.get("coverage_percent")
        missing_ranges = cov.get("missing_ranges") or []
        miss_text = "、".join(str(x) for x in missing_ranges[:8])
        if len(missing_ranges) > 8:
            miss_text += f" 等共 {missing_total} 集"
        year_part = f" ({job.year})" if job.year else ""
        title_label = f"《{job.title}》{year_part}"
        detail_lines = [
            f"**作品**：{title_label}",
            f"**来源**：{(row.candidate_title or row.filename)[:80]}",
            f"**当前集数覆盖**：**{found_total}/{expected_total} 集**" + (f"（{pct}%）" if pct is not None else ""),
        ]
        if missing_total:
            detail_lines.append(f"**当前缺失**：{miss_text or f'共缺 {missing_total} 集'}")
        detail_lines.append(
            "\n确认后将立即把已有的 **"
            f"{found_total}** 集生成 STRM 并通知 Emby 刷新供你观看；同时自动登记待补齐追踪，后续后台继续留意补齐缺失集与新更集。"
        )
        card = build_card_v2(
            title=f"⚠️ 确认缺集先入库：{title_label}",
            template="orange",
            elements=[
                v2_markdown("\n".join(detail_lines)),
                v2_hr(),
                *v2_button_row(
                    [
                        v2_button(
                            "✅ 确认缺集先入库",
                            {
                                "action": "apply_result",
                                "job_id": job.id,
                                "result_id": row.id,
                                "allow_partial": True,
                            },
                            type="primary",
                        ),
                        v2_button("取消", {"action": "cancel_card"}),
                    ],
                    max_per_row=2,
                ),
            ],
            note="仅在明确确认后执行缺集入库",
        )
        await self._send_reply(client, chat_id=chat_id, sender_open_id=sender_open_id, card=card)

    async def _apply_search_result(
        self,
        client: FeishuAppClient,
        *,
        job_id: str,
        result_id: str,
        chat_id: str,
        sender_open_id: str,
        allow_partial: bool = False,
        card_message_id: str | None = None,
        is_admin: bool = True,
    ) -> None:
        title_label = "目标作品"
        footer_elements: list[dict[str, Any]] = (
            [
                v2_hr(),
                *v2_button_row(
                    [v2_button("🎛️ 返回主控制面板", {"action": "nav_panel", "panel": "home"}, type="primary")],
                    max_per_row=1,
                ),
            ]
            if is_admin
            else [
                v2_hr(),
                v2_markdown(
                    "<font color='grey'>💡 如需继续搜片，直接发送片名即可。</font>",
                    text_size="notation",
                ),
            ]
        )
        try:
            existing_app_id: str | None = None
            blocked_existing: MediaItem | None = None
            blocked_upgrade_meta: tuple[str, int | None, str | None] | None = None
            async with get_session_factory()() as db:
                settings = await get_effective_settings(db)
                job = (
                    await db.execute(
                        select(DirectedSearchJob)
                        .where(DirectedSearchJob.id == job_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if job is None:
                    raise ValueError("搜索任务不存在或已过期，请重新搜索")
                title_label = f"《{job.title}》" + (f" ({job.year})" if job.year else "")
                # Guard 3 (atomic under row lock): search-only members cannot overwrite/upgrade an existing item
                if not is_admin:
                    existing = await _find_active_library_item(
                        db,
                        media_item_id=job.media_item_id,
                        tmdb_id=job.tmdb_id,
                        media_type=job.media_type,
                    )
                    if existing is not None:
                        blocked_existing = existing
                    elif job.mode == "upgrade":
                        blocked_upgrade_meta = (
                            job.title,
                            job.year,
                            job.media_type.value if job.media_type else None,
                        )
                if blocked_existing is None and blocked_upgrade_meta is None:
                    active_app = (
                        await db.execute(
                            select(DirectedSearchApplication)
                            .where(
                                DirectedSearchApplication.job_id == job_id,
                                DirectedSearchApplication.active_key.is_not(None),
                                DirectedSearchApplication.status.in_(["queued", "running"]),
                            )
                            .order_by(desc(DirectedSearchApplication.created_at))
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if active_app is not None:
                        existing_app_id = active_app.id
                        token = job.confirmation_token or ""
                    else:
                        if job.selected_result_id == result_id and job.confirmation_token:
                            token = job.confirmation_token
                        else:
                            token = secrets.token_urlsafe(18)
                            job.selected_result_id = result_id
                            job.selected_result_ids = json.dumps([result_id])
                            job.confirmation_token = token
                        await db.commit()

            if blocked_existing is not None:
                card = await self._build_already_in_library_card(
                    client,
                    item=blocked_existing,
                    is_admin=False,
                    timeout=1.5,
                )
                await self._update_or_send(
                    client,
                    card=card,
                    card_message_id=card_message_id,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                )
                return
            if blocked_upgrade_meta is not None:
                b_title, b_year, b_mt = blocked_upgrade_meta
                card = render_already_in_library_card(
                    title=b_title,
                    year=b_year,
                    media_type_value=b_mt,
                    poster_img_key=None,
                    is_admin=False,
                )
                await self._update_or_send(
                    client,
                    card=card,
                    card_message_id=card_message_id,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                )
                return

            if existing_app_id is not None:
                app_id = existing_app_id
            else:
                app_payload = await enqueue_application(
                    job_id, [result_id], token, settings, allow_partial=allow_partial
                )
                app_id = str(app_payload["id"])
                await run_application(app_id, settings)

            wait_app_deadline = asyncio.get_running_loop().time() + 30
            status = "unknown"
            err = None
            while True:
                async with get_session_factory()() as db:
                    app_row = await db.get(DirectedSearchApplication, app_id)
                    status = app_row.status if app_row else "unknown"
                    err = app_row.error if app_row else None
                if status not in {"queued", "running"} or asyncio.get_running_loop().time() >= wait_app_deadline:
                    break
                await asyncio.sleep(1.0)

            if status == "success":
                extra_tip = (
                    "\n\n已同步登记缺集追踪，后续后台定时补库会继续留意补齐剩余缺集与后续更新。"
                    if allow_partial
                    else ""
                )
                ok_action = "缺集先入库成功" if allow_partial else ("入库/替换成功" if is_admin else "新片入库成功")
                card = build_card_v2(
                    title=f"✅ {ok_action}：{title_label}",
                    template="green",
                    elements=[
                        v2_markdown(
                            f"**{title_label}** 已应用所选夸克资源、更新 STRM 目录并通知 Emby 刷新，现在可以直接前往播放器观看。{extra_tip}"
                        ),
                        *footer_elements,
                    ],
                )
            else:
                status_zh = translate_status_label(status)
                detail_zh = humanize_error_message(err, fallback="任务已入队等待后台继续完成", max_length=280)
                card = build_card_v2(
                    title=f"⚠️ 应用任务状态（{status_zh}）：{title_label}",
                    template="orange",
                    elements=[
                        v2_markdown(f"**详情**：{detail_zh}"),
                        *footer_elements,
                    ],
                )
        except Exception as exc:  # noqa: BLE001
            card = build_card_v2(
                title=f"❌ {'入库/替换失败' if is_admin else '入库失败'}：{title_label}",
                template="red",
                elements=[
                    v2_markdown(f"**失败原因**：{humanize_error_message(exc, max_length=280)}"),
                    *footer_elements,
                ],
            )
        await self._update_or_send(
            client,
            card=card,
            card_message_id=card_message_id,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
        )

    async def _update_or_send(
        self,
        client: FeishuAppClient,
        *,
        card: dict[str, Any],
        card_message_id: str | None,
        chat_id: str,
        sender_open_id: str,
        reply_to_message_id: str | None = None,
    ) -> str | None:
        if card_message_id:
            try:
                await client.update_card(card_message_id, card)
                return card_message_id
            except Exception:  # noqa: BLE001
                pass
        return await self._send_reply(
            client,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            card=card,
            reply_to_message_id=reply_to_message_id,
        )
