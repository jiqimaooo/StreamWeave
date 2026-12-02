"""Actionable issue deduplication and opt-in, durable webhook delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import redact_text, safe_dict
from internal.db.models import Incident, ItemStatus, MediaFile, MediaItem, SystemSetting, TaskState
from internal.security.auth import decrypt_secret, encrypt_secret

CONFIG_KEY = "incident_webhook_config"
SUPPORTED_CHANNELS = {"webhook", "telegram", "feishu", "wecom"}
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"


def _json(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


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
        "notify_on_ingest": bool(raw.get("notify_on_ingest")),
    }


def is_notification_configured(config: dict) -> bool:
    channel = str(config.get("channel_type") or "webhook").lower()
    if channel == "telegram":
        return bool(config.get("telegram_bot_token") and config.get("telegram_chat_id"))
    return bool(config.get("webhook_url"))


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
    notify_on_ingest: bool | None = None,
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
    ingest_enabled = (
        bool(existing.get("notify_on_ingest"))
        if notify_on_ingest is None
        else bool(notify_on_ingest)
    )

    if enabled:
        if channel == "telegram":
            if not bot_token or not chat_id:
                raise ValueError("启用 Telegram 通知前请填写 Bot Token 与 Chat ID")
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
        "notify_on_ingest": ingest_enabled,
    }
    row.value = encrypt_secret(json.dumps(config, ensure_ascii=False))
    row.is_secret = True
    await session.flush()
    return config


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
        md = f"**{icon} StreamWeave · {title}**\n> {message[:3000]}"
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
        '"code":31001',
        "31001",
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
        action_path="/settings",
        severity="error",
    )


async def record_incident(
    session: AsyncSession, *, kind: str, dedup_key: str, title: str,
    message: str, fingerprint: str, context: dict | None = None,
    action_path: str | None = None, severity: str = "error",
) -> Incident:
    """Repeated observation of the same evidence does not reopen resolved issues."""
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
    row.action_path = action_path if action_path and action_path.startswith("/") and not action_path.startswith("//") else None
    row.status, row.resolved_at, row.last_seen_at = "open", None, now
    row.occurrences += 1
    config = await notification_config(session)
    row.notification_status = "pending" if config.get("enabled") else "disabled"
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
        elif task.status == "success":
            await resolve_incident(session, f"task:{task.key}")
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
            await resolve_incident(session, incident.dedup_key)
    await session.flush()
    return count


async def deliver_notifications(session: AsyncSession, *, transport=None, limit: int = 5) -> dict:
    """Bounded at-least-once delivery; receiver can dedup with Idempotency-Key.

    Row locks prevent concurrent workers from delivering the same row. A crash
    after a remote success can resend it; no database can make that HTTP atomic.
    """
    config = await notification_config(session)
    if not config.get("enabled") or not is_notification_configured(config):
        return {"sent": 0, "failed": 0, "enabled": False}
    now = datetime.now(timezone.utc)
    rows = (await session.execute(select(Incident).where(
        Incident.status == "open", Incident.notification_status.in_(["pending", "retry"]),
        or_(Incident.next_notification_at.is_(None), Incident.next_notification_at <= now),
    ).order_by(Incident.first_seen_at).limit(max(1, min(limit, 5))).with_for_update(skip_locked=True))).scalars().all()
    result = {"sent": 0, "failed": 0, "enabled": True}
    if not rows:
        return result

    async def _send_one(client: httpx.AsyncClient, row: Incident) -> tuple[Incident, Exception | None]:
        target_url, payload, headers = build_channel_request(
            config,
            event="streamweave.incident",
            incident_id=row.id,
            kind=row.kind,
            severity=row.severity,
            title=row.title,
            message=row.message,
            action_path=row.action_path,
            occurrences=row.occurrences,
            idempotency_key=f"{row.id}:{row.fingerprint}",
        )
        try:
            async with client.stream("POST", target_url, json=payload, headers=headers) as response:
                if not 200 <= response.status_code < 300:
                    raise ValueError(f"通知接口返回 HTTP {response.status_code}")
            return row, None
        except Exception as exc:
            return row, exc

    async with httpx.AsyncClient(transport=transport, timeout=8.0, follow_redirects=False, trust_env=False) as client:
        outcomes = await asyncio.gather(*(_send_one(client, row) for row in rows))
    for row, error in outcomes:
        row.notification_attempts += 1
        if error is None:
            row.notification_status, row.notified_at = "sent", datetime.now(timezone.utc)
            row.notification_error, row.next_notification_at = None, None
            result["sent"] += 1
        else:
            # Exception URLs can carry webhook/bot credentials; never store them.
            row.notification_error = str(error) if isinstance(error, ValueError) else f"通知请求失败（{type(error).__name__}）"
            row.notification_status = "failed" if row.notification_attempts >= 5 else "retry"
            row.next_notification_at = now + timedelta(minutes=min(60, 2 ** row.notification_attempts))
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
        config = merged
    if not is_notification_configured(config):
        return {"ok": False, "message": "请先填写完整的通知渠道配置后再测试"}
    target_url, payload, headers = build_channel_request(
        config,
        event="streamweave.test",
        kind="test",
        severity="info",
        title="通知通道测试成功",
        message="这是一条来自 StreamWeave 的测试通知，表示告警与入库消息通道已连通。",
        action_path="/incidents",
    )
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=10.0, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.post(target_url, json=payload, headers=headers)
            if not 200 <= response.status_code < 300:
                return {"ok": False, "message": f"通知接口返回 HTTP {response.status_code}"}
        return {"ok": True, "message": "测试通知发送成功，请检查目标客户端是否收到消息"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"测试通知发送失败（{type(exc).__name__}）"}


async def send_ingest_summary_notification(
    session: AsyncSession,
    *,
    titles: list[str],
    total_new: int,
    source_label: str = "资源自动补库",
    transport=None,
) -> bool:
    """Best-effort summary push when new media titles are ingested."""
    if total_new <= 0:
        return False
    config = await notification_config(session)
    if (
        not config.get("enabled")
        or not config.get("notify_on_ingest")
        or not is_notification_configured(config)
    ):
        return False
    preview = "、".join(titles[:8])
    if len(titles) > 8:
        preview += f" 等共 {total_new} 部"
    target_url, payload, headers = build_channel_request(
        config,
        event="streamweave.ingest",
        kind="ingest_summary",
        severity="info",
        title=f"{source_label}新增 {total_new} 部作品",
        message=f"本次新上架：{preview}" if preview else f"本次共新增 {total_new} 部作品并已通知 Emby 刷新。",
        action_path="/media",
    )
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=8.0, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.post(target_url, json=payload, headers=headers)
            return 200 <= response.status_code < 300
    except Exception:  # noqa: BLE001
        return False
