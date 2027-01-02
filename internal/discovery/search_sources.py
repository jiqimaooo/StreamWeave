"""Database-backed Telegram search-source configuration and health tracking."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import redact_text
from internal.db.models import (
    SearchIndexEntry,
    SearchSourceChannel,
    SearchSourceConfig,
    SystemSetting,
)


PANSOU_ISSUE_API = "https://api.github.com/repos/fish2018/pansou/issues/4"
CHANNEL_BUCKETS = {"pansou", "custom"}
PROVIDERS = {"pansou", "custom", "hybrid"}
CHANNEL_ID_RE = re.compile(r"[A-Za-z0-9_]+")
DEFAULT_STALE_CHANNEL_DAYS = 180
MUTED_CHANNELS_SETTING_KEY = "search_sources_muted_channels"
CLEANUP_CATEGORIES: tuple[str, ...] = (
    "unhealthy",
    "non_quark",
    "stale",
    "non_media",
)
# 名称虽沿用旧他盘称呼，但实测稳定贡献大量夸克索引的混发频道保护阈值
MIXED_QUARK_PROTECT_INDEXED_THRESHOLD = 100


@dataclass(frozen=True)
class ChannelDefinition:
    channel_id: str
    name: str
    enabled: bool = True


@dataclass(frozen=True)
class CuratedChannelDefinition:
    channel_id: str
    name: str
    category: str
    note: str


# 经 2027-01 实时抓取验活的高活跃、高夸克产出、无短剧/资料噪声的精选夸克影视频道包。
# 前 3 个为 PanSou 列表未收录的增量高质源；其余为实测高产 4K/影视/海外剧/动漫核心王牌频道，
# 在 hybrid 叠加模式下与 PanSou 自动去重合并，在 custom 独立模式下也可单独支撑高质量搜片。
CURATED_QUARK_CHANNELS: tuple[CuratedChannelDefinition, ...] = (
    CuratedChannelDefinition(
        channel_id="Kfc4KFilm",
        name="肯德基の4K影视综合电影云盘站",
        category="新增 · 4K综合影视",
        note="PanSou 未收录；日更 4K 电影与热播剧集，夸克占比极高且零短剧噪声",
    ),
    CuratedChannelDefinition(
        channel_id="Quark_TV",
        name="夸克网盘4K剧集电影分享",
        category="新增 · 4K热剧电影",
        note="PanSou 未收录；日更 4K HDR/60fps 剧集与电影，夸克直出",
    ),
    CuratedChannelDefinition(
        channel_id="aliyungaoqingshipin",
        name="阿里云高清视频（含4K与新番）",
        category="新增 · 4K与动漫番剧",
        note="PanSou 未收录；日更 4K 影视与字幕组新番动漫，零短剧噪声",
    ),
    CuratedChannelDefinition(
        channel_id="Quark_Movies",
        name="夸克云盘影视资源频道",
        category="核心 · 综合4K影视",
        note="夸克主力高产日更频道，覆盖院线电影与热播 4K 剧集",
    ),
    CuratedChannelDefinition(
        channel_id="Aliyun_4K_Movies",
        name="4K影视资源频道（同步夸克）",
        category="核心 · 4K高码影视",
        note="几乎全量 4K 规格发布，高频同步夸克链接",
    ),
    CuratedChannelDefinition(
        channel_id="yunpanx",
        name="云盘影库｜4K影视网盘资源",
        category="核心 · 4K影库",
        note="日更 4K 热门影视与剧集，高健康度稳定源",
    ),
    CuratedChannelDefinition(
        channel_id="kuyupan",
        name="酷鱼 4K云盘影视",
        category="核心 · 4K剧集电影",
        note="超高产 4K 电影与连载剧集，夸克链接更新及时",
    ),
    CuratedChannelDefinition(
        channel_id="Netdisk_Movies",
        name="海外影视资源频道",
        category="核心 · 美日韩海外剧",
        note="专注美剧、日剧、韩剧与海外高分电影，补足外片覆盖",
    ),
    CuratedChannelDefinition(
        channel_id="leoziyuan",
        name="LEO网盘搜集",
        category="核心 · 高产综合影视",
        note="全品类高产日更源，经典老片与热片兼顾",
    ),
    CuratedChannelDefinition(
        channel_id="WFYSFX03",
        name="观影视界[GyWEB]",
        category="核心 · 影视高画质",
        note="日更院线电影与高码率剧集，信噪比高",
    ),
    CuratedChannelDefinition(
        channel_id="TG654TG",
        name="热门影视与综艺网盘频道",
        category="核心 · 影视与综艺",
        note="补足热门综艺、纪录片与国剧连载更新",
    ),
    CuratedChannelDefinition(
        channel_id="PanjClub",
        name="盘酱酱Club✨",
        category="核心 · 精选影视",
        note="高质量电影与剧集整理，老片与口碑片覆盖较好",
    ),
    CuratedChannelDefinition(
        channel_id="alyp_17362",
        name="4K高码率影视分享（主发夸克）",
        category="核心 · 4K HDR/杜比",
        note="高频更新 4K HDR / 60FPS / 杜比音效剧集与国漫",
    ),
)
CURATED_QUARK_CHANNEL_IDS: frozenset[str] = frozenset(
    item.channel_id.lower() for item in CURATED_QUARK_CHANNELS
)


async def get_muted_channels(session: AsyncSession) -> dict[str, dict[str, str]]:
    """Load persisted muted/hidden channel map keyed by lowercase channel_id."""
    row = await session.get(SystemSetting, MUTED_CHANNELS_SETTING_KEY)
    if row is None or not row.value:
        return {}
    try:
        parsed = json.loads(row.value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for key, meta in parsed.items():
        norm_key = str(key or "").strip().lower()
        if not norm_key:
            continue
        if isinstance(meta, dict):
            result[norm_key] = {
                "channel_id": str(meta.get("channel_id") or key),
                "name": str(meta.get("name") or meta.get("channel_id") or key),
                "reason": str(meta.get("reason") or "已屏蔽"),
                "category": str(meta.get("category") or "manual"),
                "muted_at": str(meta.get("muted_at") or ""),
            }
        else:
            result[norm_key] = {
                "channel_id": str(key),
                "name": str(key),
                "reason": str(meta or "已屏蔽"),
                "category": "manual",
                "muted_at": "",
            }
    return result


async def save_muted_channels(
    session: AsyncSession, muted: dict[str, dict[str, str]]
) -> None:
    row = await session.get(SystemSetting, MUTED_CHANNELS_SETTING_KEY)
    payload = json.dumps(muted, ensure_ascii=False, sort_keys=True)
    if row is None:
        session.add(
            SystemSetting(
                key=MUTED_CHANNELS_SETTING_KEY,
                value=payload,
                is_secret=False,
            )
        )
    else:
        row.value = payload
        row.is_secret = False
    await session.flush()


async def mute_channels(
    session: AsyncSession,
    entries: list[dict[str, str]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Mute channels so they stay disabled and hidden from the main list across syncs."""
    if not entries:
        muted = await get_muted_channels(session)
        return {"muted": 0, "newly_muted": 0, "total_muted": len(muted)}
    muted = await get_muted_channels(session)
    timestamp = (_aware_utc(now) or datetime.now(timezone.utc)).isoformat()
    target_keys: set[str] = set()
    changed = 0
    for entry in entries:
        cid = str(entry.get("channel_id") or "").strip()
        if not cid:
            continue
        key = cid.lower()
        target_keys.add(key)
        is_new = key not in muted
        muted[key] = {
            "channel_id": cid,
            "name": str(entry.get("name") or cid).strip() or cid,
            "reason": str(entry.get("reason") or "手动屏蔽").strip() or "手动屏蔽",
            "category": str(entry.get("category") or "manual").strip() or "manual",
            "muted_at": timestamp,
        }
        if is_new:
            changed += 1

    if target_keys:
        rows = (
            await session.execute(
                select(SearchSourceChannel).where(
                    func.lower(SearchSourceChannel.channel_id).in_(target_keys)
                )
            )
        ).scalars().all()
        for row in rows:
            if row.enabled:
                row.enabled = False
        await save_muted_channels(session, muted)
    return {"muted": len(target_keys), "newly_muted": changed, "total_muted": len(muted)}


