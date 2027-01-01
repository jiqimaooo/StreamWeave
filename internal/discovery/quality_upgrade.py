"""Automated library-scoped quality upgrade engine (4K disc/REMUX -> 4K -> 1080p REMUX -> BluRay).

Upgrades existing movies and multi-episode shows in place while preserving
MediaFile IDs and STRM paths, skipping actively playing files, and filtering
out multi-link digest spam, franchise installment mix-ups, and degraded rips.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.coordination import catalog_write
from internal.catalog.quark_expand import episode_numbers
from internal.common.logging import get_logger
from internal.common.redis import get_redis_client
from internal.config.settings import Settings
from internal.db.base import get_session_factory
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    DirectedSearchApplication,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PlaybackRepairJob,
    ResourceRejection,
    SearchIndexEntry,
    SearchIndexTerm,
    SourceStatus,
)
from internal.discovery.hot_targets import (
    DOUBAN_TOP250_COLLECTION,
    DOUBAN_VARIETY_COLLECTION,
)
from internal.discovery.media_quality import (
    is_degraded_release,
    is_strict_quality_upgrade,
    is_uhd_original,
    parse_specs,
    video_quality_rank,
)
from internal.discovery.resource_matching import (
    candidate_has_excluded_content,
    candidate_is_non_video_noise,
    contains_excluded_marker,
    extract_years,
    is_companion_video_path,
    resource_text_contains_alias,
    select_movie_videos,
    series_video_matches,
    tmdb_title_aliases,
)
from internal.discovery.search_index import (
    SearchCandidate,
    index_terms,
    mark_index_invalid,
    mark_index_verified,
    store_candidates,
)
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.supplement import IndependentSearchClient
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator

logger = get_logger("quality_upgrade")

QUALITY_UPGRADE_TASK_KEY = "quality_upgrade"

def _lib_meta(lib_id: str, label: str, group: str, desc: str) -> dict[str, str]:
    return {"key": lib_id, "label": label, "group": group, "desc": desc}


QUALITY_UPGRADE_LIBRARIES: tuple[dict[str, str], ...] = (
    _lib_meta("douban_top250", "豆瓣电影 Top 250", "精选榜单", "豆瓣 Top 250 经典电影，优先冲 4K 原盘 / REMUX"),
    _lib_meta("hot_movie", "豆瓣热门电影", "精选榜单", "每日同步的热门电影榜单（兼容 TMDB 热门电影）"),
    _lib_meta("hot_tv", "豆瓣热门剧集", "精选榜单", "每日同步的热门电视剧榜单，按单集逐集升高清"),
    _lib_meta("hot_variety", "豆瓣热门综艺", "精选榜单", "每日同步的热门综艺榜单，按期逐集升高清"),
    _lib_meta("movie", "电影", "主媒体库", "全库已上架电影（STRM/电影）"),
    _lib_meta("tv", "剧集", "主媒体库", "全库已上架电视剧（STRM/电视剧）"),
    _lib_meta("variety", "综艺", "主媒体库", "全库已上架综艺节目（STRM/综艺）"),
    _lib_meta("anime", "动漫", "主媒体库", "全库已上架番剧与动画电影（STRM/动漫）"),
    _lib_meta("documentary", "纪录片", "主媒体库", "全库已上架纪录片（STRM/纪录片）"),
)

LIBRARY_KEY_ORDER = tuple(entry["key"] for entry in QUALITY_UPGRADE_LIBRARIES)
LIBRARY_KEY_SET = set(LIBRARY_KEY_ORDER)
LIBRARY_LABELS = {entry["key"]: entry["label"] for entry in QUALITY_UPGRADE_LIBRARIES}

DEFAULT_ENABLED_LIBRARIES: dict[str, bool] = {
    "douban_top250": True,
    "hot_movie": True,
    "hot_tv": True,
    "hot_variety": False,
    "movie": False,
    "tv": False,
    "variety": False,
    "anime": False,
    "documentary": False,
}


class QualityUpgradeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    libraries: dict[str, bool] = Field(
        default_factory=lambda: dict(DEFAULT_ENABLED_LIBRARIES)
    )
    max_items_per_run: int = Field(default=30, ge=1, le=500)
    cooldown_days: int = Field(default=7, ge=0, le=90)
    use_remote_search: bool = True

    @field_validator("libraries", mode="before")
    @classmethod
    def _normalize_libraries(cls, value: Any) -> dict[str, bool]:
        merged = dict(DEFAULT_ENABLED_LIBRARIES)
        if value is None:
            return merged
        if not isinstance(value, dict):
            raise ValueError("libraries 必须是媒体库开关字典")
        unknown = [k for k in value if k not in LIBRARY_KEY_SET]
        if unknown:
            raise ValueError(f"不支持的媒体库标识：{', '.join(sorted(map(str, unknown)))}")
        for k, v in value.items():
            if not isinstance(v, bool):
                raise ValueError(f"媒体库 {k} 的开关值必须是布尔值")
            merged[k] = v
        return merged

    def enabled_libraries(self) -> list[str]:
        return [key for key in LIBRARY_KEY_ORDER if self.libraries.get(key)]


def parse_quality_upgrade_config(raw: str | dict | None) -> QualityUpgradeConfig:
    if isinstance(raw, str):
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            data = {}
    elif isinstance(raw, dict):
        data = raw
    else:
        data = {}
    try:
        return QualityUpgradeConfig.model_validate(data)
    except Exception:  # noqa: BLE001
        return QualityUpgradeConfig()


_SHARE_ID_RE = re.compile(r"/s/([^/?#]+)")
_PUNCT_STRIP_RE = re.compile(r"[\s·‧・•：:，,。！？!?\-_/\\()（）\[\]【】《》'\"`]+")
_MOVIE_TV_NOISE_RE = re.compile(
    r"(?:全\s*\d{2,}\s*集|共\s*\d{2,}\s*集|更新至|更至|第\s*\d+\s*集|短剧|国产剧|国剧|韩剧|美剧|日剧|泰剧|港剧|台剧"
    r"|(?<![a-z0-9])s\d{1,2}(?:e\d{1,3}|-s\d{1,2})?(?![a-z0-9])|解说|影评|深度解析|拉片|混剪|盘点|回顾|采访|幕后|预告)",
    re.I,
)
_SHOW_NOISE_RE = re.compile(
    r"(?:解说|影评|深度解析|拉片|混剪|盘点|回顾|采访|预告|花絮合集|OST|原声带)",
    re.I,
)
_COLLECTION_MARKER_RE = re.compile(
    r"(?:合集|全集|系列|三部曲|四部曲|五部曲|全\s*[2-9]\s*部|1\s*[-~至到]\s*[2-9]|两部曲|经典电影|豆瓣\s*top\s*250|top\s*250)",
    re.I,
)
_EPISODE_STEM_RE = re.compile(
    r"^(?:ep|e|第)?\s*\d{1,3}(?:[_.\-\s]*(?:集|话|60fps|120fps|4k|2160p|1080p|720p|hdr|dv|国语|粤语|英语|日语|韩语|中字|双语|原声|hq|修复|版))*$",
    re.I,
)
_MIN_REAL_MOVIE_BYTES = 300 * 1024**2
_MIN_REAL_EPISODE_BYTES = 80 * 1024**2

_FRANCHISE_RULES: list[tuple[str, list[str], list[tuple[str, str, str]]]] = [
    (
        "哈利波特",
        ["哈利波特 4K", "哈利波特全集 4K"],
        [
            ("hp1", r"魔法石|philosopher|sorcerer", r"魔法石|philosopher|sorcerer|harry[\s._-]*potter[\s._-]*(?:0?1|i)(?![0-9i])|\bhp[\s._-]*0?1\b"),
            ("hp2", r"密室|chamber", r"密室|chamber|harry[\s._-]*potter[\s._-]*(?:0?2|ii)(?![0-9i])|\bhp[\s._-]*0?2\b"),
            ("hp3", r"阿兹卡班|prisoner|azkaban", r"阿兹卡班|prisoner|azkaban|harry[\s._-]*potter[\s._-]*(?:0?3|iii)(?![0-9i])|\bhp[\s._-]*0?3\b"),
            ("hp4", r"火焰杯|goblet", r"火焰杯|goblet|harry[\s._-]*potter[\s._-]*(?:0?4|iv)(?![0-9])|\bhp[\s._-]*0?4\b"),
            ("hp5", r"凤凰社|phoenix", r"凤凰社|phoenix|harry[\s._-]*potter[\s._-]*(?:0?5|v)(?![a-z0-9])|\bhp[\s._-]*0?5\b"),
            ("hp6", r"混血王子|half[\s._-]*blood", r"混血王子|half[\s._-]*blood|harry[\s._-]*potter[\s._-]*(?:0?6|vi)(?![0-9i])|\bhp[\s._-]*0?6\b"),
            ("hp7a", r"死亡圣器.*(?:上|part[\s._-]*1|pt\.?[\s._-]*1)", r"死亡圣器[^0-9]*上|死亡圣器.*(?:part|pt)\.?\s*1|deathly[\s._-]*hallows.*(?:part|pt)\.?\s*(?:1|i)(?![0-9i])|\bhp[\s._-]*0?7[\s._-]*(?:a|1|上)"),
            ("hp7b", r"死亡圣器.*(?:下|part[\s._-]*2|pt\.?[\s._-]*2)", r"死亡圣器[^0-9]*下|死亡圣器.*(?:part|pt)\.?\s*2|deathly[\s._-]*hallows.*(?:part|pt)\.?\s*(?:2|ii)(?![0-9i])|\bhp[\s._-]*0?(?:8|7[\s._-]*(?:b|2|下))"),
        ],
    ),
    (
        "指环王",
        ["指环王 4K", "指环王三部曲 4K"],
        [
            ("lotr1", r"护戒|魔戒现身|fellowship|指环王\s*1", r"护戒|魔戒现身|fellowship|指环王[\s._-]*1(?![0-9])|魔戒[\s._-]*1(?![0-9])"),
            ("lotr2", r"双塔|two[\s._-]*towers|指环王\s*2", r"双塔|two[\s._-]*towers|指环王[\s._-]*2(?![0-9])|魔戒[\s._-]*2(?![0-9])"),
            ("lotr3", r"王者无敌|王者归来|return[\s._-]*of[\s._-]*the[\s._-]*king|指环王\s*3", r"王者无敌|王者归来|return[\s._-]*of[\s._-]*the[\s._-]*king|指环王[\s._-]*3(?![0-9])|魔戒[\s._-]*3(?![0-9])"),
        ],
    ),
    (
        "无间道",
        ["无间道 4K", "无间道三部曲 4K"],
        [
            ("ia3", r"无间道\s*[3三Ⅲ]|终极无间|infernal[\s._-]*affairs[\s._-]*(?:iii|3)", r"无间道[\s._-]*[3三Ⅲ]|终极无间|infernal[\s._-]*affairs[\s._-]*(?:iii|3)(?![0-9i])"),
            ("ia2", r"无间道\s*[2二Ⅱ]|infernal[\s._-]*affairs[\s._-]*(?:ii|2)", r"无间道[\s._-]*[2二Ⅱ]|infernal[\s._-]*affairs[\s._-]*(?:ii|2)(?![0-9i])"),
            ("ia1", r"^无间道$|无间道\s*[1一Ⅰ]|infernal[\s._-]*affairs$", r"无间道[\s._-]*[1一Ⅰ]|infernal[\s._-]*affairs[\s._-]*(?:i|1)(?![0-9i])"),
        ],
    ),
    (
        "加勒比海盗",
        ["加勒比海盗 4K", "加勒比海盗全集 4K"],
        [
            ("potc1", r"黑珍珠|black[\s._-]*pearl|加勒比海盗\s*1", r"黑珍珠|black[\s._-]*pearl|加勒比海盗[\s._-]*0?1(?![0-9])"),
            ("potc2", r"聚魂棺|dead[\s._-]*man|加勒比海盗\s*2", r"聚魂棺|dead[\s._-]*man|加勒比海盗[\s._-]*0?2(?![0-9])"),
            ("potc3", r"世界尽头|world.*end|加勒比海盗\s*3", r"世界尽头|world.*end|加勒比海盗[\s._-]*0?3(?![0-9])"),
            ("potc4", r"惊涛怪浪|stranger[\s._-]*tides|加勒比海盗\s*4", r"惊涛怪浪|stranger[\s._-]*tides|加勒比海盗[\s._-]*0?4(?![0-9])"),
            ("potc5", r"死无对证|dead[\s._-]*men[\s._-]*tell|加勒比海盗\s*5", r"死无对证|dead[\s._-]*men[\s._-]*tell|加勒比海盗[\s._-]*0?5(?![0-9])"),
        ],
    ),
    (
        "神偷奶爸",
        ["神偷奶爸 4K", "神偷奶爸全集 4K"],
        [
            ("dm4", r"神偷奶爸\s*4|despicable[\s._-]*me[\s._-]*4", r"神偷奶爸[\s._-]*4|despicable[\s._-]*me[\s._-]*4"),
            ("dm3", r"神偷奶爸\s*3|despicable[\s._-]*me[\s._-]*3", r"神偷奶爸[\s._-]*3|despicable[\s._-]*me[\s._-]*3"),
            ("dm2", r"神偷奶爸\s*2|despicable[\s._-]*me[\s._-]*2", r"神偷奶爸[\s._-]*2|despicable[\s._-]*me[\s._-]*2"),
            ("dm1", r"^神偷奶爸$|despicable[\s._-]*me$", r"神偷奶爸[\s._-]*1(?![0-9])|despicable[\s._-]*me[\s._-]*1(?![0-9])"),
        ],
    ),
    (
        "大话西游",
        ["大话西游 4K", "月光宝盒 4K"],
        [
            ("co1", r"月光宝盒|pandora", r"月光宝盒|pandora|part[\s._-]*(?:one|1)\b|大话西游[\s._-]*(?:1|上)"),
            ("co2", r"大圣娶亲|仙履奇缘|cinderella", r"大圣娶亲|仙履奇缘|cinderella|part[\s._-]*(?:two|2)\b|大话西游[\s._-]*(?:2|下)"),
        ],
    ),
    (
        "小森林",
        ["小森林 4K", "小森林 REMUX"],
        [
            ("lf1", r"夏秋|夏・秋|summer", r"夏秋|夏[·・\s_-]*秋|summer|autumn"),
            ("lf2", r"冬春|冬・春|winter", r"冬春|冬[·・\s_-]*春|winter|spring"),
        ],
    ),
    (
        "爱在",
        ["爱在三部曲 4K", "爱在三部曲 REMUX"],
        [
            ("bf1", r"黎明|sunrise", r"黎明|sunrise"),
            ("bf2", r"日落|sunset", r"日落|sunset"),
            ("bf3", r"午夜|midnight", r"午夜|midnight"),
        ],
    ),
    (
        "终结者",
        ["终结者 4K", "终结者全集 4K"],
        [
            ("t2", r"审判日|judgment[\s._-]*day|终结者\s*2|terminator\s*2", r"审判日|judgment[\s._-]*day|终结者[\s._-]*2(?![0-9])|terminator[\s._-]*2(?![0-9])|\bt2\b"),
            ("t3", r"机器的崛起|终结者\s*3|terminator\s*3", r"机器的崛起|终结者[\s._-]*3|terminator[\s._-]*3"),
            ("t4", r"救世主|salvation|终结者\s*4|terminator\s*4", r"救世主|salvation|终结者[\s._-]*4|terminator[\s._-]*4"),
            ("t5", r"创世纪|genisys|终结者\s*5|terminator\s*5", r"创世纪|genisys|终结者[\s._-]*5|terminator[\s._-]*5"),
            ("t6", r"黑暗命运|dark[\s._-]*fate|终结者\s*6|terminator\s*6", r"黑暗命运|dark[\s._-]*fate|终结者[\s._-]*6|terminator[\s._-]*6"),
            ("t1", r"^终结者$|终结者\s*1|the\s*terminator$", r"终结者[\s._-]*1(?![0-9])|terminator[\s._-]*1(?![0-9])"),
        ],
    ),
    (
        "教父",
        ["教父 4K", "教父三部曲 4K"],
        [
            ("gf3", r"教父\s*[3三Ⅲ]|part[\s._-]*(?:iii|3)", r"教父[\s._-]*[3三Ⅲ]|part[\s._-]*(?:iii|3)(?![0-9i])|godfather[\s._-]*(?:iii|3)(?![0-9i])"),
            ("gf2", r"教父\s*[2二Ⅱ]|part[\s._-]*(?:ii|2)", r"教父[\s._-]*[2二Ⅱ]|part[\s._-]*(?:ii|2)(?![0-9i])|godfather[\s._-]*(?:ii|2)(?![0-9i])"),
            ("gf1", r"^教父$|the\s*godfather$", r"教父[\s._-]*[1一Ⅰ]|part[\s._-]*(?:i|1)(?![0-9i])"),
        ],
    ),
    (
        "谍影重重",
        ["谍影重重 4K", "谍影重重全集 4K"],
        [
            ("b1", r"谍影重重\s*1|^谍影重重$|identity", r"谍影重重[\s._-]*1(?![0-9])|identity"),
            ("b2", r"谍影重重\s*2|supremacy", r"谍影重重[\s._-]*2(?![0-9])|supremacy"),
            ("b3", r"谍影重重\s*3|ultimatum", r"谍影重重[\s._-]*3(?![0-9])|ultimatum"),
            ("b4", r"谍影重重\s*4|legacy", r"谍影重重[\s._-]*4(?![0-9])|legacy"),
            ("b5", r"谍影重重\s*5|jason[\s._-]*bourne", r"谍影重重[\s._-]*5(?![0-9])|jason[\s._-]*bourne"),
        ],
    ),
]


def _norm_compact(text: str) -> str:
    return _PUNCT_STRIP_RE.sub("", (text or "").lower())


def _share_id(url: str) -> str | None:
    match = _SHARE_ID_RE.search(url or "")
    return match.group(1) if match else None


def _item_meta(item: MediaItem) -> dict[str, Any]:
    try:
        loaded = json.loads(item.extra_meta or "{}")
        details = dict(loaded) if isinstance(loaded, dict) else {}
    except (TypeError, ValueError):
        details = {}
    details.setdefault("title", item.title)
    if item.original_title:
        details.setdefault("original_title", item.original_title)
    if item.year and not details.get("release_date"):
        details["release_date"] = f"{item.year}-01-01"
    return details


def _is_variety_item(item: MediaItem) -> bool:
    meta = _item_meta(item)
    return item.media_type == MediaType.tv and meta.get("content_kind") == "variety"


def _item_franchise(
    title: str, original_title: str | None
) -> tuple[str, list[str], str, list[tuple[str, str, str]]] | None:
    combined = f"{title or ''} {original_title or ''}"
    for fname, col_queries, parts in _FRANCHISE_RULES:
        for pid, t_pat, _ in parts:
            if re.search(t_pat, combined, re.I):
                return fname, col_queries, pid, parts
    return None


def has_franchise_sequel_mismatch(
    title: str,
    original_title: str | None,
    filename: str,
    relative_path: str = "",
) -> bool:
    info = _item_franchise(title, original_title)
    if info is None:
        return False
    _, _, expected_pid, parts = info
    target_text = f"{filename or ''} {relative_path or ''}"
    matched_pids = [pid for pid, _, f_pat in parts if re.search(f_pat, target_text, re.I)]
    if not matched_pids:
        return False
    return expected_pid not in matched_pids


def _enhanced_aliases(item: MediaItem, details: dict[str, Any]) -> list[str]:
    base = list(tmdb_title_aliases(details, fallback_title=item.title))
    extras: list[str] = []
    title = (item.title or "").strip()
    cleaned = re.sub(r"[‧・•·]", "", title).rstrip("（(").strip()
    if cleaned and cleaned != title:
        extras.append(cleaned)
    if "：" in title:
        left, right = [p.strip() for p in title.split("：", 1)]
        if len(right) >= 3:
            extras.append(right)
        if len(left) >= 3:
            extras.append(left)
    if "之" in title:
        right = title.split("之", 1)[1].strip()
        if len(right) >= 3:
            extras.append(right)
    seen: set[str] = set()
    out: list[str] = []
    for alias in [*base, *extras]:
        s = (alias or "").strip()
        if not s:
            continue
        if s.lower() == "ai" and "人工智能" in title:
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _is_clear_movie_mismatch(item: MediaItem, details: dict[str, Any], media_file: MediaFile) -> bool:
    filename = str(media_file.filename or "")
    rel_path = str(media_file.logical_path or "")
    aliases = _enhanced_aliases(item, details)
    if media_file.file_size is not None and 0 < int(media_file.file_size) < _MIN_REAL_MOVIE_BYTES:
        return True
    if contains_excluded_marker(filename, allowed_aliases=aliases):
        return True
    if has_franchise_sequel_mismatch(item.title, item.original_title, filename, rel_path):
        return True
    stem = Path(filename).stem.strip()
    if _EPISODE_STEM_RE.fullmatch(stem):
        return True
    title_years = extract_years(*aliases)
    file_years = extract_years(filename) - title_years
    expected_year = item.year
    release_date = str(details.get("release_date") or "")
    if release_date[:4].isdigit():
        expected_year = int(release_date[:4])
    if expected_year and file_years and all(abs(y - expected_year) > 1 for y in file_years):
        # Allow legitimate remastered director/final cuts (e.g. 东邪西毒终极版 2009 for 1994) when title matches.
        if not any(resource_text_contains_alias(filename, alias) for alias in aliases):
            return True
    norm_fn = _norm_compact(filename)
    has_alias = any(
        resource_text_contains_alias(filename, alias)
        or (len(_norm_compact(alias)) >= 2 and _norm_compact(alias) in norm_fn)
        for alias in aliases
    )
    if not has_alias:
        non_tech_cjk = re.findall(r"[\u4e00-\u9fff]{2,}", filename)
        non_tech_cjk = [
            w
            for w in non_tech_cjk
            if w
            not in {
                "国语", "粤语", "英语", "日语", "韩语", "中字", "中英", "双语",
                "字幕", "官方", "蓝光", "原盘", "电影", "完整版", "加长版",
                "导演剪辑版", "高清", "特效", "内封", "精校",
            }
        ]
        if non_tech_cjk:
            return True
        if (media_file.file_size or 0) < 4 * 1024**3 and re.search(r"[a-z]{5,}", stem, re.I):
            return True
    return False


def _title_focus_score(raw_title: str, compact_needles: list[str], franchise_needle: str) -> int:
    lines = [ln.strip() for ln in (raw_title or "").splitlines() if ln.strip()]
    first_line_compact = _norm_compact(lines[0]) if lines else ""
    in_first = any(n in first_line_compact for n in compact_needles) or (
        bool(franchise_needle) and franchise_needle in first_line_compact
    )
    if in_first and len(lines) <= 2 and len(raw_title) <= 160:
        return 3
    if in_first and len(lines) <= 5:
        return 2
    if len(lines) <= 3 and len(raw_title) <= 220:
        return 1
    return 0


def _effective_candidate_rank(video: dict[str, Any], candidate_title: str) -> tuple[int, int, int, int, int]:
    fn = str(video.get("file_name") or video.get("filename") or video.get("name") or "")
    rel = str(video.get("relative_path") or "")
    sz = int(video.get("size") or video.get("file_size") or 0)
    self_specs = parse_specs(fn, rel, sz)
    if self_specs["resolution"] == "未知" and sz < 4 * 1024**3:
        return video_quality_rank({"file_name": fn, "relative_path": rel, "size": sz})
    return video_quality_rank(
        {"file_name": fn, "relative_path": rel, "size": sz, "candidate_context": candidate_title}
    )


def _is_multi_episode_item(item: MediaItem) -> bool:
    if item.media_type in {MediaType.tv, MediaType.anime}:
        return True
    if item.media_type == MediaType.documentary:
        return any(f.episode_id is not None for f in item.files if f.status == ItemStatus.active) or len(
            [f for f in item.files if f.status == ItemStatus.active]
        ) > 1
    return False


def _episode_at_ceiling(mf: MediaFile) -> bool:
    rank = video_quality_rank(
        {"filename": mf.filename or "", "relative_path": mf.logical_path or "", "size": mf.file_size or 0}
    )
    # Episode is already 4K BluRay/REMUX/原盘, or high-bitrate 4K (>= 4GB per episode)
    return rank[0] >= 5 and (rank[1] >= 3 or rank[4] >= 4 * 1024**3)


def _movie_at_ceiling(item: MediaItem, details: dict[str, Any], mf: MediaFile) -> bool:
    if _is_clear_movie_mismatch(item, details, mf):
        return False
    return (
        is_uhd_original(
            {"filename": mf.filename or "", "relative_path": mf.logical_path or "", "size": mf.file_size or 0}
        )
        and int(mf.file_size or 0) >= 25 * 1024**3
    )


@dataclass
class UpgradeCandidateItem:
    item: MediaItem
    library_key: str
    priority_rank: int
    is_mismatch: bool = False
    is_below_4k: bool = True


async def select_upgrade_candidates(
    session: AsyncSession,
    config: QualityUpgradeConfig,
    *,
    checked_map: dict[str, str] | None = None,
    now: datetime | None = None,
) -> list[UpgradeCandidateItem]:
    """Select active library items matching the enabled library switches."""
    enabled = set(config.enabled_libraries())
    if not enabled:
        return []

    current = now or datetime.now(timezone.utc)
    cutoff = current - timedelta(days=config.cooldown_days) if config.cooldown_days > 0 else None
    checked_timestamps = checked_map or {}

    def _in_cooldown(item_id: str) -> bool:
        if cutoff is None:
            return False
        raw_ts = checked_timestamps.get(item_id)
        if not raw_ts:
            return False
        try:
            dt = datetime.fromisoformat(str(raw_ts))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt > cutoff
        except ValueError:
            return False

    # Map item_id -> (library_key, rank_order) preferring curated charts over main libraries
    selected_meta: dict[str, tuple[str, int]] = {}
    lib_priority = {key: idx for idx, key in enumerate(LIBRARY_KEY_ORDER)}

    def _register(item_id: str | None, lib_key: str, rank: int = 9999) -> None:
        if not item_id or lib_key not in enabled:
            return
        cur = selected_meta.get(item_id)
        cand_key = (lib_priority[lib_key], rank)
        if cur is None or cand_key < (lib_priority[cur[0]], cur[1]):
            selected_meta[item_id] = (lib_key, rank)

    # 1) Curated chart libraries from CatalogTarget
    if enabled & {"douban_top250", "hot_movie", "hot_tv", "hot_variety"}:
        targets = (
            await session.scalars(
                select(CatalogTarget).where(
                    CatalogTarget.status == CatalogTargetStatus.matched,
                    CatalogTarget.matched_media_item_id.is_not(None),
                )
            )
        ).all()
        for target in targets:
            ranks: dict[str, Any] = {}
            try:
                ranks = json.loads(target.collection_ranks or "{}")
            except (TypeError, ValueError):
                ranks = {}
            if "douban_top250" in enabled and (
                target.source == DOUBAN_TOP250_COLLECTION or DOUBAN_TOP250_COLLECTION in ranks
            ):
                rank_val = int(ranks.get(DOUBAN_TOP250_COLLECTION) or target.source_rank or 999)
                _register(target.matched_media_item_id, "douban_top250", rank_val)
            if "hot_variety" in enabled and (
                target.source == DOUBAN_VARIETY_COLLECTION or DOUBAN_VARIETY_COLLECTION in ranks
            ):
                rank_val = int(ranks.get(DOUBAN_VARIETY_COLLECTION) or target.source_rank or 999)
                _register(target.matched_media_item_id, "hot_variety", rank_val)
            if target.source in {"douban_hot", "tmdb", "tmdb_trending"}:
                rank_val = int(target.source_rank or 999)
                if "hot_movie" in enabled and target.media_type == MediaType.movie:
                    _register(target.matched_media_item_id, "hot_movie", rank_val)
                elif "hot_tv" in enabled and target.media_type == MediaType.tv:
                    # Exclude variety items from hot_tv (they belong to hot_variety)
                    if DOUBAN_VARIETY_COLLECTION not in ranks:
                        _register(target.matched_media_item_id, "hot_tv", rank_val)

    # 2) Primary libraries from MediaItem
    main_libs = enabled & {"movie", "tv", "variety", "anime", "documentary"}
    if main_libs:
        wanted_types: set[MediaType] = set()
        if "movie" in main_libs:
            wanted_types.add(MediaType.movie)
        if "tv" in main_libs or "variety" in main_libs:
            wanted_types.add(MediaType.tv)
        if "anime" in main_libs:
            wanted_types.add(MediaType.anime)
        if "documentary" in main_libs:
            wanted_types.add(MediaType.documentary)
        rows = (
            await session.execute(
                select(MediaItem.id, MediaItem.media_type, MediaItem.extra_meta)
                .where(
                    MediaItem.status == ItemStatus.active,
                    MediaItem.media_type.in_(wanted_types),
                )
                .order_by(MediaItem.updated_at.desc())
            )
        ).all()
        for idx, (item_id, mtype, extra_meta) in enumerate(rows, start=1):
            if mtype == MediaType.movie and "movie" in main_libs:
                _register(item_id, "movie", idx)
            elif mtype == MediaType.anime and "anime" in main_libs:
                _register(item_id, "anime", idx)
            elif mtype == MediaType.documentary and "documentary" in main_libs:
                _register(item_id, "documentary", idx)
            elif mtype == MediaType.tv:
                is_var = False
                try:
                    is_var = json.loads(extra_meta or "{}").get("content_kind") == "variety"
                except (TypeError, ValueError):
                    is_var = False
                if is_var and "variety" in main_libs:
                    _register(item_id, "variety", idx)
                elif not is_var and "tv" in main_libs:
                    _register(item_id, "tv", idx)

    if not selected_meta:
        return []

    # Load full MediaItem graphs for selected candidates
    all_ids = list(selected_meta.keys())
    items: list[MediaItem] = []
    # Chunk IN queries so large libraries stay safe
    for offset in range(0, len(all_ids), 400):
        chunk_ids = all_ids[offset : offset + 400]
        batch = (
            await session.scalars(
                select(MediaItem)
                .where(MediaItem.id.in_(chunk_ids), MediaItem.status == ItemStatus.active)
                .options(
                    selectinload(MediaItem.files).selectinload(MediaFile.sources),
                    selectinload(MediaItem.files).selectinload(MediaFile.copies),
                    selectinload(MediaItem.episodes),
                )
            )
        ).all()
        items.extend(batch)

    candidates: list[UpgradeCandidateItem] = []
    for item in items:
        active_files = [f for f in item.files if f.status == ItemStatus.active]
        if not active_files:
            continue
        lib_key, rank_val = selected_meta[item.id]
        # Respect variety isolation for hot_tv
        if lib_key == "hot_tv" and _is_variety_item(item):
            continue
        details = _item_meta(item)
        if _is_multi_episode_item(item):
            upgradeable_eps = [f for f in active_files if not _episode_at_ceiling(f)]
            if not upgradeable_eps:
                continue
            if _in_cooldown(item.id):
                continue
            below_4k = any(
                video_quality_rank({"filename": f.filename or "", "size": f.file_size or 0})[0] < 5
                for f in upgradeable_eps
            )
            candidates.append(
                UpgradeCandidateItem(
                    item=item,
                    library_key=lib_key,
                    priority_rank=rank_val,
                    is_mismatch=False,
                    is_below_4k=below_4k,
                )
            )
        else:
            primary = max(
                active_files,
                key=lambda f: (
                    1 if f.logical_path else 0,
                    video_quality_rank(
                        {"filename": f.filename or "", "relative_path": f.logical_path or "", "size": f.file_size or 0}
                    ),
                ),
            )
            if _movie_at_ceiling(item, details, primary):
                continue
            mismatch = _is_clear_movie_mismatch(item, details, primary)
            if not mismatch and _in_cooldown(item.id):
                continue
            cur_rank = video_quality_rank(
                {"filename": primary.filename or "", "relative_path": primary.logical_path or "", "size": primary.file_size or 0}
            )
            candidates.append(
                UpgradeCandidateItem(
                    item=item,
                    library_key=lib_key,
                    priority_rank=rank_val,
                    is_mismatch=mismatch,
                    is_below_4k=cur_rank[0] < 5,
                )
            )

    # Sort: mismatches first, then enabled library order (charts before main libraries), then non-4K before 4K, then rank
    candidates.sort(
        key=lambda c: (
            0 if c.is_mismatch else 1,
            lib_priority[c.library_key],
            0 if c.is_below_4k else 1,
            c.priority_rank,
        )
    )
    return candidates[: config.max_items_per_run]


@dataclass
class QualityUpgradeReport:
    enabled_libraries: list[str]
    scanned: int = 0
    upgraded_items: int = 0
    upgraded_files: int = 0
    mismatch_fixed: int = 0
    unchanged: int = 0
    skipped_playing: int = 0
    errors: int = 0
    stopped_early: bool = False
    by_library: dict[str, dict[str, int]] = field(default_factory=dict)
    recent_upgrades: list[dict[str, Any]] = field(default_factory=list)
    checked_at: dict[str, str] = field(default_factory=dict)

    def to_result_detail(self) -> dict[str, Any]:
        return {
            "enabled_libraries": self.enabled_libraries,
            "scanned": self.scanned,
            "upgraded_items": self.upgraded_items,
            "upgraded_files": self.upgraded_files,
            "mismatch_fixed": self.mismatch_fixed,
            "unchanged": self.unchanged,
            "skipped_playing": self.skipped_playing,
            "errors": self.errors,
            "stopped_early": self.stopped_early,
            "by_library": self.by_library,
            "recent_upgrades": self.recent_upgrades[:30],
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "_checked_at": self.checked_at,
        }


async def run_quality_upgrade(
    settings: Settings,
    config: QualityUpgradeConfig,
    *,
    previous_checked_at: dict[str, str] | None = None,
    on_progress: Callable[[str, int, int, int, int], Awaitable[None]] | None = None,
    is_stop_requested: Callable[[], Awaitable[bool]] | None = None,
    quark_adapter: DirectQuarkAdapter | None = None,
    search_client: IndependentSearchClient | None = None,
) -> QualityUpgradeReport:
    """Run automated library-scoped quality upgrades across enabled libraries."""
    enabled_libs = config.enabled_libraries()
    checked_at: dict[str, str] = dict(previous_checked_at or {})
    # Prune stale cooldown entries (> 120 days) so TaskState.result_detail stays compact
    now = datetime.now(timezone.utc)
    prune_before = now - timedelta(days=120)
    for k in list(checked_at.keys()):
        try:
            dt = datetime.fromisoformat(str(checked_at[k]))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt < prune_before:
                checked_at.pop(k, None)
        except ValueError:
            checked_at.pop(k, None)

    report = QualityUpgradeReport(enabled_libraries=enabled_libs, checked_at=checked_at)
    if not enabled_libs:
        return report

    factory = get_session_factory()
    async with factory() as db:
        candidates = await select_upgrade_candidates(
            db, config, checked_map=checked_at, now=now
        )
        channels = await enabled_search_channels(db, media_only=True)
        rejections: dict[tuple[MediaType, str], set[str]] = {}
        candidate_tmdb_ids = sorted(
            {str(c.item.tmdb_id) for c in candidates if c.item.tmdb_id}
        )
        for idx in range(0, len(candidate_tmdb_ids), 500):
            chunk = candidate_tmdb_ids[idx : idx + 500]
            for mtype, tmdb_id, share_url in (
                await db.execute(
                    select(
                        ResourceRejection.media_type,
                        ResourceRejection.tmdb_id,
                        ResourceRejection.share_url,
                    ).where(ResourceRejection.tmdb_id.in_(chunk))
                )
            ).all():
                rejections.setdefault((mtype, str(tmdb_id)), set()).add(share_url)
        has_inverted_terms = (
            await db.scalar(select(SearchIndexTerm.entry_id).limit(1)) is not None
        )

    async def _recall_upgrade_local_entries(
        aliases: list[str],
        franchise_name: str = "",
        *,
        limit_per_query: int = 80,
    ) -> list[tuple[str, str, str]]:
        """Query local SearchIndex via SearchIndexTerm inverted index instead of full-table scan."""
        queries = list(dict.fromkeys([*(a for a in aliases if a), *([franchise_name] if franchise_name else [])]))
        if not queries:
            return []
        async with factory() as idx_db:
            matched_ids: list[str] = []
            seen_ids: set[str] = set()
            if has_inverted_terms:
                for q in queries:
                    terms = index_terms(q, limit=16)
                    if not terms:
                        continue
                    minimum = max(1, int(len(terms) * 0.6))
                    rows_ids = (
                        await idx_db.execute(
                            select(SearchIndexTerm.entry_id)
                            .join(
                                SearchIndexEntry,
                                SearchIndexEntry.id == SearchIndexTerm.entry_id,
                            )
                            .where(
                                SearchIndexTerm.term.in_(terms),
                                SearchIndexEntry.status == "available",
                            )
                            .group_by(SearchIndexTerm.entry_id)
                            .having(func.count(SearchIndexTerm.term) >= minimum)
                            .order_by(
                                func.count(SearchIndexTerm.term).desc(),
                                func.max(SearchIndexEntry.quality_score).desc(),
                                func.max(SearchIndexEntry.last_seen_at).desc(),
                            )
                            .limit(limit_per_query)
                        )
                    ).scalars().all()
                    for eid in rows_ids:
                        if eid not in seen_ids:
                            seen_ids.add(eid)
                            matched_ids.append(eid)
                if not matched_ids:
                    return []
                raw_rows = (
                    await idx_db.execute(
                        select(SearchIndexEntry.share_url, SearchIndexEntry.raw_title).where(
                            SearchIndexEntry.id.in_(matched_ids[:300]),
                            SearchIndexEntry.status == "available",
                        )
                    )
                ).all()
            else:
                # Defensive fallback if an unindexed legacy/test DB has entries without SearchIndexTerm rows.
                needles = [c for c in (_norm_compact(q) for q in queries) if len(c) >= 2]
                if not needles:
                    return []
                raw_rows = (
                    await idx_db.execute(
                        select(SearchIndexEntry.share_url, SearchIndexEntry.raw_title)
                        .where(
                            SearchIndexEntry.status == "available",
                            or_(*(SearchIndexEntry.normalized_text.contains(n) for n in needles)),
                        )
                        .limit(300)
                    )
                ).all()
        title_url_counts: dict[str, int] = {}
        for url, title in raw_rows:
            if url and title:
                title_url_counts[title] = title_url_counts.get(title, 0) + 1
        return [
            (url, title, _norm_compact(title))
            for url, title in raw_rows
            if url and title and title_url_counts.get(title, 0) < 4
        ]

    total = len(candidates)
    if on_progress:
        await on_progress(
            f"已筛选 {total} 部待洗版作品（{len(enabled_libs)} 个媒体库）",
            0,
            total,
            0,
            0,
        )
    if not candidates:
        return report

    owns_quark = quark_adapter is None
    quark = quark_adapter or DirectQuarkAdapter(settings, authenticated=False)
    remote_channels = channels[:45] if len(channels) > 45 else channels
    remote_client = search_client or (
        IndependentSearchClient(settings, channels=remote_channels)
        if (config.use_remote_search and remote_channels)
        else None
    )
    redis = None
    try:
        redis = await get_redis_client()
    except Exception:  # noqa: BLE001
        redis = None

    share_cache: dict[str, list[dict[str, Any]] | None] = {}
    share_locks: dict[str, asyncio.Lock] = {}
    remote_query_cache: dict[str, list[SearchCandidate]] = {}
    permanent_invalid_urls: set[str] = set()
    discovered_to_store: list[SearchCandidate] = []
    upgraded_item_ids: set[str] = set()

    async def list_share_cached(share_url: str) -> list[dict[str, Any]] | None:
        if share_url in share_cache:
            return share_cache[share_url]
        lock = share_locks.setdefault(share_url, asyncio.Lock())
        async with lock:
            if share_url in share_cache:
                return share_cache[share_url]
            for attempt in range(2):
                try:
                    videos = await asyncio.wait_for(
                        quark.list_share_video_files(Source(share_url=share_url), max_files=300),
                        timeout=12,
                    )
                    share_cache[share_url] = videos
                    return videos
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code if exc.response is not None else 0
                    body = ""
                    if exc.response is not None:
                        try:
                            body = exc.response.text or ""
                        except Exception:  # noqa: BLE001
                            body = ""
                    if code == 403 and any(
                        tok in body
                        for tok in ("410", "封禁", "受限", "失效", "违规", "不存在", "提取码", "取消", "passcode")
                    ):
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
                    if code in {403, 429}:
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    if is_permanent_source_error(exc) or code == 404:
                        permanent_invalid_urls.add(share_url)
                    share_cache[share_url] = None
                    return None
                except Exception as exc:  # noqa: BLE001
                    if is_permanent_source_error(exc):
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
                    if attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    return None
            return None

    async def _is_playing(media_file_id: str, media_item_id: str | None = None) -> bool:
        if redis is not None:
            try:
                if await redis.exists(f"playback:active:{media_file_id}"):
                    return True
                async for _ in redis.scan_iter(match=f"lease:playback:file:{media_file_id}:*", count=5):
                    return True
            except Exception:  # noqa: BLE001
                pass
        try:
            async with factory() as rdb:
                active_repair = await rdb.scalar(
                    select(PlaybackRepairJob.id).where(
                        PlaybackRepairJob.media_file_id == media_file_id,
                        PlaybackRepairJob.status.in_(("queued", "running")),
                    ).limit(1)
                )
                if active_repair is not None:
                    return True
                if media_item_id:
                    active_app = await rdb.scalar(
                        select(DirectedSearchApplication.id).where(
                            DirectedSearchApplication.active_key == f"item:{media_item_id}",
                            DirectedSearchApplication.status.in_(("queued", "running")),
                        ).limit(1)
                    )
                    if active_app is not None:
                        return True
        except Exception:  # noqa: BLE001
            pass
        return False

    async def _apply_file_upgrade(
        media_file_id: str,
        cand: SearchCandidate,
        video: dict[str, Any],
        new_specs: dict[str, Any],
        *,
        is_mismatch: bool,
    ) -> None:
        async with catalog_write():
            async with factory() as wdb:
                mf = (
                    await wdb.execute(
                        select(MediaFile)
                        .where(MediaFile.id == media_file_id)
                        .options(
                            selectinload(MediaFile.sources),
                            selectinload(MediaFile.copies),
                        )
                    )
                ).scalar_one()
                matched_existing = None
                for src in mf.sources:
                    if src.share_url == cand.share_url and src.share_file_id == str(video["fid"]):
                        matched_existing = src
                    elif is_mismatch:
                        src.status = SourceStatus.invalid
                        src.priority = max(100, int(src.priority or 10) + 50)
                    elif int(src.priority or 10) < 50:
                        src.priority = int(src.priority or 10) + 50
                if matched_existing is not None:
                    matched_existing.status = SourceStatus.available
                    matched_existing.priority = 1
                    matched_existing.share_parent_id = str(video.get("parent_id") or "") or None
                    new_src = matched_existing
                else:
                    new_src = MediaSource(
                        media_file_id=mf.id,
                        provider="quark",
                        share_url=cand.share_url,
                        share_id=_share_id(cand.share_url),
                        share_file_id=str(video["fid"]),
                        share_parent_id=str(video.get("parent_id") or "") or None,
                        source_channel="quality-upgrade",
                        priority=1,
                        status=SourceStatus.available,
                    )
                    wdb.add(new_src)
                    await wdb.flush()

                mf.filename = str(video.get("file_name") or mf.filename)
                if video.get("size"):
                    mf.file_size = int(video["size"])
                mf.resolution = new_specs["resolution"]
                mf.codec = new_specs["codec"]
                mf.hdr_type = new_specs["hdr"]
                mf.health_status = "unknown"
                mf.health_detail = None
                mf.health_checked_at = None

                for copy in mf.copies:
                    if copy.status == CopyStatus.ready and copy.source_id != new_src.id:
                        copy.status = CopyStatus.missing
                        copy.cleanup_pending = True

                await store_candidates(wdb, [cand])
                await mark_index_verified(wdb, cand.share_url)
                await wdb.commit()

        if redis is not None:
            try:
                await redis.delete(f"playurl:{media_file_id}")
            except Exception:  # noqa: BLE001
                pass

    remote_sem = asyncio.Semaphore(2)

    async def _remote_search_queries(queries: list[str]) -> list[SearchCandidate]:
        if remote_client is None or not queries:
            return []

        async def _one(q: str) -> list[SearchCandidate]:
            if q in remote_query_cache:
                return remote_query_cache[q]
            async with remote_sem:
                if q in remote_query_cache:
                    return remote_query_cache[q]
                try:
                    rows = await asyncio.wait_for(remote_client.search_remote(q, None), timeout=15)
                except Exception:  # noqa: BLE001
                    rows = []
                remote_query_cache[q] = rows
                return rows

        batches = await asyncio.gather(*(_one(q) for q in queries))
        title_counts: dict[str, int] = {}
        for rows in batches:
            for c in rows:
                title_counts[c.title] = title_counts.get(c.title, 0) + 1
        out: list[SearchCandidate] = []
        seen: set[str] = set()
        for rows in batches:
            for c in rows:
                if title_counts.get(c.title, 0) >= 4 or c.share_url in seen:
                    continue
                seen.add(c.share_url)
                out.append(c)
        return out

    async def _upgrade_movie(cand_item: UpgradeCandidateItem) -> tuple[int, bool]:
        item = cand_item.item
        active_files = [f for f in item.files if f.status == ItemStatus.active]
        primary = max(
            active_files,
            key=lambda f: (
                1 if f.logical_path else 0,
                video_quality_rank(
                    {"filename": f.filename or "", "relative_path": f.logical_path or "", "size": f.file_size or 0}
                ),
            ),
        )
        details = _item_meta(item)
        aliases = _enhanced_aliases(item, details)
        series_details = {
            "title": item.title,
            "name": item.title,
            "original_title": item.original_title,
            "original_name": item.original_title,
            "aliases": list(aliases),
            "first_air_date": details.get("first_air_date"),
            "seasons": details.get("seasons") or [],
        }
        enriched_details = dict(details)
        enriched_details["aliases"] = list(dict.fromkeys([*(enriched_details.get("aliases") or []), *aliases]))
        franchise = _item_franchise(item.title, item.original_title)
        cur_specs = parse_specs(primary.filename or "", primary.logical_path or "", size=primary.file_size)
        cur_rank = video_quality_rank(
            {"filename": primary.filename or "", "relative_path": primary.logical_path or "", "size": primary.file_size}
        )
        is_mismatch = cand_item.is_mismatch
        rejected = rejections.get((item.media_type, str(item.tmdb_id or "")), set())
        existing_urls = {s.share_url for s in primary.sources if s.share_url and s.status == SourceStatus.available}

        compact_needles = [c for c in (_norm_compact(a) for a in aliases) if len(c) >= 2] or [_norm_compact(item.title)]
        franchise_needle = _norm_compact(franchise[0]) if franchise else ""
        local_entries = await _recall_upgrade_local_entries(
            aliases, franchise[0] if franchise else ""
        )
        local_cands: list[tuple[SearchCandidate, bool]] = []
        for url, raw_title, compact in local_entries:
            if url in rejected or url in permanent_invalid_urls:
                continue
            direct_hit = any(n in compact for n in compact_needles)
            col_hit = (
                not direct_hit
                and bool(franchise_needle)
                and franchise_needle in compact
                and bool(_COLLECTION_MARKER_RE.search(raw_title))
            )
            if not direct_hit and not col_hit:
                continue
            if _MOVIE_TV_NOISE_RE.search(raw_title):
                continue
            if candidate_has_excluded_content(raw_title, allowed_aliases=aliases):
                continue
            if candidate_is_non_video_noise(raw_title, allowed_aliases=aliases):
                continue
            title_rank = video_quality_rank({"file_name": raw_title})
            if not is_mismatch:
                if cur_rank[0] >= 5 and title_rank[0] in {1, 2, 3}:
                    continue
                if cur_rank[0] >= 5 and cur_rank[1] >= 3 and title_rank[1] in {1, 2}:
                    continue
                if cur_rank[0] == 3 and cur_rank[1] == 4 and title_rank[0] in {1, 2, 3} and title_rank[1] < 4:
                    continue
            local_cands.append((SearchCandidate(title=raw_title, share_url=url, source_channel="local"), col_hit))

        local_cands.sort(
            key=lambda p: (
                _title_focus_score(p[0].title, compact_needles, franchise_needle),
                video_quality_rank({"file_name": p[0].title}),
                0 if p[1] else 1,
                0 if p[0].share_url in existing_urls else 1,
            ),
            reverse=True,
        )

        best_choice: tuple[SearchCandidate, dict[str, Any], tuple[int, int, int, int, int]] | None = None
        verified_urls: set[str] = set()

        async def _inspect(pool: list[tuple[SearchCandidate, bool]], cap: int) -> None:
            nonlocal best_choice
            queue: list[tuple[SearchCandidate, bool]] = []
            for c, is_col in pool:
                if len(queue) >= cap:
                    break
                if c.share_url in verified_urls or c.share_url in rejected or c.share_url in permanent_invalid_urls:
                    continue
                verified_urls.add(c.share_url)
                queue.append((c, is_col))
            for off in range(0, len(queue), 3):
                chunk = queue[off : off + 3]
                lists = await asyncio.gather(*(list_share_cached(c.share_url) for c, _ in chunk))
                for (c, is_col), vids in zip(chunk, lists):
                    if not vids:
                        continue
                    ep_cnt = sum(
                        1
                        for v in vids
                        if not str(v.get("file_name") or "").lower().endswith((".m2ts", ".mts"))
                        and _EPISODE_STEM_RE.fullmatch(Path(str(v.get("file_name") or "")).stem.strip())
                    )
                    if ep_cnt >= 5:
                        continue
                    ctx = "" if (is_col or _COLLECTION_MARKER_RE.search(c.title)) else c.title
                    valid = select_movie_videos(
                        enriched_details,
                        fallback_title=item.title,
                        fallback_year=item.year,
                        candidate_context=ctx,
                        videos=vids,
                    )
                    for video in valid:
                        v_fn = str(video.get("file_name") or video.get("name") or "")
                        v_rel = str(video.get("relative_path") or "")
                        v_sz = int(video.get("size") or 0)
                        if v_sz > 0 and v_sz < _MIN_REAL_MOVIE_BYTES:
                            continue
                        if not v_fn.lower().endswith((".m2ts", ".mts")) and _EPISODE_STEM_RE.fullmatch(Path(v_fn).stem.strip()):
                            continue
                        if has_franchise_sequel_mismatch(item.title, item.original_title, v_fn, v_rel):
                            continue
                        if contains_excluded_marker(v_fn, v_rel, allowed_aliases=aliases):
                            continue
                        v_rank = _effective_candidate_rank(video, ctx)
                        if not is_strict_quality_upgrade(
                            cur_rank,
                            v_rank,
                            cur_filename=primary.filename or "",
                            new_filename=v_fn,
                            is_mismatch=is_mismatch,
                        ):
                            continue
                        if best_choice is None or v_rank > best_choice[2]:
                            best_choice = (c, video, v_rank)
                if best_choice is not None:
                    br = best_choice[2]
                    if br[0] >= 5 and br[1] == 4 and br[4] >= 25 * 1024**3:
                        break

        await _inspect(local_cands, 12)
        if best_choice is None or not (best_choice[2][0] >= 5 and best_choice[2][1] == 4 and best_choice[2][4] >= 25 * 1024**3):
            clean_title = re.sub(r"[‧・•·]", "", (item.title or "").strip()).rstrip("（(").strip()
            queries = [f"{clean_title} 4K"]
            if franchise is not None:
                queries.append(franchise[1][0])
            else:
                queries.append(f"{clean_title} 原盘")
            if item.original_title and item.original_title.lower() != (item.title or "").lower():
                queries.append(item.original_title)
            remote_rows = await _remote_search_queries(list(dict.fromkeys(queries))[:3])
            remote_pool: list[tuple[SearchCandidate, bool]] = []
            for c in remote_rows:
                if c.share_url in rejected or c.share_url in verified_urls or c.share_url in permanent_invalid_urls:
                    continue
                if (
                    _MOVIE_TV_NOISE_RE.search(c.title)
                    or candidate_has_excluded_content(c.title, allowed_aliases=aliases)
                    or candidate_is_non_video_noise(c.title, allowed_aliases=aliases)
                ):
                    continue
                ct = _norm_compact(c.title)
                dh = any(n in ct for n in compact_needles)
                ch = not dh and bool(franchise_needle) and franchise_needle in ct and bool(_COLLECTION_MARKER_RE.search(c.title))
                if dh or ch:
                    remote_pool.append((c, ch))
            remote_pool.sort(
                key=lambda p: (_title_focus_score(p[0].title, compact_needles, franchise_needle), video_quality_rank({"file_name": p[0].title})),
                reverse=True,
            )
            if remote_pool:
                discovered_to_store.extend(c for c, _ in remote_pool[:10])
                await _inspect(remote_pool, 10)

        if best_choice is None:
            return 0, False
        if await _is_playing(primary.id, item.id):
            report.skipped_playing += 1
            return 0, False

        cand, video, _ = best_choice
        v_fn = str(video.get("file_name") or "")
        v_rel = str(video.get("relative_path") or "")
        v_sz = int(video.get("size") or 0)
        self_specs = parse_specs(v_fn, v_rel, v_sz)
        is_cand_collection = bool(_COLLECTION_MARKER_RE.search(cand.title))
        ctx_spec = "" if (is_cand_collection or (self_specs["resolution"] == "未知" and v_sz < 4 * 1024**3)) else cand.title
        new_specs = parse_specs(v_fn, v_rel, v_sz, context=ctx_spec)
        await _apply_file_upgrade(primary.id, cand, video, new_specs, is_mismatch=is_mismatch)
        report.recent_upgrades.append(
            {
                "library": cand_item.library_key,
                "library_label": LIBRARY_LABELS.get(cand_item.library_key, cand_item.library_key),
                "title": item.title,
                "year": item.year,
                "reason": "纠偏错绑" if is_mismatch else "画质升级",
                "from_spec": f"{cur_specs['resolution']} · {round((primary.file_size or 0)/1024**3, 2)}GB",
                "to_spec": f"{new_specs['resolution']} {new_specs['source']} · {round(v_sz/1024**3, 2)}GB",
                "upgraded_files": 1,
            }
        )
        return 1, is_mismatch

    async def _upgrade_show(cand_item: UpgradeCandidateItem) -> tuple[int, bool]:
        item = cand_item.item
        episodes_by_id: dict[str, MediaEpisode] = {ep.id: ep for ep in item.episodes}
        ep_files: dict[tuple[int, int], MediaFile] = {}
        for f in item.files:
            if f.status != ItemStatus.active or _episode_at_ceiling(f):
                continue
            ep = episodes_by_id.get(f.episode_id or "")
            if ep is not None and ep.episode_number > 0:
                key = (int(ep.season_number), int(ep.episode_number))
            else:
                s_num, e_num = episode_numbers(f.logical_path or f.filename or "", fallback=0)
                if e_num <= 0:
                    continue
                key = (s_num, e_num)
            cur_existing = ep_files.get(key)
            if cur_existing is None or video_quality_rank({"filename": f.filename or "", "size": f.file_size or 0}) > video_quality_rank(
                {"filename": cur_existing.filename or "", "size": cur_existing.file_size or 0}
            ):
                ep_files[key] = f

        if not ep_files:
            return 0, False

        details = _item_meta(item)
        aliases = _enhanced_aliases(item, details)
        series_details = {
            "title": item.title,
            "name": item.title,
            "original_title": item.original_title,
            "original_name": item.original_title,
            "aliases": list(aliases),
            "first_air_date": details.get("first_air_date"),
            "seasons": details.get("seasons") or [],
        }
        compact_needles = [c for c in (_norm_compact(a) for a in aliases) if len(c) >= 2] or [_norm_compact(item.title)]
        rejected = rejections.get((item.media_type, str(item.tmdb_id or "")), set()) | rejections.get(
            (MediaType.tv, str(item.tmdb_id or "")), set()
        )
        min_ep_rank = min(
            video_quality_rank({"filename": f.filename or "", "relative_path": f.logical_path or "", "size": f.file_size or 0})
            for f in ep_files.values()
        )

        local_entries = await _recall_upgrade_local_entries(aliases)
        local_cands: list[SearchCandidate] = []
        for url, raw_title, compact in local_entries:
            if url in rejected or url in permanent_invalid_urls:
                continue
            if not any(n in compact for n in compact_needles):
                continue
            if (
                _SHOW_NOISE_RE.search(raw_title)
                or candidate_has_excluded_content(raw_title, allowed_aliases=aliases)
                or candidate_is_non_video_noise(raw_title, allowed_aliases=aliases)
            ):
                continue
            title_rank = video_quality_rank({"file_name": raw_title})
            if min_ep_rank[0] >= 5 and title_rank[0] in {1, 2, 3}:
                continue
            local_cands.append(SearchCandidate(title=raw_title, share_url=url, source_channel="local"))

        local_cands.sort(
            key=lambda c: (
                _title_focus_score(c.title, compact_needles, ""),
                video_quality_rank({"file_name": c.title}),
            ),
            reverse=True,
        )

        # Track best upgrade found per (season, episode)
        best_per_ep: dict[tuple[int, int], tuple[SearchCandidate, dict[str, Any], tuple[int, int, int, int, int]]] = {}
        verified_urls: set[str] = set()

        async def _inspect_show(pool: list[SearchCandidate], cap: int) -> None:
            queue: list[SearchCandidate] = []
            for c in pool:
                if len(queue) >= cap:
                    break
                if c.share_url in verified_urls or c.share_url in rejected or c.share_url in permanent_invalid_urls:
                    continue
                verified_urls.add(c.share_url)
                queue.append(c)
            for off in range(0, len(queue), 3):
                chunk = queue[off : off + 3]
                lists = await asyncio.gather(*(list_share_cached(c.share_url) for c in chunk))
                for c, vids in zip(chunk, lists):
                    if not vids:
                        continue
                    for video in vids:
                        v_fn = str(video.get("file_name") or video.get("name") or "")
                        v_rel = str(video.get("relative_path") or v_fn)
                        v_sz = int(video.get("size") or 0)
                        if v_sz > 0 and v_sz < _MIN_REAL_EPISODE_BYTES:
                            continue
                        if contains_excluded_marker(v_fn, v_rel, allowed_aliases=aliases):
                            continue
                        if is_companion_video_path(v_fn, v_rel):
                            continue
                        if is_degraded_release(v_fn, v_sz):
                            continue
                        # Verify title identity via share context or file path
                        if not (
                            any(resource_text_contains_alias(c.title, a) for a in aliases)
                            or any(resource_text_contains_alias(f"{v_fn}\n{v_rel}", a) for a in aliases)
                        ):
                            continue
                        s_num, e_num = episode_numbers(v_rel or v_fn, fallback=0)
                        if e_num <= 0:
                            continue
                        if not series_video_matches(
                            series_details,
                            fallback_title=item.title,
                            fallback_year=item.year,
                            candidate_context=c.title,
                            video=video,
                            season=s_num,
                        ):
                            continue
                        target_mf = ep_files.get((s_num, e_num))
                        if target_mf is None:
                            continue
                        cur_rank = video_quality_rank(
                            {"filename": target_mf.filename or "", "relative_path": target_mf.logical_path or "", "size": target_mf.file_size or 0}
                        )
                        v_rank = _effective_candidate_rank(video, c.title)
                        if not is_strict_quality_upgrade(
                            cur_rank,
                            v_rank,
                            cur_filename=target_mf.filename or "",
                            new_filename=v_fn,
                            is_mismatch=False,
                        ):
                            continue
                        prev = best_per_ep.get((s_num, e_num))
                        if prev is None or v_rank > prev[2]:
                            best_per_ep[(s_num, e_num)] = (c, video, v_rank)
                # Early exit once all candidate episodes reached 4K
                if best_per_ep and all(
                    (k in best_per_ep and best_per_ep[k][2][0] >= 5) for k in ep_files
                ):
                    break

        await _inspect_show(local_cands, 10)
        if len(best_per_ep) < len(ep_files):
            clean_title = re.sub(r"[‧・•·]", "", (item.title or "").strip()).rstrip("（(").strip()
            queries = [f"{clean_title} 4K", clean_title]
            remote_rows = await _remote_search_queries(list(dict.fromkeys(queries)))
            remote_pool = [
                c
                for c in remote_rows
                if c.share_url not in rejected
                and c.share_url not in verified_urls
                and c.share_url not in permanent_invalid_urls
                and not _SHOW_NOISE_RE.search(c.title)
                and not candidate_has_excluded_content(c.title, allowed_aliases=aliases)
                and not candidate_is_non_video_noise(c.title, allowed_aliases=aliases)
                and any(n in _norm_compact(c.title) for n in compact_needles)
            ]
            remote_pool.sort(
                key=lambda c: (_title_focus_score(c.title, compact_needles, ""), video_quality_rank({"file_name": c.title})),
                reverse=True,
            )
            if remote_pool:
                discovered_to_store.extend(remote_pool[:8])
                await _inspect_show(remote_pool, 8)

        if not best_per_ep:
            return 0, False

        upgraded_eps = 0
        best_res_label = ""
        for key, (cand, video, _) in sorted(best_per_ep.items()):
            mf = ep_files[key]
            if await _is_playing(mf.id):
                report.skipped_playing += 1
                continue
            v_fn = str(video.get("file_name") or "")
            v_rel = str(video.get("relative_path") or "")
            v_sz = int(video.get("size") or 0)
            self_specs = parse_specs(v_fn, v_rel, v_sz)
            ctx_spec = "" if (self_specs["resolution"] == "未知" and v_sz < 2 * 1024**3) else cand.title
            new_specs = parse_specs(v_fn, v_rel, v_sz, context=ctx_spec)
            await _apply_file_upgrade(mf.id, cand, video, new_specs, is_mismatch=False)
            upgraded_eps += 1
            best_res_label = new_specs["resolution"]

        if upgraded_eps > 0:
            report.recent_upgrades.append(
                {
                    "library": cand_item.library_key,
                    "library_label": LIBRARY_LABELS.get(cand_item.library_key, cand_item.library_key),
                    "title": item.title,
                    "year": item.year,
                    "reason": f"升级 {upgraded_eps} 集",
                    "from_spec": f"{len(ep_files)} 集待升级",
                    "to_spec": f"{best_res_label or '高清'} · 已升 {upgraded_eps} 集",
                    "upgraded_files": upgraded_eps,
                }
            )
        return upgraded_eps, False

    try:
        for idx, cand_item in enumerate(candidates, start=1):
            if is_stop_requested and await is_stop_requested():
                report.stopped_early = True
                break

            lib_key = cand_item.library_key
            lib_bucket = report.by_library.setdefault(
                lib_key, {"scanned": 0, "upgraded": 0, "files": 0}
            )
            if on_progress:
                await on_progress(
                    f"正在洗版 [{LIBRARY_LABELS.get(lib_key, lib_key)}] {cand_item.item.title}",
                    idx - 1,
                    total,
                    report.upgraded_items,
                    report.errors,
                )

            try:
                if _is_multi_episode_item(cand_item.item):
                    files_upgraded, fixed_mismatch = await _upgrade_show(cand_item)
                else:
                    files_upgraded, fixed_mismatch = await _upgrade_movie(cand_item)

                report.scanned += 1
                lib_bucket["scanned"] += 1
                checked_at[cand_item.item.id] = datetime.now(timezone.utc).isoformat()
                if files_upgraded > 0:
                    report.upgraded_items += 1
                    report.upgraded_files += files_upgraded
                    lib_bucket["upgraded"] += 1
                    lib_bucket["files"] += files_upgraded
                    upgraded_item_ids.add(cand_item.item.id)
                    if fixed_mismatch:
                        report.mismatch_fixed += 1
                else:
                    report.unchanged += 1
            except Exception as exc:  # noqa: BLE001
                report.errors += 1
                logger.warning("Quality upgrade failed for %s: %s", cand_item.item.title, exc)

            if on_progress:
                await on_progress(
                    f"已处理 {idx}/{total} · 本轮升级 {report.upgraded_items} 部（{report.upgraded_files} 个文件）",
                    idx,
                    total,
                    report.upgraded_items,
                    report.errors,
                )

        if discovered_to_store or permanent_invalid_urls:
            async with catalog_write():
                async with factory() as wdb:
                    if discovered_to_store:
                        await store_candidates(wdb, discovered_to_store)
                    if permanent_invalid_urls:
                        await mark_index_invalid(wdb, permanent_invalid_urls)
                    await wdb.commit()

        if upgraded_item_ids:
            async with factory() as pdb:
                gen = CatalogGenerator(pdb, settings)
                gen_res = await gen.generate_all(item_ids=upgraded_item_ids)
                await pdb.commit()
            emby = EmbyClient(settings)
            if emby.enabled:
                try:
                    if gen_res.paths:
                        await emby.notify_media_updated(gen_res.paths)
                    else:
                        await emby.refresh_library()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Emby refresh after quality upgrade failed: %s", exc)
    finally:
        if owns_quark:
            await quark.aclose()

    return report
