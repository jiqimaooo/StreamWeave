from __future__ import annotations

import logging
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select

from adapters.quark.direct import DirectQuarkAdapter
from apps.api.deps import CurrentAdmin, DbSession
from internal.config.runtime import EDITABLE_KEYS, SECRET_KEYS, get_effective_settings
from internal.db.models import CopyStatus, PersonalCopy, SystemSetting
from internal.emby.client import EmbyClient
from internal.monitoring import add_event
from internal.openlist.client import OpenListClient
from internal.security.auth import decrypt_secret, encrypt_secret

logger = logging.getLogger("streamweave.settings")

router = APIRouter(prefix="/settings", tags=["settings"])

GROUPS = {
    "quark": ["quark_cookie", "play_url_cache_ttl", "quark_min_video_size_mb"],
    "tmdb": [
        "tmdb_read_access_token", "tmdb_api_key", "tmdb_language",
        "trending_source", "tmdb_movie_release_delay_days",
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
    target: Literal["quark", "tmdb", "emby", "openlist"]
    values: dict[str, Any] = {}
    clear_keys: list[str] = []



def _public_value(key: str, value: Any) -> dict[str, Any]:
    if key in SECRET_KEYS:
        return {"value": None, "configured": bool(value), "secret": True}
    return {"value": value, "configured": bool(value), "secret": False}


@router.get("")
async def get_public_settings(db: DbSession, admin: CurrentAdmin):
    settings = await get_effective_settings(db)
    return {
        "groups": {
            group: {key: _public_value(key, getattr(settings, key)) for key in keys}
            for group, keys in GROUPS.items()
        }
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
    await add_event(
        db, level="info", module="settings", event_type="settings.updated",
        message=f"更新了 {len(changed)} 项系统配置", detail={"keys": changed},
    )
    await db.flush()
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
        candidate_settings = type(settings).model_validate(candidate)
        if payload.target == "emby":
            result = await EmbyClient(candidate_settings).test_connection()
            return {"ok": result.ok, "message": result.message}
        if payload.target == "openlist":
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
            return {"ok": False, "message": f"TMDB 凭据验证失败：{exc}"}
        if candidate_settings.trending_source == "douban":
            douban = DoubanClient(candidate_settings)
            movies = await douban.hot("movie", limit=1)
            shows = await douban.hot("tv", limit=1)
            if not movies or not shows:
                return {"ok": False, "message": "TMDB 连接正常，但豆瓣热门榜单未返回数据"}
            return {"ok": True, "message": "豆瓣榜单与 TMDB 凭据验证正常"}
        return {"ok": True, "message": "TMDB 连接正常"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}
