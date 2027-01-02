"""Actionable issue deduplication and opt-in, durable webhook delivery."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.error_messages import translate_notification_text
from internal.common.logging import redact_text, safe_dict
from internal.db.models import Incident, ItemStatus, MediaFile, MediaItem, SystemSetting, TaskState
from internal.security.auth import decrypt_secret, encrypt_secret

CONFIG_KEY = "incident_webhook_config"
FEISHU_BIND_CODE_KEY = "feishu_bind_code"
FEISHU_BIND_CODE_TTL_SECONDS = 300
FEISHU_MEMBER_INVITE_CODE_KEY = "feishu_member_invite_code"
FEISHU_MEMBER_INVITE_CODE_TTL_SECONDS = 1800
SUPPORTED_CHANNELS = {"webhook", "telegram", "feishu", "feishu_app", "wecom"}
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_FEISHU_API_BASE = "https://open.feishu.cn"
PLAYBACK_START_SERIES_MODES = {"series_once", "every_episode"}
DEFAULT_PLAYBACK_START_SERIES_MODE = "series_once"
PLAYBACK_START_SERIES_COOLDOWN_CHOICES = (0, 7200, 10800)
DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS = 0
# 首次失败后共 4 次自动重试（总计 5 次投递尝试），累计退避窗口 257 分钟（约 4.3 小时）
NOTIFICATION_RETRY_BACKOFF_MINUTES: tuple[int, ...] = (2, 15, 60, 180)


def _json(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _normalize_series_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    if mode in PLAYBACK_START_SERIES_MODES:
        return mode
    return DEFAULT_PLAYBACK_START_SERIES_MODE


def _normalize_series_cooldown(value: object) -> int:
    try:
        seconds = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS
    if seconds in PLAYBACK_START_SERIES_COOLDOWN_CHOICES:
        return seconds
    return DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS


def _normalize_config(raw: dict) -> dict:
    channel = str(raw.get("channel_type") or "webhook").strip().lower()
    if channel not in SUPPORTED_CHANNELS:
        channel = "webhook"
    return {
        "enabled": bool(raw.get("enabled")),
        "channel_type": channel,
        "webhook_url": str(raw.get("webhook_url") or "").strip(),
        "telegram_bot_token": str(raw.get("telegram_bot_token") or "").strip(),
        "telegram_chat_id": str(raw.get("telegram_chat_id") or "").strip(),
        "telegram_api_base": str(raw.get("telegram_api_base") or DEFAULT_TELEGRAM_API_BASE).strip().rstrip("/")
        or DEFAULT_TELEGRAM_API_BASE,
        "feishu_app_id": str(raw.get("feishu_app_id") or "").strip(),
        "feishu_app_secret": str(raw.get("feishu_app_secret") or "").strip(),
        "feishu_receive_id": str(raw.get("feishu_receive_id") or "").strip(),
        "feishu_api_base": str(raw.get("feishu_api_base") or DEFAULT_FEISHU_API_BASE).strip().rstrip("/")
        or DEFAULT_FEISHU_API_BASE,
        "feishu_allowed_open_ids": str(raw.get("feishu_allowed_open_ids") or "").strip(),
        "feishu_search_only_open_ids": str(raw.get("feishu_search_only_open_ids") or "").strip(),
        "notify_on_playback_error": bool(raw.get("notify_on_playback_error", True)),
        "notify_on_repair_result": bool(raw.get("notify_on_repair_result", True)),
        "notify_on_playback_start": bool(raw.get("notify_on_playback_start", False)),
        "playback_start_series_mode": _normalize_series_mode(raw.get("playback_start_series_mode")),
        "playback_start_series_cooldown_seconds": _normalize_series_cooldown(
            raw.get("playback_start_series_cooldown_seconds")
        ),
        "notify_on_system_error": bool(raw.get("notify_on_system_error", True)),
        "notify_on_ingest": bool(raw.get("notify_on_ingest", False)),
        "notify_on_catalog_failure": bool(raw.get("notify_on_catalog_failure", False)),
    }


def is_notification_kind_enabled(config: dict, kind: str | None) -> bool:
    """Return whether external notifications are enabled for the given event kind."""
    key = str(kind or "").strip().lower()
    if key == "test":
        return True
    if key == "playback_repair":
        return bool(config.get("notify_on_playback_error", True))
    if key == "playback_repair_result":
        return bool(config.get("notify_on_repair_result", True))
    if key == "playback_start":
        return bool(config.get("notify_on_playback_start", False))
    if key == "catalog_failure":
        return bool(config.get("notify_on_catalog_failure", False))
    if key in {"ingest_summary", "resource_found", "watchlist_found", "douban_wish_ready"}:
        return bool(config.get("notify_on_ingest", False))
    return bool(config.get("notify_on_system_error", True))


def is_notification_configured(config: dict) -> bool:
    channel = str(config.get("channel_type") or "webhook").lower()
    if channel == "telegram":
        return bool(config.get("telegram_bot_token") and config.get("telegram_chat_id"))
    if channel == "feishu_app":
        return bool(config.get("feishu_app_id") and config.get("feishu_app_secret"))
    return bool(config.get("webhook_url"))


def is_feishu_bot_configured(config: dict) -> bool:
    return (
        bool(config.get("enabled"))
        and str(config.get("channel_type") or "").lower() == "feishu_app"
        and bool(config.get("feishu_app_id") and config.get("feishu_app_secret"))
    )


async def notification_config(session: AsyncSession) -> dict:
    setting = await session.get(SystemSetting, CONFIG_KEY)
    if setting is None or not setting.value:
        return _normalize_config({})
    try:
        return _normalize_config(_json(decrypt_secret(setting.value)))
    except Exception:  # Invalid/rotated encryption must not break task monitoring.
        cfg = _normalize_config({})
        cfg["configuration_error"] = True
        return cfg


def validate_webhook_url(url: str) -> str:
    url = url.strip()
    parsed = urlsplit(url)
    if (len(url) > 2048 or parsed.scheme not in {"https", "http"}
            or not parsed.hostname or parsed.username or parsed.password or parsed.fragment):
        raise ValueError("Webhook 必须是完整的 HTTP(S) 地址，不能含用户名、密码或片段")
    # Private LAN endpoints are intentional for HomeLab. Redirects are disabled
    # at delivery time so a configured destination cannot silently redirect.
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("Webhook 端口无效") from exc
    return url


async def save_notification_config(
    session: AsyncSession,
    *,
    enabled: bool,
    webhook_url: str | None = None,
    channel_type: str | None = None,
    telegram_bot_token: str | None = None,
    telegram_chat_id: str | None = None,
    telegram_api_base: str | None = None,
    feishu_app_id: str | None = None,
    feishu_app_secret: str | None = None,
    feishu_receive_id: str | None = None,
    feishu_api_base: str | None = None,
    feishu_allowed_open_ids: str | None = None,
    feishu_search_only_open_ids: str | None = None,
    notify_on_playback_error: bool | None = None,
    notify_on_repair_result: bool | None = None,
    notify_on_playback_start: bool | None = None,
    playback_start_series_mode: str | None = None,
    playback_start_series_cooldown_seconds: int | None = None,
    notify_on_system_error: bool | None = None,
    notify_on_ingest: bool | None = None,
    notify_on_catalog_failure: bool | None = None,
) -> dict:
    existing = await notification_config(session)
    channel = (
        existing.get("channel_type", "webhook")
        if channel_type is None
        else channel_type.strip().lower()
    )
    if channel not in SUPPORTED_CHANNELS:
        raise ValueError("不支持的通知渠道类型")

    url = existing.get("webhook_url", "") if webhook_url is None else webhook_url.strip()
    if url:
        url = validate_webhook_url(url)

    bot_token = (
        existing.get("telegram_bot_token", "")
        if telegram_bot_token is None
        else telegram_bot_token.strip()
    )
    chat_id = (
        existing.get("telegram_chat_id", "")
        if telegram_chat_id is None
        else telegram_chat_id.strip()
    )
    tg_base = (
        existing.get("telegram_api_base", DEFAULT_TELEGRAM_API_BASE)
        if telegram_api_base is None
        else (telegram_api_base.strip() or DEFAULT_TELEGRAM_API_BASE)
    )
    tg_base = validate_webhook_url(tg_base).rstrip("/")

    fs_app_id = (
        existing.get("feishu_app_id", "")
        if feishu_app_id is None
        else feishu_app_id.strip()
    )
    fs_app_secret = (
        existing.get("feishu_app_secret", "")
        if feishu_app_secret is None
        else feishu_app_secret.strip()
    )
    fs_receive_id = (
        existing.get("feishu_receive_id", "")
        if feishu_receive_id is None
        else feishu_receive_id.strip()
    )
    fs_api_base = (
        existing.get("feishu_api_base", DEFAULT_FEISHU_API_BASE)
        if feishu_api_base is None
        else (feishu_api_base.strip() or DEFAULT_FEISHU_API_BASE)
    )
    fs_api_base = validate_webhook_url(fs_api_base).rstrip("/")
    fs_allowed = (
        existing.get("feishu_allowed_open_ids", "")
        if feishu_allowed_open_ids is None
        else ",".join(
            part.strip()
            for part in feishu_allowed_open_ids.replace("，", ",").split(",")
            if part.strip()
        )
    )
    fs_search_only = (
        existing.get("feishu_search_only_open_ids", "")
        if feishu_search_only_open_ids is None
        else ",".join(
            part.strip()
            for part in feishu_search_only_open_ids.replace("，", ",").split(",")
            if part.strip()
        )
    )

    playback_error_enabled = (
        bool(existing.get("notify_on_playback_error", True))
        if notify_on_playback_error is None
        else bool(notify_on_playback_error)
    )
    repair_result_enabled = (
        bool(existing.get("notify_on_repair_result", True))
        if notify_on_repair_result is None
        else bool(notify_on_repair_result)
    )
    playback_start_enabled = (
        bool(existing.get("notify_on_playback_start", False))
        if notify_on_playback_start is None
        else bool(notify_on_playback_start)
    )
    if playback_start_series_mode is None:
        series_mode = _normalize_series_mode(existing.get("playback_start_series_mode"))
    else:
        raw_mode = str(playback_start_series_mode).strip().lower()
        if raw_mode not in PLAYBACK_START_SERIES_MODES:
            raise ValueError("不支持的剧集连播通知模式")
        series_mode = raw_mode
    if playback_start_series_cooldown_seconds is None:
        series_cooldown_seconds = _normalize_series_cooldown(
            existing.get("playback_start_series_cooldown_seconds")
        )
    else:
        try:
            raw_cooldown = int(playback_start_series_cooldown_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("停播后重播冷却时长无效") from exc
        if raw_cooldown not in PLAYBACK_START_SERIES_COOLDOWN_CHOICES:
            raise ValueError("停播后重播冷却时长仅支持无冷却、2 小时或 3 小时")
        series_cooldown_seconds = raw_cooldown
    system_error_enabled = (
        bool(existing.get("notify_on_system_error", True))
        if notify_on_system_error is None
        else bool(notify_on_system_error)
    )
    ingest_enabled = (
        bool(existing.get("notify_on_ingest", False))
        if notify_on_ingest is None
        else bool(notify_on_ingest)
    )
    catalog_failure_enabled = (
        bool(existing.get("notify_on_catalog_failure", False))
        if notify_on_catalog_failure is None
        else bool(notify_on_catalog_failure)
    )

    if enabled:
        if channel == "telegram":
            if not bot_token or not chat_id:
                raise ValueError("启用 Telegram 通知前请填写 Bot Token 与 Chat ID")
        elif channel == "feishu_app":
            if not fs_app_id or not fs_app_secret:
                raise ValueError("启用飞书自建应用机器人前请填写 App ID 与 App Secret")
        elif not url:
            raise ValueError("启用通知前请填写 Webhook 地址")

    row = await session.get(SystemSetting, CONFIG_KEY)
    if row is None:
        row = SystemSetting(key=CONFIG_KEY)
        session.add(row)
    config = {
        "enabled": enabled,
        "channel_type": channel,
        "webhook_url": url,
        "telegram_bot_token": bot_token,
        "telegram_chat_id": chat_id,
        "telegram_api_base": tg_base,
        "feishu_app_id": fs_app_id,
        "feishu_app_secret": fs_app_secret,
        "feishu_receive_id": fs_receive_id,
        "feishu_api_base": fs_api_base,
        "feishu_allowed_open_ids": fs_allowed,
        "feishu_search_only_open_ids": fs_search_only,
        "notify_on_playback_error": playback_error_enabled,
        "notify_on_repair_result": repair_result_enabled,
        "notify_on_playback_start": playback_start_enabled,
        "playback_start_series_mode": series_mode,
        "playback_start_series_cooldown_seconds": series_cooldown_seconds,
        "notify_on_system_error": system_error_enabled,
        "notify_on_ingest": ingest_enabled,
        "notify_on_catalog_failure": catalog_failure_enabled,
    }
    row.value = encrypt_secret(json.dumps(config, ensure_ascii=False))
    row.is_secret = True
    await session.flush()
    return config


async def issue_feishu_bind_code(
    session: AsyncSession,
    *,
    ttl_seconds: int = FEISHU_BIND_CODE_TTL_SECONDS,
) -> dict:
    """Issue a short-lived one-time bind code for bootstrapping Feishu bot admin ownership."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(secrets.choice(alphabet) for _ in range(8))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(60, int(ttl_seconds)))
    payload = {
        "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "expires_at": expires_at.isoformat(),
    }
    row = await session.get(SystemSetting, FEISHU_BIND_CODE_KEY)
    if row is None:
        row = SystemSetting(key=FEISHU_BIND_CODE_KEY)
        session.add(row)
    row.value = encrypt_secret(json.dumps(payload, ensure_ascii=False))
    row.is_secret = True
    await session.flush()
    return {"code": code, "expires_at": expires_at.isoformat(), "ttl_seconds": max(60, int(ttl_seconds))}