async def unmute_channels(
    session: AsyncSession,
    channel_ids: list[str],
    *,
    enable_rows: bool = True,
) -> dict[str, Any]:
    """Restore muted channels back into the main list and optionally re-enable them."""
    muted = await get_muted_channels(session)
    target_keys = {str(cid or "").strip().lower() for cid in channel_ids if str(cid or "").strip()}
    if not target_keys:
        return {"restored": 0, "total_muted": len(muted)}
    restored = 0
    for key in target_keys:
        if key in muted:
            del muted[key]
            restored += 1
    if enable_rows:
        rows = (
            await session.execute(
                select(SearchSourceChannel).where(
                    func.lower(SearchSourceChannel.channel_id).in_(target_keys)
                )
            )
        ).scalars().all()
        for row in rows:
            row.enabled = True
    await save_muted_channels(session, muted)
    return {"restored": restored, "total_muted": len(muted)}


def active_providers(provider: str | None) -> tuple[str, ...]:
    """Resolve logical provider mode into persisted channel buckets."""
    normalized = str(provider or "pansou").strip().lower()
    if normalized == "hybrid":
        return ("pansou", "custom")
    if normalized == "custom":
        return ("custom",)
    return ("pansou",)


async def get_search_source_config(session: AsyncSession) -> SearchSourceConfig:
    config = await session.get(SearchSourceConfig, "default")
    if config is None:
        config = SearchSourceConfig(id="default", provider="pansou")
        session.add(config)
        await session.flush()
    return config


