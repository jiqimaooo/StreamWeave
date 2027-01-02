from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Body, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select

from adapters.quark.direct import DirectQuarkAdapter
from adapters.quark.factory import reset_quark_adapter
from adapters.quark.qr_login import QUARK_QR_TTL_SECONDS, quark_qr_manager
from internal.discovery.douban_qr import DOUBAN_QR_TTL_SECONDS, douban_qr_manager
from apps.api.deps import CurrentAdmin, DbSession
from apps.api.routes.dashboard import (
    invalidate_quark_storage_cache,
    invalidate_service_probe_cache,
)
from internal.common.logging import redact_text
from internal.config.runtime import EDITABLE_KEYS, SECRET_KEYS, get_effective_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    DoubanWishBinding,
    DoubanWishItem,
    PersonalCopy,
    SystemSetting,
    TaskState,
    WatchlistEntry,
)
from internal.discovery.douban_wish import (
    _can_unsubscribe_wish_entry,
    auth_incident_key,
    encrypt_binding_cookie,
)
from internal.emby.client import EmbyClient
from internal.incidents import resolve_incident
from internal.monitoring import add_event, ensure_task_states, request_task_run
from internal.openlist.client import OpenListClient
from internal.security.audit import record_audit_log
from internal.security.auth import decrypt_secret, encrypt_secret
from internal.watchlist import unsubscribe

logger = logging.getLogger("streamweave.settings")

router = APIRouter(prefix="/settings", tags=["settings"])

GROUPS = {
    "quark": ["quark_cookie", "play_url_cache_ttl", "quark_min_video_size_mb"],
    "tmdb": [
        "tmdb_read_access_token", "tmdb_api_key", "tmdb_language",
        "trending_source", "tmdb_movie_release_delay_days",
    ],
    "douban_wish": [
        "douban_user_id",
        "douban_cookie",
        "douban_wish_collection_name",
        "douban_wish_emby_user_id",
        "douban_wish_auto_subscribe",
        "douban_wish_sync_removals",
        "douban_wish_max_items",
    ],
    "emby": ["emby_url", "emby_api_key"],
    "openlist": [
        "openlist_url", "openlist_username", "openlist_password", "webdav_url",
        "openlist_webdav_user", "openlist_webdav_password",
    ],
    "playback": [
        "playback_mode", "playback_proxy_chunk_mode",
        "playback_proxy_chunk_size_mb", "transfer_wait_timeout",
        "transfer_poll_interval",
    ],
    "tasks": [
        "catalog_supplement_target_concurrency", "quark_share_candidate_concurrency",
        "catalog_supplement_batch_size", "search_index_prefetch_concurrency",
    ],
}


class SettingsPatch(BaseModel):
    values: dict[str, Any]
    clear_keys: list[str] = []


class ValidateRequest(BaseModel):
    target: Literal["quark", "tmdb", "douban_wish", "emby", "openlist"]
    values: dict[str, Any] = {}
    clear_keys: list[str] = []


class DoubanQrStartRequest(BaseModel):
    emby_user_id: str | None = None
    emby_user_name: str | None = None



def _public_value(key: str, value: Any) -> dict[str, Any]:
    if key in SECRET_KEYS:
        return {"value": None, "configured": bool(value), "secret": True}
    return {"value": value, "configured": bool(value), "secret": False}


def _validate_http_url(label: str, url: str) -> None:
    cleaned = (url or "").strip()
    if not cleaned:
        return
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{label} 必须是有效的 http:// 或 https:// 地址")


