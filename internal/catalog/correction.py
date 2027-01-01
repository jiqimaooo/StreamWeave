"""Operator-reviewed source corrections and bounded publication recovery."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import jwt
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from internal.catalog.coordination import catalog_transaction
from internal.common.logging import redact_text
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaType,
    ResourceRejection,
    SourceStatus,
    WatchlistEntry,
)
from internal.discovery.resource_audit import repair_resource_match_audit
from internal.emby.client import EmbyClient
from internal.failures.registry import FailureRegistry
from internal.generator.catalog_generator import CatalogGenerator, PublishPathConflict
from internal.generator.publication import publication_io, publication_lease
from internal.incidents import resolve_incident

ConflictResolutionAction = Literal[
    "delete_conflict",
    "replace_owner",
    "delete_both",
    "keep_both",
    "skip",
]

_NON_MEDIA_FILENAME_RE = re.compile(
    r"(?:教程|操作指南|开场白|话术|聊天|课程|实战课|培训|营销|引流|变现|十撩|解风情|DAY\s*\d+|第[一二三四五六七八九十\d]+[步课讲节])",
    re.IGNORECASE,
)
_BARE_NUMBER_FILENAME_RE = re.compile(r"^\s*\d{1,3}\.(?:mp4|mkv|avi|mov|flv|ts|wmv)\s*$", re.IGNORECASE)
_FILENAME_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")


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


async def republish_item(session, settings, item_id, *, notify_emby: bool = True):
    # Commit the intent first: a crash during filesystem/Emby work remains retryable.
    async with catalog_transaction(session):
        await _mark_pending(session, await load_item(session, item_id))
    errors = []
    item = await load_item(session, item_id)
    paths = list(json_object(item.extra_meta).get("publication_paths") or [])
    removed = 0
    emby = {"ok": True, "skipped": True, "message": "延后批量刷新"} if not notify_emby else {"ok": False, "message": "尚未发布"}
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
        if not errors and notify_emby:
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


def summarize_conflict_party(item: MediaItem | None) -> dict | None:
    if item is None:
        return None
    active_files = [row for row in item.files if row.status != ItemStatus.invalid]
    files = active_files or list(item.files)
    available_sources = sum(
        1
        for row in files
        for src in row.sources
        if src.status == SourceStatus.available and src.share_file_id
    )
    filenames = [row.filename for row in files[:5] if row.filename]
    return {
        "id": item.id,
        "title": item.title,
        "original_title": item.original_title,
        "year": item.year,
        "media_type": item.media_type.value,
        "tmdb_id": item.tmdb_id,
        "status": item.status.value,
        "file_count": len(files),
        "available_source_count": available_sources,
        "filenames": filenames,
    }


def _file_suspect_reason(item: MediaItem | None) -> str | None:
    if item is None:
        return None
    files = [row for row in item.files if row.status != ItemStatus.invalid] or list(item.files)
    names = [row.filename.strip() for row in files if row.filename and row.filename.strip()]
    if not names:
        return "无关联视频文件"
    if all(_NON_MEDIA_FILENAME_RE.search(name) for name in names):
        return "疑似非影视教程/课程文件"
    if item.media_type == MediaType.movie and all(_BARE_NUMBER_FILENAME_RE.match(name) for name in names):
        return "电影文件名为无意义纯数字"
    if item.year and item.media_type == MediaType.movie:
        for name in names[:3]:
            years = [int(y) for y in _FILENAME_YEAR_RE.findall(name)]
            if years and all(abs(y - int(item.year)) >= 2 for y in years):
                return f"文件名年份({years[0]})与条目年份({item.year})严重不符"
    return None


def recommend_conflict_action(
    conflict_item: MediaItem,
    existing_owner: MediaItem | None,
) -> tuple[ConflictResolutionAction, str]:
    """Suggest the safest cleanup or separation strategy for a directory conflict."""
    conflict_suspect = _file_suspect_reason(conflict_item)
    owner_suspect = _file_suspect_reason(existing_owner)

    conflict_names = {
        row.filename.strip().lower()
        for row in conflict_item.files
        if row.filename and row.filename.strip()
    }
    owner_names = {
        row.filename.strip().lower()
        for row in (existing_owner.files if existing_owner else [])
        if row.filename and row.filename.strip()
    }
    identical_files = bool(conflict_names and owner_names and conflict_names == owner_names)

    if conflict_suspect and owner_suspect and existing_owner is not None:
        return "delete_both", f"双方均疑似误匹配（新：{conflict_suspect}；原：{owner_suspect}）"
    if identical_files and existing_owner is not None:
        if conflict_suspect or owner_suspect:
            return "delete_both", "双方指向同一异常/错配文件，建议一并清理"
        title_tokens = {
            token.lower()
            for token in (
                conflict_item.title,
                conflict_item.original_title,
                existing_owner.title,
                existing_owner.original_title,
            )
            if token and len(token.strip()) >= 2
        }
        any_title_hit = any(
            any(tok in fname for tok in title_tokens)
            for fname in conflict_names
        )
        if not any_title_hit:
            return "delete_both", "双方指向完全相同且与片名无关的重复文件，建议双删"
        return "delete_conflict", "双方指向相同文件，保留原条目并删除重复冲突项"
    if conflict_suspect and not owner_suspect:
        return "delete_conflict", f"待发布冲突项异常（{conflict_suspect}），建议移除冲突项"
    if owner_suspect and not conflict_suspect and existing_owner is not None:
        return "replace_owner", f"原目录占用者异常（{owner_suspect}），建议清理原项并由新条目接管"
    if existing_owner is not None:
        return "keep_both", "双方文件名正常且不同，如确为同名不同作品可分配独立目录"
    return "delete_conflict", "目录被历史残留占用，建议核对后删除冲突项或独立发布"


def _remove_owned_directory_sync(generator: CatalogGenerator, folder: Path, owner_id: str) -> bool:
    """Remove only StreamWeave-managed files under an item's published directory,
    preserving user sidecars (e.g. external subtitles) and pruning empty folders."""
    if not folder.exists() or not folder.is_dir():
        return False
    detected_owner = generator._entry_streamweave_id(folder)
    if detected_owner != owner_id:
        return False
    root_resolved = generator.strm_root.resolve()
    target_resolved = folder.resolve()
    if target_resolved == root_resolved or not target_resolved.is_relative_to(root_resolved):
        return False
    managed_names = {"poster.jpg", "fanart.jpg", "movie.nfo", "tvshow.nfo"}
    removed_any = False
    for path in sorted(target_resolved.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_symlink() or path.is_file():
            suffix = path.suffix.lower()
            name = path.name.lower()
            if (
                suffix in {".strm", ".nfo"}
                or name in managed_names
                or name.endswith("-thumb.jpg")
            ):
                try:
                    path.unlink(missing_ok=True)
                    removed_any = True
                except OSError:
                    pass
        elif path.is_dir():
            try:
                path.rmdir()
                removed_any = True
            except OSError:
                pass
    try:
        target_resolved.rmdir()
        removed_any = True
    except OSError:
        pass
    return removed_any


async def _retire_media_item(
    session,
    settings,
    item_id: str,
    *,
    reason: str,
    notify_emby: bool = False,
) -> list[str]:
    """Disable an unwanted media item, blacklist its share URLs, and withdraw published STRM."""
    touched_paths: set[str] = set()
    owner_folder: Path | None = None
    async with catalog_transaction(session):
        item = await load_item(session, item_id)
        generator = CatalogGenerator(session, settings)
        owner_folder = generator._artwork_folder(_path_item(item))
        if owner_folder.exists():
            try:
                touched_paths.add(str(owner_folder.relative_to(generator.root)))
            except ValueError:
                pass
        share_urls: set[str] = set()
        for row in item.files:
            if row.logical_path:
                touched_paths.add(str(Path(row.logical_path).parent))
            row.status = ItemStatus.invalid
            for source in row.sources:
                if source.share_url:
                    share_urls.add(source.share_url)
                source.status = SourceStatus.invalid
        if item.tmdb_id and share_urls:
            existing_urls = set(
                (
                    await session.execute(
                        select(ResourceRejection.share_url).where(
                            ResourceRejection.media_type == item.media_type,
                            ResourceRejection.tmdb_id == item.tmdb_id,
                            ResourceRejection.share_url.in_(share_urls),
                        )
                    )
                ).scalars()
            )
            for url in sorted(share_urls - existing_urls):
                session.add(
                    ResourceRejection(
                        media_type=item.media_type,
                        tmdb_id=item.tmdb_id,
                        share_url=url,
                        reason=reason[:500],
                    )
                )
        targets = (
            await session.execute(
                select(CatalogTarget).where(CatalogTarget.matched_media_item_id == item.id)
            )
        ).scalars().all()
        if targets:
            watched_ids = set(
                (
                    await session.execute(
                        select(WatchlistEntry.target_id).where(
                            WatchlistEntry.target_id.in_([t.id for t in targets])
                        )
                    )
                ).scalars()
            )
            for target in targets:
                target.matched_media_item_id = None
                if target.id in watched_ids:
                    target.status = CatalogTargetStatus.pending
                else:
                    target.status = CatalogTargetStatus.skipped
        item.status = ItemStatus.invalid
        await _mark_pending(session, item)

    published = await republish_item(session, settings, item_id, notify_emby=notify_emby)
    touched_paths.update(published.get("publication", {}).get("paths") or [])

    # Withdraw residual folder if legacy files remained under the same owner_id.
    if owner_folder is not None:
        async with publication_lease(settings):
            removed_dir = await publication_io(
                _remove_owned_directory_sync,
                CatalogGenerator(session, settings),
                owner_folder,
                item_id,
            )
            if removed_dir:
                try:
                    touched_paths.add(
                        str(owner_folder.relative_to(Path(settings.media_library_path).expanduser().resolve()))
                    )
                except ValueError:
                    pass

    await publication_io(FailureRegistry(settings).resolve, "generate", f"media_item:{item_id}")
    async with catalog_transaction(session):
        await resolve_incident(session, f"directory:{item_id}", reset_fingerprint=True)
    return sorted(touched_paths)


async def resolve_directory_conflict(
    session,
    settings,
    item_id: str,
    action: ConflictResolutionAction,
    *,
    reason: str = "目录冲突清理",
    notify_emby: bool = True,
) -> dict:
    """Resolve one directory conflict via deletion, replacement, dual deletion, or separation."""
    if action == "skip":
        return {"status": "skipped", "media_item_id": item_id, "action": action, "paths": []}

    item = await load_item(session, item_id)
    info = await publication_info(session, settings, item)
    conflict = info.get("conflict")
    existing_owner_id = (conflict or {}).get("existing_owner_id")

    touched_paths: list[str] = []
    if action == "delete_conflict":
        touched_paths = await _retire_media_item(
            session, settings, item_id, reason=reason, notify_emby=False
        )
    elif action == "delete_both":
        touched_paths.extend(
            await _retire_media_item(session, settings, item_id, reason=reason, notify_emby=False)
        )
        if existing_owner_id and existing_owner_id != item_id:
            try:
                touched_paths.extend(
                    await _retire_media_item(
                        session, settings, existing_owner_id, reason=reason, notify_emby=False
                    )
                )
            except LookupError:
                pass
    elif action == "replace_owner":
        if not existing_owner_id or existing_owner_id == item_id:
            raise CorrectionConflict("无法识别原目录占用者，请选择删除冲突项或分配独立目录")
        touched_paths.extend(
            await _retire_media_item(
                session, settings, existing_owner_id, reason=reason, notify_emby=False
            )
        )
        pub = await republish_item(session, settings, item_id, notify_emby=False)
        touched_paths.extend(pub.get("publication", {}).get("paths") or [])
        if pub.get("status") != "success":
            return {
                "status": "partial",
                "media_item_id": item_id,
                "action": action,
                "paths": sorted(set(touched_paths)),
                "errors": pub.get("publication", {}).get("errors") or [],
            }
    elif action == "keep_both":
        if not conflict:
            raise CorrectionConflict("此媒体当前没有目录冲突")
        async with catalog_transaction(session):
            item = await load_item(session, item_id)
            async with publication_lease(settings):
                generator = CatalogGenerator(session, settings)
                proposed = _path_item(item, separate=True)
                await publication_io(
                    generator._ensure_entry_available,
                    generator._artwork_folder(proposed),
                    proposed,
                )
                metadata = json_object(item.extra_meta)
                metadata["separate_publication_directory"] = True
                item.extra_meta = json.dumps(metadata, ensure_ascii=False)
                await _mark_pending(session, item)
        pub = await republish_item(session, settings, item_id, notify_emby=False)
        touched_paths.extend(pub.get("publication", {}).get("paths") or [])
        if pub.get("status") != "success":
            return {
                "status": "partial",
                "media_item_id": item_id,
                "action": action,
                "paths": sorted(set(touched_paths)),
                "errors": pub.get("publication", {}).get("errors") or [],
            }
    else:
        raise CorrectionConflict(f"不支持的处理方式：{action}")

    unique_paths = sorted(set(touched_paths))
    emby = {"ok": True, "skipped": True}
    if notify_emby and unique_paths:
        client = EmbyClient(settings)
        if client.enabled:
            emby = await client.notify_media_updated(unique_paths)
    return {
        "status": "success",
        "media_item_id": item_id,
        "action": action,
        "existing_owner_id": existing_owner_id,
        "paths": unique_paths,
        "emby_refresh": emby,
    }


async def resolve_directory_conflicts_batch(
    session,
    settings,
    decisions: list[dict],
    *,
    reason: str = "批量目录冲突处理",
) -> dict:
    """Resolve multiple directory conflicts sequentially and trigger a single Emby refresh."""
    all_paths: set[str] = set()
    results: list[dict] = []
    succeeded = 0
    skipped = 0
    failed = 0
    seen_ids: set[str] = set()

    for entry in decisions:
        item_id = str(entry.get("media_item_id") or "").strip()
        action = entry.get("action") or "skip"
        if not item_id or item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        if action == "skip":
            skipped += 1
            results.append({"media_item_id": item_id, "action": "skip", "status": "skipped"})
            continue
        try:
            outcome = await resolve_directory_conflict(
                session,
                settings,
                item_id,
                action,
                reason=reason,
                notify_emby=False,
            )
            all_paths.update(outcome.get("paths") or [])
            if outcome.get("status") == "success":
                succeeded += 1
            else:
                failed += 1
            results.append(outcome)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            results.append({
                "media_item_id": item_id,
                "action": action,
                "status": "failed",
                "error": redact_text(str(exc) or type(exc).__name__),
            })

    emby = {"ok": True, "updated": 0}
    if all_paths:
        client = EmbyClient(settings)
        if client.enabled:
            emby = await client.notify_media_updated(sorted(all_paths))

    return {
        "processed": len(results),
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "paths": sorted(all_paths),
        "emby_refresh": emby,
        "results": results,
    }
