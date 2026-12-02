"""Scan Douban Top 250 movies and safely upgrade low-quality or mismatched entries.

This script inspects every movie in the Douban Top 250 collection, searches
both the local search index and enabled public channels, verifies candidate
Quark share listings anonymously (without touching personal account cookies),
and upgrades a movie in-place only when a strictly higher-quality (or properly
matched, replacing an earlier mismatch) file is verified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.catalog.coordination import catalog_write
from internal.common.logging import get_logger
from internal.common.redis import get_redis_client
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.db.models import (
    CatalogTarget,
    CopyStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    ResourceRejection,
    SearchIndexEntry,
    SourceStatus,
)
from internal.discovery.hot_targets import DOUBAN_TOP250_COLLECTION
from internal.discovery.media_quality import is_uhd_original, parse_specs, video_quality_rank
from internal.discovery.resource_matching import (
    candidate_has_excluded_content,
    contains_excluded_marker,
    extract_years,
    match_movie_video,
    resource_text_contains_alias,
    select_movie_videos,
    tmdb_title_aliases,
)
from internal.discovery.search_index import (
    SearchCandidate,
    mark_index_invalid,
    mark_index_verified,
    store_candidates,
)
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.supplement import IndependentSearchClient
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator
from internal.generator.publication import publication_lease

logger = get_logger("upgrade_douban_top250")

_SHARE_ID_RE = re.compile(r"/s/([^/?#]+)")
_PUNCT_STRIP_RE = re.compile(r"[\s·‧・•：:，,。！？!?\-_/\\()（）\[\]【】《》'\"`]+")
_TV_NOISE_RE = re.compile(
    r"(?:全\s*\d{2,}\s*集|共\s*\d{2,}\s*集|更新至|更至|第\s*\d+\s*集|短剧|国产剧|国剧|韩剧|美剧|日剧|泰剧|港剧|台剧"
    r"|(?<![a-z0-9])s\d{1,2}(?:e\d{1,3}|-s\d{1,2})?(?![a-z0-9])|解说|影评|深度解析|拉片|混剪|盘点|回顾|采访|幕后|预告)",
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

# Franchise rules: (franchise_name, search_collection_queries, part_patterns)
# Each part is (part_id, title_matcher_regex, file_part_regex)
_FRANCHISE_RULES: list[tuple[str, list[str], list[tuple[str, str, str]]]] = [
    (
        "哈利波特",
        ["哈利波特 4K", "哈利波特全集 4K", "哈利波特 原盘", "Harry Potter 2160p"],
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
        ["指环王 4K", "指环王三部曲 4K", "指环王 原盘", "Lord of the Rings 2160p"],
        [
            ("lotr1", r"护戒|魔戒现身|fellowship|指环王\s*1", r"护戒|魔戒现身|fellowship|指环王[\s._-]*1(?![0-9])|魔戒[\s._-]*1(?![0-9])"),
            ("lotr2", r"双塔|two[\s._-]*towers|指环王\s*2", r"双塔|two[\s._-]*towers|指环王[\s._-]*2(?![0-9])|魔戒[\s._-]*2(?![0-9])"),
            ("lotr3", r"王者无敌|王者归来|return[\s._-]*of[\s._-]*the[\s._-]*king|指环王\s*3", r"王者无敌|王者归来|return[\s._-]*of[\s._-]*the[\s._-]*king|指环王[\s._-]*3(?![0-9])|魔戒[\s._-]*3(?![0-9])"),
        ],
    ),
    (
        "无间道",
        ["无间道 4K", "无间道三部曲 4K", "无间道 原盘", "Infernal Affairs 2160p"],
        [
            ("ia3", r"无间道\s*[3三Ⅲ]|终极无间|infernal[\s._-]*affairs[\s._-]*(?:iii|3)", r"无间道[\s._-]*[3三Ⅲ]|终极无间|infernal[\s._-]*affairs[\s._-]*(?:iii|3)(?![0-9i])"),
            ("ia2", r"无间道\s*[2二Ⅱ]|infernal[\s._-]*affairs[\s._-]*(?:ii|2)", r"无间道[\s._-]*[2二Ⅱ]|infernal[\s._-]*affairs[\s._-]*(?:ii|2)(?![0-9i])"),
            ("ia1", r"^无间道$|无间道\s*[1一Ⅰ]|infernal[\s._-]*affairs$", r"无间道[\s._-]*[1一Ⅰ]|infernal[\s._-]*affairs[\s._-]*(?:i|1)(?![0-9i])"),
        ],
    ),
    (
        "加勒比海盗",
        ["加勒比海盗 4K", "加勒比海盗全集 4K", "加勒比海盗 原盘", "Pirates of the Caribbean 2160p"],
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
        ["神偷奶爸 4K", "神偷奶爸全集 4K", "Despicable Me 2160p"],
        [
            ("dm4", r"神偷奶爸\s*4|despicable[\s._-]*me[\s._-]*4", r"神偷奶爸[\s._-]*4|despicable[\s._-]*me[\s._-]*4"),
            ("dm3", r"神偷奶爸\s*3|despicable[\s._-]*me[\s._-]*3", r"神偷奶爸[\s._-]*3|despicable[\s._-]*me[\s._-]*3"),
            ("dm2", r"神偷奶爸\s*2|despicable[\s._-]*me[\s._-]*2", r"神偷奶爸[\s._-]*2|despicable[\s._-]*me[\s._-]*2"),
            ("dm1", r"^神偷奶爸$|despicable[\s._-]*me$", r"神偷奶爸[\s._-]*1(?![0-9])|despicable[\s._-]*me[\s._-]*1(?![0-9])"),
        ],
    ),
    (
        "大话西游",
        ["大话西游 4K", "大话西游 原盘", "月光宝盒 4K", "大圣娶亲 4K"],
        [
            ("co1", r"月光宝盒|pandora", r"月光宝盒|pandora|part[\s._-]*(?:one|1)\b|大话西游[\s._-]*(?:1|上)"),
            ("co2", r"大圣娶亲|仙履奇缘|cinderella", r"大圣娶亲|仙履奇缘|cinderella|part[\s._-]*(?:two|2)\b|大话西游[\s._-]*(?:2|下)"),
        ],
    ),
    (
        "小森林",
        ["小森林 4K", "小森林 REMUX", "Little Forest"],
        [
            ("lf1", r"夏秋|夏・秋|summer", r"夏秋|夏[·・\s_-]*秋|summer|autumn"),
            ("lf2", r"冬春|冬・春|winter", r"冬春|冬[·・\s_-]*春|winter|spring"),
        ],
    ),
    (
        "爱在",
        ["爱在三部曲 4K", "爱在三部曲 REMUX", "Before Trilogy"],
        [
            ("bf1", r"黎明|sunrise", r"黎明|sunrise"),
            ("bf2", r"日落|sunset", r"日落|sunset"),
            ("bf3", r"午夜|midnight", r"午夜|midnight"),
        ],
    ),
    (
        "终结者",
        ["终结者 4K", "终结者2 4K", "终结者全集 4K", "Terminator 2 2160p"],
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
        ["教父 4K", "教父三部曲 4K", "The Godfather 2160p"],
        [
            ("gf3", r"教父\s*[3三]|part[\s._-]*(?:iii|3)", r"教父[\s._-]*[3三]|part[\s._-]*(?:iii|3)(?![0-9i])|godfather[\s._-]*(?:iii|3)(?![0-9i])"),
            ("gf2", r"教父\s*[2二]|part[\s._-]*(?:ii|2)", r"教父[\s._-]*[2二]|part[\s._-]*(?:ii|2)(?![0-9i])|godfather[\s._-]*(?:ii|2)(?![0-9i])"),
            ("gf1", r"^教父$|the\s*godfather$", r"教父[\s._-]*[1一]|part[\s._-]*(?:i|1)(?![0-9i])"),
        ],
    ),
    (
        "谍影重重",
        ["谍影重重 4K", "谍影重重全集 4K", "Bourne 2160p"],
        [
            ("b1", r"谍影重重\s*1|^谍影重重$|identity", r"谍影重重[\s._-]*1(?![0-9])|identity"),
            ("b2", r"谍影重重\s*2|supremacy", r"谍影重重[\s._-]*2(?![0-9])|supremacy"),
            ("b3", r"谍影重重\s*3|ultimatum", r"谍影重重[\s._-]*3(?![0-9])|ultimatum"),
            ("b4", r"谍影重重\s*4|legacy", r"谍影重重[\s._-]*4(?![0-9])|legacy"),
            ("b5", r"谍影重重\s*5|jason[\s._-]*bourne", r"谍影重重[\s._-]*5(?![0-9])|jason[\s._-]*bourne"),
        ],
    ),
]

# Extra clean aliases for tricky Top 250 punctuation / common alternate names
_EXTRA_ALIASES: dict[str, list[str]] = {
    "色‧戒": ["色戒", "色，戒", "Lust, Caution", "Lust Caution", "色戒未删减"],
    "小姐": ["下女的诱惑", "The Handmaiden", "아가씨", "朴赞郁", "小姐2016"],
    "新世界": ["新世界2013", "신세계", "New World 2013", "新世界 韩国"],
    "哈利·波特与死亡圣器（下": ["哈利·波特与死亡圣器(下)", "哈利波特与死亡圣器下", "死亡圣器下", "Harry Potter and the Deathly Hallows Part 2"],
    "哈利·波特与死亡圣器（上": ["哈利·波特与死亡圣器(上)", "哈利波特与死亡圣器上", "死亡圣器上", "Harry Potter and the Deathly Hallows Part 1"],
    "指环王3：王者无敌": ["指环王3：王者归来", "魔戒3：王者归来", "指环王3", "The Return of the King"],
    "指环王2：双塔奇兵": ["魔戒2：双塔奇兵", "指环王2", "The Two Towers"],
    "加勒比海盗1：黑珍珠号的诅咒": ["加勒比海盗", "加勒比海盗1", "黑珍珠号的诅咒", "The Curse of the Black Pearl"],
    "大话西游之月光宝盒": ["月光宝盒", "西游记第壹佰零壹回之月光宝盒", "A Chinese Odyssey Part One"],
    "大话西游之大圣娶亲": ["大圣娶亲", "仙履奇缘", "A Chinese Odyssey Part Two"],
    "射雕英雄传之东成西就": ["东成西就", "The Eagle Shooting Heroes"],
    "未麻的部屋": ["蓝色恐惧", "Perfect Blue"],
    "无间道2": ["无间道II", "無間道II", "Infernal Affairs II", "Infernal Affairs 2"],
    "人工智能": ["人工智能", "A.I. Artificial Intelligence", "Artificial Intelligence"],
    "无人知晓": ["无人知晓", "Nobody Knows", "誰も知らない"],
    "消失的爱人": ["消失的爱人", "控制", "Gone Girl"],
    "九品芝麻官": ["九品芝麻官", "白面包青天", "Hail the Judge"],
    "达拉斯买家俱乐部": ["达拉斯买家俱乐部", "Dallas Buyers Club"],
}


def _norm_compact(text: str) -> str:
    return _PUNCT_STRIP_RE.sub("", (text or "").lower())


def _item_franchise(title: str, original_title: str | None) -> tuple[str, list[str], str, list[tuple[str, str, str]]] | None:
    combined = f"{title or ''} {original_title or ''}"
    for fname, col_queries, parts in _FRANCHISE_RULES:
        for pid, t_pat, _ in parts:
            if re.search(t_pat, combined, re.I):
                return fname, col_queries, pid, parts
    return None


def _sequel_mismatch(title: str, original_title: str | None, filename: str, relative_path: str = "") -> bool:
    """Return True if file explicitly belongs to a different installment of the same franchise."""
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
    if title in _EXTRA_ALIASES:
        extras.extend(_EXTRA_ALIASES[title])
    # Clean uncommon punctuation (e.g. 色‧戒 -> 色戒, unclosed parentheses)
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
    for a in [*base, *extras]:
        s = (a or "").strip()
        if not s:
            continue
        # Drop overly ambiguous 2-char English abbreviation like "AI" for 人工智能
        if s.lower() == "ai" and "人工智能" in title:
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _share_id(url: str) -> str | None:
    match = _SHARE_ID_RE.search(url or "")
    return match.group(1) if match else None


def _item_details(item: MediaItem) -> dict[str, Any]:
    details: dict[str, Any] = {}
    try:
        loaded = json.loads(item.extra_meta or "{}")
        if isinstance(loaded, dict):
            details.update(loaded)
    except (TypeError, ValueError):
        pass
    details.setdefault("title", item.title)
    if item.original_title:
        details.setdefault("original_title", item.original_title)
    if item.year and not details.get("release_date"):
        details["release_date"] = f"{item.year}-01-01"
    return details


def _is_clear_mismatch(item: MediaItem, details: dict[str, Any], media_file: MediaFile) -> bool:
    """Detect definite historical misbindings without flagging valid foreign-named releases."""
    filename = str(media_file.filename or "")
    rel_path = str(media_file.logical_path or "")
    aliases = _enhanced_aliases(item, details)
    # Tiny clips (<300MB) are never genuine full Top 250 movies (except very rare short animations >=250MB)
    if media_file.file_size is not None and 0 < int(media_file.file_size) < _MIN_REAL_MOVIE_BYTES:
        return True
    if contains_excluded_marker(filename, allowed_aliases=aliases):
        return True
    if _sequel_mismatch(item.title, item.original_title, filename, rel_path):
        return True
    # Pure numbered files like '08.mp4' or '01国语.mp4'
    stem = Path(filename).stem.strip()
    if re.fullmatch(r"\d{1,3}(?:国语|粤语|英语|原声)?", stem):
        return True
    title_years = extract_years(*aliases)
    file_years = extract_years(filename) - title_years
    expected_year = item.year
    release_date = str(details.get("release_date") or "")
    if release_date[:4].isdigit():
        expected_year = int(release_date[:4])
    if expected_year and file_years:
        if all(abs(y - expected_year) > 1 for y in file_years):
            return True
    # Catch misbound Top250 pack entries like 'Top212.7号房的礼物...' stored under '素媛'
    top_match = re.match(r"top\d{2,3}[._\-\s]+([\u4e00-\u9fff0-9]+)", filename, re.I)
    if top_match:
        pack_title = top_match.group(1)
        if not any(resource_text_contains_alias(pack_title, alias) for alias in aliases):
            return True
    # Catch completely unrelated named files (e.g. Adventureland.冒险乐园, AI创世者, 时时刻刻, GQ回顾)
    norm_fn = _norm_compact(filename)
    has_alias = any(
        resource_text_contains_alias(filename, alias)
        or (len(_norm_compact(alias)) >= 2 and _norm_compact(alias) in norm_fn)
        for alias in aliases
    )
    if not has_alias:
        # Ignore purely technical filenames like '1080p BluRay REMUX AVC.mkv' or '2014.2160p.WEB-DL.mkv'
        # or short scene codes like 'japhson-hads1080p.mkv' when size >= 4GB.
        non_tech_cjk = re.findall(r"[\u4e00-\u9fff]{2,}", filename)
        non_tech_cjk = [
            w for w in non_tech_cjk
            if w not in {"国语", "粤语", "英语", "日语", "韩语", "中字", "中英", "双语", "字幕", "官方", "蓝光", "原盘", "电影", "完整版", "加长版", "导演剪辑版", "高清", "特效", "内封", "精校"}
        ]
        if non_tech_cjk:
            return True
        if (media_file.file_size or 0) < 4 * 1024**3 and re.search(r"[a-z]{5,}", stem, re.I):
            return True
    return False


def _is_strict_upgrade(
    cur_rank: tuple[int, int, int, int, int],
    new_rank: tuple[int, int, int, int, int],
    *,
    is_mismatch: bool,
) -> bool:
    if is_mismatch:
        return True
    # Higher resolution, source tier, HDR tier, or lossless audio tier
    if new_rank[:4] > cur_rank[:4]:
        # Do not downgrade a much larger unlabeled high-bitrate file at the same
        # resolution to a smaller WEBRip (source tier 1).
        if (
            new_rank[0] == cur_rank[0]
            and cur_rank[1] == 0
            and new_rank[1] == 1
            and cur_rank[4] > 0
            and cur_rank[4] >= int(new_rank[4] * 1.2)
        ):
            return False
        return True
    # Same quality tier: require substantial bitrate/size upgrade (e.g. 3GB x265 -> 15GB high-bitrate BluRay)
    if new_rank[:4] == cur_rank[:4]:
        old_size = cur_rank[4]
        new_size = new_rank[4]
        if old_size <= 0 and new_size > 0:
            return True
        if new_size >= int(old_size * 1.8) and (new_size - old_size) >= 4 * 1024**3:
            return True
    return False


@dataclass
class UpgradeRecord:
    rank: int
    title: str
    year: int | None
    media_item_id: str
    media_file_id: str
    reason: str
    old_filename: str
    old_spec: str
    old_gb: float
    new_filename: str
    new_spec: str
    new_gb: float
    new_share_url: str


def _title_focus_score(raw_title: str, compact_needles: list[str], franchise_needle: str) -> int:
    """Rank dedicated single-title/franchise posts far above multi-link digest spam."""
    lines = [ln.strip() for ln in (raw_title or "").splitlines() if ln.strip()]
    first_line_compact = _norm_compact(lines[0]) if lines else ""
    in_first = any(n in first_line_compact for n in compact_needles) or (
        bool(franchise_needle) and franchise_needle in first_line_compact
    )
    if in_first and len(lines) <= 2 and len(raw_title) <= 140:
        return 3
    if in_first and len(lines) <= 5:
        return 2
    if len(lines) <= 3 and len(raw_title) <= 200:
        return 1
    return 0


def _build_remote_queries(
    item: MediaItem,
    aliases: list[str],
    franchise: tuple[str, list[str], str, list[tuple[str, str, str]]] | None,
    *,
    deep: bool,
) -> list[str]:
    clean_title = re.sub(r"[‧・•·]", "", (item.title or "").strip()).rstrip("（(").strip()
    queries: list[str] = [f"{clean_title} 4K"]
    if franchise is not None:
        _, col_queries, _, _ = franchise
        queries.append(col_queries[0])
        if deep and len(col_queries) > 1:
            queries.append(col_queries[1])
    else:
        if deep:
            queries.append(f"{clean_title} 原盘")
        queries.append(clean_title)
    # Short alternate Chinese name (e.g. 色戒, 东成西就, 月光宝盒, 蓝色恐惧)
    for alias in aliases:
        if alias == item.title or alias == clean_title:
            continue
        if re.search(r"[\u4e00-\u9fff]", alias) and 2 <= len(alias) <= 10:
            queries.append(f"{alias} 4K")
            break
    if item.original_title and item.original_title.lower() != (item.title or "").lower():
        queries.append(item.original_title)
    # Cap to top 4 distinct high-signal queries so t.me stays fast and unthrottled
    return list(dict.fromkeys(q.strip() for q in queries if q and q.strip()))[: (4 if deep else 3)]


def _effective_candidate_rank(video: dict[str, Any], candidate_title: str) -> tuple[int, int, int, int, int]:
    """Compute quality rank while guarding against clickbait 4K posts with tiny files."""
    fn = str(video.get("file_name") or video.get("filename") or video.get("name") or "")
    rel = str(video.get("relative_path") or "")
    sz = int(video.get("size") or video.get("file_size") or 0)
    self_specs = parse_specs(fn, rel, sz)
    if self_specs["resolution"] == "未知" and sz < 4 * 1024**3:
        # Do not let a post title upgrade a tiny (<4GB) unlabeled file into fake 4K/REMUX
        return video_quality_rank({"file_name": fn, "relative_path": rel, "size": sz})
    return video_quality_rank(
        {"file_name": fn, "relative_path": rel, "size": sz, "candidate_context": candidate_title}
    )


async def run_upgrade(
    *,
    dry_run: bool = False,
    limit: int | None = None,
    start_rank: int = 1,
    end_rank: int = 250,
    ranks_filter: set[int] | None = None,
    remote_fallback: bool = True,
    only_below_4k: bool = False,
    deep: bool = False,
    max_local_verify: int = 10,
    max_remote_verify: int = 8,
    report_path: Path | None = None,
) -> dict[str, Any]:
    if deep:
        max_local_verify = max(max_local_verify, 16)
        max_remote_verify = max(max_remote_verify, 12)
    t_start = time.monotonic()
    factory = get_session_factory()
    async with factory() as db:
        settings = await get_effective_settings(db)
        channels = await enabled_search_channels(db)
        targets = (await db.scalars(select(CatalogTarget))).all()
        top250: list[tuple[int, CatalogTarget]] = []
        for target in targets:
            ranks: dict[str, Any] = {}
            try:
                ranks = json.loads(target.collection_ranks or "{}")
            except (TypeError, ValueError):
                pass
            if target.source == DOUBAN_TOP250_COLLECTION or DOUBAN_TOP250_COLLECTION in ranks:
                rank_val = int(ranks.get(DOUBAN_TOP250_COLLECTION) or target.source_rank or 999)
                if ranks_filter is not None:
                    if rank_val in ranks_filter:
                        top250.append((rank_val, target))
                elif start_rank <= rank_val <= end_rank:
                    top250.append((rank_val, target))
        top250.sort(key=lambda pair: pair[0])
        if limit is not None:
            top250 = top250[:limit]

        item_ids = [t.matched_media_item_id for _, t in top250 if t.matched_media_item_id]
        items = (
            await db.scalars(
                select(MediaItem)
                .where(MediaItem.id.in_(item_ids))
                .options(
                    selectinload(MediaItem.files).selectinload(MediaFile.sources),
                    selectinload(MediaItem.files).selectinload(MediaFile.copies),
                )
            )
        ).all()
        items_by_id = {it.id: it for it in items}

        rejections: dict[str, set[str]] = {}
        for tmdb_id, share_url in (
            await db.execute(
                select(ResourceRejection.tmdb_id, ResourceRejection.share_url).where(
                    ResourceRejection.media_type == MediaType.movie
                )
            )
        ).all():
            rejections.setdefault(str(tmdb_id), set()).add(share_url)

        # Load local search index once into memory for millisecond matching.
        raw_index = (
            await db.execute(
                select(SearchIndexEntry.share_url, SearchIndexEntry.raw_title).where(
                    SearchIndexEntry.status == "available"
                )
            )
        ).all()
        title_url_counts: dict[str, int] = {}
        for url, title in raw_index:
            if url and title:
                title_url_counts[title] = title_url_counts.get(title, 0) + 1
        # Filter out multi-link digest spam posts where one wall-of-text message attaches >=4 unrelated share URLs.
        index_entries: list[tuple[str, str, str, str]] = [
            (url, title, title.lower(), _norm_compact(title))
            for url, title in raw_index
            if url and title and title_url_counts.get(title, 0) < 4
        ]
        skipped_digest_spam = len(raw_index) - len(index_entries)

    # Use top 45 healthiest channels for remote fallback to keep remote search snappy & reliable.
    remote_channels = channels[:45] if len(channels) > 45 else channels
    print(
        f"[init] Loaded {len(top250)} Top250 targets, {len(index_entries)} clean local index entries "
        f"(filtered {skipped_digest_spam} digest-spam rows), {len(remote_channels)}/{len(channels)} remote channels, "
        f"deep={deep} ({time.monotonic() - t_start:.1f}s)",
        flush=True,
    )

    # Anonymous Quark adapter: never touches personal account cookies.
    quark = DirectQuarkAdapter(settings, authenticated=False)
    search_client = IndependentSearchClient(settings, channels=remote_channels) if (remote_fallback and remote_channels) else None
    redis = await get_redis_client()

    # Share listing & remote query caches to avoid hitting Quark / channels twice for collection shares.
    share_cache: dict[str, list[dict[str, Any]] | None] = {}
    share_locks: dict[str, asyncio.Lock] = {}
    remote_query_cache: dict[str, list[SearchCandidate]] = {}
    permanent_invalid_urls: set[str] = set()
    rate_limit_hits = 0

    async def list_share_cached(share_url: str) -> list[dict[str, Any]] | None:
        nonlocal rate_limit_hits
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
                        except Exception:
                            body = ""
                    # Quark returns HTTP 403 with JSON code 41xxx for banned/expired/passworded shares.
                    if code == 403 and any(
                        tok in body
                        for tok in ("410", "封禁", "受限", "失效", "违规", "不存在", "提取码", "取消", "passcode")
                    ):
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
                    if code in {403, 429}:
                        rate_limit_hits += 1
                        backoff = 5 * (attempt + 1)
                        print(f"[rate-limit] HTTP {code} on {share_url}, sleeping {backoff}s...", flush=True)
                        await asyncio.sleep(backoff)
                        continue
                    if is_permanent_source_error(exc) or code == 404:
                        permanent_invalid_urls.add(share_url)
                        share_cache[share_url] = None
                        return None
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

    upgraded: list[UpgradeRecord] = []
    skipped_already_best = 0
    skipped_playing = 0
    unchanged = 0
    errors: list[str] = []
    discovered_to_store: list[SearchCandidate] = []

    try:
        for idx, (rank, target) in enumerate(top250, start=1):
            item = items_by_id.get(target.matched_media_item_id) if target.matched_media_item_id else None
            if item is None:
                continue
            active_files = [f for f in item.files if f.status == ItemStatus.active]
            if not active_files:
                continue
            primary = max(
                active_files,
                key=lambda f: (
                    1 if f.logical_path else 0,
                    video_quality_rank(
                        {"filename": f.filename, "relative_path": f.logical_path or "", "size": f.file_size}
                    ),
                ),
            )
            details = _item_details(item)
            aliases = _enhanced_aliases(item, details)
            enriched_details = dict(details)
            existing_aliases = list(enriched_details.get("aliases") or [])
            enriched_details["aliases"] = list(dict.fromkeys([*existing_aliases, *aliases]))
            franchise = _item_franchise(item.title, item.original_title)
            cur_specs = parse_specs(primary.filename or "", primary.logical_path or "", size=primary.file_size)
            cur_rank = video_quality_rank(
                {"filename": primary.filename, "relative_path": primary.logical_path or "", "size": primary.file_size}
            )
            is_mismatch = _is_clear_mismatch(item, details, primary)

            if (
                not is_mismatch
                and (
                    (only_below_4k and cur_rank[0] >= 5)
                    or (
                        is_uhd_original(
                            {
                                "filename": primary.filename,
                                "relative_path": primary.logical_path or "",
                                "size": primary.file_size,
                            }
                        )
                        and (primary.file_size or 0) >= 25 * 1024**3
                    )
                )
            ):
                skipped_already_best += 1
                continue

            rejected_urls = rejections.get(str(item.tmdb_id or ""), set())
            existing_urls = {
                s.share_url
                for s in primary.sources
                if s.share_url and s.status == SourceStatus.available
            }

            # 1) Match local index candidates in RAM (including franchise collections)
            compact_needles = [
                c for c in (_norm_compact(a) for a in aliases) if len(c) >= 2
            ] or [_norm_compact(item.title)]
            # Avoid generic 2-char Chinese words like "小姐"/"新世界" flooding with unrelated posts
            if item.title == "小姐":
                compact_needles = [c for c in compact_needles if c != "小姐"] + ["小姐2016", "下女的诱惑", "handmaiden", "朴赞郁"]
            franchise_needle = _norm_compact(franchise[0]) if franchise else ""
            local_cands: list[tuple[SearchCandidate, bool]] = []
            for url, raw_title, low, compact in index_entries:
                if url in rejected_urls or url in permanent_invalid_urls:
                    continue
                if _TV_NOISE_RE.search(raw_title):
                    continue
                if item.title == "新世界" and any(k in raw_title for k in ("孙红雷", "张鲁一", "万茜", "2020")):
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
                if candidate_has_excluded_content(raw_title, allowed_aliases=aliases):
                    continue
                if direct_hit and not (
                    any(resource_text_contains_alias(raw_title, a) for a in aliases)
                    or any(len(n) >= 2 and n in compact for n in compact_needles)
                ):
                    continue
                # Pre-filter: skip candidates whose title explicitly declares a lower quality tier
                title_rank = video_quality_rank({"file_name": raw_title})
                if not is_mismatch:
                    if cur_rank[0] >= 5 and title_rank[0] in {1, 2, 3}:
                        continue  # Already 4K, skip explicit 1080p/720p posts
                    if cur_rank[0] >= 5 and cur_rank[1] >= 3 and title_rank[1] in {1, 2}:
                        continue  # Already 4K BluRay, skip explicit WEB-DL/WEBRip
                    if cur_rank[0] == 3 and cur_rank[1] == 4 and title_rank[0] in {1, 2, 3} and title_rank[1] < 4:
                        continue  # Already 1080p REMUX, skip explicit lower 1080p/720p (keep unlabeled!)
                local_cands.append((SearchCandidate(title=raw_title, share_url=url, source_channel="local"), col_hit))

            local_cands.sort(
                key=lambda pair: (
                    _title_focus_score(pair[0].title, compact_needles, franchise_needle),
                    video_quality_rank({"file_name": pair[0].title}),
                    0 if pair[1] else 1,
                    0 if pair[0].share_url in existing_urls else 1,
                ),
                reverse=True,
            )

            best_choice: tuple[SearchCandidate, dict[str, Any], tuple[int, int, int, int, int]] | None = None
            verified_urls: set[str] = set()

            async def inspect_candidates(cands: list[tuple[SearchCandidate, bool]], cap: int) -> None:
                nonlocal best_choice
                batch_queue: list[tuple[SearchCandidate, bool]] = []
                for cand, is_collection_cand in cands:
                    if len(batch_queue) >= cap:
                        break
                    if cand.share_url in verified_urls or cand.share_url in rejected_urls or cand.share_url in permanent_invalid_urls:
                        continue
                    verified_urls.add(cand.share_url)
                    batch_queue.append((cand, is_collection_cand))

                for offset in range(0, len(batch_queue), 3):
                    chunk = batch_queue[offset : offset + 3]
                    video_lists = await asyncio.gather(*(list_share_cached(c.share_url) for c, _ in chunk))
                    for (cand, is_collection_cand), videos in zip(chunk, video_lists):
                        if not videos:
                            continue
                        # Reject obvious serialized TV shares where >=5 videos have pure episode-numbered stems
                        non_bdmv_ep_count = sum(
                            1
                            for v in videos
                            if not str(v.get("file_name") or "").lower().endswith((".m2ts", ".mts"))
                            and _EPISODE_STEM_RE.fullmatch(Path(str(v.get("file_name") or "")).stem.strip())
                        )
                        if non_bdmv_ep_count >= 5:
                            continue
                        # For franchise collection shares, pass empty candidate_context so match MUST come from file/path!
                        ctx_for_match = "" if (is_collection_cand or _COLLECTION_MARKER_RE.search(cand.title)) else cand.title
                        valid = select_movie_videos(
                            enriched_details,
                            fallback_title=item.title,
                            fallback_year=item.year,
                            candidate_context=ctx_for_match,
                            videos=videos,
                        )
                        if not valid:
                            continue
                        for video in valid:
                            v_fn = str(video.get("file_name") or video.get("name") or "")
                            v_rel = str(video.get("relative_path") or "")
                            v_size = int(video.get("size") or 0)
                            if v_size > 0 and v_size < _MIN_REAL_MOVIE_BYTES:
                                continue
                            if (
                                not v_fn.lower().endswith((".m2ts", ".mts"))
                                and _EPISODE_STEM_RE.fullmatch(Path(v_fn).stem.strip())
                            ):
                                continue
                            if _sequel_mismatch(item.title, item.original_title, v_fn, v_rel):
                                continue
                            if contains_excluded_marker(v_fn, v_rel, allowed_aliases=aliases):
                                continue
                            v_rank = _effective_candidate_rank(video, cand.title)
                            if not _is_strict_upgrade(cur_rank, v_rank, is_mismatch=is_mismatch):
                                continue
                            if best_choice is None or v_rank > best_choice[2]:
                                best_choice = (cand, video, v_rank)
                    if best_choice is not None:
                        b_rank = best_choice[2]
                        if b_rank[0] >= 5 and b_rank[1] == 4 and b_rank[4] >= 25 * 1024**3:
                            # Found genuine 4K disc/REMUX (>=25GB); stop inspecting remaining candidates.
                            break

            await inspect_candidates(local_cands, max_local_verify)

            # 2) If we still haven't found a genuine 4K disc/REMUX (>=25GB), query remote channels
            need_remote = search_client is not None and (
                best_choice is None
                or not (best_choice[2][0] >= 5 and best_choice[2][1] == 4 and best_choice[2][4] >= 25 * 1024**3)
            )
            if need_remote:
                queries = _build_remote_queries(item, aliases, franchise, deep=deep)
                remote_pool: dict[str, tuple[SearchCandidate, bool]] = {}

                remote_sem = asyncio.Semaphore(2)

                async def _remote_one(query: str) -> list[SearchCandidate]:
                    if query in remote_query_cache:
                        return remote_query_cache[query]
                    async with remote_sem:
                        if query in remote_query_cache:
                            return remote_query_cache[query]
                        try:
                            rows = await asyncio.wait_for(
                                search_client.search_remote(query, None),
                                timeout=15,
                            )
                        except Exception:
                            rows = []
                        remote_query_cache[query] = rows
                        return rows

                batches = await asyncio.gather(*(_remote_one(q) for q in queries))
                # Also drop digest-spam batches where one remote post attaches >=4 URLs
                remote_title_counts: dict[str, int] = {}
                for found_rows in batches:
                    for cand in found_rows:
                        remote_title_counts[cand.title] = remote_title_counts.get(cand.title, 0) + 1
                for found_rows in batches:
                    for cand in found_rows:
                        if remote_title_counts.get(cand.title, 0) >= 4:
                            continue
                        if cand.share_url in rejected_urls or cand.share_url in verified_urls or cand.share_url in permanent_invalid_urls:
                            continue
                        if _TV_NOISE_RE.search(cand.title):
                            continue
                        if candidate_has_excluded_content(cand.title, allowed_aliases=aliases):
                            continue
                        compact_title = _norm_compact(cand.title)
                        direct_hit = any(
                            resource_text_contains_alias(cand.title, a)
                            or (len(_norm_compact(a)) >= 2 and _norm_compact(a) in compact_title)
                            for a in aliases
                        )
                        col_hit = (
                            not direct_hit
                            and bool(franchise_needle)
                            and franchise_needle in compact_title
                            and bool(_COLLECTION_MARKER_RE.search(cand.title))
                        )
                        if not direct_hit and not col_hit:
                            continue
                        remote_pool.setdefault(cand.share_url, (cand, col_hit))
                remote_list = sorted(
                    remote_pool.values(),
                    key=lambda pair: (
                        _title_focus_score(pair[0].title, compact_needles, franchise_needle),
                        video_quality_rank({"file_name": pair[0].title}),
                        0 if pair[1] else 1,
                    ),
                    reverse=True,
                )
                if remote_list:
                    discovered_to_store.extend(c for c, _ in remote_list[:15])
                    await inspect_candidates(remote_list, max_remote_verify)

            if best_choice is None:
                unchanged += 1
                if idx % 10 == 0:
                    print(
                        f"[progress] {idx}/{len(top250)} upgraded={len(upgraded)} unchanged={unchanged} "
                        f"already_uhd_orig={skipped_already_best} cached_shares={len(share_cache)}",
                        flush=True,
                    )
                continue

            cand, video, new_rank = best_choice
            v_fn = str(video.get("file_name") or "")
            v_rel = str(video.get("relative_path") or "")
            v_sz = int(video.get("size") or 0)
            self_specs = parse_specs(v_fn, v_rel, v_sz)
            ctx_for_spec = "" if (self_specs["resolution"] == "未知" and v_sz < 4 * 1024**3) else cand.title
            new_specs = parse_specs(v_fn, v_rel, v_sz, context=ctx_for_spec)
            old_gb = round((primary.file_size or 0) / (1024**3), 2)
            new_gb = round(int(video.get("size") or 0) / (1024**3), 2)
            old_spec_str = f"{cur_specs['resolution']}|{cur_specs['source']}|{cur_specs['hdr']}"
            new_spec_str = f"{new_specs['resolution']}|{new_specs['source']}|{new_specs['hdr']}"
            reason = "纠偏错绑+升级" if is_mismatch else "画质升级"

            record = UpgradeRecord(
                rank=rank,
                title=item.title,
                year=item.year,
                media_item_id=item.id,
                media_file_id=primary.id,
                reason=reason,
                old_filename=primary.filename or "",
                old_spec=old_spec_str,
                old_gb=old_gb,
                new_filename=str(video.get("file_name") or ""),
                new_spec=new_spec_str,
                new_gb=new_gb,
                new_share_url=cand.share_url,
            )

            if not dry_run:
                # Skip if user is actively streaming this movie right now
                if redis is not None:
                    try:
                        if await redis.exists(f"playback:active:{primary.id}"):
                            skipped_playing += 1
                            print(f"[skip-playing] #{rank} {item.title} is currently playing", flush=True)
                            continue
                    except Exception:
                        pass

                try:
                    async with catalog_write():
                        async with factory() as wdb:
                            mf = (
                                await wdb.execute(
                                    select(MediaFile)
                                    .where(MediaFile.id == primary.id)
                                    .options(
                                        selectinload(MediaFile.sources),
                                        selectinload(MediaFile.copies),
                                    )
                                )
                            ).scalar_one()
                            # Demote old sources (or invalidate if clearly mismatched)
                            matched_existing_source = None
                            for src in mf.sources:
                                if (
                                    src.share_url == cand.share_url
                                    and src.share_file_id == video["fid"]
                                ):
                                    matched_existing_source = src
                                elif is_mismatch:
                                    src.status = SourceStatus.invalid
                                    src.priority = max(100, int(src.priority or 10) + 50)
                                else:
                                    if int(src.priority or 10) < 50:
                                        src.priority = int(src.priority or 10) + 50

                            if matched_existing_source is not None:
                                matched_existing_source.status = SourceStatus.available
                                matched_existing_source.priority = 1
                                matched_existing_source.share_parent_id = video.get("parent_id")
                                new_source = matched_existing_source
                            else:
                                new_source = MediaSource(
                                    media_file_id=mf.id,
                                    provider="quark",
                                    share_url=cand.share_url,
                                    share_id=_share_id(cand.share_url),
                                    share_file_id=str(video["fid"]),
                                    share_parent_id=str(video.get("parent_id") or "") or None,
                                    source_channel="top250-quality-upgrade",
                                    priority=1,
                                    status=SourceStatus.available,
                                )
                                wdb.add(new_source)
                                await wdb.flush()

                            mf.filename = str(video.get("file_name") or mf.filename)
                            if video.get("size"):
                                mf.file_size = int(video["size"])
                            mf.resolution = new_specs["resolution"]
                            mf.codec = new_specs["codec"]
                            mf.hdr_type = new_specs["hdr"]

                            # Retire old low-quality / mismatched personal copies so next playback transfers the new source
                            for copy in mf.copies:
                                if copy.status == CopyStatus.ready and copy.source_id != new_source.id:
                                    copy.status = CopyStatus.missing
                                    copy.cleanup_pending = True

                            await store_candidates(wdb, [cand])
                            await mark_index_verified(wdb, cand.share_url)
                            await wdb.commit()

                    if redis is not None:
                        try:
                            await redis.delete(f"playurl:{primary.id}")
                        except Exception:
                            pass
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"#{rank} {item.title}: {exc}")
                    print(f"[error] #{rank} {item.title}: {exc}", flush=True)
                    continue

            upgraded.append(record)
            print(
                f"[{'DRY' if dry_run else 'UPGRADED'}] #{rank:3d} {item.title} ({item.year}) [{reason}] "
                f"{old_spec_str} ({old_gb}GB) -> {new_spec_str} ({new_gb}GB) | {record.new_filename[:55]}",
                flush=True,
            )

        # Persist newly discovered remote candidates & confirmed dead URLs
        if not dry_run and (discovered_to_store or permanent_invalid_urls):
            async with catalog_write():
                async with factory() as wdb:
                    if discovered_to_store:
                        await store_candidates(wdb, discovered_to_store)
                    if permanent_invalid_urls:
                        await mark_index_invalid(wdb, permanent_invalid_urls)
                    await wdb.commit()

        # Republish STRM/NFO and notify Emby for upgraded items
        emby_result: dict[str, Any] = {"skipped": True}
        published_count = 0
        if not dry_run and upgraded:
            upgraded_item_ids = {r.media_item_id for r in upgraded}
            async with factory() as pdb:
                gen = CatalogGenerator(pdb, settings)
                gen_res = await gen.generate_all(item_ids=upgraded_item_ids)
                await pdb.commit()
                published_count = len(gen_res.paths)
            emby = EmbyClient(settings)
            if emby.enabled:
                try:
                    emby_result = await emby.notify_media_updated(gen_res.paths) if gen_res.paths else await emby.refresh_library()
                except Exception as exc:  # noqa: BLE001
                    emby_result = {"ok": False, "error": str(exc)}
            print(
                f"[publish] Republished {len(upgraded_item_ids)} items ({published_count} paths), Emby={emby_result}",
                flush=True,
            )
    finally:
        await quark.aclose()

    summary = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - t_start, 1),
        "dry_run": dry_run,
        "total_scanned": len(top250),
        "already_uhd_original": skipped_already_best,
        "upgraded_count": len(upgraded),
        "mismatch_fixed_count": sum(1 for r in upgraded if r.reason.startswith("纠偏")),
        "unchanged_count": unchanged,
        "skipped_playing": skipped_playing,
        "unique_shares_checked": len(share_cache),
        "permanent_invalid_marked": len(permanent_invalid_urls),
        "rate_limit_hits": rate_limit_hits,
        "errors": errors,
        "upgraded": [r.__dict__ for r in upgraded],
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[done] elapsed={summary['elapsed_seconds']}s scanned={summary['total_scanned']} "
        f"already_4k_orig={skipped_already_best} upgraded={len(upgraded)} "
        f"(mismatch_fixed={summary['mismatch_fixed_count']}) unchanged={unchanged} "
        f"shares_checked={len(share_cache)} rate_limits={rate_limit_hits} errors={len(errors)}",
        flush=True,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Upgrade Douban Top 250 movies to highest verified quality")
    parser.add_argument("--dry-run", action="store_true", help="Scan and report without modifying DB")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of movies processed")
    parser.add_argument("--start-rank", type=int, default=1, help="Start Top 250 rank (inclusive)")
    parser.add_argument("--end-rank", type=int, default=250, help="End Top 250 rank (inclusive)")
    parser.add_argument("--ranks", type=str, default=None, help="Comma-separated specific ranks to process")
    parser.add_argument("--no-remote", action="store_true", help="Only inspect local search index")
    parser.add_argument("--only-below-4k", action="store_true", help="Skip movies already >= 4K (unless mismatched)")
    parser.add_argument("--deep", action="store_true", help="Deep search with franchise collections & disc/REMUX queries")
    parser.add_argument("--max-local-verify", type=int, default=10, help="Max local candidates verified per movie")
    parser.add_argument("--max-remote-verify", type=int, default=8, help="Max remote candidates verified per movie")
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("/data/logs/top250-upgrade-report.json"),
        help="Path to save JSON summary report",
    )
    args = parser.parse_args()
    ranks_filter = (
        {int(part.strip()) for part in args.ranks.split(",") if part.strip().isdigit()}
        if args.ranks
        else None
    )
    asyncio.run(
        run_upgrade(
            dry_run=args.dry_run,
            limit=args.limit,
            start_rank=args.start_rank,
            end_rank=args.end_rank,
            ranks_filter=ranks_filter,
            remote_fallback=not args.no_remote,
            only_below_4k=args.only_below_4k,
            deep=args.deep,
            max_local_verify=args.max_local_verify,
            max_remote_verify=args.max_remote_verify,
            report_path=args.report,
        )
    )


if __name__ == "__main__":
    main()
