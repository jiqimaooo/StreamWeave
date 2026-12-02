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


def _json(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


async def notification_config(session: AsyncSession) -> dict:
    setting = await session.get(SystemSetting, CONFIG_KEY)
    if setting is None or not setting.value:
        return {"enabled": False, "webhook_url": ""}
    try:
        return _json(decrypt_secret(setting.value))
    except Exception:  # Invalid/rotated encryption must not break task monitoring.
        return {"enabled": False, "webhook_url": "", "configuration_error": True}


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


async def save_notification_config(session: AsyncSession, *, enabled: bool, webhook_url: str | None) -> dict:
    config = await notification_config(session)
    url = config.get("webhook_url", "") if webhook_url is None else webhook_url.strip()
    if url:
        url = validate_webhook_url(url)
    if enabled and not url:
        raise ValueError("启用通知前请填写 Webhook 地址")
    row = await session.get(SystemSetting, CONFIG_KEY)
    if row is None:
        row = SystemSetting(key=CONFIG_KEY)
        session.add(row)
    config = {"enabled": enabled, "webhook_url": url}
    row.value = encrypt_secret(json.dumps(config, ensure_ascii=False))
    row.is_secret = True
    await session.flush()
    return config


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
    if not config.get("enabled") or not config.get("webhook_url"):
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
        payload = {
            "event": "streamweave.incident",
            "id": row.id,
            "kind": row.kind,
            "severity": row.severity,
            "title": row.title,
            "message": row.message,
            "action_path": row.action_path,
            "occurrences": row.occurrences,
        }
        try:
            async with client.stream(
                "POST",
                config["webhook_url"],
                json=payload,
                headers={"Idempotency-Key": f"{row.id}:{row.fingerprint}"},
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise ValueError(f"Webhook 返回 HTTP {response.status_code}")
            return row, None
        except Exception as exc:
            return row, exc

    async with httpx.AsyncClient(transport=transport, timeout=5.0, follow_redirects=False, trust_env=False) as client:
        outcomes = await asyncio.gather(*(_send_one(client, row) for row in rows))
    for row, error in outcomes:
        row.notification_attempts += 1
        if error is None:
            row.notification_status, row.notified_at = "sent", datetime.now(timezone.utc)
            row.notification_error, row.next_notification_at = None, None
            result["sent"] += 1
        else:
            # Exception URLs can carry webhook credentials; never store them.
            row.notification_error = str(error) if isinstance(error, ValueError) else f"Webhook 请求失败（{type(error).__name__}）"
            row.notification_status = "failed" if row.notification_attempts >= 5 else "retry"
            row.next_notification_at = now + timedelta(minutes=min(60, 2 ** row.notification_attempts))
            result["failed"] += 1
    await session.flush()
    return result
