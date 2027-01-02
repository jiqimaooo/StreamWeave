"""Admin API for sanitized catalog snapshot export, listing, download, and import."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import os
import re
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from apps.api.deps import CurrentAdmin, DbSession
from internal.catalog.snapshot import (
    audit_snapshot_archive,
    collect_environment_secrets,
    export_catalog_snapshot,
    import_catalog_snapshot,
)
from internal.common.leases import LeaseUnavailable, RedisLease
from internal.common.logging import get_logger
from internal.common.redis import get_redis_client
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.monitoring import add_event
from internal.security.audit import record_audit_log

logger = get_logger(__name__)
router = APIRouter(prefix="/catalog/snapshots", tags=["catalog-snapshots"])

SNAPSHOT_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.swsnap\.gz$")
MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB
_SNAPSHOT_LEASE_KEY = "catalog:snapshot:op"
_snapshot_op_lock = asyncio.Lock()
_background_publish_tasks: set[asyncio.Task] = set()


async def _make_snapshot_lease() -> RedisLease:
    redis = await get_redis_client()
    return RedisLease(redis, _SNAPSHOT_LEASE_KEY, ttl=300, allow_local=True)


async def _is_snapshot_busy() -> bool:
    if _snapshot_op_lock.locked():
        return True
    try:
        lease = await _make_snapshot_lease()
        return await lease.is_locked()
    except LeaseUnavailable:
        return False


@asynccontextmanager
async def _snapshot_op_guard():
    if _snapshot_op_lock.locked():
        raise HTTPException(status_code=409, detail="已有快照任务正在执行，请稍后再试")
    async with _snapshot_op_lock:
        lease = await _make_snapshot_lease()
        try:
            acquired = await lease.acquire()
        except LeaseUnavailable:
            # Fall back cleanly to the in-process lock if Redis is unreachable.
            lease = None
            acquired = True
        if not acquired:
            raise HTTPException(status_code=409, detail="已有快照任务正在执行，请稍后再试")
        try:
            if lease is not None:
                async with lease.keepalive():
                    yield
            else:
                yield
        finally:
            if lease is not None:
                with suppress(LeaseUnavailable):
                    await lease.release()


def _scan_snapshots_dir(base: Path) -> list[dict]:
    items = []
    entries: list[tuple[float, Path, os.stat_result]] = []
    for path in base.glob("*.swsnap.gz"):
        if not SNAPSHOT_FILENAME_RE.fullmatch(path.name):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if not path.is_file():
            continue
        entries.append((stat.st_mtime, path, stat))
    entries.sort(key=lambda item: item[0], reverse=True)
    for _, path, stat in entries:
        scope = "curated" if "curated" in path.name else ("full" if "full" in path.name else "custom")
        items.append(
            {
                "filename": path.name,
                "scope": scope,
                "size_bytes": stat.st_size,
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    return items


def _create_upload_temp_file(tmp_dir: Path):
    fd, tmp_name = tempfile.mkstemp(prefix=".upload-", suffix=".swsnap.gz", dir=str(tmp_dir))
    return open(fd, "wb"), Path(tmp_name)


class ExportSnapshotRequest(BaseModel):
    scope: Literal["curated", "full"] = "curated"
    include_search_index: bool = True
    include_credits: bool = True


def _snapshots_dir(logs_path: Path) -> Path:
    directory = Path(logs_path).expanduser().resolve() / "snapshots"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _resolve_snapshot_file(logs_path: Path, filename: str) -> Path:
    if not SNAPSHOT_FILENAME_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="无效的快照文件名")
    base = _snapshots_dir(logs_path).resolve()
    target = (base / filename).resolve()
    if target.parent != base:
        raise HTTPException(status_code=400, detail="无效的快照路径")
    return target


def _file_sha256_prefix(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:16]


async def _publish_imported_catalog() -> None:
    factory = get_session_factory()
    try:
        async with factory() as db:
            settings = await get_effective_settings(db)
            gen = CatalogGenerator(db, settings)
            gen_res = await gen.generate_all(
                fetch_episode_metadata=False,
                preserve_artwork=True,
                download_artwork=False,
            )
            await db.commit()
            try:
                from apps.api.routes.dashboard import invalidate_catalog_cache

                invalidate_catalog_cache(settings.media_library_path)
            except Exception:  # noqa: BLE001
                pass
            emby = EmbyClient(settings)
            if emby.enabled:
                try:
                    await emby.ensure_default_libraries(refresh=True)
                except Exception:  # noqa: BLE001
                    logger.warning("Emby library setup/refresh after snapshot import failed", exc_info=True)
            await add_event(
                db,
                level="info",
                module="catalog",
                event_type="snapshot.publish",
                message=f"快照导入后目录重建完成：STRM {gen_res.strm_files} 个，NFO {gen_res.nfo_files} 个",
                detail={
                    "strm_files": gen_res.strm_files,
                    "nfo_files": gen_res.nfo_files,
                    "paths": len(gen_res.paths),
                },
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Background catalog publish after snapshot import failed")


@router.get("")
async def list_snapshots(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    base = _snapshots_dir(settings.logs_path)
    items = await asyncio.to_thread(_scan_snapshots_dir, base)
    return {"items": items, "busy": await _is_snapshot_busy()}


@router.post("/export")
async def export_snapshot(
    payload: ExportSnapshotRequest,
    db: DbSession,
    admin: CurrentAdmin,
):
    if await _is_snapshot_busy():
        raise HTTPException(status_code=409, detail="已有快照任务正在执行，请稍后再试")
    settings = await get_effective_settings(db)
    _snapshots_dir(settings.logs_path)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"streamweave-{payload.scope}-{stamp}-{secrets.token_hex(3)}.swsnap.gz"
    output_path = _resolve_snapshot_file(settings.logs_path, filename)

    async with _snapshot_op_guard():
        env_secrets = await collect_environment_secrets(db)
        summary = await export_catalog_snapshot(
            db,
            output_path,
            scope=payload.scope,
            include_search_index=payload.include_search_index,
            include_credits=payload.include_credits,
            forbidden_literals=env_secrets,
        )
        audit = await asyncio.to_thread(
            audit_snapshot_archive,
            output_path,
            forbidden_literals=env_secrets,
        )
        if not audit.passed:
            await asyncio.to_thread(output_path.unlink, True)
            raise HTTPException(
                status_code=500,
                detail=f"导出快照未通过安全脱敏审计（命中 {len(audit.findings)} 项），已自动销毁文件",
            )

    size_mb = round(summary.compressed_bytes / (1024 * 1024), 2)
    await record_audit_log(
        db,
        actor=admin.username,
        action="catalog.snapshot.export",
        detail={
            "filename": filename,
            "scope": payload.scope,
            "size_bytes": summary.compressed_bytes,
            "counts": summary.counts,
            "audit_passed": audit.passed,
        },
    )
    await add_event(
        db,
        level="info",
        module="catalog",
        event_type="snapshot.export",
        message=f"已导出脱敏目录快照 {filename}（{size_mb} MB，安全审计通过）",
        detail={"filename": filename, "scope": payload.scope, "counts": summary.counts},
    )
    await db.commit()
    return {
        "filename": filename,
        "scope": summary.scope,
        "size_bytes": summary.compressed_bytes,
        "size_mb": size_mb,
        "sha256_prefix": summary.sha256[:16],
        "counts": summary.counts,
        "skipped_unsafe_rows": summary.skipped_unsafe_rows,
        "audit_passed": audit.passed,
        "audit_lines_scanned": audit.lines_scanned,
    }


@router.get("/{filename}/download")
async def download_snapshot(filename: str, db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    target = _resolve_snapshot_file(settings.logs_path, filename)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="快照文件不存在")
    return FileResponse(
        path=target,
        media_type="application/gzip",
        filename=target.name,
    )


@router.delete("/{filename}")
async def delete_snapshot(filename: str, db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    target = _resolve_snapshot_file(settings.logs_path, filename)
    if not await asyncio.to_thread(target.is_file):
        raise HTTPException(status_code=404, detail="快照文件不存在")
    await asyncio.to_thread(target.unlink)
    await record_audit_log(
        db,
        actor=admin.username,
        action="catalog.snapshot.delete",
        detail={"filename": target.name},
    )
    await db.commit()
    return {"ok": True, "filename": target.name}


@router.post("/import")
async def import_snapshot(
    db: DbSession,
    admin: CurrentAdmin,
    file: UploadFile | None = File(default=None),
    local_filename: str | None = Form(default=None),
    import_search_index: bool = Form(default=True),
    publish: bool = Form(default=True),
    publish_sync: bool = Form(default=False),
):
    if await _is_snapshot_busy():
        raise HTTPException(status_code=409, detail="已有快照任务正在执行，请稍后再试")
    if file is None and not local_filename:
        raise HTTPException(status_code=400, detail="请上传 .swsnap.gz 快照文件或指定已有快照")

    settings = await get_effective_settings(db)
    temp_path: Path | None = None
    source_name = ""

    try:
        if file is not None:
            raw_name = Path(file.filename or "upload.swsnap.gz").name
            if not raw_name.endswith(".swsnap.gz"):
                raise HTTPException(status_code=400, detail="仅支持导入 .swsnap.gz 格式的目录快照文件")
            source_name = raw_name
            tmp_dir = _snapshots_dir(settings.logs_path)
            out_fh, temp_path = await asyncio.to_thread(_create_upload_temp_file, tmp_dir)
            total_written = 0
            first_bytes = b""
            try:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    if not first_bytes:
                        first_bytes = chunk[:2]
                        if first_bytes != b"\x1f\x8b":
                            raise HTTPException(status_code=400, detail="上传文件不是有效的 gzip 快照格式")
                    total_written += len(chunk)
                    if total_written > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="快照文件超过 512 MB 限制")
                    await asyncio.to_thread(out_fh.write, chunk)
            finally:
                await asyncio.to_thread(out_fh.close)
            if total_written == 0:
                raise HTTPException(status_code=400, detail="上传的快照文件为空")
            archive_path = temp_path
        else:
            archive_path = _resolve_snapshot_file(settings.logs_path, str(local_filename))
            if not await asyncio.to_thread(archive_path.is_file):
                raise HTTPException(status_code=404, detail="指定的本地快照文件不存在")
            source_name = archive_path.name

        async with _snapshot_op_guard():
            try:
                audit = await asyncio.to_thread(
                    audit_snapshot_archive,
                    archive_path,
                    forbidden_literals=[],
                )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=f"快照文件解析失败：{exc}") from exc

            if not audit.passed:
                sample_rules = sorted({f.rule for f in audit.findings})[:5]
                raise HTTPException(
                    status_code=400,
                    detail=f"快照安全/结构校验未通过（{', '.join(sample_rules)}），拒绝导入",
                )

            counts = await import_catalog_snapshot(
                db,
                archive_path,
                import_search_index=import_search_index,
            )
            await record_audit_log(
                db,
                actor=admin.username,
                action="catalog.snapshot.import",
                detail={
                    "source": source_name,
                    "imported": counts,
                    "publish": publish,
                },
            )
            await add_event(
                db,
                level="info",
                module="catalog",
                event_type="snapshot.import",
                message=f"已导入目录快照 {source_name}（新增作品 {counts.get('media_item', 0)} 部，资源源 {counts.get('media_source', 0)} 条）",
                detail={"source": source_name, "imported": counts},
            )
            await db.commit()

        publish_queued = False
        publish_summary = None
        if publish:
            if publish_sync:
                gen = CatalogGenerator(db, settings)
                gen_res = await gen.generate_all(
                    fetch_episode_metadata=False,
                    preserve_artwork=True,
                    download_artwork=False,
                )
                await db.commit()
                try:
                    from apps.api.routes.dashboard import invalidate_catalog_cache

                    invalidate_catalog_cache(settings.media_library_path)
                except Exception:  # noqa: BLE001
                    pass
                publish_summary = {
                    "strm_files": gen_res.strm_files,
                    "nfo_files": gen_res.nfo_files,
                    "paths": len(gen_res.paths),
                }
            else:
                task = asyncio.create_task(_publish_imported_catalog())
                _background_publish_tasks.add(task)
                task.add_done_callback(_background_publish_tasks.discard)
                publish_queued = True

        return {
            "ok": True,
            "source": source_name,
            "imported": counts,
            "audit_lines_scanned": audit.lines_scanned,
            "publish_queued": publish_queued,
            "published": publish_summary,
        }
    finally:
        if temp_path is not None:
            await asyncio.to_thread(temp_path.unlink, True)