async def feishu_bind_code_expires_at(session: AsyncSession) -> str | None:
    row = await session.get(SystemSetting, FEISHU_BIND_CODE_KEY)
    if row is None or not row.value:
        return None
    try:
        data = _json(decrypt_secret(row.value))
        raw_exp = str(data.get("expires_at") or "").strip()
        if not raw_exp:
            return None
        exp = datetime.fromisoformat(raw_exp)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return None
        return exp.isoformat()
    except Exception:  # noqa: BLE001
        return None


async def consume_feishu_bind_code(session: AsyncSession, code: str) -> bool:
    """Verify and atomically burn a one-time Feishu bind code."""
    candidate = str(code or "").strip().upper()
    if not candidate:
        return False
    row = (
        await session.execute(
            select(SystemSetting).where(SystemSetting.key == FEISHU_BIND_CODE_KEY).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or not row.value:
        return False
    try:
        data = _json(decrypt_secret(row.value))
        expected_hash = str(data.get("code_hash") or "")
        raw_exp = str(data.get("expires_at") or "")
        exp = datetime.fromisoformat(raw_exp)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        row.value = ""
        await session.flush()
        return False
    if exp <= datetime.now(timezone.utc):
        row.value = ""
        await session.flush()
        return False
    actual_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    if not expected_hash or not hmac.compare_digest(actual_hash, expected_hash):
        return False
    row.value = ""
    await session.flush()
    return True


async def issue_feishu_member_invite_code(
    session: AsyncSession,
    *,
    ttl_seconds: int = FEISHU_MEMBER_INVITE_CODE_TTL_SECONDS,
) -> dict:
    """Issue a short-lived one-time invite code for adding a search-only Feishu member.

    Strictly isolated from the admin bootstrap bind code (`FEISHU_BIND_CODE_KEY`):
    redeeming this code can ONLY grant search-only permission and can NEVER grant
    admin access or alter the notification push target.
    """
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(secrets.choice(alphabet) for _ in range(8))
    ttl = max(60, int(ttl_seconds))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
    payload = {
        "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "expires_at": expires_at.isoformat(),
    }
    row = await session.get(SystemSetting, FEISHU_MEMBER_INVITE_CODE_KEY)
    if row is None:
        row = SystemSetting(key=FEISHU_MEMBER_INVITE_CODE_KEY)
        session.add(row)
    row.value = encrypt_secret(json.dumps(payload, ensure_ascii=False))
    row.is_secret = True
    await session.flush()
    return {"code": code, "expires_at": expires_at.isoformat(), "ttl_seconds": ttl}


async def feishu_member_invite_code_expires_at(session: AsyncSession) -> str | None:
    row = await session.get(SystemSetting, FEISHU_MEMBER_INVITE_CODE_KEY)
    if row is None or not row.value:
        return None
    try:
        data = _json(decrypt_secret(row.value))
        raw_exp = str(data.get("expires_at") or "").strip()
        if not raw_exp:
            return None
        exp = datetime.fromisoformat(raw_exp)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return None
        return exp.isoformat()
    except Exception:  # noqa: BLE001
        return None


async def consume_feishu_member_invite_code(session: AsyncSession, code: str) -> bool:
    """Verify and atomically burn a one-time Feishu search-only member invite code."""
    candidate = str(code or "").strip().upper()
    if not candidate:
        return False
    row = (
        await session.execute(
            select(SystemSetting)
            .where(SystemSetting.key == FEISHU_MEMBER_INVITE_CODE_KEY)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or not row.value:
        return False
    try:
        data = _json(decrypt_secret(row.value))
        expected_hash = str(data.get("code_hash") or "")
        raw_exp = str(data.get("expires_at") or "")
        exp = datetime.fromisoformat(raw_exp)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        row.value = ""
        await session.flush()
        return False
    if exp <= datetime.now(timezone.utc):
        row.value = ""
        await session.flush()
        return False
    actual_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    if not expected_hash or not hmac.compare_digest(actual_hash, expected_hash):
        return False
    row.value = ""
    await session.flush()
    return True


async def add_feishu_search_only_member(
    session: AsyncSession,
    open_id: str,
) -> tuple[dict, bool]:
    """Append a user open_id to the search-only whitelist without altering admins or push targets."""
    member_id = str(open_id or "").strip()
    if not member_id:
        return await notification_config(session), False
    # Lock config row to prevent lost updates on concurrent joins
    await session.execute(
        select(SystemSetting).where(SystemSetting.key == CONFIG_KEY).with_for_update()
    )
    existing = await notification_config(session)
    admin_ids = {
        part.strip()
        for part in str(existing.get("feishu_allowed_open_ids") or "").replace("，", ",").split(",")
        if part.strip()
    }
    if member_id in admin_ids:
        return existing, False
    member_parts = [
        part.strip()
        for part in str(existing.get("feishu_search_only_open_ids") or "").replace("，", ",").split(",")
        if part.strip()
    ]
    added = False
    if member_id not in member_parts:
        member_parts.append(member_id)
        added = True
    updated = await save_notification_config(
        session,
        enabled=bool(existing.get("enabled")),
        channel_type=existing.get("channel_type") or "feishu_app",
        feishu_search_only_open_ids=",".join(member_parts),
    )
    return updated, added


async def bind_feishu_receive_target(
    session: AsyncSession,
    receive_id: str,
    *,
    operator_open_id: str | None = None,
) -> dict:
    """Persist the Feishu chat/user target bound via bot conversation."""
    existing = await notification_config(session)
    allowed_parts = [
        part.strip()
        for part in str(existing.get("feishu_allowed_open_ids") or "").replace("，", ",").split(",")
        if part.strip()
    ]
    if operator_open_id and operator_open_id.strip() and operator_open_id.strip() not in allowed_parts:
        allowed_parts.append(operator_open_id.strip())
    return await save_notification_config(
        session,
        enabled=bool(existing.get("enabled")),
        channel_type=existing.get("channel_type") or "feishu_app",
        feishu_receive_id=receive_id.strip(),
        feishu_allowed_open_ids=",".join(allowed_parts),
    )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = str(text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return str(text or "")
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _validate_channel_response(channel: str, response: httpx.Response) -> None:
    if not 200 <= response.status_code < 300:
        raise ValueError(f"通知接口返回 HTTP {response.status_code}")
    if channel not in {"feishu", "wecom", "telegram"}:
        return
    try:
        body = response.json()
    except Exception:
        return
    if not isinstance(body, dict):
        return
    if channel == "feishu":
        code = body.get("code")
        if code is None:
            code = body.get("StatusCode")
        if code not in (None, 0):
            msg = redact_text(str(body.get("msg") or body.get("StatusMessage") or "飞书推送失败"))[:200]
            raise ValueError(f"飞书 Webhook 返回错误({code})：{msg}")
    elif channel == "wecom":
        errcode = body.get("errcode")
        if errcode not in (None, 0):
            errmsg = redact_text(str(body.get("errmsg") or "企业微信推送失败"))[:200]
            raise ValueError(f"企业微信 Webhook 返回错误({errcode})：{errmsg}")
    elif channel == "telegram":
        if body.get("ok") is False:
            desc = redact_text(str(body.get("description") or "Telegram 推送失败"))[:200]
            raise ValueError(f"Telegram 通知返回错误：{desc}")


def build_channel_request(
    config: dict,
    *,
    event: str,
    title: str,
    message: str,
    severity: str = "info",
    kind: str = "system",
    action_path: str | None = None,
    incident_id: str | None = None,
    occurrences: int | None = None,
    idempotency_key: str | None = None,
) -> tuple[str, dict, dict[str, str]]:
    """Build (url, json_payload, headers) for the configured notification channel."""
    channel = str(config.get("channel_type") or "webhook").lower()
    headers: dict[str, str] = {}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    icon = "🔴" if severity in {"critical", "error"} else ("🟡" if severity == "warning" else "🟢")
    plain_text = f"{icon} [StreamWeave] {title}\n{message}"

    if channel == "telegram":
        base = str(config.get("telegram_api_base") or DEFAULT_TELEGRAM_API_BASE).rstrip("/")
        token = str(config.get("telegram_bot_token") or "")
        chat_id = str(config.get("telegram_chat_id") or "")
        return (
            f"{base}/bot{token}/sendMessage",
            {
                "chat_id": chat_id,
                "text": plain_text[:4000],
                "disable_web_page_preview": True,
            },
            {},
        )
    if channel == "feishu":
        return (
            str(config.get("webhook_url") or ""),
            {"msg_type": "text", "content": {"text": plain_text[:4000]}},
            headers,
        )
    if channel == "wecom":
        header = f"**{icon} StreamWeave · {title}**\n> "
        header_bytes = len(header.encode("utf-8"))
        body_part = _truncate_utf8(message, max(200, 3900 - header_bytes))
        md = f"{header}{body_part}"
        return (
            str(config.get("webhook_url") or ""),
            {"msg_type": "markdown", "markdown": {"content": md}},
            headers,
        )
    payload: dict = {
        "event": event,
        "kind": kind,
        "severity": severity,
        "title": title,
        "message": message,
        "action_path": action_path,
    }
    if incident_id is not None:
        payload["id"] = incident_id
    if occurrences is not None:
        payload["occurrences"] = occurrences
    return str(config.get("webhook_url") or ""), payload, headers


def is_quark_auth_error(error: object) -> bool:
    """Detect Quark personal-account Cookie expiry / unauthenticated errors."""
    text = str(error or "").lower()
    markers = (
        "http 401",
        "status 401",
        "401 unauthorized",
        "code:31001",
        "code=31001",
        '"code":31001',
        '"code": 31001',
        "status 31001",
        "error 31001",
        "need login",
        "未登录",
        "登录失效",
        "cookie 已失效",
        "cookie无效",
    )
    return any(marker in text for marker in markers)


async def record_quark_cookie_expired(session: AsyncSession, detail: str) -> Incident:
    return await record_incident(
        session,
        kind="quark_auth",
        dedup_key="quark:cookie_expired",
        fingerprint=f"expired:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
        title="夸克账号凭据可能已过期",
        message=f"转存或播放请求返回未登录/认证失败，请前往系统设置重新扫码登录夸克网盘。详情：{redact_text(detail)[:500]}",
        context={"category": "quark_auth"},
        action_path="/settings?section=quark",
        severity="error",
    )


async def record_incident(
    session: AsyncSession, *, kind: str, dedup_key: str, title: str,
    message: str, fingerprint: str, context: dict | None = None,
    action_path: str | None = None, severity: str = "error",
) -> Incident:
    """Repeated observation of the same evidence does not reopen resolved issues."""
    dedup_key = str(dedup_key)[:255]
    digest = hashlib.sha256(str(fingerprint).encode()).hexdigest()
    row = (await session.execute(select(Incident).where(
        Incident.dedup_key == dedup_key,
    ).with_for_update())).scalar_one_or_none()
    if row is not None and row.fingerprint == digest:
        return row
    now = datetime.now(timezone.utc)
    is_new = row is None
    if is_new:
        row = Incident(dedup_key=dedup_key, occurrences=0, first_seen_at=now)
    row.kind, row.severity, row.fingerprint = kind, severity, digest
    row.title, row.message = redact_text(title)[:512], redact_text(message)[:4000]
    row.context = json.dumps(safe_dict(context or {}), ensure_ascii=False)
    # Only local UI links are persisted; protocol-relative redirects are rejected.
    row.action_path = (
        action_path[:512]
        if action_path and action_path.startswith("/") and not action_path.startswith("//")
        else None
    )
    row.status, row.resolved_at, row.last_seen_at = "open", None, now
    row.occurrences += 1
    config = await notification_config(session)
    should_notify = bool(config.get("enabled")) and is_notification_kind_enabled(config, kind)
    row.notification_status = "pending" if should_notify else "disabled"
    row.notification_attempts, row.notification_error = 0, None
    row.next_notification_at, row.notified_at = now, None
    if is_new:
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            # Another collector can observe the same issue before our insert.
            # Preserve the surrounding catalog transaction and compare again.
            existing = (await session.execute(select(Incident).where(
                Incident.dedup_key == dedup_key,
            ))).scalar_one_or_none()
            if existing is None:
                raise
            return await record_incident(
                session, kind=kind, dedup_key=dedup_key, title=title, message=message,
                fingerprint=fingerprint, context=context, action_path=action_path, severity=severity,
            )
    else:
        await session.flush()
    return row


async def resolve_incident(
    session: AsyncSession,
    dedup_key: str,
    *,
    reset_fingerprint: bool = False,
) -> None:
    row = (await session.execute(select(Incident).where(Incident.dedup_key == dedup_key))).scalar_one_or_none()
    if row is None:
        return
    if row.status != "resolved":
        row.status, row.resolved_at = "resolved", datetime.now(timezone.utc)
        if row.notification_status in {"pending", "retry"}:
            row.notification_status = "cancelled"
    if reset_fingerprint and not str(row.fingerprint or "").startswith("resolved:"):
        row.fingerprint = f"resolved:{row.fingerprint}"[:128]


def incident_payload(row: Incident) -> dict:
    payload = {name: getattr(row, name) for name in (
        "id", "kind", "severity", "title", "message", "status", "action_path", "occurrences",
        "first_seen_at", "last_seen_at", "resolved_at", "notification_status", "notification_error",
    )} | {"context": _json(row.context)}
    if payload.get("message"):
        payload["message"] = translate_notification_text(payload["message"], max_length=4000) or payload["message"]
    for name in ("first_seen_at", "last_seen_at", "resolved_at"):
        value = payload[name]
        if value is not None and value.tzinfo is None:
            payload[name] = value.replace(tzinfo=timezone.utc)
    return payload


async def sync_incidents(session: AsyncSession) -> int:
    """Reconcile current evidence; dedicated resource/generator hooks report theirs."""
    from internal.monitoring import INTERNAL_TASK_KEYS

    count = 0
    tasks = (await session.execute(select(TaskState))).scalars().all()
    for task in tasks:
        if task.key in INTERNAL_TASK_KEYS:
            await resolve_incident(session, f"task:{task.key}", reset_fingerprint=True)
            continue
        if task.status in {"failed", "interrupted", "partial"}:
            details = _json(task.result_detail)
            message = task.last_error or str(details.get("error") or task.phase or "任务未完成，请查看运行日志后重试")
            await record_incident(
                session, kind="task_failure", dedup_key=f"task:{task.key}",
                fingerprint=f"{task.status}:{task.last_finished_at or task.last_started_at}:{task.failure_count}:{message}",
                title=f"{task.label}：{'部分完成' if task.status == 'partial' else '执行异常'}",
                message=message, context={"task_key": task.key, "status": task.status,
                                         "failure_count": task.failure_count},
                action_path="/", severity="warning" if task.status == "partial" else "error",
            )
            count += 1
        elif task.status in {"success", "paused", "skipped", "disabled", "cancelled"}:
            await resolve_incident(session, f"task:{task.key}", reset_fingerprint=True)
    # Process only checked or previously reported files; the health index can be
    # large, so do not hydrate relationships or scan the library filesystem.
    cursor = None
    while True:
        query = select(MediaFile, MediaItem.title).join(
            MediaItem, MediaFile.media_item_id == MediaItem.id,
        ).where(MediaFile.status == ItemStatus.active, MediaFile.health_status.in_(["warning", "error", "unhealthy"]))
        if cursor is not None:
            query = query.where(MediaFile.id > cursor)
        unhealthy = (await session.execute(query.order_by(MediaFile.id).limit(1000))).all()
        if not unhealthy:
            break
        for file, title in unhealthy:
            detail = _json(file.health_detail)
            await record_incident(
                session, kind="playback_health", dedup_key=f"playback:{file.id}",
                fingerprint=f"{file.health_checked_at}:{file.health_detail}",
                title=f"播放检查异常：{title}", message=f"{file.filename}：{detail.get('summary') or detail.get('message') or '检查发现异常，请打开媒体详情查看具体时间段与检测结果'}",
                context={"media_file_id": file.id, "media_item_id": file.media_item_id, "health_status": file.health_status},
                action_path=f"/media?item={file.media_item_id}", severity="warning",
            )
            count += 1
        cursor = unhealthy[-1][0].id
    open_health = (await session.execute(select(Incident).where(
        Incident.kind == "playback_health", Incident.status != "resolved",
    ))).scalars().all()
    for incident in open_health:
        file_id = _json(incident.context).get("media_file_id")
        file = await session.get(MediaFile, file_id) if file_id else None
        if file is None or file.status != ItemStatus.active or file.health_status in {"healthy", "ok", "unknown"}:
            await resolve_incident(session, incident.dedup_key, reset_fingerprint=True)
    # Repair incidents are normally resolved by the repair worker, but jobs that
    # were finished/cleaned through other paths must not leave alerts open forever.
    from internal.db.models import PlaybackRepairJob

    open_repairs = (await session.execute(select(Incident).where(
        Incident.kind == "playback_repair", Incident.status != "resolved",
    ))).scalars().all()
    for incident in open_repairs:
        file_id = _json(incident.context).get("media_file_id") or str(incident.dedup_key).removeprefix("playback_repair:")
        if not file_id:
            continue
        job = (await session.execute(select(PlaybackRepairJob).where(
            PlaybackRepairJob.media_file_id == file_id,
        ))).scalars().first()
        file = await session.get(MediaFile, file_id)
        if (
            file is None
            or file.status != ItemStatus.active
            or job is None
            or job.status in {"success", "cancelled"}
        ):
            await resolve_incident(session, incident.dedup_key, reset_fingerprint=True)
    from internal.db.models import CatalogTarget, CatalogTargetStatus

    open_catalog = (await session.execute(select(Incident).where(
        Incident.kind == "catalog_failure", Incident.status != "resolved",
    ))).scalars().all()
    for incident in open_catalog:
        target_id = _json(incident.context).get("target_id") or str(incident.dedup_key).removeprefix("catalog_failure:")
        if not target_id:
            continue
        target = await session.get(CatalogTarget, target_id)
        if target is None or target.status == CatalogTargetStatus.matched:
            await resolve_incident(session, incident.dedup_key, reset_fingerprint=True)
    await session.flush()
    return count


async def deliver_notifications(
    session: AsyncSession,
    *,
    transport=None,
    limit: int = 5,
    release_locks: bool = False,
) -> dict:
    """Bounded at-least-once delivery; receiver can dedup with Idempotency-Key.

    When release_locks=True (worker loops), claimed rows are marked 'sending'
    with a short lease and committed before network I/O so DB row locks and
    connections are never held across remote HTTP timeouts.
    """
    config = await notification_config(session)
    if not config.get("enabled") or not is_notification_configured(config):
        return {"sent": 0, "failed": 0, "enabled": False}
    channel = str(config.get("channel_type") or "webhook").lower()
    if channel == "feishu_app" and not str(config.get("feishu_receive_id") or "").strip():
        # Wait for the user to complete one-time bot binding without burning retries.
        return {"sent": 0, "failed": 0, "enabled": True}
    now = datetime.now(timezone.utc)
    rows = (await session.execute(select(Incident).where(
        Incident.status == "open",
        or_(
            Incident.notification_status.in_(["pending", "retry"]),
            (Incident.notification_status == "sending") & (Incident.next_notification_at <= now),
        ),
        or_(Incident.next_notification_at.is_(None), Incident.next_notification_at <= now),
    ).order_by(Incident.first_seen_at).limit(max(1, min(limit, 5))).with_for_update(skip_locked=True))).scalars().all()
    result = {"sent": 0, "failed": 0, "enabled": True}
    if not rows:
        return result
    active_rows: list[Incident] = []
    for row in rows:
        if not is_notification_kind_enabled(config, row.kind):
            row.notification_status = "disabled"
            row.next_notification_at = None
            continue
        active_rows.append(row)
    if not active_rows:
        await session.flush()
        return result

    eff_settings = None
    media_items_by_id: dict[str, MediaItem] = {}
    if channel == "feishu_app":
        from internal.config.runtime import get_effective_settings

        eff_settings = await get_effective_settings(session)
        item_ids = {
            str(_json(row.context).get("media_item_id") or "").strip()
            for row in active_rows
        }
        item_ids.discard("")
        if item_ids:
            found_items = (
                await session.execute(select(MediaItem).where(MediaItem.id.in_(list(item_ids))))
            ).scalars().all()
            for mi in found_items:
                # Access needed fields eagerly before any commit/expire.
                _ = (mi.id, mi.title, mi.media_type, mi.year, mi.poster_path, mi.extra_meta, mi.countries)
                media_items_by_id[mi.id] = mi

    snapshots: list[dict] = []
    for row in active_rows:
        ctx = _json(row.context)
        ctx.setdefault("incident_id", row.id)
        item_id = str(ctx.get("media_item_id") or "").strip()
        matched_item = media_items_by_id.get(item_id) if item_id else None
        poster_path = str(
            ctx.get("poster_path")
            or (matched_item.poster_path if matched_item is not None else "")
            or ""
        ).strip()
        snapshots.append({
            "id": row.id,
            "kind": row.kind,
            "severity": row.severity,
            "title": row.title,
            "message": row.message,
            "context": ctx,
            "action_path": row.action_path,
            "occurrences": row.occurrences,
            "fingerprint": row.fingerprint,
            "media_item": matched_item,
            "poster_path": poster_path or None,
        })
        if release_locks:
            row.notification_status = "sending"
            row.next_notification_at = now + timedelta(minutes=2)
    if release_locks:
        await session.commit()

    async def _send_one(client: httpx.AsyncClient, snap: dict) -> tuple[str, Exception | None]:
        clean_message = translate_notification_text(snap["message"])
        if channel == "feishu_app":
            receive_id = str(config.get("feishu_receive_id") or "").strip()
            try:
                from internal.feishu.client import FeishuAppClient, build_notification_card
                from internal.feishu.media import resolve_and_upload_poster_key

                feishu = FeishuAppClient(
                    config.get("feishu_app_id") or "",
                    config.get("feishu_app_secret") or "",
                    api_base=config.get("feishu_api_base") or DEFAULT_FEISHU_API_BASE,
                    transport=transport,
                    timeout=8.0,
                )
                poster_img_key: str | None = None
                if snap.get("media_item") is not None or snap.get("poster_path"):
                    poster_img_key = await resolve_and_upload_poster_key(
                        feishu,
                        settings=eff_settings,
                        media_item=snap.get("media_item"),
                        poster_path=snap.get("poster_path"),
                        timeout=3.0,
                        image_transport=transport,
                    )
                card = build_notification_card(
                    title=snap["title"],
                    message=clean_message,
                    severity=snap["severity"],
                    kind=snap["kind"],
                    context=snap["context"],
                    poster_img_key=poster_img_key,
                    note=f"事件类型：{snap['kind']} · 可直接点击上方按钮或回复『面板』打开控制台",
                )
                await feishu.send_card(receive_id, card)
                return snap["id"], None
            except Exception as exc:
                return snap["id"], exc

        target_url, payload, headers = build_channel_request(
            config,
            event="streamweave.incident",
            incident_id=snap["id"],
            kind=snap["kind"],
            severity=snap["severity"],
            title=snap["title"],
            message=clean_message,
            action_path=snap["action_path"],
            occurrences=snap["occurrences"],
            idempotency_key=f"{snap['id']}:{snap['fingerprint']}",
        )
        try:
            response = await client.post(target_url, json=payload, headers=headers)
            _validate_channel_response(channel, response)
            return snap["id"], None
        except Exception as exc:
            return snap["id"], exc

    async with httpx.AsyncClient(transport=transport, timeout=8.0, follow_redirects=False, trust_env=False) as client:
        outcomes = await asyncio.gather(*(_send_one(client, snap) for snap in snapshots))
    rows_by_id = {row.id: row for row in active_rows}
    if release_locks:
        reloaded = (await session.execute(select(Incident).where(Incident.id.in_(list(rows_by_id))))).scalars().all()
        rows_by_id = {row.id: row for row in reloaded}
    for row_id, error in outcomes:
        row = rows_by_id.get(row_id)
        if row is None:
            continue
        row.notification_attempts += 1
        if error is None:
            row.notification_status, row.notified_at = "sent", datetime.now(timezone.utc)
            row.notification_error, row.next_notification_at = None, None
            result["sent"] += 1
        else:
            # Exception URLs can carry webhook/bot credentials; never store them.
            row.notification_error = str(error) if isinstance(error, ValueError) else f"通知请求失败（{type(error).__name__}）"
            if row.notification_attempts > len(NOTIFICATION_RETRY_BACKOFF_MINUTES):
                row.notification_status = "failed"
                row.next_notification_at = None
            else:
                row.notification_status = "retry"
                delay_min = NOTIFICATION_RETRY_BACKOFF_MINUTES[max(0, row.notification_attempts - 1)]
                row.next_notification_at = now + timedelta(minutes=delay_min)
            result["failed"] += 1
    await session.flush()
    return result


async def send_test_notification(
    session: AsyncSession,
    *,
    override_config: dict | None = None,
    transport=None,
) -> dict:
    """Send a single test message to verify the configured or draft notification channel."""
    config = await notification_config(session)
    if override_config:
        merged = dict(config)
        channel = override_config.get("channel_type")
        if channel is not None:
            normalized_channel = str(channel).strip().lower()
            if normalized_channel not in SUPPORTED_CHANNELS:
                return {"ok": False, "message": "不支持的通知渠道类型"}
            merged["channel_type"] = normalized_channel
        if override_config.get("webhook_url"):
            try:
                merged["webhook_url"] = validate_webhook_url(str(override_config["webhook_url"]))
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
        if override_config.get("telegram_bot_token"):
            merged["telegram_bot_token"] = str(override_config["telegram_bot_token"]).strip()
        if override_config.get("telegram_chat_id") is not None:
            chat_val = str(override_config["telegram_chat_id"]).strip()
            if chat_val:
                merged["telegram_chat_id"] = chat_val
        if override_config.get("telegram_api_base"):
            try:
                merged["telegram_api_base"] = validate_webhook_url(
                    str(override_config["telegram_api_base"])
                ).rstrip("/")
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
        if override_config.get("feishu_app_id") is not None:
            val = str(override_config["feishu_app_id"]).strip()
            if val:
                merged["feishu_app_id"] = val
        if override_config.get("feishu_app_secret"):
            merged["feishu_app_secret"] = str(override_config["feishu_app_secret"]).strip()
        if override_config.get("feishu_receive_id") is not None:
            merged["feishu_receive_id"] = str(override_config["feishu_receive_id"]).strip()
        if override_config.get("feishu_api_base"):
            try:
                merged["feishu_api_base"] = validate_webhook_url(
                    str(override_config["feishu_api_base"])
                ).rstrip("/")
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
        config = merged
    if not is_notification_configured(config):
        return {"ok": False, "message": "请先填写完整的通知渠道配置后再测试"}
    if str(config.get("channel_type") or "").lower() == "feishu_app":
        from internal.feishu.client import FeishuAppClient, build_notification_card

        feishu = FeishuAppClient(
            config.get("feishu_app_id") or "",
            config.get("feishu_app_secret") or "",
            api_base=config.get("feishu_api_base") or DEFAULT_FEISHU_API_BASE,
            transport=transport,
            timeout=10.0,
        )
        receive_id = str(config.get("feishu_receive_id") or "").strip()
        try:
            await feishu.get_tenant_access_token(force_refresh=True)
            if not receive_id:
                return {
                    "ok": True,
                    "message": "飞书应用凭证校验通过！保存启用后，请在飞书对话框中向机器人发送「绑定」即可自动绑定接收人。",
                }
            card = build_notification_card(
                title="飞书机器人通道测试成功",
                message="这是一条来自 **StreamWeave** 的测试通知。\n\n点击下方「打开控制台」即可直接在卡片内搜片、看在播、查告警与管理想看清单。",
                severity="success",
                kind="test",
                actions=[
                    {
                        "label": "打开控制台",
                        "type": "primary_filled",
                        "value": {"action": "nav_panel", "panel": "home"},
                    },
                    {
                        "label": "系统状态",
                        "type": "default",
                        "value": {"action": "nav_panel", "panel": "status"},
                    },
                ],
            )
            await feishu.send_card(receive_id, card)
            return {"ok": True, "message": "飞书测试卡片发送成功，请检查飞书客户端是否收到消息"}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"飞书测试通知发送失败（{type(exc).__name__}）"}
    target_url, payload, headers = build_channel_request(
        config,
        event="streamweave.test",
        kind="test",
        severity="info",
        title="通知通道测试成功",
        message="这是一条来自 StreamWeave 的测试通知，表示告警与入库消息通道已连通。",
        action_path="/incidents",
    )
    channel_name = str(config.get("channel_type") or "webhook").lower()
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=10.0, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.post(target_url, json=payload, headers=headers)
            _validate_channel_response(channel_name, response)
        return {"ok": True, "message": "测试通知发送成功，请检查目标客户端是否收到消息"}
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"测试通知发送失败（{type(exc).__name__}）"}


async def send_direct_notification(
    session: AsyncSession,
    *,
    event: str,
    kind: str,
    severity: str,
    title: str,
    message: str,
    action_path: str | None = None,
    context: dict | None = None,
    actions: list[dict] | None = None,
    note: str | None = None,
    poster_path: str | None = None,
    subtitle: str | None = None,
    require_ingest_flag: bool = False,
    transport=None,
) -> bool:
    """Best-effort immediate push through the active notification channel."""
    config = await notification_config(session)
    if not config.get("enabled") or not is_notification_configured(config):
        return False
    if require_ingest_flag and not config.get("notify_on_ingest"):
        return False
    if not is_notification_kind_enabled(config, kind):
        return False

    channel = str(config.get("channel_type") or "webhook").lower()
    clean_message = translate_notification_text(message)
    if channel == "feishu_app":
        receive_id = str(config.get("feishu_receive_id") or "").strip()
        if not receive_id:
            return False
        try:
            from internal.feishu.client import FeishuAppClient, build_notification_card
            from internal.feishu.media import resolve_and_upload_poster_key

            feishu = FeishuAppClient(
                config.get("feishu_app_id") or "",
                config.get("feishu_app_secret") or "",
                api_base=config.get("feishu_api_base") or DEFAULT_FEISHU_API_BASE,
                transport=transport,
                timeout=8.0,
            )
            ctx = context or {}
            media_item_id = str(ctx.get("media_item_id") or "").strip() or None
            eff_poster_path = str(poster_path or ctx.get("poster_path") or "").strip() or None
            poster_img_key: str | None = None
            if media_item_id or eff_poster_path:
                poster_img_key = await resolve_and_upload_poster_key(
                    feishu,
                    db=session,
                    media_item_id=media_item_id,
                    poster_path=eff_poster_path,
                    timeout=3.0,
                    image_transport=transport,
                )
            card = build_notification_card(
                title=title,
                message=clean_message,
                severity=severity,
                kind=kind,
                context=context,
                actions=actions,
                note=note,
                poster_img_key=poster_img_key,
                subtitle=subtitle,
            )
            await feishu.send_card(receive_id, card)
            return True
        except Exception:  # noqa: BLE001
            return False

    target_url, payload, headers = build_channel_request(
        config,
        event=event,
        kind=kind,
        severity=severity,
        title=title,
        message=clean_message,
        action_path=action_path,
    )
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=8.0, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.post(target_url, json=payload, headers=headers)
            _validate_channel_response(channel, response)
            return True
    except Exception:  # noqa: BLE001
        return False


async def send_repair_outcome_notification(
    session: AsyncSession,
    *,
    title: str,
    message: str,
    severity: str = "success",
    context: dict | None = None,
    actions: list[dict] | None = None,
    transport=None,
) -> bool:
    """Notify the user when an automatic playback repair succeeds or produces a milestone result."""
    return await send_direct_notification(
        session,
        event="streamweave.playback_repair_result",
        kind="playback_repair_result",
        severity=severity,
        title=title,
        message=message,
        action_path="/incidents",
        context=context,
        actions=actions,
        note="StreamWeave 播放自动修复反馈",
        transport=transport,
    )


async def send_playback_start_notification(
    session: AsyncSession,
    *,
    user_name: str,
    media_label: str,
    device_label: str = "",
    spec_label: str = "",
    started_at_text: str = "",
    context: dict | None = None,
    transport=None,
) -> bool:
    """Push a playback activity notification when someone starts watching in Emby."""
    lines = [
        f"**观看用户**：{user_name or '未知用户'}",
        f"**播放内容**：{media_label}",
    ]
    if device_label:
        lines.append(f"**播放设备**：{device_label}")
    if spec_label:
        lines.append(f"**视频规格**：{spec_label}")
    if started_at_text:
        lines.append(f"**开始时间**：{started_at_text}")
    return await send_direct_notification(
        session,
        event="streamweave.playback_start",
        kind="playback_start",
        severity="info",
        title=f"开始播放：{media_label}",
        message="\n".join(lines),
        action_path="/media",
        context=context,
        note="StreamWeave 实时观影动态",
        transport=transport,
    )


async def send_ingest_summary_notification(
    session: AsyncSession,
    *,
    titles: list[str],
    total_new: int,
    source_label: str = "资源自动补库",
    poster_item_id: str | None = None,
    poster_path: str | None = None,
    transport=None,
) -> bool:
    """Best-effort summary push when new media titles are ingested."""
    if total_new <= 0:
        return False
    preview = "、".join(titles[:8])
    if len(titles) > 8:
        preview += f" 等共 {total_new} 部"
    ctx: dict = {}
    if poster_item_id:
        ctx["media_item_id"] = poster_item_id
    if poster_path:
        ctx["poster_path"] = poster_path
    return await send_direct_notification(
        session,
        event="streamweave.ingest",
        kind="ingest_summary",
        severity="info",
        title=f"{source_label}新增 {total_new} 部作品",
        message=f"本次新上架：{preview}" if preview else f"本次共新增 {total_new} 部作品并已通知 Emby 刷新。",
        action_path="/media",
        context=ctx or None,
        poster_path=poster_path,
        require_ingest_flag=True,
        note="StreamWeave 自动入库摘要",
        transport=transport,
    )