def _channel_id(value: Any) -> str | None:
    candidate = str(value or "").strip()
    candidate = re.sub(r"^https?://t\.me/(?:s/)?", "", candidate, flags=re.I)
    candidate = candidate.lstrip("@").split("/", 1)[0].split("?", 1)[0]
    return candidate if CHANNEL_ID_RE.fullmatch(candidate) else None


def parse_custom_channels(payload: Any) -> list[ChannelDefinition]:
    """Accept a JSON list or {"channels": [...]} and normalize common shapes."""
    rows = payload.get("channels") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("JSON 必须是频道数组，或包含 channels 数组")

    channels: dict[str, ChannelDefinition] = {}
    for index, row in enumerate(rows, start=1):
        if isinstance(row, str):
            channel_id = _channel_id(row)
            name = channel_id or ""
            enabled = True
        elif isinstance(row, dict):
            channel_id = _channel_id(
                row.get("channel_id") or row.get("username") or row.get("id") or row.get("url")
            )
            name = str(row.get("name") or row.get("title") or channel_id or "").strip()
            enabled = bool(row.get("enabled", True))
        else:
            raise ValueError(f"第 {index} 个频道格式不正确")
        if not channel_id:
            raise ValueError(f"第 {index} 个频道缺少有效的 channel_id")
        channels[channel_id.lower()] = ChannelDefinition(channel_id, name or channel_id, enabled)
    if not channels:
        raise ValueError("JSON 中没有可导入的频道")
    return list(channels.values())


def parse_pansou_channels(issue_body: str) -> list[ChannelDefinition]:
    match = re.search(
        r"TG频道\s*\d+个.*?export\s+CHANNELS=([^\n`]+)", issue_body, re.S | re.I
    )
    if not match:
        raise ValueError("盘搜频道列表格式已变化，无法解析")
    return parse_custom_channels(
        [value.strip() for value in match.group(1).split(",") if value.strip()]
    )


