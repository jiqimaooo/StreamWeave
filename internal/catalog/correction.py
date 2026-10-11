"""Operator-reviewed source corrections and bounded publication recovery."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from internal.catalog.coordination import catalog_transaction
from internal.common.logging import redact_text
from internal.db.models import MediaFile, MediaItem, ResourceRejection, SourceStatus
from internal.discovery.resource_audit import repair_resource_match_audit
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator, PublishPathConflict
from internal.generator.publication import publication_io, publication_lease


class CorrectionConflict(ValueError):
    pass


def json_object(value):
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def load_item(session, item_id):
    item = (await session.execute(select(MediaItem).where(MediaItem.id == item_id).options(
        selectinload(MediaItem.files).selectinload(MediaFile.sources),
        selectinload(MediaItem.files).selectinload(MediaFile.copies),
        selectinload(MediaItem.files).selectinload(MediaFile.episode),
    ).execution_options(populate_existing=True))).scalar_one_or_none()
    if item is None:
        raise LookupError("媒体条目不存在")
    return item


def _snapshot(item):
    return {
        "id": item.id, "tmdb_id": item.tmdb_id, "media_type": item.media_type.value,
        "files": sorted([
            {"id": row.id, "status": row.status.value, "logical_path": row.logical_path,
             "sources": sorted([
                 {"id": source.id, "status": source.status.value,
                  "url": source.share_url, "file": source.share_file_id}
                 for source in row.sources
             ], key=lambda value: value["id"])} for row in item.files
        ], key=lambda value: value["id"]),
    }


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _token(settings, action, item, payload, fingerprint):
    return jwt.encode({
        "type": "media_correction", "action": action, "item_id": item.id,
        "fingerprint": fingerprint, "payload": payload,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
    }, settings.secret_key, algorithm="HS256")


def read_token(settings, token, item_id, action):
    try:
        value = jwt.decode(token, settings.secret_key, algorithms=["HS256"], options={
            "require": ["type", "action", "item_id", "fingerprint", "payload", "exp"],
        })
    except jwt.InvalidTokenError as exc:
        raise CorrectionConflict("预览已过期或无效，请重新预览") from exc
    if value["type"] != "media_correction" or value["action"] != action or value["item_id"] != item_id:
        raise CorrectionConflict("确认信息与当前操作不一致")
    return value


def _path_item(item, *, separate=False):
    metadata = json_object(item.extra_meta)
    if separate:
        metadata["separate_publication_directory"] = True
    return SimpleNamespace(
        id=item.id, title=item.title, year=item.year, media_type=item.media_type,
        tmdb_id=item.tmdb_id, extra_meta=json.dumps(metadata),
        files=[SimpleNamespace(id=row.id) for row in item.files],
    )


def _directory_info(generator, snapshot):
    path = generator._artwork_folder(snapshot)
    conflict = None
    try:
        generator._ensure_entry_available(path, snapshot)
    except PublishPathConflict as exc:
        conflict = str(exc)
    separated = _path_item(snapshot, separate=True)
    suggested = generator._artwork_folder(separated)
    return {
        "path": str(path.relative_to(generator.root)),
        "conflict": ({
            "reason": conflict,
            "existing_owner_id": generator._entry_streamweave_id(path),
            "suggested_path": str(suggested.relative_to(generator.root)),
        } if conflict else None),
    }


async def publication_info(session, settings, item):
    info = await publication_io(_directory_info, CatalogGenerator(session, settings), _path_item(item))
    metadata = json_object(item.extra_meta)
    return {**info, "pending": bool(metadata.get("publication_pending")),
            "last_error": metadata.get("publication_error")}


async def preview_correction(session, settings, item_id, source_ids, reason):
    item = await load_item(session, item_id)
    if not item.tmdb_id:
        raise CorrectionConflict("媒体缺少 TMDB 身份，无法建立资源排除记录")
    sources = {source.id: source for row in item.files for source in row.sources}
    selected = set(source_ids)
    if not selected or not selected.issubset(sources):
        raise CorrectionConflict("请选择此媒体条目中的来源")
    if any(sources[key].status != SourceStatus.available or not sources[key].share_url for key in selected):
        raise CorrectionConflict("所选来源已失效或不支持分享纠错，请刷新详情")
    urls = {sources[key].share_url for key in selected}
    # One Quark share can bind many episodes. Preview every affected binding.
    selected = {key for key, source in sources.items()
                if source.share_url in urls and source.status == SourceStatus.available}
    affected = [{
        "id": row.id, "filename": row.filename,
        "will_be_unavailable": not any(
            source.status == SourceStatus.available and source.share_file_id and source.id not in selected
            for source in row.sources
        ),
    } for row in item.files if any(source.id in selected for source in row.sources)]
    return {
        "token": _token(settings, "reject_sources", item,
                        {"share_urls": sorted(urls), "reason": reason}, _digest(_snapshot(item))),
        "action": "reject_sources", "media_item_id": item.id, "title": item.title,
        "source_ids": sorted(selected), "affected_files": affected,
        "paths": sorted({row.logical_path for row in item.files if row.logical_path}),
        "requeue": True, "cloud_files_deleted": False,
    }


async def _mark_pending(session, item, error=None):
    metadata = json_object(item.extra_meta)
    paths = set(metadata.get("publication_paths") or [])
    paths.update(str(Path(row.logical_path).parent) for row in item.files if row.logical_path)
    metadata.update(publication_pending=True, publication_error=error, publication_paths=sorted(paths))
    item.extra_meta = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    await session.flush()


async def confirm_correction(session, settings, item_id, token):
    confirmation = read_token(settings, token, item_id, "reject_sources")
    async with catalog_transaction(session):
        item = await load_item(session, item_id)
        if confirmation["fingerprint"] != _digest(_snapshot(item)):
            raise CorrectionConflict("媒体来源已变化，请重新预览")
        selected_urls = set(confirmation["payload"]["share_urls"])
        selected = {source.id for row in item.files for source in row.sources
                    if source.share_url in selected_urls and source.status == SourceStatus.available}
        findings = [{
            "id": source.id, "media_item_id": item.id, "media_file_id": row.id,
            "source_id": source.id, "source_url": source.share_url, "title": item.title,
            "reason": confirmation["payload"]["reason"],
        } for row in item.files for source in row.sources if source.id in selected]
        result = await repair_resource_match_audit(session, {"findings": findings})
        if result.errors:
            raise CorrectionConflict("; ".join(result.errors))
        await _mark_pending(session, item)
    published = await republish_item(session, settings, item_id)
    return {**published, "repaired": result.repaired}


async def preview_directory(session, settings, item_id):
    item = await load_item(session, item_id)
    generator = CatalogGenerator(session, settings)
    async with publication_lease(settings):
        info = await publication_info(session, settings, item)
        if not info["conflict"]:
            raise CorrectionConflict("此媒体当前没有目录冲突")
        proposed = _path_item(item, separate=True)
        await publication_io(generator._ensure_entry_available, generator._artwork_folder(proposed), proposed)
    fingerprint = _digest({"item": _snapshot(item), "publication": info})
    payload = {"path": info["path"], **info["conflict"], "tmdb_id": item.tmdb_id,
               "filenames": [row.filename for row in item.files[:20]],
               "identity_warning": "请先核对 TMDB 身份与文件名称。仅确认属于同名不同作品时使用独立目录；身份错误请先纠正来源。"}
    return {"token": _token(settings, "separate_directory", item, payload, fingerprint),
            "action": "separate_directory", "media_item_id": item.id, "title": item.title, **payload}


async def confirm_directory(session, settings, item_id, token):
    confirmation = read_token(settings, token, item_id, "separate_directory")
    async with catalog_transaction(session):
        item = await load_item(session, item_id)
        async with publication_lease(settings):
            info = await publication_info(session, settings, item)
            if confirmation["fingerprint"] != _digest({"item": _snapshot(item), "publication": info}):
                raise CorrectionConflict("目录或媒体状态已变化，请重新预览")
            generator = CatalogGenerator(session, settings)
            proposed = _path_item(item, separate=True)
            await publication_io(generator._ensure_entry_available, generator._artwork_folder(proposed), proposed)
            metadata = json_object(item.extra_meta)
            metadata["separate_publication_directory"] = True
            item.extra_meta = json.dumps(metadata, ensure_ascii=False)
            await _mark_pending(session, item)
    return await republish_item(session, settings, item_id)


async def republish_item(session, settings, item_id):
    # Commit the intent first: a crash during filesystem/Emby work remains retryable.
    async with catalog_transaction(session):
        await _mark_pending(session, await load_item(session, item_id))
    errors = []
    item = await load_item(session, item_id)
    paths = list(json_object(item.extra_meta).get("publication_paths") or [])
    removed = 0
    emby = {"ok": False, "message": "尚未发布"}
    try:
        generated = await CatalogGenerator(session, settings).generate_all(
            item_ids={item_id}, fetch_episode_metadata=False,
        )
        errors = generated.errors
        paths = sorted(set(paths) | set(generated.paths))
        async with catalog_transaction(session):
            item = await load_item(session, item_id)
            metadata = json_object(item.extra_meta)
            metadata["publication_paths"] = paths
            item.extra_meta = json.dumps(metadata, ensure_ascii=False)
        removed = generated.removed
        if not errors:
            emby = (await EmbyClient(settings).notify_media_updated(paths)
                    if paths else {"ok": True, "updated": 0})
            if not emby.get("ok") and EmbyClient(settings).enabled:
                errors.append(str(emby.get("message") or "Emby 刷新失败"))
    except Exception as exc:
        errors.append(redact_text(str(exc) or type(exc).__name__))
    async with catalog_transaction(session):
        item = await load_item(session, item_id)
        metadata = json_object(item.extra_meta)
        errors = [redact_text(error) for error in errors]
        metadata["publication_pending"] = bool(errors)
        metadata["publication_paths"] = paths if errors else []
        metadata["publication_error"] = "; ".join(errors)[:2000] if errors else None
        item.extra_meta = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    return {"status": "partial" if errors else "success", "media_item_id": item_id,
            "publication": {"errors": errors, "paths": paths, "removed": removed}, "emby_refresh": emby}
