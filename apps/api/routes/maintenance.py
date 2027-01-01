from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool

from apps.api.deps import CurrentAdmin, DbSession
from internal.db.models import TaskState
from internal.monitoring import (
    MANUAL_TASK_KEY,
    MANUAL_TASK_LABEL,
    MANUAL_TASK_DESCRIPTION,
    add_event,
    ensure_task_states,
    request_task_run,
)

router = APIRouter(prefix="/maintenance", tags=["maintenance"])


def _report(state: TaskState) -> dict | None:
    try:
        value = json.loads(state.result_detail or "null")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _serialize(state: TaskState) -> dict:
    report = _report(state)
    repair = report.get("repair") if isinstance(report, dict) else None
    findings = report.get("findings") if isinstance(report, dict) else []
    if not isinstance(findings, list):
        findings = []
    return {
        "key": MANUAL_TASK_KEY,
        "label": MANUAL_TASK_LABEL,
        "description": MANUAL_TASK_DESCRIPTION,
        "status": state.status,
        "stop_requested": state.cancel_requested,
        "phase": state.phase,
        "completed": state.completed,
        "total": state.total,
        "success_count": state.success_count,
        "failure_count": state.failure_count,
        "last_error": state.last_error,
        "last_started_at": state.last_started_at,
        "last_finished_at": state.last_finished_at,
        "updated_at": state.updated_at,
        "report": report,
        "findings": findings,
        "repair": repair,
    }


class RepairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: StrictBool
    finding_ids: list[str] | None = None


async def _state(db: DbSession) -> TaskState:
    await ensure_task_states(db)
    state = await db.get(TaskState, MANUAL_TASK_KEY)
    assert state is not None
    return state


@router.get("/resource-match-audit")
async def get_resource_match_audit(db: DbSession, admin: CurrentAdmin):
    return _serialize(await _state(db))


@router.post("/resource-match-audit/scan")
async def scan_resource_match_audit(db: DbSession, admin: CurrentAdmin):
    state = await _state(db)
    if state.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="审计正在运行")
    state.result_detail = None
    state.last_error = None
    state.run_payload = None
    state.completed = 0
    state.total = 0
    state.success_count = 0
    state.failure_count = 0
    state.phase = "等待扫描"
    state = await request_task_run(db, MANUAL_TASK_KEY)
    await add_event(
        db,
        level="info",
        module="maintenance",
        event_type="resource_match_audit.scan_requested",
        task_key=MANUAL_TASK_KEY,
        message="历史资源匹配审计扫描已请求",
    )
    await db.commit()
    await db.refresh(state)
    return _serialize(state)


@router.post("/resource-match-audit/repair")
async def repair_resource_match_audit(
    payload: RepairRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="执行修复前必须明确确认")
    if payload.finding_ids is not None and not payload.finding_ids:
        raise HTTPException(status_code=422, detail="请选择至少一条审计条目")
    state = await _state(db)
    report = _report(state)
    findings = report.get("findings") if report else None
    if not isinstance(findings, list) or not findings:
        raise HTTPException(status_code=409, detail="没有可修复的审计结果，请先运行扫描")
    if state.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="审计正在运行")
    if payload.finding_ids is not None:
        requested = list(dict.fromkeys(str(item).strip() for item in payload.finding_ids if str(item).strip()))
    else:
        requested = [
            str(row.get("id")) for row in findings if isinstance(row, dict) and row.get("id")
        ]
    if not requested:
        raise HTTPException(status_code=409, detail="没有可修复的审计条目")
    state.last_error = None
    state.completed = 0
    state.total = len(requested)
    state.success_count = 0
    state.failure_count = 0
    state.phase = "等待执行修复"
    state.run_payload = json.dumps(
        {"mode": "repair", "finding_ids": requested},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    state = await request_task_run(db, MANUAL_TASK_KEY)
    await add_event(
        db,
        level="warning",
        module="maintenance",
        event_type="resource_match_audit.repair_requested",
        task_key=MANUAL_TASK_KEY,
        message=f"历史资源匹配审计已确认修复 {len(requested)} 条",
        detail={"finding_ids": requested},
    )
    await db.commit()
    await db.refresh(state)
    return _serialize(state)


@router.post("/resource-match-audit/stop")
async def stop_resource_match_audit(db: DbSession, admin: CurrentAdmin):
    state = await _state(db)
    state.run_requested = False
    state.retry_requested = False
    state.run_payload = None
    if state.status == "running":
        state.cancel_requested = True
        state.phase = "正在停止"
    else:
        state.cancel_requested = False
        state.status = "idle"
        state.phase = "已停止"
    await db.commit()
    await db.refresh(state)
    return _serialize(state)