async def replace_provider_channels(
    session: AsyncSession,
    provider: str,
    channels: list[ChannelDefinition],
) -> tuple[int, int, int]:
    if provider not in CHANNEL_BUCKETS:
        raise ValueError("不支持的搜索源")
    existing = {
        row.channel_id.lower(): row
        for row in (
            await session.execute(
                select(SearchSourceChannel).where(SearchSourceChannel.provider == provider)
            )
        ).scalars()
    }
    incoming = {row.channel_id.lower(): row for row in channels}
    muted = await get_muted_channels(session) if provider == "pansou" else {}
    muted_dirty = False
    now_iso = datetime.now(timezone.utc).isoformat()
    created = 0
    updated = 0
    for key, definition in incoming.items():
        row = existing.get(key)
        is_muted = provider == "pansou" and key in muted
        if row is None:
            enabled = definition.enabled
            if is_muted:
                enabled = False
            elif provider == "pansou":
                auto_cat, auto_reason = classify_channel_cleanup(
                    definition.channel_id,
                    definition.name,
                )
                if auto_cat in {"non_media", "non_quark", "unhealthy"} and auto_reason:
                    enabled = False
                    muted[key] = {
                        "channel_id": definition.channel_id,
                        "name": definition.name,
                        "reason": auto_reason,
                        "category": auto_cat,
                        "muted_at": now_iso,
                    }
                    muted_dirty = True
            session.add(
                SearchSourceChannel(
                    provider=provider,
                    channel_id=definition.channel_id,
                    name=definition.name,
                    enabled=enabled,
                )
            )
            created += 1
        else:
            changed = row.name != definition.name
            row.name = definition.name
            if provider == "custom" and row.enabled != definition.enabled:
                row.enabled = definition.enabled
                changed = True
            elif is_muted and row.enabled:
                row.enabled = False
                changed = True
            updated += int(changed)
    if muted_dirty:
        await save_muted_channels(session, muted)
    removed_ids = [row.id for key, row in existing.items() if key not in incoming]
    if removed_ids:
        await session.execute(
            delete(SearchSourceChannel).where(SearchSourceChannel.id.in_(removed_ids))
        )
    await session.flush()
    return created, updated, len(removed_ids)


async def sync_pansou_channels(
    session: AsyncSession,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, int]:
    config = await get_search_source_config(session)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=10),
            follow_redirects=True,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "StreamWeave/1.0",
            },
        ) as client:
            response = await client.get(PANSOU_ISSUE_API)
            response.raise_for_status()
            channels = parse_pansou_channels(str(response.json().get("body") or ""))
        created, updated, removed = await replace_provider_channels(
            session, "pansou", channels
        )
        config.last_synced_at = datetime.now(timezone.utc)
        config.last_sync_error = None
        await session.flush()
        return {
            "total": len(channels),
            "created": created,
            "updated": updated,
            "removed": removed,
        }
    except Exception as exc:
        config.last_sync_error = redact_text(str(exc) or type(exc).__name__)
        await session.flush()
        raise


