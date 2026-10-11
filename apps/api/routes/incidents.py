from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import Incident
from internal.incidents import incident_payload, notification_config, save_notification_config

router = APIRouter(prefix="/incidents", tags=["incidents"])


class NotificationConfig(BaseModel):
    enabled: bool
    webhook_url: str | None = None


@router.get("")
async def list_incidents(db: DbSession, admin: CurrentAdmin,
                         status: Literal["open", "acknowledged", "resolved", "all"] = "open",
                         limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    condition = [] if status == "all" else [Incident.status == status]
    rows = (await db.execute(select(Incident).where(*condition).order_by(
        Incident.last_seen_at.desc(), Incident.id,
    ).offset(offset).limit(limit))).scalars().all()
    return {"items": [incident_payload(row) for row in rows],
            "total": (await db.execute(select(func.count()).select_from(Incident).where(*condition))).scalar_one(),
            "open_count": (await db.execute(select(func.count()).select_from(Incident).where(Incident.status == "open"))).scalar_one()}


@router.get("/notifications")
async def get_notifications(db: DbSession, admin: CurrentAdmin):
    config = await notification_config(db)
    return {"enabled": bool(config.get("enabled")), "url_configured": bool(config.get("webhook_url")),
            "configuration_error": bool(config.get("configuration_error")),
            "last_delivery_at": (await db.execute(select(func.max(Incident.notified_at)))).scalar_one()}


@router.put("/notifications")
async def configure_notifications(body: NotificationConfig, db: DbSession, admin: CurrentAdmin):
    try:
        config = await save_notification_config(db, enabled=body.enabled, webhook_url=body.webhook_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"enabled": config["enabled"], "url_configured": bool(config["webhook_url"])}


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