@router.get("")
async def get_public_settings(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    return {
        "groups": {
            group: {key: _public_value(key, getattr(settings, key)) for key in keys}
            for group, keys in GROUPS.items()
        },
        "runtime": {
            "quark_adapter_mode": settings.quark_adapter_mode,
            "quark_cache_root": settings.quark_cache_root,
            "public_api_base": settings.public_api_base,
            "app_env": settings.app_env,
        },
    }


@router.get("/{group}/secrets")
async def get_group_secrets(
    group: str, response: Response, db: DbSession, admin: CurrentAdmin
):
    keys = GROUPS.get(group)
    if keys is None:
        raise HTTPException(status_code=404, detail="配置分组不存在")
    secret_keys = [key for key in keys if key in SECRET_KEYS]
    effective = await get_effective_settings(db)
    rows = (
        await db.execute(
            select(SystemSetting).where(
                SystemSetting.key.in_(secret_keys),
                SystemSetting.is_secret.is_(True),
            )
        )
    ).scalars().all()
    stored: dict[str, str] = {}
    for row in rows:
        if not row.value:
            stored[row.key] = ""
            continue
        try:
            stored[row.key] = decrypt_secret(row.value)
        except Exception:  # noqa: BLE001
            logger.warning("Failed to decrypt secret setting key=%s during reveal", row.key)
            stored[row.key] = ""
    await record_audit_log(
        db,
        actor=admin.username,
        action="settings.secrets_revealed",
        detail={"group": group, "keys": secret_keys},
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "values": {
            key: stored[key] if key in stored else str(getattr(effective, key, "") or "")
            for key in secret_keys
        }
    }


@router.patch("")
async def update_settings(payload: SettingsPatch, db: DbSession, admin: CurrentAdmin):
    clear_set = set(payload.clear_keys)
    unknown = (set(payload.values) | clear_set) - EDITABLE_KEYS
    if unknown:
        raise HTTPException(status_code=422, detail=f"不可修改的配置项: {', '.join(sorted(unknown))}")
    base = await get_effective_settings(db)
    candidate = base.model_dump()
    for key in clear_set:
        candidate[key] = ""
    for key, value in payload.values.items():
        if key in clear_set:
            continue
        if key in SECRET_KEYS and (value is None or value == ""):
            continue
        if key == "douban_user_id":
            from internal.discovery.douban import normalize_douban_user_id
            try:
                value = normalize_douban_user_id(str(value or ""))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        if key == "douban_wish_collection_name":
            value = str(value or "").strip() or "豆瓣想看"
        candidate[key] = value
    try:
        validated = type(base).model_validate(candidate)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    for key in clear_set:
        row = await db.get(SystemSetting, key)
        if row is None:
            row = SystemSetting(key=key)
            db.add(row)
        row.is_secret = key in SECRET_KEYS
        row.value = ""
    for key, raw in payload.values.items():
        if key in clear_set:
            continue
        if key in SECRET_KEYS and (raw is None or raw == ""):
            continue
        value = str(getattr(validated, key))
        row = await db.get(SystemSetting, key)
        if row is None:
            row = SystemSetting(key=key)
            db.add(row)
        row.is_secret = key in SECRET_KEYS
        row.value = encrypt_secret(value) if row.is_secret else value
    changed = sorted(set(payload.values) | clear_set)
    await record_audit_log(
        db,
        actor=admin.username,
        action="settings.updated",
        detail={"keys": changed, "cleared": sorted(clear_set)},
    )
    await add_event(
        db, level="info", module="settings", event_type="settings.updated",
        message=f"更新了 {len(changed)} 项系统配置", detail={"keys": changed},
    )
    if "quark_cookie" in payload.values and str(payload.values.get("quark_cookie") or "").strip():
        await resolve_incident(db, "quark:cookie_expired", reset_fingerprint=True)
    if (
        ("douban_cookie" in payload.values and str(payload.values.get("douban_cookie") or "").strip())
        or ("douban_user_id" in payload.values and str(payload.values.get("douban_user_id") or "").strip())
    ):
        await resolve_incident(db, "douban:auth_failed", reset_fingerprint=True)
    await db.flush()
    invalidate_service_probe_cache()
    return await get_public_settings(db, admin)


@router.post("/validate")
async def validate_settings(payload: ValidateRequest, db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    candidate = settings.model_dump()
    clear_set = set(payload.clear_keys) & EDITABLE_KEYS
    for key in clear_set:
        candidate[key] = ""
    for key, value in payload.values.items():
        if key in clear_set:
            continue
        if key in EDITABLE_KEYS and value not in (None, ""):
            candidate[key] = value
    try:
        if "douban_user_id" in candidate and str(candidate["douban_user_id"] or "").strip():
            from internal.discovery.douban import normalize_douban_user_id
            candidate["douban_user_id"] = normalize_douban_user_id(str(candidate["douban_user_id"]))
        candidate_settings = type(settings).model_validate(candidate)
        if payload.target == "douban_wish":
            from internal.discovery.douban import DoubanClient, normalize_douban_user_id

            uid = normalize_douban_user_id(candidate_settings.douban_user_id)
            if not uid:
                return {"ok": False, "message": "请先填写豆瓣用户 ID 或个人主页链接"}
            douban = DoubanClient(candidate_settings)
            fetched = await douban.user_wish_list(
                uid,
                cookie=candidate_settings.douban_cookie,
                limit=50,
            )
            channel_labels = {
                "rexxar_cookie": "Rexxar（带 Cookie）",
                "rexxar_public": "Rexxar（公开）",
                "web_html": "网页端",
                "rss": "公开 RSS（仅最近动态）",
            }
            channel_text = channel_labels.get(fetched.channel, fetched.channel)
            count_text = f"{fetched.total} 部" if fetched.total is not None else f"{len(fetched.items)} 部"
            parts = [f"豆瓣想看连通正常（{channel_text}，检测到 {count_text} 想看）"]
            emby = EmbyClient(candidate_settings)
            if emby.enabled:
                user = await emby.resolve_target_user(candidate_settings.douban_wish_emby_user_id)
                if candidate_settings.douban_wish_emby_user_id and candidate_settings.douban_wish_emby_user_id != "__all__" and user is None:
                    return {"ok": False, "message": f"豆瓣连通正常，但指定的 Emby 用户不存在：{candidate_settings.douban_wish_emby_user_id}"}
                if user:
                    parts.append(f"Emby 目标用户：{user['name']}")
                else:
                    parts.append("Emby 未读取到可用用户")
            else:
                parts.append("Emby 尚未配置")
            if fetched.warnings:
                parts.append(fetched.warnings[0])
            return {"ok": True, "message": "；".join(parts)}
        if payload.target == "emby":
            _validate_http_url("Emby 服务地址", candidate_settings.emby_url)
            result = await EmbyClient(candidate_settings).test_connection()
            return {"ok": result.ok, "message": result.message}
        if payload.target == "openlist":
            _validate_http_url("OpenList 地址", candidate_settings.openlist_url)
            _validate_http_url("WebDAV 地址", candidate_settings.webdav_url)
            openlist = OpenListClient(candidate_settings)
            result = await openlist.ping()
            if not result.ok:
                return {"ok": False, "message": result.message}
            if candidate_settings.openlist_username and candidate_settings.openlist_password:
                token = await openlist.login()
                if not token:
                    return {
                        "ok": False,
                        "message": "OpenList 服务可达，但管理员用户名或密码验证失败",
                    }
                return {"ok": True, "message": "OpenList 服务与管理员凭据验证正常"}
            return {"ok": True, "message": f"OpenList 服务可达（{result.message}，未填写管理员密码，未校验登录）"}
        if payload.target == "quark":
            adapter = DirectQuarkAdapter(candidate_settings)
            try:
                info = await adapter.get_account_info()
                copy = (
                    await db.execute(
                        select(PersonalCopy)
                        .where(PersonalCopy.status == CopyStatus.ready)
                        .order_by(PersonalCopy.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if copy is None:
                    return {
                        "ok": True,
                        "message": (
                            f"账号连接正常：{info.nickname or '夸克账号'}；"
                            "暂无已转存文件，未验证播放授权"
                        ),
                    }
                try:
                    play = await adapter.get_playback_url(None, copy.quark_file_id)
                except FileNotFoundError:
                    return {
                        "ok": True,
                        "message": (
                            f"账号连接正常：{info.nickname or '夸克账号'}；"
                            "历史缓存副本不在当前账号网盘中，播放时会自动重新转存"
                        ),
                    }
                headers = {**play.headers, "Range": "bytes=0-0"}
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(20, connect=10),
                    follow_redirects=True,
                ) as client:
                    async with client.stream(
                        "GET", play.url, headers=headers
                    ) as response:
                        if response.status_code not in {200, 206}:
                            return {
                                "ok": False,
                                "message": (
                                    "账号接口可连接，但播放授权验证失败"
                                    f"（HTTP {response.status_code}）"
                                ),
                            }
                return {
                    "ok": True,
                    "message": f"账号与播放授权正常：{info.nickname or '夸克账号'}",
                }
            finally:
                await adapter.aclose()
        from internal.discovery.douban import DoubanClient
        from internal.discovery.tmdb import TMDBClient
        client = TMDBClient(candidate_settings)
        if not client.configured:
            return {"ok": False, "message": "TMDB 令牌未配置"}
        try:
            await client.trending("movie", pages=1)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"TMDB 凭据验证失败：{_safe_validation_error(exc)}"}
        if candidate_settings.trending_source == "douban":
            douban = DoubanClient(candidate_settings)
            movies = await douban.hot("movie", limit=1)
            shows = await douban.hot("tv", limit=1)
            if not movies or not shows:
                return {"ok": False, "message": "TMDB 连接正常，但豆瓣热门榜单未返回数据"}
            return {"ok": True, "message": "豆瓣榜单与 TMDB 凭据验证正常"}
        return {"ok": True, "message": "TMDB 连接正常"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": _safe_validation_error(exc)}


def _safe_validation_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return f"上游返回 HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return f"网络请求失败（{type(exc).__name__}）"
    return redact_text(str(exc))[:300] or type(exc).__name__


@router.get("/emby/users")
async def list_emby_users(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    client = EmbyClient(settings)
    if not client.enabled:
        return {"enabled": False, "users": [], "message": "Emby 尚未配置"}
    try:
        users = await client.list_users()
        return {"enabled": True, "users": users}
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "users": [],
            "message": f"获取 Emby 用户列表失败：{_safe_validation_error(exc)}",
        }


@router.post("/quark/qr/start")
async def start_quark_qr_login(response: Response, admin: CurrentAdmin):
    response.headers["Cache-Control"] = "no-store, private"
    try:
        session = await quark_qr_manager.start_session()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=_safe_validation_error(exc)) from exc
    return {
        "session_id": session.session_id,
        "qr_svg_data_url": session.qr_svg_data_url,
        "expires_in": QUARK_QR_TTL_SECONDS,
    }


@router.get("/quark/qr/{session_id}")
async def poll_quark_qr_login(
    session_id: str,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
):
    response.headers["Cache-Control"] = "no-store, private"
    try:
        poll = await quark_qr_manager.poll_session(session_id)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "message": f"轮询夸克扫码状态失败：{_safe_validation_error(exc)}"}

    if poll.status == "confirmed" and poll.cookie:
        row = await db.get(SystemSetting, "quark_cookie")
        if row is None:
            row = SystemSetting(key="quark_cookie")
            db.add(row)
        row.is_secret = True
        row.value = encrypt_secret(poll.cookie)
        await resolve_incident(db, "quark:cookie_expired", reset_fingerprint=True)
        await record_audit_log(
            db,
            actor=admin.username,
            action="quark.qr_login_succeeded",
            detail={"nickname": poll.nickname} if poll.nickname else {},
        )
        await add_event(
            db,
            level="info",
            module="settings",
            event_type="quark.qr_login_succeeded",
            message=(
                f"通过夸克 App 扫码登录并更新账号凭据（{poll.nickname}）"
                if poll.nickname
                else "通过夸克 App 扫码登录并更新账号凭据"
            ),
            detail={"nickname": poll.nickname} if poll.nickname else {},
        )
        await db.flush()
        invalidate_service_probe_cache()
        invalidate_quark_storage_cache()
        reset_quark_adapter()
        member_type: str | None = None
        is_vip: bool | None = None
        free_bytes: int | None = None
        total_bytes: int | None = None
        try:
            eff = await get_effective_settings(db)
            if eff.quark_adapter_mode == "direct" and eff.quark_cookie:
                adapter = DirectQuarkAdapter(eff)
                try:
                    profile = await adapter.get_member_profile()
                    member_type = profile.get("member_type")
                    is_vip = profile.get("is_vip")
                    free_bytes = profile.get("free_bytes")
                    total_bytes = profile.get("total_bytes")
                finally:
                    await adapter.aclose()
        except Exception:  # noqa: BLE001
            pass
        return {
            "status": "confirmed",
            "message": poll.message,
            "nickname": poll.nickname,
            "configured": True,
            "member_type": member_type,
            "is_vip": is_vip,
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
        }

    return {
        "status": poll.status,
        "message": poll.message,
        "nickname": poll.nickname,
        "configured": False,
    }


@router.post("/quark/logout")
async def logout_quark_account(
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
):
    """Best-effort revoke the Quark web session and clear local encrypted credentials."""
    response.headers["Cache-Control"] = "no-store, private"
    eff = await get_effective_settings(db)
    had_cookie = bool(eff.quark_cookie)
    remote_revoked = False

    if had_cookie and eff.quark_adapter_mode == "direct":
        adapter = DirectQuarkAdapter(eff)
        try:
            remote_revoked = await adapter.logout_session()
        except Exception:  # noqa: BLE001
            remote_revoked = False
        finally:
            await adapter.aclose()

    # Persist an explicit empty override so any fallback QUARK_COOKIE in .env is also masked.
    row = await db.get(SystemSetting, "quark_cookie")
    if row is None:
        row = SystemSetting(key="quark_cookie", is_secret=True, value="")
        db.add(row)
    else:
        row.is_secret = True
        row.value = ""

    await record_audit_log(
        db,
        actor=admin.username,
        action="quark.logout",
        detail={"had_cookie": had_cookie, "remote_revoked": remote_revoked},
    )
    await add_event(
        db,
        level="info",
        module="settings",
        event_type="quark.logout",
        message="已退出夸克网盘账号并清除本机保存的登录凭据",
        detail={"remote_revoked": remote_revoked},
    )
    await db.flush()
    invalidate_service_probe_cache()
    invalidate_quark_storage_cache()
    reset_quark_adapter()

    return {
        "ok": True,
        "configured": False,
        "remote_revoked": remote_revoked,
        "message": (
            "已退出夸克登录并清除本机凭据（已同步请求注销夸克网页会话；未删除网盘内任何文件）。"
            if remote_revoked
            else "已清除本机保存的夸克登录凭据（未删除网盘内任何文件；如需确认云端会话下线，可在手机夸克 App「登录设备管理」核对）。"
        ),
    }


@router.post("/douban/qr/start")
async def start_douban_qr_login(
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
    payload: DoubanQrStartRequest | None = Body(default=None),
):
    response.headers["Cache-Control"] = "no-store, private"
    emby_user_id = str(payload.emby_user_id or "").strip() if payload else ""
    emby_user_name = str(payload.emby_user_name or "").strip() if payload else ""
    if emby_user_id and not emby_user_name:
        existing = (
            await db.execute(
                select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == emby_user_id)
            )
        ).scalar_one_or_none()
        if existing is not None and existing.emby_user_name:
            emby_user_name = existing.emby_user_name
    try:
        session = await douban_qr_manager.start_session(
            emby_user_id=emby_user_id or None,
            emby_user_name=emby_user_name or None,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=_safe_validation_error(exc)) from exc
    return {
        "session_id": session.session_id,
        "qr_svg_data_url": session.qr_svg_data_url,
        "expires_in": DOUBAN_QR_TTL_SECONDS,
        "emby_user_id": session.emby_user_id,
        "emby_user_name": session.emby_user_name,
    }


@router.get("/douban/qr/{session_id}")
async def poll_douban_qr_login(
    session_id: str,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
):
    response.headers["Cache-Control"] = "no-store, private"
    try:
        poll = await douban_qr_manager.poll_session(session_id)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "message": f"轮询豆瓣扫码状态失败：{_safe_validation_error(exc)}"}

    if poll.status == "confirmed" and poll.cookie:
        target_uid = str(poll.emby_user_id or "").strip()
        if target_uid:
            settings = await get_effective_settings(db)
            binding = (
                await db.execute(
                    select(DoubanWishBinding).where(DoubanWishBinding.emby_user_id == target_uid)
                )
            ).scalar_one_or_none()
            if binding is None:
                binding = DoubanWishBinding(
                    emby_user_id=target_uid,
                    emby_user_name=str(poll.emby_user_name or target_uid).strip() or target_uid,
                    auto_subscribe=True,
                    sync_removals=True,
                    max_items=int(settings.douban_wish_max_items or 500),
                )
                db.add(binding)
            elif poll.emby_user_name and binding.emby_user_name != poll.emby_user_name:
                binding.emby_user_name = poll.emby_user_name

            old_douban_uid = str(binding.douban_user_id or "").strip()
            new_douban_uid = str(poll.user_id or "").strip()
            if old_douban_uid and new_douban_uid and old_douban_uid != new_douban_uid:
                now = datetime.now(timezone.utc)
                stale_rows = list(
                    (
                        await db.execute(
                            select(DoubanWishItem).where(
                                DoubanWishItem.emby_user_id == target_uid,
                                DoubanWishItem.douban_user_id == old_douban_uid,
                                DoubanWishItem.status == "active",
                            )
                        )
                    ).scalars().all()
                )
                for stale in stale_rows:
                    stale.status = "removed"
                    stale.removed_at = now
                    stale.in_emby_collection = False
                    if stale.managed_watchlist and stale.watchlist_entry_id:
                        if await _can_unsubscribe_wish_entry(
                            db, stale.watchlist_entry_id, excluding_wish_id=stale.id
                        ):
                            entry = await db.get(WatchlistEntry, stale.watchlist_entry_id)
                            if entry is not None:
                                target = await db.get(CatalogTarget, entry.target_id)
                                if target is not None and target.status != CatalogTargetStatus.matched:
                                    await unsubscribe(db, entry, target)
                        stale.managed_watchlist = False
                        stale.watchlist_entry_id = None

            if new_douban_uid:
                binding.douban_user_id = new_douban_uid
            if poll.nickname:
                binding.douban_nickname = poll.nickname
            binding.douban_cookie_encrypted = encrypt_binding_cookie(poll.cookie)
            binding.last_sync_error = None

            await resolve_incident(db, auth_incident_key(target_uid), reset_fingerprint=True)
            await resolve_incident(db, "douban:auth_failed", reset_fingerprint=True)

            emby_label = binding.emby_user_name or target_uid
            detail = {
                "emby_user_id": target_uid,
                "emby_user_name": emby_label,
                **({"user_id": poll.user_id} if poll.user_id else {}),
                **({"nickname": poll.nickname} if poll.nickname else {}),
            }
            await record_audit_log(
                db,
                actor=admin.username,
                action="douban.qr_login_succeeded",
                detail=detail,
            )
            await add_event(
                db,
                level="info",
                module="douban_wish",
                event_type="douban.qr_login_succeeded",
                message=(
                    f"通过豆瓣 App 为 Emby 用户「{emby_label}」扫码绑定豆瓣账号（{poll.nickname or poll.user_id}）"
                    if (poll.nickname or poll.user_id)
                    else f"通过豆瓣 App 为 Emby 用户「{emby_label}」扫码更新豆瓣凭据"
                ),
                detail=detail,
            )
            await ensure_task_states(db)
            task_state = await db.get(TaskState, "douban_wish_sync")
            if task_state is not None:
                task_state.run_payload = json.dumps({"emby_user_id": target_uid}, ensure_ascii=False)
            await request_task_run(db, "douban_wish_sync")
            await db.flush()
            invalidate_service_probe_cache()
            label_parts = [p for p in (poll.nickname, f"ID: {poll.user_id}" if poll.user_id else None) if p]
            account_label = f"（{' · '.join(label_parts)}）" if label_parts else ""
            return {
                "status": "confirmed",
                "message": f"已为「{emby_label}」绑定豆瓣账号{account_label}，已自动排队同步想看与个人合集！",
                "user_id": poll.user_id,
                "nickname": poll.nickname,
                "emby_user_id": target_uid,
                "emby_user_name": emby_label,
                "configured": True,
            }

        cookie_row = await db.get(SystemSetting, "douban_cookie")
        if cookie_row is None:
            cookie_row = SystemSetting(key="douban_cookie")
            db.add(cookie_row)
        cookie_row.is_secret = True
        cookie_row.value = encrypt_secret(poll.cookie)

        if poll.user_id:
            uid_row = await db.get(SystemSetting, "douban_user_id")
            if uid_row is None:
                uid_row = SystemSetting(key="douban_user_id")
                db.add(uid_row)
            uid_row.is_secret = False
            uid_row.value = poll.user_id

            # Keep matching per-user binding credentials fresh if already migrated.
            matched_bindings = list(
                (
                    await db.execute(
                        select(DoubanWishBinding).where(
                            DoubanWishBinding.douban_user_id == poll.user_id
                        )
                    )
                ).scalars().all()
            )
            for bound in matched_bindings:
                bound.douban_cookie_encrypted = encrypt_binding_cookie(poll.cookie)
                if poll.nickname:
                    bound.douban_nickname = poll.nickname
                await resolve_incident(
                    db, auth_incident_key(bound.emby_user_id), reset_fingerprint=True
                )

        await resolve_incident(db, "douban:auth_failed", reset_fingerprint=True)
        detail = {
            **({"user_id": poll.user_id} if poll.user_id else {}),
            **({"nickname": poll.nickname} if poll.nickname else {}),
        }
        await record_audit_log(
            db,
            actor=admin.username,
            action="douban.qr_login_succeeded",
            detail=detail,
        )
        await add_event(
            db,
            level="info",
            module="settings",
            event_type="douban.qr_login_succeeded",
            message=(
                f"通过豆瓣 App 扫码登录并更新账号凭据（{poll.nickname or poll.user_id}）"
                if (poll.nickname or poll.user_id)
                else "通过豆瓣 App 扫码登录并更新账号凭据"
            ),
            detail=detail,
        )
        await db.flush()
        invalidate_service_probe_cache()
        invalidate_quark_storage_cache()
        reset_quark_adapter()
        return {
            "status": "confirmed",
            "message": poll.message,
            "user_id": poll.user_id,
            "nickname": poll.nickname,
            "emby_user_id": None,
            "emby_user_name": None,
            "configured": True,
        }

    return {
        "status": poll.status,
        "message": poll.message,
        "user_id": poll.user_id,
        "nickname": poll.nickname,
        "emby_user_id": poll.emby_user_id,
        "emby_user_name": poll.emby_user_name,
        "configured": False,
    }