async def sync_pansou_if_due(
    session: AsyncSession,
    *,
    max_age: timedelta = timedelta(days=1),
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Refresh the selected PanSou catalog without creating another scheduler job."""
    config = await get_search_source_config(session)
    if config.provider not in {"pansou", "hybrid"}:
        return False
    now = datetime.now(timezone.utc)
    if config.last_synced_at:
        last_synced_at = config.last_synced_at
        if last_synced_at.tzinfo is None:
            last_synced_at = last_synced_at.replace(tzinfo=timezone.utc)
        if now - last_synced_at < max_age:
            return False
    await sync_pansou_channels(session, transport=transport)
    return True


_NON_MEDIA_CHANNEL_IDS: frozenset[str] = frozenset(
    {
        "booksrealm",
        "rjyxfx",
        "d_wusun",
        "xuexiziliaobaibaoku",
        "dzsgx",
        "kaipanshare",
        "zhoulanziyuan",
        "jdbigdiscount",
        "xxzlzn",
        "xxziliao",
        "wpzyk",
        "kuake0007",
        "yoyokuakeduanju",
        "kduanju",
        "cbduanju",
        "duanjushare",
        "xiangnikanj",
        "zdqxm",
    }
)
_NON_MEDIA_CHANNEL_RE = re.compile(
    r"(?:duanju|短剧|微剧|爽剧|擦边|无码|精选\s*av|成人|里番|写真|有声|听书|"
    r"电子书|书籍|kindle|学习资料|考公|考研|自习室|小学|初中|高中|教材|网课|教程|课程|"
    r"ai工具|开源项目|实用网站|无损音乐|无损|wusun|软件分享|破解软件|安卓软件|游戏软件|"
    r"京东|优惠券|羊毛|线报|壁纸|wallpaper)",
    re.I,
)
_NON_QUARK_ONLY_DRIVE_RE = re.compile(
    r"(?:123云盘|光鸭云盘|光鸭|天翼云盘|移动云盘|百度网盘|迅雷网盘|迅雷云盘|uc网盘|115网盘|115影视|115资源|gweb[ ]*光鸭)",
    re.I,
)
_QUARK_HINT_RE = re.compile(r"(?:夸克|quark|kuake)", re.I)
_ADULT_OR_DRAMA_RE = re.compile(r"(?:duanju|短剧|微剧|擦边|无码|精选\s*av|成人|里番|写真)", re.I)
_MEDIA_CHANNEL_HINT_RE = re.compile(
    r"(?:影视|电影|剧集|美剧|日剧|韩剧|动漫|番剧|纪录片|综艺|4k|蓝光|原盘)",
    re.I,
)
_DEAD_TG_TITLE_RE = re.compile(r"^telegram:[ ]*contact[ ]*@", re.I)


def is_dead_channel_title(name: str | None) -> bool:
    return bool(_DEAD_TG_TITLE_RE.match(str(name or "").strip()))


def _aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def classify_channel_cleanup(
    channel_id: str,
    name: str,
    *,
    health_status: str = "unknown",
    fetch_count: int = 0,
    quark_links_found: int = 0,
    indexed_links: int = 0,
    last_post_at: datetime | None = None,
    stale_days: int | None = None,
    now: datetime | None = None,
) -> tuple[str | None, str | None]:
    """Classify a channel into (category, reason) for one-click cleanup while protecting proven mixed-Quark sources."""
    cid = str(channel_id or "").strip().lower()
    raw_name = str(name or "").strip()
    combined = f"{cid} {raw_name}"

    if _ADULT_OR_DRAMA_RE.search(combined) or cid in {
        "yoyokuakeduanju",
        "kduanju",
        "cbduanju",
        "duanjushare",
        "xiangnikanj",
        "zdqxm",
        "xxzlzn",
    }:
        return "non_media", "短剧/擦边噪声"
    if cid in _NON_MEDIA_CHANNEL_IDS:
        return "non_media", "非影视资料/软件"
    if _NON_MEDIA_CHANNEL_RE.search(combined) and not _MEDIA_CHANNEL_HINT_RE.search(combined):
        return "non_media", "非影视资料/软件"

    # 纯非夸克 / 零夸克判定：对实测已稳定索引大量夸克资源的旧名混发源（如迅雷/阿里老频道）予以保护
    proven_quark_yield = (
        cid in CURATED_QUARK_CHANNEL_IDS
        or indexed_links >= MIXED_QUARK_PROTECT_INDEXED_THRESHOLD
    )
    if (
        not proven_quark_yield
        and _NON_QUARK_ONLY_DRIVE_RE.search(combined)
        and not _QUARK_HINT_RE.search(combined)
    ):
        return "non_quark", "非夸克网盘频道"
    if fetch_count >= 3 and quark_links_found <= 0 and indexed_links <= 0:
        return "non_quark", "连续抓取零夸克产出"

    if stale_days and stale_days > 0 and fetch_count >= 1 and last_post_at is not None:
        current = _aware_utc(now or datetime.now(timezone.utc))
        post_at = _aware_utc(last_post_at)
        assert current is not None and post_at is not None
        if current - post_at > timedelta(days=stale_days):
            return "stale", f"长期停更（超过 {stale_days} 天）"

    if health_status == "unhealthy" or _DEAD_TG_TITLE_RE.match(raw_name):
        return "unhealthy", "频道失效或异常"

    return None, None


def noise_reason(
    channel_id: str,
    name: str,
    *,
    fetch_count: int = 0,
    quark_links_found: int = 0,
    indexed_links: int = 0,
    last_post_at: datetime | None = None,
    stale_days: int | None = None,
    now: datetime | None = None,
) -> str | None:
    """Return a concise Chinese reason when a channel is non-media, non-Quark, or dead."""
    category, reason = classify_channel_cleanup(
        channel_id,
        name,
        health_status="unknown",
        fetch_count=fetch_count,
        quark_links_found=quark_links_found,
        indexed_links=indexed_links,
        last_post_at=last_post_at,
        stale_days=stale_days,
        now=now,
    )
    if category in {"non_media", "non_quark", "stale"}:
        return reason
    return None


def is_non_media_or_non_quark_channel(
    channel_id: str,
    name: str,
    *,
    fetch_count: int = 0,
    quark_links_found: int = 0,
    last_post_at: datetime | None = None,
    stale_days: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Filter out zero-Quark-yield channels and pure non-video/short-drama channels."""
    return (
        noise_reason(
            channel_id,
            name,
            fetch_count=fetch_count,
            quark_links_found=quark_links_found,
            last_post_at=last_post_at,
            stale_days=stale_days,
            now=now,
        )
        is not None
    )


async def merge_curated_channels(
    session: AsyncSession,
    *,
    activate_hybrid: bool = True,
    cleanup_noise: bool = False,
    stale_days: int = DEFAULT_STALE_CHANNEL_DAYS,
) -> dict[str, Any]:
    """Incrementally merge verified curated Quark channels into custom bucket without overwriting user rows."""
    existing = {
        row.channel_id.lower(): row
        for row in (
            await session.execute(
                select(SearchSourceChannel).where(SearchSourceChannel.provider == "custom")
            )
        ).scalars()
    }
    created = 0
    updated = 0
    for item in CURATED_QUARK_CHANNELS:
        key = item.channel_id.lower()
        row = existing.get(key)
        if row is None:
            session.add(
                SearchSourceChannel(
                    provider="custom",
                    channel_id=item.channel_id,
                    name=item.name,
                    enabled=True,
                )
            )
            created += 1
        else:
            changed = row.name != item.name or not row.enabled
            row.name = item.name
            row.enabled = True
            if changed:
                updated += 1
    config = await get_search_source_config(session)
    if activate_hybrid:
        config.provider = "hybrid"
    # 确保精选频道不被先前的屏蔽列表挡住
    await unmute_channels(
        session,
        [item.channel_id for item in CURATED_QUARK_CHANNELS],
        enable_rows=False,
    )
    await session.flush()

    noise_result = {"disabled": 0, "reasons": {}}
    if cleanup_noise:
        noise_result = await disable_noise_channels(
            session,
            provider="pansou",
            stale_days=stale_days,
        )
    return {
        "total": len(CURATED_QUARK_CHANNELS),
        "created": created,
        "updated": updated,
        "provider": config.provider,
        "noise_disabled": noise_result["disabled"],
        "noise_reasons": noise_result["reasons"],
    }


async def disable_noise_channels(
    session: AsyncSession,
    *,
    provider: str | None = None,
    stale_days: int = DEFAULT_STALE_CHANNEL_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Disable enabled channels identified as non-media, short-drama, zero-Quark, or long-stale."""
    config = await get_search_source_config(session)
    buckets = active_providers(provider or config.provider)
    rows = (
        await session.execute(
            select(SearchSourceChannel).where(
                SearchSourceChannel.provider.in_(buckets),
                SearchSourceChannel.enabled.is_(True),
            )
        )
    ).scalars().all()
    disabled = 0
    reasons: dict[str, int] = {}
    for row in rows:
        reason = noise_reason(
            row.channel_id,
            row.name,
            fetch_count=int(row.fetch_count or 0),
            quark_links_found=int(row.quark_links_found or 0),
            last_post_at=row.last_post_at,
            stale_days=stale_days,
            now=now,
        )
        if reason is not None:
            row.enabled = False
            disabled += 1
            reasons[reason] = reasons.get(reason, 0) + 1
    await session.flush()
    return {"disabled": disabled, "reasons": reasons}


async def cleanup_and_mute_channels(
    session: AsyncSession,
    *,
    provider: str | None = None,
    categories: list[str] | tuple[str, ...] | None = None,
    stale_days: int = DEFAULT_STALE_CHANNEL_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One-click cleanup: disable and mute unhealthy, non-Quark, stale, or non-media channels."""
    config = await get_search_source_config(session)
    buckets = active_providers(provider or config.provider)
    selected_categories = {
        str(cat).strip()
        for cat in (categories if categories is not None else CLEANUP_CATEGORIES)
        if str(cat).strip() in CLEANUP_CATEGORIES
    }
    if not selected_categories:
        muted = await get_muted_channels(session)
        return {"muted": 0, "categories": {}, "total_muted": len(muted)}

    muted = await get_muted_channels(session)
    rows = (
        await session.execute(
            select(SearchSourceChannel).where(SearchSourceChannel.provider.in_(buckets))
        )
    ).scalars().all()
    channel_ids = [row.channel_id for row in rows]
    indexed_counts: dict[str, int] = {}
    if channel_ids:
        indexed_rows = (
            await session.execute(
                select(
                    SearchIndexEntry.source_channel,
                    func.count(SearchIndexEntry.id),
                )
                .where(SearchIndexEntry.source_channel.in_(channel_ids))
                .group_by(SearchIndexEntry.source_channel)
            )
        ).all()
        indexed_counts = {str(cid).lower(): int(cnt) for cid, cnt in indexed_rows}

    to_mute: dict[str, dict[str, str]] = {}
    category_counts: dict[str, int] = {}
    for row in rows:
        key = row.channel_id.lower()
        if key in muted or key in to_mute:
            continue
        category, reason = classify_channel_cleanup(
            row.channel_id,
            row.name,
            health_status=str(row.health_status or "unknown"),
            fetch_count=int(row.fetch_count or 0),
            quark_links_found=int(row.quark_links_found or 0),
            indexed_links=indexed_counts.get(key, 0),
            last_post_at=row.last_post_at,
            stale_days=stale_days,
            now=now,
        )
        if category in selected_categories and reason:
            to_mute[key] = {
                "channel_id": row.channel_id,
                "name": row.name,
                "reason": reason,
                "category": category,
            }
            category_counts[category] = category_counts.get(category, 0) + 1

    mute_res = await mute_channels(session, list(to_mute.values()), now=now)
    return {
        "muted": len(to_mute),
        "categories": category_counts,
        "total_muted": mute_res["total_muted"],
    }


async def enabled_search_channels(
    session: AsyncSession,
    *,
    media_only: bool = False,
) -> list[dict[str, str]]:
    config = await get_search_source_config(session)
    buckets = active_providers(config.provider)
    muted = await get_muted_channels(session)
    rows = (
        await session.execute(
            select(SearchSourceChannel)
            .where(
                SearchSourceChannel.provider.in_(buckets),
                SearchSourceChannel.enabled.is_(True),
            )
            .order_by(
                SearchSourceChannel.health_score.desc(),
                SearchSourceChannel.name.asc(),
            )
        )
    ).scalars().all()
    # Deduplicate case-insensitively across pansou + custom while keeping custom metadata preferred on ties.
    ordered_rows = sorted(
        rows,
        key=lambda r: (
            -(int(r.health_score or 0)),
            0 if r.provider == "custom" else 1,
            str(r.name or "").lower(),
        ),
    )
    seen_ids: set[str] = set()
    result: list[dict[str, str]] = []
    for row in ordered_rows:
        key = row.channel_id.lower()
        if key in seen_ids or key in muted:
            continue
        if media_only and is_non_media_or_non_quark_channel(
            row.channel_id,
            row.name,
            fetch_count=int(row.fetch_count or 0),
            quark_links_found=int(row.quark_links_found or 0),
        ):
            continue
        seen_ids.add(key)
        result.append({"name": row.name, "channel_id": row.channel_id})
    return result


def _health_score(channel: SearchSourceChannel) -> int:
    if channel.fetch_count <= 0:
        return 0
    success_rate = channel.success_count / channel.fetch_count
    links_per_success = channel.quark_links_found / max(1, channel.success_count)
    latency = (
        channel.average_latency_ms
        if channel.average_latency_ms is not None
        else 20_000
    )
    availability = round(success_rate * 50)
    yield_score = min(35, round(links_per_success * 3))
    latency_score = (
        15
        if latency <= 1_000
        else 10
        if latency <= 3_000
        else 5
        if latency <= 8_000
        else 0
    )
    failure_penalty = min(30, channel.consecutive_failures * 10)
    return max(0, min(100, availability + yield_score + latency_score - failure_penalty))


async def record_channel_probes(
    session: AsyncSession,
    provider: str | tuple[str, ...],
    probes: list[Any],
) -> None:
    if not probes:
        return
    buckets = (
        active_providers(provider)
        if isinstance(provider, str)
        else tuple(provider)
    )
    channel_ids_lower = {str(probe.channel_id).lower() for probe in probes}
    rows = (
        await session.execute(
            select(SearchSourceChannel).where(
                SearchSourceChannel.provider.in_(buckets),
                func.lower(SearchSourceChannel.channel_id).in_(channel_ids_lower),
            )
        )
    ).scalars().all()
    by_id: dict[str, list[SearchSourceChannel]] = {}
    for row in rows:
        by_id.setdefault(row.channel_id.lower(), []).append(row)
    now = datetime.now(timezone.utc)
    for probe in probes:
        matched_rows = by_id.get(str(probe.channel_id).lower())
        if not matched_rows:
            continue
        for row in matched_rows:
            previous_fetches = row.fetch_count
            row.fetch_count += 1
            row.last_checked_at = now
            latency_ms = max(0, int(probe.latency_ms))
            row.average_latency_ms = (
                latency_ms
                if row.average_latency_ms is None
                else round((row.average_latency_ms * previous_fetches + latency_ms) / row.fetch_count)
            )
            if probe.ok:
                if row.provider == "pansou" and probe.name and row.name == row.channel_id:
                    row.name = str(probe.name)[:256]
                row.success_count += 1
                row.consecutive_failures = 0
                row.quark_links_found += max(0, int(probe.link_count))
                row.last_success_at = now
                row.last_error = None
                if probe.last_post_at:
                    probe_post = (
                        probe.last_post_at.replace(tzinfo=timezone.utc)
                        if probe.last_post_at.tzinfo is None
                        else probe.last_post_at.astimezone(timezone.utc)
                    )
                    row_post = (
                        None
                        if row.last_post_at is None
                        else (
                            row.last_post_at.replace(tzinfo=timezone.utc)
                            if row.last_post_at.tzinfo is None
                            else row.last_post_at.astimezone(timezone.utc)
                        )
                    )
                    if row_post is None or probe_post > row_post:
                        row.last_post_at = probe_post
                probe_message_id = getattr(probe, "last_message_id", None)
                if probe_message_id is not None and (
                    row.last_message_id is None
                    or probe_message_id > row.last_message_id
                ):
                    row.last_message_id = probe_message_id
            else:
                row.consecutive_failures += 1
                row.last_error = redact_text(str(probe.error) or "频道抓取失败")[:1000]
            row.health_score = _health_score(row)
            row.health_status = (
                "healthy"
                if row.health_score >= 75
                else "degraded"
                if row.health_score >= 45
                else "unhealthy"
            )
    await session.flush()
