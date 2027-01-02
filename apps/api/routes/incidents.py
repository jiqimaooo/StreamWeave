from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.common.redis import get_redis_client
from internal.db.models import Incident
from internal.feishu.ws_client import FEISHU_STATUS_REDIS_KEY
from internal.incidents import (
    DEFAULT_FEISHU_API_BASE,
    DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS,
    DEFAULT_PLAYBACK_START_SERIES_MODE,
    feishu_bind_code_expires_at,
    feishu_member_invite_code_expires_at,
    incident_payload,
    is_notification_configured,
    issue_feishu_bind_code,
    issue_feishu_member_invite_code,
    notification_config,
    save_notification_config,
    send_test_notification,
)
from internal.security.audit import record_audit_log

router = APIRouter(prefix="/incidents", tags=["incidents"])


class NotificationConfig(BaseModel):
    enabled: bool
    channel_type: Literal["webhook", "telegram", "feishu", "feishu_app", "wecom"] | None = None
    webhook_url: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_api_base: str | None = None
    feishu_app_id: str | None = None
    feishu_app_secret: str | None = None
    feishu_receive_id: str | None = None
    feishu_api_base: str | None = None
    feishu_allowed_open_ids: str | None = None
    feishu_search_only_open_ids: str | None = None
    notify_on_playback_error: bool | None = None
    notify_on_repair_result: bool | None = None
    notify_on_playback_start: bool | None = None
    playback_start_series_mode: Literal["series_once", "every_episode"] | None = None
    playback_start_series_cooldown_seconds: Literal[0, 7200, 10800] | None = None
    notify_on_system_error: bool | None = None
    notify_on_ingest: bool | None = None
    notify_on_catalog_failure: bool | None = None


class NotificationTestDraft(BaseModel):
    channel_type: Literal["webhook", "telegram", "feishu", "feishu_app", "wecom"] | None = None
    webhook_url: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_api_base: str | None = None
    feishu_app_id: str | None = None
    feishu_app_secret: str | None = None
    feishu_receive_id: str | None = None
    feishu_api_base: str | None = None


class BatchIncidentAction(BaseModel):
    action: Literal["acknowledge", "resolve"]
    ids: list[str] = Field(default_factory=list, max_length=200)
    all_open: bool = False


async def _feishu_bot_runtime_status() -> dict | None:
    try:
        redis = await get_redis_client()
        if redis is None:
            return None
        raw = await redis.get(FEISHU_STATUS_REDIS_KEY)
        if not raw:
            return None
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _public_notification_response(
    config: dict,
    last_delivery_at=None,
    feishu_bot_status=None,
    feishu_bind_code_expires_at_val: str | None = None,
    feishu_member_invite_code_expires_at_val: str | None = None,
) -> dict:
    return {
        "enabled": bool(config.get("enabled")),
        "channel_type": config.get("channel_type", "webhook"),
        "url_configured": bool(config.get("webhook_url")),
        "telegram_configured": bool(config.get("telegram_bot_token") and config.get("telegram_chat_id")),
        "telegram_chat_id": config.get("telegram_chat_id") or "",
        "telegram_api_base": config.get("telegram_api_base") or "https://api.telegram.org",
        "feishu_app_configured": bool(config.get("feishu_app_id") and config.get("feishu_app_secret")),
        "feishu_app_id": config.get("feishu_app_id") or "",
        "feishu_receive_id": config.get("feishu_receive_id") or "",
        "feishu_api_base": config.get("feishu_api_base") or DEFAULT_FEISHU_API_BASE,
        "feishu_allowed_open_ids": config.get("feishu_allowed_open_ids") or "",
        "feishu_search_only_open_ids": config.get("feishu_search_only_open_ids") or "",
        "feishu_bot_status": feishu_bot_status,
        "feishu_bind_code_expires_at": feishu_bind_code_expires_at_val,
        "feishu_member_invite_code_expires_at": feishu_member_invite_code_expires_at_val,
        "notify_on_playback_error": bool(config.get("notify_on_playback_error", True)),
        "notify_on_repair_result": bool(config.get("notify_on_repair_result", True)),
        "notify_on_playback_start": bool(config.get("notify_on_playback_start", False)),
        "playback_start_series_mode": config.get(
            "playback_start_series_mode", DEFAULT_PLAYBACK_START_SERIES_MODE
        ),
        "playback_start_series_cooldown_seconds": int(
            config.get(
                "playback_start_series_cooldown_seconds",
                DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS,
            )
        ),
        "notify_on_system_error": bool(config.get("notify_on_system_error", True)),
        "notify_on_ingest": bool(config.get("notify_on_ingest", False)),
        "notify_on_catalog_failure": bool(config.get("notify_on_catalog_failure", False)),
        "configured": is_notification_configured(config),
        "configuration_error": bool(config.get("configuration_error")),
        "last_delivery_at": last_delivery_at,
    }


