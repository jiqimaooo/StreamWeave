"""Persistent state machine and orchestrator for Quark seed bundle bootstrap.

Both the interactive CLI installer (``scripts/seed_bootstrap_cli.py``) and the
Web onboarding / settings UI share this exact state machine so progress,
membership checks, deferred resumes, and cold-start schedule holds stay
completely in sync.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Literal

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.seed_bundle import (
    InsufficientLocalSpaceError,
    SeedBundleError,
    SeedInspection,
    SeedSourceType,
    _paths_same_filesystem,
    check_local_disk_space_for_entry,
    classify_seed_source_url,
    download_http_seed_file,
    download_quark_seed_file,
    extract_artwork_archive,
    get_local_free_bytes,
    inspect_seed_source,
    resolve_seed_share_url,
    seed_downloads_dir,
)
from internal.catalog.snapshot import (
    SNAPSHOT_RECORD_LABELS,
    audit_snapshot_archive,
    import_catalog_snapshot,
)
from internal.common.leases import LeaseUnavailable, RedisLease
from internal.common.logging import get_logger, redact_text
from internal.common.redis import get_redis_client
from internal.config.runtime import get_effective_settings
from internal.config.settings import Settings
from internal.db.base import get_session_factory
from internal.db.models import MediaItem, SystemSetting
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.monitoring import add_event
from internal.security.audit import record_audit_log

logger = get_logger(__name__)

SEED_BOOTSTRAP_STATE_KEY = "seed_bootstrap_state"
SEED_BOOTSTRAP_LEASE_KEY = "catalog:snapshot:op"
SEED_BOOTSTRAP_PROGRESS_REDIS_KEY = "seed_bootstrap:live_progress"

SeedDecision = Literal[
    "pending",
    "downloading",
    "completed",
    "partial_metadata_only",
    "deferred",
    "skipped_self_scrape",
    "existing_library",
]
SeedImportMode = Literal["full", "metadata_only", "artwork_only"]

# Heavy scraping / discovery tasks paused automatically during a fresh empty
# install until the user finishes importing the seed pack or opts to self-scrape.
COLD_START_HELD_TASK_KEYS: frozenset[str] = frozenset(
    {
        "tmdb_sync",
        "catalog_metadata",
        "search_index_prefetch",
        "resource_availability",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_state(decision: SeedDecision = "pending") -> dict[str, Any]:
    return {
        "decision": decision,
        "mode": None,
        "keep_quark_copy": False,
        "share_url": "",
        "selected_version": None,
        "manifest_version": None,
        "manifest_generated_at": None,
        "manifest_label": None,
        "metadata_imported": False,
        "artwork_imported": False,
        "phase": "",
        "progress": {
            "stage": "idle",
            "percent": None,
            "current_step": "",
            "current_target": "",
            "processed_items": 0,
            "total_items": 0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "speed_bps": 0,
            "eta_seconds": None,
            "extracted_files": 0,
            "total_extract_files": 0,
            "details": {},
            "steps": [],
        },
        "active_temp_fids": [],
        "last_summary": None,
        "last_error": None,
        "deferred_at": None,
        "completed_at": None,
        "updated_at": _now_iso(),
    }


def _normalize_state(raw: Any) -> dict[str, Any]:
    base = _default_state()
    if isinstance(raw, dict):
        for k in base:
            if k in raw:
                if k == "progress" and isinstance(raw[k], dict):
                    base["progress"] = {**base["progress"], **raw[k]}
                else:
                    base[k] = raw[k]
    return base


async def _real_media_item_count(session: AsyncSession) -> int:
    count = (
        await session.execute(
            select(func.count())
            .select_from(MediaItem)
            .where(MediaItem.demo_data.is_(False))
        )
    ).scalar()
    return int(count or 0)


async def ensure_seed_bootstrap_state(session: AsyncSession) -> dict[str, Any]:
    """Load or initialize the persistent seed bootstrap state.

    Existing non-empty installations are automatically marked ``existing_library``
    so upgrading never interrupts production schedules or pops up onboarding.
    """
    row = await session.get(SystemSetting, SEED_BOOTSTRAP_STATE_KEY)
    if row is not None and row.value:
        try:
            state = _normalize_state(json.loads(row.value))
        except (TypeError, ValueError):
            state = _default_state("pending")
        # If an installation had items populated outside bootstrap (e.g. manual import),
        # automatically lift any pending cold-start hold.
        if state["decision"] == "pending" and (await _real_media_item_count(session)) > 0:
            state["decision"] = "existing_library"
            state["updated_at"] = _now_iso()
            row.value = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
            await session.flush()
        return state

    item_count = await _real_media_item_count(session)
    initial_decision: SeedDecision = "existing_library" if item_count > 0 else "pending"
    state = _default_state(initial_decision)
    if row is None:
        row = SystemSetting(
            key=SEED_BOOTSTRAP_STATE_KEY,
            value=json.dumps(state, ensure_ascii=False, separators=(",", ":")),
            is_secret=False,
        )
        session.add(row)
    else:
        row.value = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        row.is_secret = False
    await session.flush()
    return state


async def save_seed_bootstrap_state(
    session: AsyncSession,
    state: dict[str, Any],
) -> dict[str, Any]:
    normalized = _normalize_state(state)
    normalized["updated_at"] = _now_iso()
    row = await session.get(SystemSetting, SEED_BOOTSTRAP_STATE_KEY)
    encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    if row is None:
        row = SystemSetting(key=SEED_BOOTSTRAP_STATE_KEY, value=encoded, is_secret=False)
        session.add(row)
    else:
        row.value = encoded
        row.is_secret = False
    await session.flush()
    return normalized


async def is_seed_cold_start_hold_active(session: AsyncSession) -> bool:
    """Return True when heavy scheduled scrapers should stay paused for a fresh install."""
    state = await ensure_seed_bootstrap_state(session)
    decision = state.get("decision")
    if decision not in {"pending", "downloading", "deferred"}:
        return False
    if state.get("metadata_imported"):
        return False
    if (await _real_media_item_count(session)) > 0:
        return False
    return True


async def _publish_live_progress(progress: dict[str, Any], phase: str) -> None:
    redis = await get_redis_client()
    if redis is None:
        return
    with suppress(Exception):
        await redis.set(
            SEED_BOOTSTRAP_PROGRESS_REDIS_KEY,
            json.dumps(
                {"phase": phase, "progress": progress, "updated_at": _now_iso()},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            ex=600,
        )


async def _load_live_progress() -> dict[str, Any] | None:
    redis = await get_redis_client()
    if redis is None:
        return None
    with suppress(Exception):
        raw = await redis.get(SEED_BOOTSTRAP_PROGRESS_REDIS_KEY)
        if not raw:
            return None
        parsed = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed
    return None


async def _clear_live_progress() -> None:
    redis = await get_redis_client()
    if redis is None:
        return
    with suppress(Exception):
        await redis.delete(SEED_BOOTSTRAP_PROGRESS_REDIS_KEY)


async def query_quark_member_summary(settings: Settings) -> dict[str, Any]:
    """Return Quark login, VIP tier, and storage summary without raising."""
    if settings.quark_adapter_mode == "mock":
        return {
            "configured": True,
            "adapter_mode": "mock",
            "nickname": "Mock 沙盒账号",
            "member_type": "SUPER_VIP",
            "is_vip": True,
            "total_bytes": 1024 * 1024 * 1024 * 1024,
            "used_bytes": 0,
            "free_bytes": 1024 * 1024 * 1024 * 1024,
            "error": None,
        }
    if not settings.quark_cookie:
        return {
            "configured": False,
            "adapter_mode": settings.quark_adapter_mode,
            "nickname": None,
            "member_type": None,
            "is_vip": None,
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "error": None,
        }
    adapter = DirectQuarkAdapter(settings)
    try:
        profile = await adapter.get_member_profile()
        return {
            "configured": True,
            "adapter_mode": settings.quark_adapter_mode,
            **profile,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "configured": True,
            "adapter_mode": settings.quark_adapter_mode,
            "nickname": None,
            "member_type": None,
            "is_vip": None,
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "error": redact_text(str(exc) or type(exc).__name__)[:200],
        }
    finally:
        await adapter.aclose()


class SeedBootstrapManager:
    """Coordinates interactive and background seed bundle downloads & imports."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active_task: asyncio.Task | None = None
        self._cancel_event: asyncio.Event | None = None
        self._live_phase: str = ""
        self._live_progress: dict[str, Any] | None = None

    @property
    def is_running_locally(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    async def read_live_progress(self) -> dict[str, Any] | None:
        """Return latest in-memory or Redis live progress snapshot for active bootstrap runs."""
        if self._live_progress is not None:
            return {
                "phase": self._live_phase,
                "progress": dict(self._live_progress),
                "updated_at": _now_iso(),
            }
        return await _load_live_progress()

    async def is_busy(self) -> bool:
        if self.is_running_locally:
            return True
        redis = await get_redis_client()
        if redis is not None:
            try:
                lease = RedisLease(redis, SEED_BOOTSTRAP_LEASE_KEY, ttl=300, allow_local=True)
                return await lease.is_locked()
            except LeaseUnavailable:
                pass
        return False

    async def get_status(
        self,
        session: AsyncSession,
        *,
        include_quark_profile: bool = True,
    ) -> dict[str, Any]:
        settings = await get_effective_settings(session)
        state = await ensure_seed_bootstrap_state(session)
        busy = await self.is_busy()

        # Recover cleanly if a previous process crashed mid-download.
        if state["decision"] == "downloading" and not busy:
            state["decision"] = "deferred" if not state.get("metadata_imported") else "partial_metadata_only"
            if not state.get("last_error"):
                state["last_error"] = "上次种子包任务因服务重启中断，可点击继续（支持断点续传）"
            state["phase"] = "任务已中断，支持断点续传"
            state = await save_seed_bootstrap_state(session, state)

        live_phase = state.get("phase") or ""
        live_progress = dict(state.get("progress") or {})
        if busy:
            if self._live_progress is not None:
                live_phase = self._live_phase or live_phase
                live_progress = dict(self._live_progress)
            else:
                redis_live = await _load_live_progress()
                if redis_live:
                    live_phase = str(redis_live.get("phase") or live_phase)
                    if isinstance(redis_live.get("progress"), dict):
                        live_progress = dict(redis_live["progress"])

        configured_source_type: SeedSourceType | None = None
        try:
            configured_share_url = resolve_seed_share_url(settings)
            if configured_share_url:
                configured_source_type, configured_share_url = classify_seed_source_url(
                    configured_share_url
                )
        except SeedBundleError:
            configured_share_url = (settings.seed_bundle_share_url or "").strip()

        quark_profile = (
            await query_quark_member_summary(settings) if include_quark_profile else None
        )
        cold_start_hold = await is_seed_cold_start_hold_active(session)
        needs_artwork = bool(state.get("metadata_imported") and not state.get("artwork_imported"))
        show_onboarding_panel = state["decision"] in {
            "pending",
            "downloading",
            "deferred",
        } or needs_artwork

        return {
            "decision": state["decision"],
            "mode": state.get("mode"),
            "busy": busy,
            "cold_start_hold": cold_start_hold,
            "show_onboarding_panel": show_onboarding_panel,
            "metadata_imported": bool(state.get("metadata_imported")),
            "artwork_imported": bool(state.get("artwork_imported")),
            "needs_artwork": needs_artwork,
            "keep_quark_copy": bool(state.get("keep_quark_copy")),
            "share_url": configured_share_url,
            "source_type": configured_source_type,
            "selected_version": state.get("selected_version"),
            "has_share_password": bool((settings.seed_bundle_share_password or "").strip()),
            "manifest": (
                {
                    "version": state.get("manifest_version"),
                    "generated_at": state.get("manifest_generated_at"),
                    "label": state.get("manifest_label"),
                }
                if state.get("manifest_version")
                else None
            ),
            "phase": live_phase,
            "progress": live_progress,
            "last_summary": state.get("last_summary"),
            "last_error": state.get("last_error"),
            "deferred_at": state.get("deferred_at"),
            "completed_at": state.get("completed_at"),
            "updated_at": state.get("updated_at"),
            "quark": quark_profile,
        }

    async def inspect_source(
        self,
        session: AsyncSession,
        *,
        share_url: str | None = None,
        share_password: str | None = None,
        adapter: DirectQuarkAdapter | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        settings = await get_effective_settings(session)
        resolved_url = resolve_seed_share_url(settings, share_url)
        if not resolved_url:
            raise SeedBundleError("尚未配置种子数据包链接，请先填入夸克公开分享链接或 HTTP 直链目录")
        source_type, canonical_url = classify_seed_source_url(resolved_url)
        quark_profile = (
            await query_quark_member_summary(settings)
            if source_type == "quark" and adapter is None
            else None
        )
        free_bytes = (
            int(quark_profile["free_bytes"])
            if quark_profile and quark_profile.get("configured") and quark_profile.get("total_bytes", 0) > 0
            else None
        )
        inspection = await inspect_seed_source(
            settings,
            share_url=canonical_url,
            share_password=share_password,
            fetch_manifest=True,
            adapter=adapter,
            http_transport=http_transport,
        )
        dl_dir = seed_downloads_dir(settings)
        media_root = Path(settings.media_library_path)
        local_dl_free = get_local_free_bytes(dl_dir)
        local_media_free = get_local_free_bytes(media_root)
        same_fs = _paths_same_filesystem(dl_dir, media_root)
        return {
            **inspection.to_public_dict(
                free_bytes=free_bytes,
                local_download_free_bytes=local_dl_free,
                local_media_free_bytes=local_media_free,
                local_same_fs=same_fs,
            ),
            **({"quark": quark_profile} if quark_profile is not None else {}),
        }

    async def update_source(
        self,
        session: AsyncSession,
        *,
        share_url: str,
        share_password: str = "",
        actor: str = "admin",
    ) -> dict[str, Any]:
        cleaned = (share_url or "").strip()
        source_type: SeedSourceType | None = None
        if cleaned:
            source_type, cleaned = classify_seed_source_url(cleaned)

        clean_pwd = "" if source_type == "http" else (share_password or "").strip()
        for key, value in (
            ("seed_bundle_share_url", cleaned),
            ("seed_bundle_share_password", clean_pwd),
        ):
            row = await session.get(SystemSetting, key)
            if row is None:
                row = SystemSetting(key=key, value=value, is_secret=False)
                session.add(row)
            else:
                row.value = value
                row.is_secret = False
        await record_audit_log(
            session,
            actor=actor,
            action="seed_bootstrap.source_updated",
            detail={
                "share_url": cleaned,
                "source_type": source_type,
                "has_password": bool(clean_pwd),
            },
        )
        await session.flush()
        return {
            "ok": True,
            "share_url": cleaned,
            "source_type": source_type,
            "has_password": bool(clean_pwd),
        }

    async def record_decision(
        self,
        session: AsyncSession,
        *,
        action: Literal["defer", "skip_self_scrape", "reset"],
        actor: str = "admin",
    ) -> dict[str, Any]:
        if await self.is_busy():
            raise SeedBundleError("当前有种子包下载任务正在执行，请先取消后再变更状态")
        state = await ensure_seed_bootstrap_state(session)
        if action == "defer":
            state["decision"] = "deferred" if not state.get("metadata_imported") else "partial_metadata_only"
            state["deferred_at"] = _now_iso()
            state["phase"] = "已延后下载，可随时在首页或设置中一键继续"
            msg = "已选择「后续再下载」种子数据包，自动刮削任务将继续暂缓等待"
        elif action == "skip_self_scrape":
            state["decision"] = "skipped_self_scrape"
            state["phase"] = "已跳过种子包，交由系统自行刮削"
            state["last_error"] = None
            msg = "已选择「不下载，自行刮削」，日常定时刮削任务将按配置自动启动"
        else:
            item_count = await _real_media_item_count(session)
            state["decision"] = "pending" if item_count == 0 else "deferred"
            state["phase"] = "已重新打开种子包引导"
            state["last_error"] = None
            msg = "已重置种子包引导状态"

        await save_seed_bootstrap_state(session, state)
        await record_audit_log(
            session,
            actor=actor,
            action=f"seed_bootstrap.decision.{action}",
            detail={"decision": state["decision"]},
        )
        await add_event(
            session,
            level="info",
            module="catalog",
            event_type=f"seed_bootstrap.{action}",
            message=msg,
            detail={"decision": state["decision"]},
        )
        await session.flush()
        return await self.get_status(session, include_quark_profile=False)

    async def start_background_import(
        self,
        session: AsyncSession,
        *,
        mode: SeedImportMode = "full",
        keep_quark_copy: bool = False,
        share_url: str | None = None,
        share_password: str | None = None,
        publish: bool = True,
        actor: str = "admin",
    ) -> dict[str, Any]:
        """Validate prerequisites and launch seed download & import asynchronously."""
        settings = await get_effective_settings(session)
        resolved_url = resolve_seed_share_url(settings, share_url)
        if not resolved_url:
            raise SeedBundleError(
                "尚未配置种子数据包链接，请先填入夸克公开分享文件夹链接或 HTTP/HTTPS 直链目录"
            )
        source_type, resolved_url = classify_seed_source_url(resolved_url)
        if source_type == "quark":
            if settings.quark_adapter_mode == "direct" and not settings.quark_cookie:
                raise SeedBundleError("请先通过夸克 App 扫码登录夸克网盘，再下载种子数据包")
            if settings.quark_adapter_mode == "mock":
                raise SeedBundleError(
                    "当前运行在 mock 沙盒模式，请切换 QUARK_ADAPTER_MODE=direct 后使用夸克种子包下载，或改用 HTTP 直链目录源"
                )

        async with self._lock:
            if await self.is_busy():
                raise SeedBundleError("已有快照或种子包任务正在执行，请稍后再试")

            state = await ensure_seed_bootstrap_state(session)
            previous_decision = state["decision"]
            state["decision"] = "downloading"
            state["mode"] = mode
            state["keep_quark_copy"] = bool(keep_quark_copy) if source_type == "quark" else False
            state["share_url"] = resolved_url
            state["last_error"] = None
            state["phase"] = (
                "正在连接 HTTP 直链种子目录并校验清单…"
                if source_type == "http"
                else "正在连接夸克分享目录并校验清单…"
            )
            state["progress"] = {
                "stage": "inspecting",
                "percent": None,
                "current_step": "校验源与版本清单",
                "current_target": resolved_url,
                "processed_items": 0,
                "total_items": 0,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "speed_bps": 0,
                "eta_seconds": None,
                "extracted_files": 0,
                "total_extract_files": 0,
                "details": {"source_type": source_type, "share_url": resolved_url},
                "steps": [],
            }
            await save_seed_bootstrap_state(session, state)
            await record_audit_log(
                session,
                actor=actor,
                action="seed_bootstrap.started",
                detail={
                    "mode": mode,
                    "keep_quark_copy": bool(keep_quark_copy),
                    "share_url": resolved_url,
                },
            )
            await session.commit()

            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._live_phase = state["phase"]
            self._live_progress = dict(state["progress"])

            task = asyncio.create_task(
                self.run_import_pipeline(
                    mode=mode,
                    keep_quark_copy=bool(keep_quark_copy),
                    share_url=resolved_url,
                    share_password=share_password,
                    publish=publish,
                    actor=actor,
                    previous_decision=previous_decision,
                    cancel_event=cancel_event,
                )
            )
            self._active_task = task

            def _cleanup(_t: asyncio.Task) -> None:
                if self._active_task is _t:
                    self._active_task = None
                    self._cancel_event = None
                    self._live_progress = None
                    self._live_phase = ""

            task.add_done_callback(_cleanup)

        return await self.get_status(session, include_quark_profile=False)

    async def cancel_import(
        self,
        session: AsyncSession,
        *,
        cleanup_temp: bool = False,
        actor: str = "admin",
    ) -> dict[str, Any]:
        if self._cancel_event is not None:
            self._cancel_event.set()
        task = self._active_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)

        state = await ensure_seed_bootstrap_state(session)
        settings = await get_effective_settings(session)

        if cleanup_temp:
            # Clean local .part files and any tracked temporary Quark fids.
            dl_dir = seed_downloads_dir(settings)
            for part in dl_dir.glob("*.part"):
                with suppress(OSError):
                    part.unlink()
            active_fids = list(state.get("active_temp_fids") or [])
            if active_fids and settings.quark_cookie and settings.quark_adapter_mode == "direct":
                adapter = DirectQuarkAdapter(settings)
                try:
                    for fid in active_fids:
                        with suppress(Exception):
                            await adapter.delete_personal_file(None, str(fid))
                finally:
                    await adapter.aclose()
            state["active_temp_fids"] = []

        if state["decision"] == "downloading":
            state["decision"] = (
                "partial_metadata_only" if state.get("metadata_imported") else "deferred"
            )
        state["phase"] = (
            "已取消下载并清理临时文件"
            if cleanup_temp
            else "已暂停下载（保留断点续传缓存，随时可继续）"
        )
        await save_seed_bootstrap_state(session, state)
        await _clear_live_progress()
        await record_audit_log(
            session,
            actor=actor,
            action="seed_bootstrap.cancelled",
            detail={"cleanup_temp": cleanup_temp},
        )
        await session.flush()
        return await self.get_status(session, include_quark_profile=False)

    async def run_import_pipeline(
        self,
        *,
        mode: SeedImportMode = "full",
        keep_quark_copy: bool = False,
        share_url: str | None = None,
        share_password: str | None = None,
        publish: bool = True,
        actor: str = "admin",
        previous_decision: str = "pending",
        cancel_event: asyncio.Event | None = None,
        on_update: Any = None,
        adapter_override: DirectQuarkAdapter | None = None,
        http_transport_override: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        """Execute the complete seed bundle download, verification, import, extraction, and publish pipeline.

        Can run either as an API background task or synchronously inside the CLI installer.
        """
        factory = get_session_factory()
        redis = await get_redis_client()
        lease: RedisLease | None = None
        if redis is not None:
            try:
                candidate_lease = RedisLease(
                    redis, SEED_BOOTSTRAP_LEASE_KEY, ttl=300, allow_local=True
                )
                if await candidate_lease.acquire():
                    lease = candidate_lease
                else:
                    raise SeedBundleError("已有其他快照或种子包任务正在执行，请稍后再试")
            except LeaseUnavailable:
                lease = None

        keepalive_cm = lease.keepalive() if lease is not None else None
        if keepalive_cm is not None:
            await keepalive_cm.__aenter__()

        step_states: list[dict[str, str]] = [
            {"key": "inspect", "label": "校验源与版本清单", "status": "active", "summary": ""},
        ]

        def _init_pipeline_steps(*, has_meta: bool, has_art: bool, do_publish: bool) -> None:
            step_states.clear()
            step_states.append({"key": "inspect", "label": "校验源与版本清单", "status": "done", "summary": ""})
            if has_meta:
                step_states.append({"key": "metadata_download", "label": "下载元数据包", "status": "pending", "summary": ""})
                step_states.append({"key": "metadata_audit", "label": "零敏感安全审计", "status": "pending", "summary": ""})
                step_states.append({"key": "metadata_import", "label": "导入目录与搜索索引", "status": "pending", "summary": ""})
            if has_art:
                step_states.append({"key": "artwork_download", "label": "下载预缓存图片包", "status": "pending", "summary": ""})
                step_states.append({"key": "artwork_extract", "label": "解压海报与剧照", "status": "pending", "summary": ""})
            if do_publish:
                step_states.append({"key": "publish", "label": "生成 STRM/NFO 与刷新 Emby", "status": "pending", "summary": ""})

        def _set_step(key: str, status: str, summary: str | None = None) -> None:
            for item in step_states:
                if item["key"] == key:
                    item["status"] = status
                    if summary is not None:
                        item["summary"] = summary
                    break

        def _calc_percent(done: int, total: int) -> int | None:
            if total <= 0:
                return None
            return max(0, min(100, int(round((done / total) * 100))))

        async def _update_progress(
            phase: str,
            *,
            stage: str,
            percent: int | None = None,
            current_step: str = "",
            current_target: str = "",
            processed_items: int = 0,
            total_items: int = 0,
            downloaded: int = 0,
            total: int = 0,
            speed_bps: float = 0.0,
            eta_seconds: int | None = None,
            extracted_files: int = 0,
            total_extract_files: int = 0,
            details: dict[str, Any] | None = None,
            persist: bool = False,
        ) -> None:
            eff_percent = percent
            if eff_percent is None:
                if stage.startswith("downloading") and total > 0:
                    eff_percent = _calc_percent(downloaded, total)
                elif total_items > 0:
                    eff_percent = _calc_percent(processed_items, total_items)
                elif total_extract_files > 0:
                    eff_percent = _calc_percent(extracted_files, total_extract_files)
            prog = {
                "stage": stage,
                "percent": eff_percent,
                "current_step": current_step,
                "current_target": current_target,
                "processed_items": int(processed_items),
                "total_items": int(total_items),
                "downloaded_bytes": int(downloaded),
                "total_bytes": int(total),
                "speed_bps": int(round(speed_bps)),
                "eta_seconds": eta_seconds,
                "extracted_files": int(extracted_files),
                "total_extract_files": int(total_extract_files),
                "details": dict(details or {}),
                "steps": [dict(s) for s in step_states],
            }
            self._live_phase = phase
            self._live_progress = prog
            await _publish_live_progress(prog, phase)
            if on_update is not None:
                res = on_update(phase, prog)
                if asyncio.iscoroutine(res):
                    await res
            if persist:
                async with factory() as db:
                    st = await ensure_seed_bootstrap_state(db)
                    st["phase"] = phase
                    st["progress"] = prog
                    await save_seed_bootstrap_state(db, st)
                    await db.commit()

        async def _track_temp_fid(fid: str, *, add: bool) -> None:
            async with factory() as db:
                st = await ensure_seed_bootstrap_state(db)
                fids = [str(x) for x in (st.get("active_temp_fids") or [])]
                if add and fid not in fids:
                    fids.append(fid)
                elif not add and fid in fids:
                    fids.remove(fid)
                st["active_temp_fids"] = fids
                await save_seed_bootstrap_state(db, st)
                await db.commit()

        owned_adapter = False
        adapter: DirectQuarkAdapter | None = adapter_override
        try:
            async with factory() as db:
                settings = await get_effective_settings(db)
                resolved_url = resolve_seed_share_url(settings, share_url)
                if not resolved_url:
                    raise SeedBundleError(
                        "尚未配置种子数据包链接，请先填入夸克公开分享文件夹链接或 HTTP/HTTPS 直链目录"
                    )
                source_type, resolved_url = classify_seed_source_url(resolved_url)
                st = await ensure_seed_bootstrap_state(db)
                st["decision"] = "downloading"
                st["mode"] = mode
                st["keep_quark_copy"] = bool(keep_quark_copy) if source_type == "quark" else False
                st["share_url"] = resolved_url
                st["last_error"] = None
                await save_seed_bootstrap_state(db, st)
                await db.commit()

            if source_type == "quark" and adapter is None:
                adapter = DirectQuarkAdapter(settings)
                owned_adapter = True

            await _update_progress(
                "正在读取 HTTP 直链种子目录与版本清单…"
                if source_type == "http"
                else "正在读取夸克分享目录与版本清单…",
                stage="inspecting",
                current_step="校验源与版本清单",
                current_target=resolved_url,
                details={"source_type": source_type, "share_url": resolved_url},
                persist=True,
            )
            inspection: SeedInspection = await inspect_seed_source(
                settings,
                share_url=resolved_url,
                share_password=share_password,
                fetch_manifest=True,
                adapter=adapter,
                http_transport=http_transport_override,
            )

            need_meta = mode in {"full", "metadata_only"}
            need_art = mode in {"full", "artwork_only"}
            if need_meta and inspection.metadata_entry is None:
                raise SeedBundleError("种子包目录中缺少目录元数据包（.swsnap.gz）")
            if need_art and inspection.artwork_entry is None:
                if mode == "artwork_only":
                    raise SeedBundleError("种子包目录中暂未提供预缓存图片包（.swart.tar）")
                need_art = False

            _init_pipeline_steps(has_meta=need_meta, has_art=need_art, do_publish=publish)
            _set_step(
                "inspect",
                "done",
                inspection.selected_version
                or ("HTTP 直链" if inspection.source_type == "http" else "夸克分享"),
            )

            # Persist manifest & version metadata
            async with factory() as db:
                st = await ensure_seed_bootstrap_state(db)
                st["share_url"] = inspection.share_url
                st["selected_version"] = inspection.selected_version
                if inspection.manifest is not None:
                    st["manifest_version"] = inspection.manifest.version
                    st["manifest_generated_at"] = inspection.manifest.generated_at
                    st["manifest_label"] = inspection.manifest.label
                await save_seed_bootstrap_state(db, st)
                await db.commit()

            dl_dir = seed_downloads_dir(settings)
            summary: dict[str, Any] = {
                "mode": mode,
                "source_type": inspection.source_type,
                "selected_version": inspection.selected_version,
                "artwork_version": inspection.artwork_version,
                "share_url": inspection.share_url,
                "metadata_imported": None,
                "artwork_extracted": None,
                "published": None,
                "retained_quark_fids": [],
            }

            def _versioned_download_path(entry_obj: Any) -> Path:
                ver_tag = str(getattr(entry_obj, "version_label", None) or "").strip()
                if ver_tag:
                    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "_", ver_tag)
                    return dl_dir / f"{safe_ver}__{entry_obj.filename}"
                return dl_dir / entry_obj.filename

            metadata_just_imported = False
            published_done = False
            artwork_soft_error: str | None = None

            async def _run_publish_step() -> None:
                nonlocal published_done
                if not publish or published_done:
                    return
                _set_step("publish", "active", "准备生成")
                await _update_progress(
                    "正在按当前环境生成 STRM/NFO 并通知 Emby 刷新媒体库…",
                    stage="publishing",
                    current_step="生成 STRM/NFO 与刷新 Emby",
                    current_target="正在扫描待发布影视目录…",
                    persist=True,
                )

                async def _publish_progress_cb(info: dict[str, Any]) -> None:
                    done_works = int(info.get("processed") or 0)
                    total_works = int(info.get("total") or 0)
                    pct = _calc_percent(done_works, total_works)
                    cur_dir = str(info.get("current_dir") or "")
                    _set_step(
                        "publish",
                        "active",
                        f"{pct}% · {done_works:,}/{total_works:,}"
                        if pct is not None
                        else f"{done_works:,} 部",
                    )
                    await _update_progress(
                        f"正在生成本地媒体库（{done_works:,}/{total_works:,} 部作品）"
                        if total_works > 0
                        else "正在生成本地媒体库…",
                        stage="publishing",
                        percent=pct,
                        current_step="生成 STRM/NFO 与刷新 Emby",
                        current_target=cur_dir or "STRM/",
                        processed_items=done_works,
                        total_items=total_works,
                        details={
                            "current_dir": cur_dir,
                            "movies": int(info.get("movies") or 0),
                            "shows": int(info.get("shows") or 0),
                            "episodes": int(info.get("episodes") or 0),
                            "strm_files": int(info.get("strm_files") or 0),
                            "nfo_files": int(info.get("nfo_files") or 0),
                        },
                    )

                async with factory() as db:
                    eff_settings = await get_effective_settings(db)
                    gen = CatalogGenerator(db, eff_settings)
                    gen_res = await gen.generate_all(
                        fetch_episode_metadata=False,
                        preserve_artwork=True,
                        download_artwork=False,
                        progress_cb=_publish_progress_cb,
                    )
                    await db.commit()
                    summary["published"] = {
                        "strm_files": gen_res.strm_files,
                        "nfo_files": gen_res.nfo_files,
                        "paths": len(gen_res.paths),
                    }
                    # Invalidate dashboard catalog stats cache immediately so homepage reflects new library counts.
                    with suppress(Exception):
                        from apps.api.routes.dashboard import invalidate_catalog_cache

                        invalidate_catalog_cache(Path(eff_settings.media_library_path))
                    emby = EmbyClient(eff_settings)
                    if emby.enabled:
                        await _update_progress(
                            "STRM/NFO 已生成，正在同步 Emby 媒体库并触发刷新…",
                            stage="publishing",
                            percent=99,
                            current_step="生成 STRM/NFO 与刷新 Emby",
                            current_target="同步 Emby 媒体库并刷新扫描",
                            details={
                                "movies": gen_res.movies,
                                "shows": gen_res.shows,
                                "episodes": gen_res.episodes,
                                "strm_files": gen_res.strm_files,
                                "nfo_files": gen_res.nfo_files,
                            },
                        )
                        try:
                            await emby.ensure_default_libraries(refresh=False)
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "Emby default library check after seed bootstrap failed",
                                exc_info=True,
                            )
                        try:
                            await emby.refresh_library()
                        except Exception:  # noqa: BLE001
                            logger.warning("Emby refresh after seed bootstrap failed", exc_info=True)
                published_done = True
                _set_step("publish", "done", f"STRM {gen_res.strm_files:,} 个")

            # 1) Metadata snapshot package
            if need_meta and inspection.metadata_entry is not None:
                meta_entry = inspection.metadata_entry
                meta_path = _versioned_download_path(meta_entry)
                ver_hint = f"（{meta_entry.version_label}）" if meta_entry.version_label else ""
                _set_step("metadata_download", "active", "准备中")
                meta_dl_details = {
                    "source_type": inspection.source_type,
                    "version": meta_entry.version_label or inspection.selected_version or "",
                    "filename": meta_entry.filename,
                }
                await _update_progress(
                    f"正在直链下载元数据包 {meta_entry.filename}{ver_hint}…"
                    if inspection.source_type == "http"
                    else f"正在转存并下载元数据包 {meta_entry.filename}{ver_hint}…",
                    stage="downloading_metadata",
                    current_step="下载元数据包",
                    current_target=f"{meta_entry.version_label}/{meta_entry.filename}"
                    if meta_entry.version_label
                    else meta_entry.filename,
                    total=meta_entry.size_bytes,
                    details=meta_dl_details,
                    persist=True,
                )

                async def _meta_dl_cb(done: int, total: int, speed: float, eta: int | None) -> None:
                    pct = _calc_percent(done, total)
                    _set_step("metadata_download", "active", f"{pct}%" if pct is not None else "下载中")
                    await _update_progress(
                        f"正在下载元数据包 {meta_entry.filename}{ver_hint}",
                        stage="downloading_metadata",
                        percent=pct,
                        current_step="下载元数据包",
                        current_target=f"{meta_entry.version_label}/{meta_entry.filename}"
                        if meta_entry.version_label
                        else meta_entry.filename,
                        downloaded=done,
                        total=total,
                        speed_bps=speed,
                        eta_seconds=eta,
                        details=meta_dl_details,
                    )

                if inspection.source_type == "http":
                    meta_file = await download_http_seed_file(
                        entry=meta_entry,
                        dest_path=meta_path,
                        progress_cb=_meta_dl_cb,
                        cancel_event=cancel_event,
                        transport=http_transport_override,
                    )
                    retained_meta_fid = None
                else:
                    assert adapter is not None
                    meta_file, retained_meta_fid = await download_quark_seed_file(
                        adapter,
                        settings,
                        pwd_id=inspection.pwd_id,
                        stoken=inspection.stoken,
                        entry=meta_entry,
                        dest_path=meta_path,
                        keep_quark_copy=keep_quark_copy,
                        check_space=True,
                        progress_cb=_meta_dl_cb,
                        on_temp_fid_created=lambda fid: _track_temp_fid(fid, add=True),
                        on_temp_fid_deleted=lambda fid: _track_temp_fid(fid, add=False),
                        cancel_event=cancel_event,
                    )
                if retained_meta_fid:
                    summary["retained_quark_fids"].append(retained_meta_fid)
                _set_step(
                    "metadata_download",
                    "done",
                    f"{round(meta_entry.size_bytes / (1024 * 1024), 1)} MB"
                    if meta_entry.size_bytes
                    else "已完成",
                )

                expected_audit_lines = 0
                if inspection.manifest and inspection.manifest.counts:
                    expected_audit_lines = sum(
                        int(inspection.manifest.counts.get(k) or 0)
                        for k in SNAPSHOT_RECORD_LABELS
                    )
                _set_step("metadata_audit", "active", "扫描中")
                await _update_progress(
                    "正在对元数据包执行零敏感信息安全审计…",
                    stage="auditing_metadata",
                    percent=0 if expected_audit_lines > 0 else None,
                    current_step="零敏感安全审计",
                    current_target=meta_entry.filename,
                    processed_items=0,
                    total_items=expected_audit_lines,
                    details={"filename": meta_entry.filename},
                    persist=True,
                )

                loop = asyncio.get_running_loop()
                audit_tasks: list[asyncio.Task[Any]] = []

                def _audit_progress_sync(lines_scanned: int, cur_rtype: str) -> None:
                    pct = _calc_percent(lines_scanned, expected_audit_lines)
                    lbl = SNAPSHOT_RECORD_LABELS.get(cur_rtype, cur_rtype or "校验记录")
                    _set_step("metadata_audit", "active", f"{pct}%" if pct is not None else f"{lines_scanned:,} 行")

                    async def _push() -> None:
                        await _update_progress(
                            f"正在执行零敏感安全审计（已扫描 {lines_scanned:,} 行）…",
                            stage="auditing_metadata",
                            percent=pct,
                            current_step="零敏感安全审计",
                            current_target=f"{lbl}（{cur_rtype}）" if cur_rtype else meta_entry.filename,
                            processed_items=lines_scanned,
                            total_items=expected_audit_lines,
                            details={
                                "filename": meta_entry.filename,
                                "lines_scanned": lines_scanned,
                                "current_type": lbl,
                            },
                        )

                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(lambda: audit_tasks.append(asyncio.create_task(_push())))

                audit = await asyncio.to_thread(
                    audit_snapshot_archive,
                    meta_file,
                    forbidden_literals=[],
                    progress_cb=_audit_progress_sync,
                )
                if audit_tasks:
                    await asyncio.gather(*audit_tasks, return_exceptions=True)
                if not audit.passed:
                    meta_file.unlink(missing_ok=True)
                    sample_rules = sorted({f.rule for f in audit.findings})[:5]
                    raise SeedBundleError(
                        f"元数据包安全脱敏审计未通过（{', '.join(sample_rules)}），已拒绝导入并删除"
                    )
                _set_step("metadata_audit", "done", f"{audit.lines_scanned:,} 行通过")

                import_expected = {
                    k: int(audit.record_counts.get(k) or 0)
                    for k in SNAPSHOT_RECORD_LABELS
                }
                import_total = sum(import_expected.values())
                _set_step("metadata_import", "active", "0%")
                await _update_progress(
                    "安全审计通过，正在导入影视目录与搜索索引…",
                    stage="importing_metadata",
                    percent=0 if import_total > 0 else None,
                    current_step="导入目录与搜索索引",
                    current_target="准备写入数据库…",
                    processed_items=0,
                    total_items=import_total,
                    details={
                        "tables": {
                            k: {
                                "label": SNAPSHOT_RECORD_LABELS[k],
                                "processed": 0,
                                "inserted": 0,
                                "total": import_expected[k],
                            }
                            for k in SNAPSHOT_RECORD_LABELS
                        }
                    },
                    persist=True,
                )

                async def _import_progress_cb(info: dict[str, Any]) -> None:
                    done_rows = int(info.get("processed") or 0)
                    total_rows = int(info.get("total") or import_total)
                    pct = _calc_percent(done_rows, total_rows)
                    cur_label = str(info.get("current_label") or "目录数据")
                    cur_sample = str(info.get("current_sample") or "")
                    target_text = f"{cur_label} · {cur_sample}" if cur_sample else cur_label
                    _set_step(
                        "metadata_import",
                        "active",
                        f"{pct}% · {cur_label}" if pct is not None else cur_label,
                    )
                    await _update_progress(
                        f"正在导入{cur_label}（{done_rows:,}/{total_rows:,}）"
                        if total_rows > 0
                        else f"正在导入{cur_label}（已处理 {done_rows:,} 条）",
                        stage="importing_metadata",
                        percent=pct,
                        current_step="导入目录与搜索索引",
                        current_target=target_text,
                        processed_items=done_rows,
                        total_items=total_rows,
                        details={
                            "current_type": str(info.get("current_type") or ""),
                            "current_label": cur_label,
                            "current_sample": cur_sample,
                            "tables": info.get("tables") or {},
                        },
                    )

                async with factory() as db:
                    imported_counts = await import_catalog_snapshot(
                        db,
                        meta_file,
                        import_search_index=True,
                        expected_counts=import_expected,
                        progress_cb=_import_progress_cb,
                    )
                    st = await ensure_seed_bootstrap_state(db)
                    st["metadata_imported"] = True
                    await save_seed_bootstrap_state(db, st)
                    await db.commit()
                summary["metadata_imported"] = imported_counts
                metadata_just_imported = True
                _set_step(
                    "metadata_import",
                    "done",
                    f"作品 {imported_counts.get('media_item', 0):,} 部",
                )
                # Remove local downloaded snapshot once imported cleanly.
                with suppress(OSError):
                    meta_file.unlink()

            # 2) Pre-cached artwork archive
            if need_art and inspection.artwork_entry is not None:
                art_entry = inspection.artwork_entry
                art_path = _versioned_download_path(art_entry)
                art_ver_hint = f"（{art_entry.version_label}）" if art_entry.version_label else ""

                # Pre-check local disk space before downloading the large artwork archive.
                # In full mode where metadata was already imported, degrade gracefully so
                # STRM/NFO publication and Emby refresh still complete instead of leaving an empty library.
                try:
                    check_local_disk_space_for_entry(
                        entry=art_entry,
                        dest_path=art_path,
                        media_root=Path(settings.media_library_path),
                        include_extract=True,
                    )
                except InsufficientLocalSpaceError as space_exc:
                    if mode == "full" and metadata_just_imported:
                        artwork_soft_error = str(space_exc)
                        _set_step("artwork_download", "skipped", "本机空间不足")
                        _set_step("artwork_extract", "skipped", "待空间就绪")
                        logger.warning(
                            "Skipping artwork package in full bootstrap due to local disk space; proceeding to publish metadata: %s",
                            artwork_soft_error,
                        )
                        need_art = False
                    else:
                        raise

            if need_art and inspection.artwork_entry is not None:
                art_entry = inspection.artwork_entry
                art_path = _versioned_download_path(art_entry)
                art_ver_hint = f"（{art_entry.version_label}）" if art_entry.version_label else ""
                _set_step("artwork_download", "active", "准备中")
                art_dl_details = {
                    "source_type": inspection.source_type,
                    "version": art_entry.version_label or inspection.selected_version or "",
                    "filename": art_entry.filename,
                }
                await _update_progress(
                    f"正在直链下载预缓存图片包 {art_entry.filename}{art_ver_hint}…"
                    if inspection.source_type == "http"
                    else f"正在转存并下载预缓存图片包 {art_entry.filename}{art_ver_hint}…",
                    stage="downloading_artwork",
                    current_step="下载预缓存图片包",
                    current_target=f"{art_entry.version_label}/{art_entry.filename}"
                    if art_entry.version_label
                    else art_entry.filename,
                    total=art_entry.size_bytes,
                    details=art_dl_details,
                    persist=True,
                )

                async def _art_dl_cb(done: int, total: int, speed: float, eta: int | None) -> None:
                    pct = _calc_percent(done, total)
                    _set_step("artwork_download", "active", f"{pct}%" if pct is not None else "下载中")
                    await _update_progress(
                        f"正在下载预缓存图片包 {art_entry.filename}{art_ver_hint}",
                        stage="downloading_artwork",
                        percent=pct,
                        current_step="下载预缓存图片包",
                        current_target=f"{art_entry.version_label}/{art_entry.filename}"
                        if art_entry.version_label
                        else art_entry.filename,
                        downloaded=done,
                        total=total,
                        speed_bps=speed,
                        eta_seconds=eta,
                        details=art_dl_details,
                    )

                try:
                    if inspection.source_type == "http":
                        art_file = await download_http_seed_file(
                            entry=art_entry,
                            dest_path=art_path,
                            media_root=Path(settings.media_library_path),
                            progress_cb=_art_dl_cb,
                            cancel_event=cancel_event,
                            transport=http_transport_override,
                        )
                        retained_art_fid = None
                    else:
                        assert adapter is not None
                        art_file, retained_art_fid = await download_quark_seed_file(
                            adapter,
                            settings,
                            pwd_id=inspection.pwd_id,
                            stoken=inspection.stoken,
                            entry=art_entry,
                            dest_path=art_path,
                            keep_quark_copy=keep_quark_copy,
                            check_space=True,
                            progress_cb=_art_dl_cb,
                            on_temp_fid_created=lambda fid: _track_temp_fid(fid, add=True),
                            on_temp_fid_deleted=lambda fid: _track_temp_fid(fid, add=False),
                            cancel_event=cancel_event,
                        )
                    if retained_art_fid:
                        summary["retained_quark_fids"].append(retained_art_fid)
                    _set_step(
                        "artwork_download",
                        "done",
                        f"{round(art_entry.size_bytes / (1024 * 1024 * 1024), 2)} GB"
                        if art_entry.size_bytes >= 1024 * 1024 * 1024
                        else f"{round(art_entry.size_bytes / (1024 * 1024), 1)} MB",
                    )

                    _set_step("artwork_extract", "active", "统计图片数…")
                    await _update_progress(
                        "图片包校验通过，正在安全解压海报、背景图与剧照到本地目录…",
                        stage="extracting_artwork",
                        current_step="解压海报与剧照",
                        current_target=art_entry.filename,
                        persist=True,
                    )

                    async def _extract_detail_cb(info: dict[str, Any]) -> None:
                        done_files = int(info.get("processed") or 0)
                        total_files = int(info.get("total") or 0)
                        pct = _calc_percent(done_files, total_files)
                        cur_dir = str(info.get("current_dir") or "")
                        cur_file = str(info.get("current_file") or "")
                        target_dir = f"{cur_dir}/{cur_file}".strip("/") if cur_dir else cur_file
                        _set_step("artwork_extract", "active", f"{pct}%" if pct is not None else f"{done_files:,} 张")
                        await _update_progress(
                            f"正在解压本地图片（{done_files:,}/{total_files:,}）",
                            stage="extracting_artwork",
                            percent=pct,
                            current_step="解压海报与剧照",
                            current_target=target_dir or art_entry.filename,
                            processed_items=done_files,
                            total_items=total_files,
                            extracted_files=done_files,
                            total_extract_files=total_files,
                            details={
                                "current_dir": cur_dir,
                                "current_file": cur_file,
                                "extracted": int(info.get("extracted") or 0),
                                "skipped_existing": int(info.get("skipped_existing") or 0),
                                "episode_thumbs_extracted": int(info.get("episode_thumbs_extracted") or 0),
                            },
                        )

                    async with factory() as db:
                        extract_res = await extract_artwork_archive(
                            db,
                            settings,
                            art_file,
                            detail_cb=_extract_detail_cb,
                            cancel_event=cancel_event,
                        )
                        st = await ensure_seed_bootstrap_state(db)
                        st["artwork_imported"] = True
                        await save_seed_bootstrap_state(db, st)
                        await db.commit()
                    summary["artwork_extracted"] = extract_res.to_dict()
                    _set_step("artwork_extract", "done", f"写入 {extract_res.extracted:,} 张")
                    with suppress(OSError):
                        art_file.unlink()
                except asyncio.CancelledError:
                    raise
                except Exception as art_exc:  # noqa: BLE001
                    if mode == "full" and metadata_just_imported:
                        artwork_soft_error = redact_text(str(art_exc) or type(art_exc).__name__)[:360]
                        logger.warning(
                            "Artwork stage failed after metadata import; falling back to publish metadata first: %s",
                            artwork_soft_error,
                        )
                        _set_step("artwork_extract", "skipped", "失败待重试")
                    else:
                        raise

            # 3) Local STRM/NFO publication + Emby library setup & refresh
            await _run_publish_step()

            # 4) Finalize state
            async with factory() as db:
                st = await ensure_seed_bootstrap_state(db)
                both_done = bool(st.get("metadata_imported") and st.get("artwork_imported"))
                if artwork_soft_error:
                    summary["artwork_error"] = artwork_soft_error
                    st["decision"] = "partial_metadata_only"
                    st["completed_at"] = _now_iso()
                    final_phase = "元数据包已导入并完成 STRM/NFO 建库（图片包未完成，可稍后补下载）"
                    st["last_error"] = f"图片包未完成：{artwork_soft_error}"
                elif both_done or (mode == "full" and not need_art):
                    st["decision"] = "completed"
                    st["completed_at"] = _now_iso()
                    final_phase = "种子数据包导入并建库完成！"
                    st["last_error"] = None
                elif st.get("metadata_imported"):
                    st["decision"] = "partial_metadata_only"
                    st["completed_at"] = _now_iso()
                    final_phase = "元数据包导入完成（预缓存图片包可随时补下载）"
                    st["last_error"] = None
                else:
                    st["decision"] = "completed"
                    st["completed_at"] = _now_iso()
                    final_phase = "预缓存图片包解压完成！"
                    st["last_error"] = None
                st["phase"] = final_phase
                st["last_summary"] = summary
                st["progress"] = {
                    "stage": "completed",
                    "percent": 100,
                    "current_step": "全部完成",
                    "current_target": "",
                    "processed_items": 0,
                    "total_items": 0,
                    "downloaded_bytes": 0,
                    "total_bytes": 0,
                    "speed_bps": 0,
                    "eta_seconds": 0,
                    "extracted_files": (
                        summary["artwork_extracted"]["extracted"]
                        if summary.get("artwork_extracted")
                        else 0
                    ),
                    "total_extract_files": (
                        summary["artwork_extracted"]["extracted"]
                        if summary.get("artwork_extracted")
                        else 0
                    ),
                    "details": {},
                    "steps": [dict(s) for s in step_states],
                }
                await save_seed_bootstrap_state(db, st)
                await record_audit_log(
                    db,
                    actor=actor,
                    action="seed_bootstrap.completed",
                    detail={"mode": mode, "summary": summary},
                )
                await add_event(
                    db,
                    level="info",
                    module="catalog",
                    event_type="seed_bootstrap.completed",
                    message=final_phase,
                    detail={"mode": mode, "summary": summary},
                )
                await db.commit()

            await _clear_live_progress()
            return summary

        except asyncio.CancelledError:
            async with factory() as db:
                st = await ensure_seed_bootstrap_state(db)
                st["decision"] = (
                    "partial_metadata_only" if st.get("metadata_imported") else "deferred"
                )
                st["phase"] = "下载已暂停，支持随时断点续传"
                await save_seed_bootstrap_state(db, st)
                await db.commit()
            await _clear_live_progress()
            raise
        except Exception as exc:  # noqa: BLE001
            err_msg = redact_text(str(exc) or type(exc).__name__)[:400]
            logger.exception("Seed bootstrap pipeline failed: %s", err_msg)
            async with factory() as db:
                st = await ensure_seed_bootstrap_state(db)
                if st.get("metadata_imported"):
                    st["decision"] = "partial_metadata_only"
                elif previous_decision in {"existing_library", "skipped_self_scrape"}:
                    st["decision"] = previous_decision
                else:
                    st["decision"] = "deferred"
                st["phase"] = f"执行失败：{err_msg}"
                st["last_error"] = err_msg
                st["progress"] = {**(st.get("progress") or {}), "stage": "failed"}
                await save_seed_bootstrap_state(db, st)
                await add_event(
                    db,
                    level="error",
                    module="catalog",
                    event_type="seed_bootstrap.failed",
                    message=f"种子数据包导入失败：{err_msg}",
                    detail={"mode": mode},
                )
                await db.commit()
            await _clear_live_progress()
            raise
        finally:
            if owned_adapter and adapter is not None:
                await adapter.aclose()
            if keepalive_cm is not None:
                with suppress(Exception):
                    await keepalive_cm.__aexit__(None, None, None)
            if lease is not None:
                with suppress(LeaseUnavailable, Exception):
                    await lease.release()


seed_bootstrap_manager = SeedBootstrapManager()
