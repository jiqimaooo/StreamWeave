"""Admin API for Quark-hosted seed bundle inspection, download, and bootstrap state."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from apps.api.deps import CurrentAdmin, DbSession
from internal.catalog.seed_bootstrap import seed_bootstrap_manager
from internal.catalog.seed_bundle import (
    InsufficientLocalSpaceError,
    InsufficientQuarkSpaceError,
    SeedBundleError,
)
from internal.common.logging import redact_text

router = APIRouter(prefix="/seed-bootstrap", tags=["seed-bootstrap"])


class InspectSeedRequest(BaseModel):
    share_url: str | None = None
    share_password: str | None = None


class StartSeedImportRequest(BaseModel):
    mode: Literal["full", "metadata_only", "artwork_only"] = "full"
    keep_quark_copy: bool = False
    share_url: str | None = None
    share_password: str | None = None
    publish: bool = True


class CancelSeedImportRequest(BaseModel):
    cleanup_temp: bool = False


class DecisionRequest(BaseModel):
    action: Literal["defer", "skip_self_scrape", "reset"]


class UpdateSourceRequest(BaseModel):
    share_url: str = ""
    share_password: str = ""


@router.get("/status")
async def get_seed_bootstrap_status(
    db: DbSession,
    admin: CurrentAdmin,
    include_quark: bool = True,
):
    return await seed_bootstrap_manager.get_status(db, include_quark_profile=include_quark)


@router.post("/inspect")
async def inspect_seed_source(
    payload: InspectSeedRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    try:
        return await seed_bootstrap_manager.inspect_source(
            db,
            share_url=payload.share_url,
            share_password=payload.share_password,
        )
    except SeedBundleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502,
            detail=f"读取种子数据包源失败：{redact_text(str(exc) or type(exc).__name__)[:240]}",
        ) from exc


@router.post("/start")
async def start_seed_import(
    payload: StartSeedImportRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    try:
        return await seed_bootstrap_manager.start_background_import(
            db,
            mode=payload.mode,
            keep_quark_copy=payload.keep_quark_copy,
            share_url=payload.share_url,
            share_password=payload.share_password,
            publish=payload.publish,
            actor=admin.username,
        )
    except (InsufficientQuarkSpaceError, InsufficientLocalSpaceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SeedBundleError as exc:
        msg = str(exc)
        status = 409 if "正在执行" in msg else 400
        raise HTTPException(status_code=status, detail=msg) from exc


@router.post("/cancel")
async def cancel_seed_import(
    payload: CancelSeedImportRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    return await seed_bootstrap_manager.cancel_import(
        db,
        cleanup_temp=payload.cleanup_temp,
        actor=admin.username,
    )


@router.post("/decision")
async def record_seed_decision(
    payload: DecisionRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    try:
        return await seed_bootstrap_manager.record_decision(
            db,
            action=payload.action,
            actor=admin.username,
        )
    except SeedBundleError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/source")
async def update_seed_source(
    payload: UpdateSourceRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    try:
        return await seed_bootstrap_manager.update_source(
            db,
            share_url=payload.share_url,
            share_password=payload.share_password,
            actor=admin.username,
        )
    except SeedBundleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