@router.get("")
async def list_incidents(
    db: DbSession,
    admin: CurrentAdmin,
    status: Literal["open", "acknowledged", "resolved", "all"] = "open",
    kind: str | None = None,
    severity: Literal["info", "warning", "error", "critical"] | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    condition = [] if status == "all" else [Incident.status == status]
    if kind:
        kind_aliases = {
            "directory": ["directory", "directory_conflict"],
            "directory_conflict": ["directory", "directory_conflict"],
            "watchlist_found": ["watchlist_found", "resource_found"],
            "resource_found": ["watchlist_found", "resource_found"],
            "task_failure": ["task_failure", "task_failed"],
            "task_failed": ["task_failure", "task_failed"],
        }
        matched_kinds = kind_aliases.get(kind)
        if matched_kinds:
            condition.append(Incident.kind.in_(matched_kinds))
        else:
            condition.append(Incident.kind == kind)
    if severity:
        condition.append(Incident.severity == severity)
    rows = (await db.execute(select(Incident).where(*condition).order_by(
        Incident.last_seen_at.desc(), Incident.id,
    ).offset(offset).limit(limit))).scalars().all()
    return {"items": [incident_payload(row) for row in rows],
            "total": (await db.execute(select(func.count()).select_from(Incident).where(*condition))).scalar_one(),
            "open_count": (await db.execute(select(func.count()).select_from(Incident).where(Incident.status == "open"))).scalar_one()}


@router.post("/batch")
async def batch_update_incidents(body: BatchIncidentAction, db: DbSession, admin: CurrentAdmin):
    if not body.ids and not body.all_open:
        raise HTTPException(status_code=422, detail="请选择至少一条记录或开启全部待处理")
    stmt = select(Incident)
    if body.all_open:
        stmt = stmt.where(Incident.status == "open")
    else:
        stmt = stmt.where(Incident.id.in_(body.ids))
    rows = (await db.execute(stmt.with_for_update())).scalars().all()
    now = datetime.now(timezone.utc)
    updated = 0
    for row in rows:
        if body.action == "acknowledge":
            if row.status == "open":
                row.status = "acknowledged"
                if row.notification_status in {"pending", "retry"}:
                    row.notification_status = "cancelled"
                updated += 1
        elif body.action == "resolve":
            if row.status != "resolved":
                row.status, row.resolved_at = "resolved", now
                if row.notification_status in {"pending", "retry"}:
                    row.notification_status = "cancelled"
                updated += 1
    await record_audit_log(
        db,
        actor=admin.username,
        action=f"incidents.batch_{body.action}",
        detail={"updated": updated, "all_open": body.all_open, "requested": len(body.ids)},
    )
    await db.flush()
    return {"updated": updated}


@router.get("/notifications")
async def get_notifications(db: DbSession, admin: CurrentAdmin):
    config = await notification_config(db)
    last_at = (await db.execute(select(func.max(Incident.notified_at)))).scalar_one()
    feishu_status = await _feishu_bot_runtime_status() if config.get("channel_type") == "feishu_app" else None
    bind_exp = await feishu_bind_code_expires_at(db) if config.get("channel_type") == "feishu_app" else None
    invite_exp = await feishu_member_invite_code_expires_at(db) if config.get("channel_type") == "feishu_app" else None
    return _public_notification_response(config, last_at, feishu_status, bind_exp, invite_exp)


@router.post("/notifications/feishu-bind-code")
async def create_feishu_bind_code(db: DbSession, admin: CurrentAdmin):
    issued = await issue_feishu_bind_code(db)
    await record_audit_log(
        db,
        actor=admin.username,
        action="notifications.feishu_bind_code_issued",
        detail={"expires_at": issued["expires_at"]},
    )
    return issued


@router.post("/notifications/feishu-member-invite-code")
async def create_feishu_member_invite_code(db: DbSession, admin: CurrentAdmin):
    issued = await issue_feishu_member_invite_code(db)
    await record_audit_log(
        db,
        actor=admin.username,
        action="notifications.feishu_member_invite_code_issued",
        detail={"expires_at": issued["expires_at"]},
    )
    return issued


@router.put("/notifications")
async def configure_notifications(body: NotificationConfig, db: DbSession, admin: CurrentAdmin):
    try:
        config = await save_notification_config(
            db,
            enabled=body.enabled,
            channel_type=body.channel_type,
            webhook_url=body.webhook_url,
            telegram_bot_token=body.telegram_bot_token,
            telegram_chat_id=body.telegram_chat_id,
            telegram_api_base=body.telegram_api_base,
            feishu_app_id=body.feishu_app_id,
            feishu_app_secret=body.feishu_app_secret,
            feishu_receive_id=body.feishu_receive_id,
            feishu_api_base=body.feishu_api_base,
            feishu_allowed_open_ids=body.feishu_allowed_open_ids,
            feishu_search_only_open_ids=body.feishu_search_only_open_ids,
            notify_on_playback_error=body.notify_on_playback_error,
            notify_on_repair_result=body.notify_on_repair_result,
            notify_on_playback_start=body.notify_on_playback_start,
            playback_start_series_mode=body.playback_start_series_mode,
            playback_start_series_cooldown_seconds=body.playback_start_series_cooldown_seconds,
            notify_on_system_error=body.notify_on_system_error,
            notify_on_ingest=body.notify_on_ingest,
            notify_on_catalog_failure=body.notify_on_catalog_failure,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit_log(
        db,
        actor=admin.username,
        action="notifications.updated",
        detail={
            "enabled": bool(config.get("enabled")),
            "channel_type": config.get("channel_type"),
            "notify_on_playback_error": bool(config.get("notify_on_playback_error", True)),
            "notify_on_repair_result": bool(config.get("notify_on_repair_result", True)),
            "notify_on_playback_start": bool(config.get("notify_on_playback_start", False)),
            "playback_start_series_mode": config.get(
                "playback_start_series_mode", DEFAULT_PLAYBACK_START_SERIES_MODE
            ),
            "playback_start_series_cooldown_seconds": int(
                config.get(
                    "playback_start_series_cooldown_seconds",
                    DEFAULT_PLAYBACK_START_SERIES_COOLDOWN_SECONDS,
                )
            ),
            "notify_on_system_error": bool(config.get("notify_on_system_error", True)),
            "notify_on_ingest": bool(config.get("notify_on_ingest", False)),
            "notify_on_catalog_failure": bool(config.get("notify_on_catalog_failure", False)),
        },
    )
    feishu_status = await _feishu_bot_runtime_status() if config.get("channel_type") == "feishu_app" else None
    return _public_notification_response(config, feishu_bot_status=feishu_status)


@router.post("/notifications/test")
async def test_notifications(
    db: DbSession,
    admin: CurrentAdmin,
    body: NotificationTestDraft | None = Body(default=None),
):
    override = body.model_dump(exclude_none=True) if body is not None else None
    return await send_test_notification(db, override_config=override or None)


async def _incident(db, incident_id: str) -> Incident:
    row = (await db.execute(select(Incident).where(Incident.id == incident_id).with_for_update())).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="待处理事项不存在")
    return row


@router.post("/{incident_id}/acknowledge")
async def acknowledge(incident_id: str, db: DbSession, admin: CurrentAdmin):
    row = await _incident(db, incident_id)
    if row.status != "resolved":
        row.status = "acknowledged"
        if row.notification_status in {"pending", "retry"}:
            row.notification_status = "cancelled"
    return incident_payload(row)


@router.post("/{incident_id}/resolve")
async def resolve(incident_id: str, db: DbSession, admin: CurrentAdmin):
    row = await _incident(db, incident_id)
    row.status, row.resolved_at = "resolved", datetime.now(timezone.utc)
    if row.notification_status in {"pending", "retry"}:
        row.notification_status = "cancelled"
    return incident_payload(row)


@router.post("/{incident_id}/retry-notification")
async def retry_notification(incident_id: str, db: DbSession, admin: CurrentAdmin):
    row = await _incident(db, incident_id)
    if row.status != "open":
        raise HTTPException(status_code=409, detail="仅未处理事项可以重试通知")
    if not (await notification_config(db)).get("enabled"):
        raise HTTPException(status_code=409, detail="请先启用通知")
    row.notification_status, row.notification_attempts = "pending", 0
    row.notification_error, row.next_notification_at = None, datetime.now(timezone.utc)
    return incident_payload(row)
