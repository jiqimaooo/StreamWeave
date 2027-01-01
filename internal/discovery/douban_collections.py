"""Curated Douban chart collections synchronized to native ordered Emby BoxSets."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
import time
from typing import Any, Literal

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.common.logging import get_logger
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DoubanChartEntry,
    DoubanWishItem,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
    WatchlistEntry,
)
from internal.discovery.douban import DoubanClient
from internal.discovery.douban_poster import (
    POSTER_STYLE_OPTIONS,
    PosterEntry,
    clear_poster_fingerprint,
    compute_poster_fingerprint,
    get_poster_fingerprint,
    normalize_poster_style,
    render_collection_poster,
    set_poster_fingerprint,
)
from internal.discovery.douban_top250_collection import (
    DOUBAN_TOP250_COLLECTION_NAME,
    DOUBAN_TOP250_ORDER_KIND,
    DOUBAN_TOP250_TITLE_PREFIX,
    reconcile_douban_top250_emby_collection,
)
from internal.discovery.hot_targets import (
    _key,
    _resolve_douban_row,
    _set_collection_rank,
    _target_id,
    _title_keys,
)
from internal.discovery.tmdb import TMDBClient
from internal.emby.client import EmbyClient
from internal.emby.collection_order import (
    OrderedCollectionRule,
    load_all_collection_orders,
    publish_collection_order,
    remove_collection_order,
)

logger = get_logger(__name__)

COLLECTION_ORDER_KIND_PREFIX = "douban_chart:"
BOXSETS_ROOT_ORDER_KIND = "emby_boxsets_root"
SYNC_STATE_REDIS_KEY = "douban:collections:sync_state"
TOP250_HEAD_META_REDIS_KEY = "douban:collections:top250_head_meta"
DEFAULT_RANK_PREFIX_TEMPLATE = "Top {rank}. "

_SEASON_STRIP_RE = re.compile(
    r"\s*(?:第\s*[0-9一二两三四五六七八九十百]+\s*[季部辑]|Season\s*\d+|S0*\d{1,2})\s*$",
    re.I,
)
_EPILOGUE_STRIP_RE = re.compile(r"\s*(?:终结篇|完结篇|特别篇|前篇|后篇)$")

_sync_lock = asyncio.Lock()
_FALLBACK_TMDB_MISS_TTL_SECONDS = 24 * 3600
_FALLBACK_TMDB_MISS_MAX = 2048
_FALLBACK_TMDB_MISS_CACHE: dict[tuple[Literal["movie", "tv"], str, int | None], float] = {}
_local_sync_state: dict[str, Any] = {
    "running": False,
    "active_keys": [],
    "last_finished_at": None,
    "last_error": None,
    "last_summary": None,
}


@dataclass(frozen=True)
class DoubanCollectionSpec:
    key: str
    name: str
    group: Literal["classic_weekly", "movie_genre", "tv_high_score"]
    group_label: str
    media_type: Literal["movie", "tv"]
    source_kind: Literal["top250", "subject_collection", "recommend_tv"]
    limit: int
    sort_weight: int
    description: str
    sample_titles: tuple[str, ...]
    source_label: str
    collection_id: str = ""
    selected_categories: dict[str, str] = field(default_factory=dict)
    tags: str = ""
    min_score: int = 8


DOUBAN_COLLECTION_GROUPS: tuple[dict[str, str], ...] = (
    {
        "key": "classic_weekly",
        "label": "经典与每周口碑榜",
        "description": "豆瓣官方影史总榜与每周更新的电影、剧集、综艺口碑榜",
    },
    {
        "key": "movie_genre",
        "label": "电影题材高分榜",
        "description": "豆瓣官方精选各题材高分代表作（每榜 20 部，高覆盖零凑数）",
    },
    {
        "key": "tv_high_score",
        "label": "剧集经典与地区高分榜",
        "description": "豆瓣 8 分以上综合高分剧集，自动按整部剧集去重合并多季",
    },
)

DOUBAN_COLLECTION_CATALOG: tuple[DoubanCollectionSpec, ...] = (
    # 一、经典与每周口碑榜
    DoubanCollectionSpec(
        key="douban_top250",
        name=DOUBAN_TOP250_COLLECTION_NAME,
        group="classic_weekly",
        group_label="经典与每周口碑榜",
        media_type="movie",
        source_kind="top250",
        limit=250,
        sort_weight=10,
        description="豆瓣影史最经典 250 部电影总榜，保留既有自动补库与 4K 洗版联动",
        sample_titles=("肖申克的救赎", "霸王别姬", "泰坦尼克号"),
        source_label="官方总榜 · 250 部",
        collection_id="movie_top250",
    ),
    DoubanCollectionSpec(
        key="douban_movie_weekly",
        name="一周口碑电影榜",
        group="classic_weekly",
        group_label="经典与每周口碑榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=10,
        sort_weight=20,
        description="豆瓣每周五更新的近期口碑佳片，与「豆瓣热门电影」形成口碑互补",
        sample_titles=("每周五自动更新",),
        source_label="官方周榜 · 10 部",
        collection_id="movie_weekly_best",
    ),
    DoubanCollectionSpec(
        key="douban_tv_chinese_weekly",
        name="华语口碑剧集榜",
        group="classic_weekly",
        group_label="经典与每周口碑榜",
        media_type="tv",
        source_kind="subject_collection",
        limit=10,
        sort_weight=30,
        description="豆瓣每周三更新的近期华语高分口碑剧集",
        sample_titles=("每周三自动更新",),
        source_label="官方周榜 · 10 部",
        collection_id="tv_chinese_best_weekly",
    ),
    DoubanCollectionSpec(
        key="douban_tv_global_weekly",
        name="全球口碑剧集榜",
        group="classic_weekly",
        group_label="经典与每周口碑榜",
        media_type="tv",
        source_kind="subject_collection",
        limit=10,
        sort_weight=40,
        description="豆瓣每周三更新的近期欧美、日韩等全球口碑剧集",
        sample_titles=("每周三自动更新",),
        source_label="官方周榜 · 10 部",
        collection_id="tv_global_best_weekly",
    ),
    DoubanCollectionSpec(
        key="douban_show_chinese_weekly",
        name="国内口碑综艺榜",
        group="classic_weekly",
        group_label="经典与每周口碑榜",
        media_type="tv",
        source_kind="subject_collection",
        limit=10,
        sort_weight=50,
        description="豆瓣每周一更新的近期高口碑国内综艺节目",
        sample_titles=("每周一自动更新",),
        source_label="官方周榜 · 10 部",
        collection_id="show_chinese_best_weekly",
    ),
    DoubanCollectionSpec(
        key="douban_show_global_weekly",
        name="国外口碑综艺榜",
        group="classic_weekly",
        group_label="经典与每周口碑榜",
        media_type="tv",
        source_kind="subject_collection",
        limit=10,
        sort_weight=60,
        description="豆瓣每周一更新的近期高口碑海外综艺节目",
        sample_titles=("每周一自动更新",),
        source_label="官方周榜 · 10 部",
        collection_id="show_global_best_weekly",
    ),
    # 二、电影题材高分榜（豆瓣官方精选 20 部）
    DoubanCollectionSpec(
        key="douban_movie_scifi",
        name="豆瓣高分科幻电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=100,
        description="豆瓣官方「高分经典科幻片榜」，星际探索、赛博与时间穿越神作",
        sample_titles=("星际穿越", "黑客帝国", "头号玩家"),
        source_label="官方精选 · 20 部",
        collection_id="movie_scifi",
    ),
    DoubanCollectionSpec(
        key="douban_movie_suspense",
        name="豆瓣高分悬疑电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=110,
        description="豆瓣官方「高分经典悬疑片榜」，高能反转与烧脑推理精选",
        sample_titles=("盗梦空间", "无间道", "看不见的客人"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_32",
    ),
    DoubanCollectionSpec(
        key="douban_movie_horror",
        name="豆瓣高分恐怖电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=120,
        description="豆瓣官方「高分经典恐怖片榜」，影史口碑最佳惊悚恐怖代表作",
        sample_titles=("电锯惊魂", "惊魂记", "孤儿怨", "闪灵"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_34",
    ),
    DoubanCollectionSpec(
        key="douban_movie_thriller",
        name="豆瓣高分惊悚电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=130,
        description="豆瓣官方「高分经典惊悚片榜」，心理压迫与全程紧张佳片",
        sample_titles=("搏击俱乐部", "七宗罪", "沉默的羔羊"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_33",
    ),
    DoubanCollectionSpec(
        key="douban_movie_crime",
        name="豆瓣高分犯罪电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=140,
        description="豆瓣官方「高分经典犯罪片榜」，警匪、黑帮与高智商罪案经典",
        sample_titles=("肖申克的救赎", "这个杀手不太冷", "教父"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_46",
    ),
    DoubanCollectionSpec(
        key="douban_movie_action",
        name="豆瓣高分动作电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=150,
        description="豆瓣官方「高分经典动作片榜」，硬核打斗与大银幕爽片集结",
        sample_titles=("黑暗骑士崛起", "谍影重重3", "复仇者联盟4"),
        source_label="官方精选 · 20 部",
        collection_id="movie_action",
    ),
    DoubanCollectionSpec(
        key="douban_movie_comedy",
        name="豆瓣高分喜剧电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=160,
        description="豆瓣官方「高分经典喜剧片榜」，轻松解压又经得起回味的高分喜剧",
        sample_titles=("三傻大闹宝莱坞", "大话西游", "两杆大烟枪"),
        source_label="官方精选 · 20 部",
        collection_id="movie_comedy",
    ),
    DoubanCollectionSpec(
        key="douban_movie_love",
        name="豆瓣高分爱情电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=170,
        description="豆瓣官方「高分经典爱情片榜」，浪漫动人的影史爱情经典",
        sample_titles=("泰坦尼克号", "大话西游之大圣娶亲", "乱世佳人"),
        source_label="官方精选 · 20 部",
        collection_id="movie_love",
    ),
    DoubanCollectionSpec(
        key="douban_movie_animation",
        name="豆瓣高分动画电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=180,
        description="豆瓣官方「高分经典动画片榜」，宫崎骏、皮克斯与全球顶级动画长片",
        sample_titles=("千与千寻", "机器人总动员", "疯狂动物城"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_31",
    ),
    DoubanCollectionSpec(
        key="douban_movie_fantasy",
        name="豆瓣高分奇幻电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=190,
        description="豆瓣官方「高分经典奇幻片榜」，魔法史诗与奇观异想世界",
        sample_titles=("少年派的奇幻漂流", "指环王3", "哈利·波特与魔法石"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_48",
    ),
    DoubanCollectionSpec(
        key="douban_movie_war",
        name="豆瓣高分战争电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=200,
        description="豆瓣官方「高分经典战争片榜」，震撼人心的战争史诗与反战杰作",
        sample_titles=("美丽人生", "辛德勒的名单", "拯救大兵瑞恩"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_45",
    ),
    DoubanCollectionSpec(
        key="douban_movie_disaster",
        name="豆瓣高分灾难电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=210,
        description="豆瓣官方「高分经典灾难片榜」，末日求生与震撼视听巨制",
        sample_titles=("泰坦尼克号", "釜山行", "后天"),
        source_label="官方精选 · 20 部",
        collection_id="natural_disasters",
    ),
    DoubanCollectionSpec(
        key="douban_movie_wuxia",
        name="豆瓣高分武侠电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=220,
        description="豆瓣官方「高分经典武侠片榜」，华语江湖侠义与经典港式武侠",
        sample_titles=("倩女幽魂", "东成西就", "东邪西毒"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_50",
    ),
    DoubanCollectionSpec(
        key="douban_movie_documentary",
        name="豆瓣高分纪录电影",
        group="movie_genre",
        group_label="电影题材高分榜",
        media_type="movie",
        source_kind="subject_collection",
        limit=20,
        sort_weight=230,
        description="豆瓣官方「评分最高纪录片」，人文、自然与真实影像佳作",
        sample_titles=("人生果实", "三十二", "海豚湾"),
        source_label="官方精选 · 20 部",
        collection_id="film_genre_35",
    ),
    # 三、剧集经典与地区高分榜（8+ 综合高分，按整剧去重）
    DoubanCollectionSpec(
        key="douban_tv_classic",
        name="豆瓣高分经典剧集",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=50,
        sort_weight=300,
        description="豆瓣 8 分以上综合口碑神剧总榜，填补剧集经典排行榜空白",
        sample_titles=("隐秘的角落", "漫长的季节", "请回答1988", "琅琊榜"),
        source_label="高分去重 · 50 部",
        selected_categories={"类型": "电视剧"},
        tags="电视剧",
    ),
    DoubanCollectionSpec(
        key="douban_tv_suspense",
        name="豆瓣高分悬疑剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=310,
        description="豆瓣 8 分以上高口碑悬疑推理剧，按整部剧集去重合并多季",
        sample_titles=("隐秘的角落", "沉默的真相", "非自然死亡", "神探夏洛克"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "形式": "悬疑"},
        tags="电视剧,悬疑",
    ),
    DoubanCollectionSpec(
        key="douban_tv_scifi",
        name="豆瓣高分科幻剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=320,
        description="豆瓣 8 分以上科幻与未来世界神剧，按整部剧集去重",
        sample_titles=("怪奇物语", "黑镜", "三体", "西部世界"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "形式": "科幻"},
        tags="电视剧,科幻",
    ),
    DoubanCollectionSpec(
        key="douban_tv_crime",
        name="豆瓣高分犯罪剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=330,
        description="豆瓣 8 分以上高能罪案、扫黑与暗黑犯罪剧集精选",
        sample_titles=("绝命毒师", "风骚律师", "狂飙", "致命女人"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "形式": "犯罪"},
        tags="电视剧,犯罪",
    ),
    DoubanCollectionSpec(
        key="douban_tv_domestic",
        name="豆瓣高分国产剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=340,
        description="豆瓣 8 分以上经典国产口碑大剧精选",
        sample_titles=("漫长的季节", "甄嬛传", "琅琊榜", "武林外传"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "地区": "中国大陆"},
        tags="电视剧,中国大陆",
    ),
    DoubanCollectionSpec(
        key="douban_tv_american",
        name="豆瓣高分美剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=350,
        description="豆瓣 8 分以上口碑必看经典美剧合集",
        sample_titles=("权力的游戏", "绝命毒师", "致命女人", "老友记"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "地区": "美国"},
        tags="电视剧,美国",
    ),
    DoubanCollectionSpec(
        key="douban_tv_korean",
        name="豆瓣高分韩剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=360,
        description="豆瓣 8 分以上人气与口碑兼备的高分韩剧",
        sample_titles=("请回答1988", "黑暗荣耀", "信号", "机智医生生活"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "地区": "韩国"},
        tags="电视剧,韩国",
    ),
    DoubanCollectionSpec(
        key="douban_tv_japanese",
        name="豆瓣高分日剧",
        group="tv_high_score",
        group_label="剧集经典与地区高分榜",
        media_type="tv",
        source_kind="recommend_tv",
        limit=30,
        sort_weight=370,
        description="豆瓣 8 分以上经典日剧口碑神作精选",
        sample_titles=("非自然死亡", "重启人生", "胜者即是正义", "半泽直树"),
        source_label="高分去重 · 30 部",
        selected_categories={"类型": "电视剧", "地区": "日本"},
        tags="电视剧,日本",
    ),
)

DOUBAN_COLLECTION_MAP: dict[str, DoubanCollectionSpec] = {
    spec.key: spec for spec in DOUBAN_COLLECTION_CATALOG
}

RECOMMENDED_COLLECTION_KEYS: tuple[str, ...] = (
    "douban_top250",
    "douban_movie_weekly",
    "douban_movie_horror",
    "douban_movie_suspense",
    "douban_movie_scifi",
    "douban_tv_classic",
)


def parse_enabled_collections(raw: Any) -> list[str]:
    """Parse and validate enabled Douban collection keys preserving catalog order."""
    candidates: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        candidates = [str(item).strip() for item in raw]
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                candidates = [str(item).strip() for item in parsed]
            elif isinstance(parsed, str):
                candidates = [part.strip() for part in parsed.split(",")]
        except ValueError:
            candidates = [part.strip() for part in text.split(",")]
    valid_set = {key for key in candidates if key in DOUBAN_COLLECTION_MAP}
    return [spec.key for spec in DOUBAN_COLLECTION_CATALOG if spec.key in valid_set]


def serialize_enabled_collections(keys: list[str] | set[str] | tuple[str, ...]) -> str:
    ordered = parse_enabled_collections(list(keys))
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def _base_series_title_key(title: str) -> str:
    cleaned = _SEASON_STRIP_RE.sub("", str(title or "").strip()).strip()
    cleaned = _EPILOGUE_STRIP_RE.sub("", cleaned).strip()
    return _key(cleaned or title)


def _chart_order_kind(chart_key: str) -> str:
    if chart_key == "douban_top250":
        return DOUBAN_TOP250_ORDER_KIND
    return f"{COLLECTION_ORDER_KIND_PREFIX}{chart_key}"


async def _set_sync_state(
    *,
    running: bool,
    active_keys: list[str] | None = None,
    last_finished_at: str | None = None,
    last_error: str | None = None,
    last_summary: dict[str, Any] | None = None,
    redis: Any = None,
) -> None:
    _local_sync_state["running"] = running
    if active_keys is not None:
        _local_sync_state["active_keys"] = list(active_keys)
    if last_finished_at is not None:
        _local_sync_state["last_finished_at"] = last_finished_at
    if last_error is not None or not running:
        _local_sync_state["last_error"] = last_error
    if last_summary is not None:
        _local_sync_state["last_summary"] = last_summary
    try:
        if redis is None:
            from internal.common.redis import get_redis_client

            redis = await get_redis_client()
        if redis is not None:
            await redis.set(
                SYNC_STATE_REDIS_KEY,
                json.dumps(_local_sync_state, ensure_ascii=False, separators=(",", ":")),
                ex=600,
            )
    except Exception:  # noqa: BLE001
        pass


async def get_collections_sync_state(*, redis: Any = None) -> dict[str, Any]:
    try:
        if redis is None:
            from internal.common.redis import get_redis_client

            redis = await get_redis_client()
        if redis is not None:
            raw = await redis.get(SYNC_STATE_REDIS_KEY)
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
    except Exception:  # noqa: BLE001
        pass
    return dict(_local_sync_state)


async def _load_playable_media_index(
    session: AsyncSession,
) -> tuple[dict[tuple[MediaType, str], str], dict[str, dict[str, str]], dict[str, list[dict[str, Any]]]]:
    """Build in-memory indexes of active playable MediaItems for fast chart matching."""
    rows = (
        await session.execute(
            select(
                MediaItem.id,
                MediaItem.media_type,
                MediaItem.tmdb_id,
                MediaItem.title,
                MediaItem.original_title,
                MediaItem.year,
            )
            .join(MediaFile, MediaFile.media_item_id == MediaItem.id)
            .join(MediaSource, MediaSource.media_file_id == MediaFile.id)
            .where(
                MediaItem.status == ItemStatus.active,
                MediaFile.status.in_([ItemStatus.active, ItemStatus.unmatched]),
                MediaSource.status == SourceStatus.available,
                MediaSource.share_file_id.is_not(None),
            )
            .distinct()
        )
    ).all()

    exact_by_tmdb: dict[tuple[MediaType, str], str] = {}
    # Group fallback allows movie/tv charts to match anime or documentary items sharing the same TMDB ID.
    fallback_by_group: dict[str, dict[str, tuple[int, str]]] = {"movie": {}, "tv": {}}
    by_title_key: dict[str, list[dict[str, Any]]] = {}

    movie_priority = {MediaType.movie: 0, MediaType.anime: 1, MediaType.documentary: 2}
    tv_priority = {MediaType.tv: 0, MediaType.anime: 1, MediaType.documentary: 2}

    for item_id, mtype, tmdb_id, title, original_title, year in rows:
        item_id_s = str(item_id)
        tmdb_s = str(tmdb_id or "").strip()
        if tmdb_s:
            exact_by_tmdb[(mtype, tmdb_s)] = item_id_s
            if mtype in movie_priority:
                prio = movie_priority[mtype]
                prev = fallback_by_group["movie"].get(tmdb_s)
                if prev is None or prio < prev[0]:
                    fallback_by_group["movie"][tmdb_s] = (prio, item_id_s)
            if mtype in tv_priority:
                prio = tv_priority[mtype]
                prev = fallback_by_group["tv"].get(tmdb_s)
                if prev is None or prio < prev[0]:
                    fallback_by_group["tv"][tmdb_s] = (prio, item_id_s)

        info = {
            "id": item_id_s,
            "media_type": mtype,
            "tmdb_id": tmdb_s or None,
            "year": year,
        }
        kind_hint = "tv" if mtype in {MediaType.tv, MediaType.anime} else "movie"
        keys = _title_keys(str(title or ""), media_type=kind_hint)
        if original_title:
            keys |= _title_keys(str(original_title), media_type=kind_hint)
        for tk in keys:
            by_title_key.setdefault(tk, []).append(info)

    grouped_fallback = {
        group: {tid: val[1] for tid, val in mapping.items()}
        for group, mapping in fallback_by_group.items()
    }
    return exact_by_tmdb, grouped_fallback, by_title_key


def _match_playable_item(
    *,
    media_kind: Literal["movie", "tv"],
    tmdb_id: str | None,
    title: str,
    year: int | None,
    exact_by_tmdb: dict[tuple[MediaType, str], str],
    grouped_fallback: dict[str, dict[str, str]],
    by_title_key: dict[str, list[dict[str, Any]]],
) -> tuple[str | None, str | None]:
    """Return (media_item_id, resolved_tmdb_id) from local playable library."""
    if tmdb_id:
        primary_type = MediaType.movie if media_kind == "movie" else MediaType.tv
        matched = exact_by_tmdb.get((primary_type, tmdb_id)) or grouped_fallback.get(
            media_kind, {}
        ).get(tmdb_id)
        if matched:
            return matched, tmdb_id

    allowed_types = (
        {MediaType.movie, MediaType.anime, MediaType.documentary}
        if media_kind == "movie"
        else {MediaType.tv, MediaType.anime, MediaType.documentary}
    )
    keys = _title_keys(title, media_type=media_kind)
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for tk in keys:
        for cand in by_title_key.get(tk, []):
            if cand["id"] in seen_ids or cand["media_type"] not in allowed_types:
                continue
            cand_year = cand.get("year")
            if year and cand_year:
                if media_kind == "tv":
                    if cand_year > year + 1 or cand_year < 1980:
                        continue
                elif abs(int(cand_year) - int(year)) > 1:
                    continue
            seen_ids.add(cand["id"])
            candidates.append(cand)
    if len(candidates) == 1:
        return candidates[0]["id"], tmdb_id or candidates[0].get("tmdb_id")
    if candidates:
        primary_type = MediaType.movie if media_kind == "movie" else MediaType.tv
        for cand in candidates:
            if cand["media_type"] == primary_type:
                return cand["id"], tmdb_id or cand.get("tmdb_id")
        return candidates[0]["id"], tmdb_id or candidates[0].get("tmdb_id")
    return None, tmdb_id


async def _load_known_douban_tmdb_cache(
    session: AsyncSession,
) -> dict[str, tuple[str, MediaType]]:
    """Reuse previously resolved douban_id -> (tmdb_id, media_type) mappings across charts."""
    cache: dict[str, tuple[str, MediaType]] = {}
    chart_rows = (
        await session.execute(
            select(
                DoubanChartEntry.douban_id,
                DoubanChartEntry.tmdb_id,
                DoubanChartEntry.media_type,
            ).where(DoubanChartEntry.tmdb_id.is_not(None))
        )
    ).all()
    for douban_id, tmdb_id, media_type in chart_rows:
        if douban_id and tmdb_id and media_type is not None:
            cache[str(douban_id)] = (str(tmdb_id), media_type)

    wish_rows = (
        await session.execute(
            select(
                DoubanWishItem.douban_id,
                DoubanWishItem.tmdb_id,
                DoubanWishItem.media_type,
            ).where(
                DoubanWishItem.tmdb_id.is_not(None),
                DoubanWishItem.media_type.is_not(None),
            )
        )
    ).all()
    for douban_id, tmdb_id, media_type in wish_rows:
        if douban_id and tmdb_id and media_type is not None:
            cache.setdefault(str(douban_id), (str(tmdb_id), media_type))
    return cache


async def _fetch_chart_rows(
    douban: DoubanClient,
    spec: DoubanCollectionSpec,
) -> list[dict[str, Any]]:
    if spec.source_kind == "subject_collection":
        return await douban.subject_collection(
            spec.collection_id,
            media_type=spec.media_type,
            limit=spec.limit,
        )
    if spec.source_kind == "recommend_tv":
        # Over-fetch so multi-season TV entries deduplicated into one series still fill spec.limit.
        fetch_limit = min(200, max(spec.limit * 2 + 10, spec.limit + 30))
        return await douban.recommend_high_score(
            "tv",
            selected_categories=dict(spec.selected_categories),
            tags=spec.tags,
            limit=fetch_limit,
            min_score=spec.min_score,
            sort="T",
        )
    return []


async def _fallback_tmdb_same_year_match(
    tmdb_client: TMDBClient,
    *,
    media_kind: Literal["movie", "tv"],
    title: str,
    year: int | None,
) -> str | None:
    """Strict same-year fallback when Douban & TMDB Chinese translations differ slightly
    (e.g. '机智牢房生活' vs '机智的监狱生活')."""
    if not year or not title or not tmdb_client.configured:
        return None
    try:
        rows = await tmdb_client.search(media_kind, title, int(year))
    except httpx.HTTPError:
        return None
    src_chars = set(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", title.lower()))
    if len(src_chars) < 2:
        return None
    for cand in (rows or [])[:3]:
        rel = str(cand.get("release_date") or cand.get("first_air_date") or "")
        cand_year = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
        if cand_year != int(year):
            continue
        cand_title = str(cand.get("title") or cand.get("name") or "")
        cand_chars = set(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", cand_title.lower()))
        if not cand_chars:
            continue
        overlap = len(src_chars & cand_chars)
        ratio = overlap / max(1, min(len(src_chars), len(cand_chars)))
        if overlap >= 2 and ratio >= 0.4:
            return str(cand["id"])
    return None


async def _ensure_chart_targets_queued(
    session: AsyncSession,
    settings: Settings,
    chart_keys: list[str],
    *,
    tmdb: TMDBClient | None = None,
) -> dict[str, int]:
    """Ensure every missing entry in enabled curated charts is present in CatalogTarget
    with a chart collection rank so auto-supplement prioritizes it ahead of legacy bulk repairs."""
    if not settings.douban_collections_auto_supplement or not chart_keys:
        return {"created": 0, "tagged": 0, "tmdb_resolved": 0}

    non_top_keys = [k for k in chart_keys if k != "douban_top250" and k in DOUBAN_COLLECTION_MAP]
    if not non_top_keys:
        return {"created": 0, "tagged": 0, "tmdb_resolved": 0}

    missing_entries = list(
        (
            await session.execute(
                select(DoubanChartEntry)
                .where(
                    DoubanChartEntry.chart_key.in_(non_top_keys),
                    DoubanChartEntry.media_item_id.is_(None),
                )
                .order_by(DoubanChartEntry.chart_key.asc(), DoubanChartEntry.rank.asc())
            )
        ).scalars().all()
    )
    if not missing_entries:
        return {"created": 0, "tagged": 0, "tmdb_resolved": 0}

    tmdb_resolved = 0
    # Reuse already-resolved tmdb_id for the same douban_id across charts before hitting TMDB.
    missing_douban_ids = sorted(
        {str(e.douban_id).strip() for e in missing_entries if not e.tmdb_id and e.douban_id}
    )
    if missing_douban_ids:
        known_rows = (
            await session.execute(
                select(DoubanChartEntry.douban_id, DoubanChartEntry.tmdb_id).where(
                    DoubanChartEntry.douban_id.in_(missing_douban_ids),
                    DoubanChartEntry.tmdb_id.is_not(None),
                    DoubanChartEntry.tmdb_id != "",
                )
            )
        ).all()
        known_by_douban = {str(did): str(tid) for did, tid in known_rows if did and tid}
        for entry in missing_entries:
            if not entry.tmdb_id and entry.douban_id in known_by_douban:
                entry.tmdb_id = known_by_douban[entry.douban_id]
                tmdb_resolved += 1

    unresolved = [e for e in missing_entries if not e.tmdb_id]
    if unresolved:
        use_neg_cache = tmdb is None
        tmdb_client = tmdb or TMDBClient(settings)
        if tmdb_client.configured:
            now_mono = time.monotonic()
            if use_neg_cache:
                for cached_key in list(_FALLBACK_TMDB_MISS_CACHE):
                    if _FALLBACK_TMDB_MISS_CACHE[cached_key] <= now_mono:
                        _FALLBACK_TMDB_MISS_CACHE.pop(cached_key, None)

            unique_queries: dict[tuple[Literal["movie", "tv"], str, int | None], list[DoubanChartEntry]] = {}
            for entry in unresolved:
                spec = DOUBAN_COLLECTION_MAP.get(entry.chart_key)
                media_kind: Literal["movie", "tv"] = (
                    spec.media_type
                    if spec
                    else ("tv" if entry.media_type == MediaType.tv else "movie")
                )
                qkey = (media_kind, str(entry.title or "").strip(), entry.year)
                if use_neg_cache and _FALLBACK_TMDB_MISS_CACHE.get(qkey, 0.0) > now_mono:
                    continue
                unique_queries.setdefault(qkey, []).append(entry)

            if unique_queries:
                sem = asyncio.Semaphore(6)

                async def _lookup_one(
                    qkey: tuple[Literal["movie", "tv"], str, int | None],
                ) -> tuple[tuple[Literal["movie", "tv"], str, int | None], str | None]:
                    mk, title_text, yr = qkey
                    async with sem:
                        tid = await _fallback_tmdb_same_year_match(
                            tmdb_client,
                            media_kind=mk,
                            title=title_text,
                            year=yr,
                        )
                        return qkey, tid

                outcomes = await asyncio.gather(
                    *(_lookup_one(qkey) for qkey in unique_queries)
                )
                for qkey, resolved_tid in outcomes:
                    if resolved_tid:
                        for entry in unique_queries[qkey]:
                            entry.tmdb_id = resolved_tid
                            tmdb_resolved += 1
                    elif use_neg_cache:
                        if len(_FALLBACK_TMDB_MISS_CACHE) >= _FALLBACK_TMDB_MISS_MAX:
                            oldest = next(iter(_FALLBACK_TMDB_MISS_CACHE))
                            _FALLBACK_TMDB_MISS_CACHE.pop(oldest, None)
                        _FALLBACK_TMDB_MISS_CACHE[qkey] = now_mono + _FALLBACK_TMDB_MISS_TTL_SECONDS

    all_targets = list((await session.execute(select(CatalogTarget))).scalars().all())
    by_key: dict[tuple[MediaType, str], CatalogTarget] = {
        (t.media_type, str(t.tmdb_id)): t for t in all_targets if t.tmdb_id
    }
    by_id: dict[str, CatalogTarget] = {str(t.id): t for t in all_targets}

    created = 0
    tagged = 0
    for entry in missing_entries:
        if not entry.tmdb_id:
            continue
        tid_str = str(entry.tmdb_id)
        tkey = (entry.media_type, tid_str)
        target_id = _target_id(entry.media_type, tid_str)
        rank_key = f"douban_chart:{entry.chart_key}"
        target = by_key.get(tkey) or by_id.get(target_id)
        if target is None:
            target = CatalogTarget(
                id=target_id,
                source=rank_key,
                source_rank=entry.rank,
                media_type=entry.media_type,
                title=entry.title,
                year=entry.year,
                tmdb_id=tid_str,
                status=CatalogTargetStatus.pending,
            )
            _set_collection_rank(target, rank_key, entry.rank)
            session.add(target)
            by_key[tkey] = target
            by_id[target_id] = target
            created += 1
        else:
            prev_ranks = target.collection_ranks
            _set_collection_rank(target, rank_key, entry.rank)
            if target.status == CatalogTargetStatus.matched:
                target.status = CatalogTargetStatus.pending
            if target.collection_ranks != prev_ranks:
                tagged += 1

    if created or tagged or tmdb_resolved:
        await session.flush()
    return {"created": created, "tagged": tagged, "tmdb_resolved": tmdb_resolved}


async def sync_douban_collection_data(
    session: AsyncSession,
    settings: Settings,
    *,
    chart_keys: list[str] | None = None,
    douban: DoubanClient | None = None,
    tmdb: TMDBClient | None = None,
) -> dict[str, Any]:
    """Fetch selected curated Douban charts, resolve TMDB IDs with cache, and update DB entries."""
    enabled = parse_enabled_collections(settings.douban_enabled_collections)
    target_keys = (
        [key for key in chart_keys if key in DOUBAN_COLLECTION_MAP and key != "douban_top250"]
        if chart_keys is not None
        else [key for key in enabled if key != "douban_top250"]
    )
    if not target_keys:
        return {"ok": True, "synced_charts": 0, "results": {}}

    douban_client = douban or DoubanClient(settings)
    tmdb_client = tmdb or TMDBClient(settings)
    tmdb_ready = bool(tmdb_client.configured)

    exact_by_tmdb, grouped_fallback, by_title_key = await _load_playable_media_index(session)
    known_cache = await _load_known_douban_tmdb_cache(session)
    existing_targets_by_key: dict[tuple[MediaType, str], CatalogTarget] = {}
    if settings.douban_collections_auto_supplement:
        existing_targets_by_key = {
            (target.media_type, target.tmdb_id): target
            for target in (await session.execute(select(CatalogTarget))).scalars().all()
        }

    semaphore = asyncio.Semaphore(6)
    results: dict[str, Any] = {}
    now = datetime.now(timezone.utc)

    async def _resolve_row(row: dict[str, Any], media_kind: Literal["movie", "tv"]) -> tuple[str | None, MediaType]:
        douban_id = str(row.get("douban_id") or "").strip()
        default_type = MediaType.movie if media_kind == "movie" else MediaType.tv
        if douban_id in known_cache:
            cached_tmdb, cached_type = known_cache[douban_id]
            return cached_tmdb, cached_type

        # Fast path: check unambiguous local library title+year match that already carries tmdb_id.
        local_item_id, local_tmdb = _match_playable_item(
            media_kind=media_kind,
            tmdb_id=None,
            title=str(row.get("title") or ""),
            year=row.get("year"),
            exact_by_tmdb=exact_by_tmdb,
            grouped_fallback=grouped_fallback,
            by_title_key=by_title_key,
        )
        if local_item_id and local_tmdb:
            if douban_id:
                known_cache[douban_id] = (local_tmdb, default_type)
            return local_tmdb, default_type

        if not tmdb_ready:
            return local_tmdb, default_type

        async with semaphore:
            lookup_row = {**row, "media_type": media_kind}
            try:
                matched = await _resolve_douban_row(
                    tmdb_client,
                    lookup_row,
                    allow_earlier_year=(media_kind == "tv"),
                    enforce_availability=False,
                )
            except httpx.HTTPError:
                matched = None
            if not matched and douban_id:
                try:
                    aliases = await douban_client.aliases(douban_id, media_type=media_kind)
                except (httpx.HTTPError, ValueError, KeyError):
                    aliases = []
                for alias in aliases[:4]:
                    try:
                        matched = await _resolve_douban_row(
                            tmdb_client,
                            {**lookup_row, "title": alias},
                            allow_earlier_year=(media_kind == "tv"),
                            enforce_availability=False,
                        )
                    except httpx.HTTPError:
                        matched = None
                    if matched:
                        break
            if not matched and row.get("year"):
                fallback_tid = await _fallback_tmdb_same_year_match(
                    tmdb_client,
                    media_kind=media_kind,
                    title=str(row.get("title") or ""),
                    year=row.get("year"),
                )
                if fallback_tid:
                    matched = {"tmdb_id": fallback_tid}
            if matched and matched.get("tmdb_id"):
                tid = str(matched["tmdb_id"])
                if douban_id:
                    known_cache[douban_id] = (tid, default_type)
                return tid, default_type
        return local_tmdb, default_type

    for idx, chart_key in enumerate(target_keys):
        spec = DOUBAN_COLLECTION_MAP[chart_key]
        try:
            raw_rows = await _fetch_chart_rows(douban_client, spec)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to fetch Douban chart key=%s: %s", chart_key, exc)
            results[chart_key] = {"ok": False, "fetched": 0, "message": str(exc)}
            continue

        if not raw_rows:
            results[chart_key] = {"ok": False, "fetched": 0, "message": "豆瓣返回空榜单，保留原有缓存"}
            continue

        # Deduplicate by non-empty douban_id before concurrent resolution so
        # known_cache never experiences redundant lookups for duplicate rows.
        dedup_raw_rows: list[dict[str, Any]] = []
        pre_seen_douban: set[str] = set()
        for row in raw_rows:
            did = str(row.get("douban_id") or "").strip()
            if not did or did in pre_seen_douban:
                continue
            pre_seen_douban.add(did)
            dedup_raw_rows.append(row)
        raw_rows = dedup_raw_rows

        resolved_pairs = await asyncio.gather(
            *(_resolve_row(row, spec.media_type) for row in raw_rows)
        )

        # Deduplicate multi-season TV recommendations into whole series while keeping official ranks for collections.
        final_rows: list[dict[str, Any]] = []
        seen_douban: set[str] = set()
        seen_series_identity: set[str] = set()
        for row, (tmdb_id, resolved_type) in zip(raw_rows, resolved_pairs):
            douban_id = str(row.get("douban_id") or "").strip()
            title = str(row.get("title") or "").strip()
            if not douban_id or not title or douban_id in seen_douban:
                continue
            if spec.source_kind == "recommend_tv":
                dedup_token = (
                    f"tmdb:{tmdb_id}"
                    if tmdb_id
                    else f"title:{_base_series_title_key(title)}"
                )
                if dedup_token in seen_series_identity:
                    continue
                seen_series_identity.add(dedup_token)
            seen_douban.add(douban_id)
            rank_val = (
                len(final_rows) + 1
                if spec.source_kind == "recommend_tv"
                else int(row.get("rank") or (len(final_rows) + 1))
            )
            media_item_id, final_tmdb = _match_playable_item(
                media_kind=spec.media_type,
                tmdb_id=tmdb_id,
                title=title,
                year=row.get("year"),
                exact_by_tmdb=exact_by_tmdb,
                grouped_fallback=grouped_fallback,
                by_title_key=by_title_key,
            )
            final_rows.append(
                {
                    "rank": rank_val,
                    "douban_id": douban_id,
                    "title": title,
                    "year": row.get("year"),
                    "rating": float(row.get("rating") or 0) or None,
                    "media_type": MediaType.movie if spec.media_type == "movie" else MediaType.tv,
                    "tmdb_id": final_tmdb,
                    "media_item_id": media_item_id,
                    "poster_url": row.get("poster"),
                }
            )
            if len(final_rows) >= spec.limit:
                break

        await session.execute(
            delete(DoubanChartEntry).where(DoubanChartEntry.chart_key == chart_key)
        )
        in_library = 0
        auto_queued = 0
        for item in final_rows:
            if item["media_item_id"]:
                in_library += 1
            session.add(
                DoubanChartEntry(
                    chart_key=chart_key,
                    rank=item["rank"],
                    douban_id=item["douban_id"],
                    title=item["title"],
                    year=item["year"],
                    rating=item["rating"],
                    media_type=item["media_type"],
                    tmdb_id=item["tmdb_id"],
                    media_item_id=item["media_item_id"],
                    poster_url=item["poster_url"],
                    updated_at=now,
                )
            )
            if (
                settings.douban_collections_auto_supplement
                and not item["media_item_id"]
                and item["tmdb_id"]
            ):
                tkey = (item["media_type"], str(item["tmdb_id"]))
                rank_key = f"douban_chart:{chart_key}"
                existing = existing_targets_by_key.get(tkey)
                if existing is None:
                    new_target = CatalogTarget(
                        id=_target_id(item["media_type"], str(item["tmdb_id"])),
                        source=rank_key,
                        source_rank=item["rank"],
                        media_type=item["media_type"],
                        title=item["title"],
                        year=item["year"],
                        tmdb_id=str(item["tmdb_id"]),
                        status=CatalogTargetStatus.pending,
                    )
                    _set_collection_rank(new_target, rank_key, item["rank"])
                    session.add(new_target)
                    existing_targets_by_key[tkey] = new_target
                    auto_queued += 1
                else:
                    _set_collection_rank(existing, rank_key, item["rank"])
                    if existing.status == CatalogTargetStatus.matched:
                        existing.status = CatalogTargetStatus.pending

        await session.flush()
        results[chart_key] = {
            "ok": True,
            "fetched": len(final_rows),
            "in_library": in_library,
            "auto_queued": auto_queued,
        }
        if idx + 1 < len(target_keys) and douban_client.page_delay_seconds > 0:
            await asyncio.sleep(douban_client.page_delay_seconds)

    return {
        "ok": True,
        "synced_charts": sum(1 for r in results.values() if r.get("ok")),
        "results": results,
    }


async def _refresh_entry_library_links(
    session: AsyncSession,
    chart_keys: list[str],
) -> None:
    """Re-link cached DoubanChartEntry rows against newly ingested playable MediaItems."""
    if not chart_keys:
        return
    entries = list(
        (
            await session.execute(
                select(DoubanChartEntry).where(DoubanChartEntry.chart_key.in_(chart_keys))
            )
        ).scalars().all()
    )
    if not entries:
        return
    exact_by_tmdb, grouped_fallback, by_title_key = await _load_playable_media_index(session)
    for entry in entries:
        spec = DOUBAN_COLLECTION_MAP.get(entry.chart_key)
        media_kind: Literal["movie", "tv"] = (
            spec.media_type
            if spec
            else ("tv" if entry.media_type == MediaType.tv else "movie")
        )
        matched_id, resolved_tmdb = _match_playable_item(
            media_kind=media_kind,
            tmdb_id=entry.tmdb_id,
            title=entry.title,
            year=entry.year,
            exact_by_tmdb=exact_by_tmdb,
            grouped_fallback=grouped_fallback,
            by_title_key=by_title_key,
        )
        if entry.media_item_id != matched_id:
            entry.media_item_id = matched_id
        if resolved_tmdb and not entry.tmdb_id:
            entry.tmdb_id = resolved_tmdb
    await session.flush()


async def publish_boxsets_root_order(
    settings: Settings,
    *,
    emby: EmbyClient,
    redis: Any = None,
) -> bool:
    """Publish deterministic display order for the top-level Emby Collections ('boxsets') view."""
    if not emby.enabled:
        return False
    view_id = await emby.get_collections_view_id()
    if not view_id:
        return False
    collections = await emby.list_collections(
        preferred_user_id=settings.douban_wish_emby_user_id
    )
    if not collections:
        return False

    from internal.emby.client import WISH_OWNER_TAG_PREFIX
    from internal.emby.collection_order import load_all_wish_owners

    wish_name = str(settings.douban_wish_collection_name or "").strip() or "豆瓣想看"
    wish_prefix = f"{wish_name} · "
    weight_by_name: dict[str, int] = {wish_name: 1}
    for offset, spec in enumerate(
        sorted(DOUBAN_COLLECTION_CATALOG, key=lambda item: item.sort_weight),
        start=2,
    ):
        weight_by_name.setdefault(spec.name, offset)

    ranks: dict[str, int] = {}
    for col in collections:
        col_id = str(col.get("id") or "").strip()
        col_name = str(col.get("name") or "").strip()
        if not col_id:
            continue
        tags_ci = [str(t or "").strip().lower() for t in (col.get("tags") or [])]
        is_personal_wish = (
            any(tag.startswith(WISH_OWNER_TAG_PREFIX) for tag in tags_ci)
            or col_name == wish_name
            or col_name.startswith(wish_prefix)
        )
        if is_personal_wish:
            ranks[col_id] = 1
        elif col_name in weight_by_name:
            ranks[col_id] = weight_by_name[col_name]

    # Include known empty personal Wish BoxSets (Emby 4.9.x omits ChildCount == 0 BoxSets from list_collections).
    try:
        known_owners = await load_all_wish_owners(redis=redis)
        for owner_cid in known_owners:
            if owner_cid:
                ranks[owner_cid] = 1
    except Exception:  # noqa: BLE001
        pass

    if not ranks:
        return False

    rule = OrderedCollectionRule(
        collection_id=view_id,
        collection_name="合集",
        kind=BOXSETS_ROOT_ORDER_KIND,
        title_prefix_template="",
        ranks=ranks,
        tmdb_ranks={},
        updated_at=int(time.time()),
    )
    try:
        return await publish_collection_order(rule, redis=redis)
    except Exception:  # noqa: BLE001
        logger.warning("Failed to publish Emby boxsets root order", exc_info=True)
        return False


async def _download_douban_poster_bytes(
    url: str | None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bytes | None:
    """Best-effort download of a Douban poster image for unowned top-ranked entries."""
    target = str(url or "").strip()
    if not target or not target.startswith(("http://", "https://")):
        return None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
        ),
        "Referer": "https://m.douban.com/",
    }
    try:
        async with httpx.AsyncClient(
            timeout=12.0,
            follow_redirects=True,
            transport=transport,
        ) as client:
            resp = await client.get(target, headers=headers)
            if resp.status_code == 200 and resp.content:
                return resp.content
    except Exception:  # noqa: BLE001
        logger.debug("Douban fallback poster download skipped url=%s", target)
    return None


async def _load_top250_head_meta(
    settings: Settings,
    *,
    douban: DoubanClient | None = None,
    redis: Any = None,
) -> list[dict[str, Any]]:
    """Return cached Douban Top250 top-10 official metadata (real Douban ratings & poster URLs)."""
    client_redis = redis
    try:
        if client_redis is None:
            from internal.common.redis import get_redis_client

            client_redis = await get_redis_client()
        raw = await client_redis.get(TOP250_HEAD_META_REDIS_KEY)
        if raw:
            parsed = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
            if isinstance(parsed, list) and parsed:
                return parsed
    except Exception:  # noqa: BLE001
        pass

    douban_client = douban or DoubanClient(settings)
    try:
        rows = await douban_client.top250(limit=10)
    except Exception:  # noqa: BLE001
        logger.debug("Douban Top250 head metadata fetch skipped", exc_info=True)
        return []

    cleaned = [
        {
            "rank": int(row.get("rank") or idx),
            "title": str(row.get("title") or "").strip(),
            "rating": float(row.get("rating") or 0.0),
            "year": row.get("year"),
            "poster": str(row.get("poster") or "").strip(),
            "douban_id": str(row.get("douban_id") or "").strip(),
        }
        for idx, row in enumerate(rows[:10], 1)
        if str(row.get("title") or "").strip()
    ]
    if cleaned and client_redis is not None:
        try:
            await client_redis.set(
                TOP250_HEAD_META_REDIS_KEY,
                json.dumps(cleaned, ensure_ascii=False),
                ex=86400,
            )
        except Exception:  # noqa: BLE001
            pass
    return cleaned


async def _collect_top_poster_specs(
    session: AsyncSession,
    settings: Settings,
    *,
    chart_key: str,
    spec: DoubanCollectionSpec,
    primary_index: dict[str, dict] | None,
    douban: DoubanClient | None = None,
    redis: Any = None,
    limit: int = 4,
) -> list[dict[str, Any]]:
    """Collect official top-ranked chart entries for poster rendering (without downloading images yet)."""
    by_sw = (primary_index or {}).get("by_streamweave") or {}
    by_tmdb = (primary_index or {}).get("by_tmdb") or {}

    if chart_key == "douban_top250":
        rows = (
            await session.execute(
                select(CatalogTarget, MediaItem)
                .outerjoin(MediaItem, MediaItem.id == CatalogTarget.matched_media_item_id)
                .where(CatalogTarget.collection_ranks.contains('"douban_top250":'))
            )
        ).all()
        by_rank: dict[int, dict[str, Any]] = {}
        for target, media in rows:
            try:
                rank = int((json.loads(target.collection_ranks or "{}")).get("douban_top250") or 0)
            except (TypeError, ValueError):
                rank = 0
            if rank <= 0 or rank > 10:
                continue
            emby_id = by_sw.get(media.id) if media and media.status == ItemStatus.active else None
            if not emby_id and target.tmdb_id:
                emby_id = by_tmdb.get(("movie", str(target.tmdb_id)))
            by_rank[rank] = {
                "rank": rank,
                "title": (media.title if media else target.title) or target.title,
                "year": (media.year if media else None) or target.year,
                "rating": None,  # populated from official Douban metadata below to avoid TMDB scores
                "emby_id": emby_id,
                "poster_url": None,
                "source_key": emby_id or f"tmdb:{target.tmdb_id or rank}",
            }

        head_meta = await _load_top250_head_meta(settings, douban=douban, redis=redis)
        head_by_rank = {int(item["rank"]): item for item in head_meta if item.get("rank")}
        merged: list[dict[str, Any]] = []
        all_ranks = sorted(set(by_rank.keys()) | set(head_by_rank.keys()))
        for rank in all_ranks[:limit]:
            local = by_rank.get(rank) or {}
            official = head_by_rank.get(rank) or {}
            title = str(official.get("title") or local.get("title") or "").strip()
            if not title:
                continue
            emby_id = local.get("emby_id")
            poster_url = official.get("poster") or local.get("poster_url")
            rating = official.get("rating")
            merged.append(
                {
                    "rank": rank,
                    "title": title,
                    "year": official.get("year") or local.get("year"),
                    "rating": float(rating) if rating else None,
                    "emby_id": emby_id,
                    "poster_url": poster_url,
                    "source_key": emby_id or str(poster_url or title),
                }
            )
        return merged

    entries = list(
        (
            await session.execute(
                select(DoubanChartEntry)
                .where(DoubanChartEntry.chart_key == chart_key)
                .order_by(DoubanChartEntry.rank.asc(), DoubanChartEntry.id.asc())
                .limit(limit)
            )
        ).scalars().all()
    )
    emby_kind = "tv" if spec.media_type == "tv" else "movie"
    result: list[dict[str, Any]] = []
    for entry in entries:
        emby_id = by_sw.get(entry.media_item_id) if entry.media_item_id else None
        if not emby_id and entry.tmdb_id:
            emby_id = by_tmdb.get((emby_kind, str(entry.tmdb_id)))
        result.append(
            {
                "rank": int(entry.rank),
                "title": str(entry.title or "").strip(),
                "year": entry.year,
                "rating": float(entry.rating) if entry.rating else None,
                "emby_id": emby_id,
                "poster_url": entry.poster_url,
                "source_key": emby_id or str(entry.poster_url or entry.douban_id or entry.title),
            }
        )
    return result


async def sync_collection_poster(
    session: AsyncSession,
    settings: Settings,
    *,
    chart_key: str,
    spec: DoubanCollectionSpec,
    collection_id: str,
    emby: EmbyClient,
    primary_index: dict[str, dict] | None = None,
    douban: DoubanClient | None = None,
    redis: Any = None,
    changed: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Keep a curated Douban collection's Emby Primary poster synced to the configured style."""
    style = normalize_poster_style(settings.douban_collections_poster_style)
    prev_fp = await get_poster_fingerprint(collection_id, redis=redis)

    if style == "emby_native":
        switched_from_custom = bool(prev_fp and prev_fp != "emby_native")
        if switched_from_custom or force:
            await emby.delete_item_primary_image(collection_id)
            refresh_res = await emby.refresh_native_collection_poster(
                collection_id=collection_id,
                force_refresh=True,
            )
            await set_poster_fingerprint(collection_id, "emby_native", redis=redis)
            return {
                "ok": bool(refresh_res.get("ok", True)),
                "updated": True,
                "style": style,
            }
        refresh_res = await emby.refresh_native_collection_poster(
            collection_id=collection_id,
            force_refresh=changed,
        )
        if prev_fp != "emby_native":
            await set_poster_fingerprint(collection_id, "emby_native", redis=redis)
        return {
            "ok": bool(refresh_res.get("ok", True)),
            "updated": bool(refresh_res.get("refreshed")),
            "style": style,
        }

    top_specs = await _collect_top_poster_specs(
        session,
        settings,
        chart_key=chart_key,
        spec=spec,
        primary_index=primary_index,
        douban=douban,
        redis=redis,
        limit=4,
    )
    stub_entries = [
        PosterEntry(
            rank=int(row["rank"]),
            title=str(row["title"]),
            rating=row.get("rating"),
            year=row.get("year"),
            image_bytes=None,
            source_key=str(row.get("source_key") or ""),
        )
        for row in top_specs
    ]
    fp = compute_poster_fingerprint(
        chart_key=chart_key,
        style=style,
        entries=stub_entries,
    )
    if not force and prev_fp == fp and await emby.has_primary_image(collection_id):
        return {"ok": True, "updated": False, "skipped": True, "style": style}

    # Fetch image bytes only when rendering is actually needed.
    # For douban_minimal (full-bleed magazine cover), only the first valid lead poster image is needed.
    douban_transport = douban.transport if douban is not None else None
    hydrated: list[PosterEntry] = []
    lead_fetched = False
    for row in top_specs[:3]:
        img_bytes: bytes | None = None
        need_image = (not lead_fetched) if style == "douban_minimal" else True
        if need_image:
            if row.get("emby_id"):
                img_bytes = await emby.get_item_primary_image_bytes(
                    str(row["emby_id"]), max_width=720, quality=92
                )
            if img_bytes is None and row.get("poster_url"):
                img_bytes = await _download_douban_poster_bytes(
                    row.get("poster_url"), transport=douban_transport
                )
            if img_bytes is not None:
                lead_fetched = True
        hydrated.append(
            PosterEntry(
                rank=int(row["rank"]),
                title=str(row["title"]),
                rating=row.get("rating"),
                year=row.get("year"),
                image_bytes=img_bytes,
                source_key=str(row.get("source_key") or ""),
            )
        )

    jpeg_bytes = await asyncio.to_thread(
        render_collection_poster,
        chart_key=chart_key,
        chart_name=spec.name,
        style=style,
        entries=hydrated,
    )
    upload_res = await emby.upload_item_primary_image(
        collection_id,
        jpeg_bytes,
        content_type="image/jpeg",
    )
    if upload_res.get("ok"):
        await set_poster_fingerprint(collection_id, fp, redis=redis)
    return {
        "ok": bool(upload_res.get("ok")),
        "updated": bool(upload_res.get("uploaded")),
        "style": style,
        "message": upload_res.get("message"),
    }


async def reconcile_all_douban_collections(
    session: AsyncSession,
    settings: Settings,
    *,
    emby: EmbyClient | None = None,
    douban: DoubanClient | None = None,
    tmdb: TMDBClient | None = None,
    redis: Any = None,
    refresh_source: bool = False,
    only_keys: list[str] | None = None,
    force_posters: bool = False,
) -> dict[str, Any]:
    """Reconcile enabled Douban chart collections into Emby BoxSets and remove disabled ones."""
    async with _sync_lock:
        enabled_keys = parse_enabled_collections(settings.douban_enabled_collections)
        enabled_set = set(enabled_keys)
        scoped_keys = (
            [key for key in only_keys if key in DOUBAN_COLLECTION_MAP]
            if only_keys is not None
            else [spec.key for spec in DOUBAN_COLLECTION_CATALOG]
        )
        prefix_template = (
            DEFAULT_RANK_PREFIX_TEMPLATE
            if settings.douban_collections_show_rank_prefix
            else ""
        )

        await _set_sync_state(running=True, active_keys=scoped_keys, redis=redis)
        try:
            # 1. Decide which enabled non-Top250 charts need fresh Douban fetching.
            enabled_non_top = [
                key for key in scoped_keys if key in enabled_set and key != "douban_top250"
            ]
            keys_to_fetch: list[str] = []
            if enabled_non_top:
                if refresh_source:
                    keys_to_fetch = list(enabled_non_top)
                else:
                    existing_chart_keys = set(
                        (
                            await session.execute(
                                select(DoubanChartEntry.chart_key)
                                .where(DoubanChartEntry.chart_key.in_(enabled_non_top))
                                .distinct()
                            )
                        ).scalars().all()
                    )
                    keys_to_fetch = [
                        key for key in enabled_non_top if key not in existing_chart_keys
                    ]

            fetch_report: dict[str, Any] = {"synced_charts": 0, "results": {}}
            if keys_to_fetch:
                fetch_report = await sync_douban_collection_data(
                    session,
                    settings,
                    chart_keys=keys_to_fetch,
                    douban=douban,
                    tmdb=tmdb,
                )

            # Re-link cached entries not fetched in this pass so newly ingested media enters Emby.
            relink_keys = [key for key in enabled_non_top if key not in set(keys_to_fetch)]
            if relink_keys:
                await _refresh_entry_library_links(session, relink_keys)

            # Ensure all missing entries in enabled charts are queued & tagged for prioritized auto-supplement.
            if enabled_non_top and settings.douban_collections_auto_supplement:
                await _ensure_chart_targets_queued(
                    session,
                    settings,
                    enabled_non_top,
                    tmdb=tmdb,
                )

            emby_client = emby or EmbyClient(settings)
            if not emby_client.enabled:
                summary = {
                    "ok": True,
                    "emby_skipped": True,
                    "enabled_count": len(enabled_keys),
                    "fetched": fetch_report.get("synced_charts", 0),
                    "synced": 0,
                    "removed": 0,
                    "results": fetch_report.get("results") or {},
                    "message": "已更新榜单缓存，但尚未配置 Emby，跳过合集同步",
                }
                await _set_sync_state(
                    running=False,
                    active_keys=[],
                    last_finished_at=datetime.now(timezone.utc).isoformat(),
                    last_error=None,
                    last_summary=summary,
                    redis=redis,
                )
                return summary

            target_user = await emby_client.resolve_target_user(
                settings.douban_wish_emby_user_id
            )
            user_id = target_user["id"] if target_user else None

            existing_collections = await emby_client.list_collections(
                preferred_user_id=settings.douban_wish_emby_user_id
            )
            existing_by_name = {
                str(row["name"]): str(row["id"])
                for row in existing_collections
                if row.get("name") and row.get("id")
            }

            primary_index: dict[str, dict] | None = None
            if any(key in enabled_set for key in scoped_keys):
                primary_index = await emby_client.build_primary_item_index(user_id=user_id)

            per_chart: dict[str, Any] = {}
            synced_count = 0
            removed_count = 0
            posters_updated = 0
            any_structure_changed = False

            # 2. Sync enabled charts & safely remove disabled charts.
            for key in scoped_keys:
                spec = DOUBAN_COLLECTION_MAP[key]
                order_kind = _chart_order_kind(key)

                if key not in enabled_set:
                    existing_id = existing_by_name.get(spec.name)
                    if existing_id:
                        del_res = await emby_client.delete_collection(
                            collection_name=spec.name,
                            preferred_user_id=settings.douban_wish_emby_user_id,
                        )
                        if del_res.get("deleted"):
                            removed_count += 1
                            any_structure_changed = True
                        per_chart[key] = del_res
                    else:
                        per_chart[key] = {"ok": True, "deleted": False, "skipped": True}
                    try:
                        await remove_collection_order(
                            collection_id=existing_id,
                            kind=order_kind,
                            redis=redis,
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning("Failed to remove Redis order rule kind=%s", order_kind)
                    if existing_id:
                        await clear_poster_fingerprint(existing_id, redis=redis)
                    continue

                if key == "douban_top250":
                    top_res = await reconcile_douban_top250_emby_collection(
                        session,
                        settings,
                        emby=emby_client,
                        redis=redis,
                        collection_name=spec.name,
                        title_prefix_template=prefix_template,
                        primary_index=primary_index,
                        refresh_poster=False,
                        refresh_view_poster=False,
                    )
                    if top_res.get("ok") and not top_res.get("skipped"):
                        synced_count += 1
                        if top_res.get("created"):
                            any_structure_changed = True
                        top_col_id = str(top_res.get("collection_id") or "").strip()
                        if top_col_id:
                            top_changed = bool(
                                top_res.get("created")
                                or int(top_res.get("added") or 0) > 0
                                or int(top_res.get("removed") or 0) > 0
                            )
                            try:
                                poster_res = await sync_collection_poster(
                                    session,
                                    settings,
                                    chart_key=key,
                                    spec=spec,
                                    collection_id=top_col_id,
                                    emby=emby_client,
                                    primary_index=primary_index,
                                    douban=douban,
                                    redis=redis,
                                    changed=top_changed,
                                    force=force_posters,
                                )
                                top_res = {**top_res, "poster": poster_res}
                                if poster_res.get("updated"):
                                    posters_updated += 1
                            except Exception:  # noqa: BLE001
                                logger.warning("Top250 poster sync failed", exc_info=True)
                    per_chart[key] = top_res
                    continue

                entries = list(
                    (
                        await session.execute(
                            select(DoubanChartEntry)
                            .where(DoubanChartEntry.chart_key == key)
                            .order_by(DoubanChartEntry.rank.asc(), DoubanChartEntry.id.asc())
                        )
                    ).scalars().all()
                )
                if not entries or primary_index is None:
                    per_chart[key] = {
                        "ok": True,
                        "skipped": True,
                        "collection_name": spec.name,
                        "message": "暂无可同步榜单条目",
                    }
                    continue

                by_sw = primary_index["by_streamweave"]
                by_tmdb = primary_index["by_tmdb"]
                desired_emby_ids: list[str] = []
                ranks_by_emby_id: dict[str, int] = {}
                ranks_by_tmdb: dict[str, int] = {}
                for entry in entries:
                    emby_kind = "tv" if spec.media_type == "tv" else "movie"
                    if entry.tmdb_id:
                        ranks_by_tmdb.setdefault(
                            f"{emby_kind}:{entry.tmdb_id}", int(entry.rank)
                        )
                    emby_id = by_sw.get(entry.media_item_id) if entry.media_item_id else None
                    if not emby_id and entry.tmdb_id:
                        emby_id = by_tmdb.get((emby_kind, str(entry.tmdb_id)))
                    if not emby_id:
                        continue
                    if emby_id not in ranks_by_emby_id:
                        ranks_by_emby_id[emby_id] = int(entry.rank)
                        desired_emby_ids.append(emby_id)

                sync_res = await emby_client.sync_collection_items(
                    collection_name=spec.name,
                    desired_item_ids=desired_emby_ids,
                    remove_candidate_ids=set(),
                    preferred_user_id=settings.douban_wish_emby_user_id,
                    prune_unlisted=True,
                )
                per_chart[key] = {
                    **sync_res,
                    "entries_total": len(entries),
                    "mapped_emby_items": len(desired_emby_ids),
                }
                if not sync_res.get("ok"):
                    continue
                if sync_res.get("created"):
                    any_structure_changed = True
                collection_id = str(sync_res.get("collection_id") or "").strip()
                if collection_id:
                    synced_count += 1
                    rule = OrderedCollectionRule(
                        collection_id=collection_id,
                        collection_name=spec.name,
                        kind=order_kind,
                        title_prefix_template=prefix_template,
                        ranks=ranks_by_emby_id,
                        tmdb_ranks=ranks_by_tmdb,
                        updated_at=int(time.time()),
                    )
                    try:
                        await publish_collection_order(rule, redis=redis)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "Failed to publish order rule key=%s collection_id=%s",
                            key,
                            collection_id,
                            exc_info=True,
                        )
                    changed = bool(
                        sync_res.get("created")
                        or int(sync_res.get("added") or 0) > 0
                        or int(sync_res.get("removed") or 0) > 0
                    )
                    try:
                        poster_res = await sync_collection_poster(
                            session,
                            settings,
                            chart_key=key,
                            spec=spec,
                            collection_id=collection_id,
                            emby=emby_client,
                            primary_index=primary_index,
                            douban=douban,
                            redis=redis,
                            changed=changed,
                            force=force_posters,
                        )
                        per_chart[key]["poster"] = poster_res
                        if poster_res.get("updated"):
                            posters_updated += 1
                    except Exception:  # noqa: BLE001
                        logger.warning("Poster sync skipped key=%s", key, exc_info=True)

            # 3. Publish deterministic order for the top-level Collections ('boxsets') directory.
            root_order_published = await publish_boxsets_root_order(
                settings, emby=emby_client, redis=redis
            )
            try:
                await emby_client.refresh_collections_view_poster(
                    force_refresh=bool(any_structure_changed or posters_updated > 0),
                )
            except Exception:  # noqa: BLE001
                logger.debug("Collections view poster refresh skipped", exc_info=True)
            try:
                await emby_client.ensure_collections_view_first()
            except Exception:  # noqa: BLE001
                logger.debug("Collections view ordering skipped", exc_info=True)

            summary = {
                "ok": True,
                "enabled_count": len(enabled_keys),
                "fetched": fetch_report.get("synced_charts", 0),
                "synced": synced_count,
                "removed": removed_count,
                "posters_updated": posters_updated,
                "root_order_published": root_order_published,
                "results": per_chart,
            }
            await _set_sync_state(
                running=False,
                active_keys=[],
                last_finished_at=datetime.now(timezone.utc).isoformat(),
                last_error=None,
                last_summary=summary,
                redis=redis,
            )
            return summary
        except Exception as exc:  # noqa: BLE001
            await _set_sync_state(
                running=False,
                active_keys=[],
                last_finished_at=datetime.now(timezone.utc).isoformat(),
                last_error=str(exc),
                redis=redis,
            )
            raise


async def build_collections_overview(
    session: AsyncSession,
    settings: Settings,
    *,
    redis: Any = None,
) -> dict[str, Any]:
    """Return all 28 curated Douban collections with enabled flags and library coverage stats."""
    enabled_set = set(parse_enabled_collections(settings.douban_enabled_collections))
    emby = EmbyClient(settings)

    # Load cached entry counts per chart.
    entry_rows = (
        await session.execute(
            select(
                DoubanChartEntry.chart_key,
                DoubanChartEntry.media_item_id,
                DoubanChartEntry.updated_at,
            )
        )
    ).all()
    stats: dict[str, dict[str, Any]] = {}
    for chart_key, media_item_id, updated_at in entry_rows:
        bucket = stats.setdefault(
            str(chart_key),
            {"total": 0, "in_library": 0, "last_synced_at": None},
        )
        bucket["total"] += 1
        if media_item_id:
            bucket["in_library"] += 1
        if updated_at and (
            bucket["last_synced_at"] is None or updated_at > bucket["last_synced_at"]
        ):
            bucket["last_synced_at"] = updated_at

    # Compute douban_top250 stats directly from CatalogTarget (authoritative Top250 source).
    top250_rows = (
        await session.execute(
            select(
                CatalogTarget.status,
                CatalogTarget.matched_media_item_id,
                CatalogTarget.updated_at,
            ).where(CatalogTarget.collection_ranks.contains('"douban_top250":'))
        )
    ).all()
    top250_total = len(top250_rows)
    top250_in_lib = sum(
        1
        for status, media_item_id, _ in top250_rows
        if status == CatalogTargetStatus.matched and media_item_id
    )
    top250_updated = max((u for _, _, u in top250_rows if u is not None), default=None)
    stats["douban_top250"] = {
        "total": top250_total,
        "in_library": top250_in_lib,
        "last_synced_at": top250_updated,
    }

    # Read published Emby collection IDs from Redis without hitting Emby synchronously on every page load.
    emby_col_by_kind: dict[str, str] = {}
    try:
        rules = await load_all_collection_orders(redis=redis)
        for col_id, rule in rules.items():
            if rule.kind:
                emby_col_by_kind[rule.kind] = col_id
    except Exception:  # noqa: BLE001
        pass

    items: list[dict[str, Any]] = []
    for spec in DOUBAN_COLLECTION_CATALOG:
        st = stats.get(spec.key) or {"total": 0, "in_library": 0, "last_synced_at": None}
        total = int(st["total"])
        in_lib = int(st["in_library"])
        last_synced = st["last_synced_at"]
        emby_collection_id = emby_col_by_kind.get(_chart_order_kind(spec.key))
        items.append(
            {
                "key": spec.key,
                "name": spec.name,
                "group": spec.group,
                "group_label": spec.group_label,
                "media_type": spec.media_type,
                "limit": spec.limit,
                "sort_weight": spec.sort_weight,
                "description": spec.description,
                "sample_titles": list(spec.sample_titles),
                "source_label": spec.source_label,
                "enabled": spec.key in enabled_set,
                "recommended": spec.key in RECOMMENDED_COLLECTION_KEYS,
                "total_entries": total,
                "in_library_count": in_lib,
                "missing_count": max(0, total - in_lib),
                "emby_collection_id": emby_collection_id,
                "last_synced_at": last_synced.isoformat() if last_synced else None,
            }
        )

    sync_state = await get_collections_sync_state(redis=redis)
    return {
        "emby_enabled": emby.enabled,
        "enabled_keys": [spec.key for spec in DOUBAN_COLLECTION_CATALOG if spec.key in enabled_set],
        "recommended_keys": list(RECOMMENDED_COLLECTION_KEYS),
        "show_rank_prefix": bool(settings.douban_collections_show_rank_prefix),
        "auto_supplement": bool(settings.douban_collections_auto_supplement),
        "poster_style": normalize_poster_style(settings.douban_collections_poster_style),
        "poster_style_options": list(POSTER_STYLE_OPTIONS),
        "groups": list(DOUBAN_COLLECTION_GROUPS),
        "items": items,
        "sync": sync_state,
    }


async def list_collection_entries(
    session: AsyncSession,
    chart_key: str,
) -> list[dict[str, Any]]:
    """Return ranked entries for a single Douban curated collection with library & watchlist state."""
    spec = DOUBAN_COLLECTION_MAP.get(chart_key)
    if spec is None:
        raise KeyError(f"未知的豆瓣榜单：{chart_key}")

    watchlist_tmdbs: set[tuple[MediaType, str]] = set(
        (
            await session.execute(
                select(CatalogTarget.media_type, CatalogTarget.tmdb_id)
                .join(WatchlistEntry, WatchlistEntry.target_id == CatalogTarget.id)
            )
        ).all()
    )

    if chart_key == "douban_top250":
        rows = (
            await session.execute(
                select(CatalogTarget, MediaItem)
                .outerjoin(MediaItem, MediaItem.id == CatalogTarget.matched_media_item_id)
                .where(CatalogTarget.collection_ranks.contains('"douban_top250":'))
            )
        ).all()
        items: list[dict[str, Any]] = []
        for target, media in rows:
            try:
                rank = int((json.loads(target.collection_ranks or "{}")).get("douban_top250") or 0)
            except (TypeError, ValueError):
                rank = 0
            if rank <= 0:
                continue
            in_lib = bool(
                target.status == CatalogTargetStatus.matched
                and media is not None
                and media.status == ItemStatus.active
            )
            items.append(
                {
                    "rank": rank,
                    "douban_id": None,
                    "title": media.title if media else target.title,
                    "year": (media.year if media else None) or target.year,
                    "rating": media.rating if media else None,
                    "media_type": target.media_type.value,
                    "tmdb_id": target.tmdb_id,
                    "in_library": in_lib,
                    "media_item_id": media.id if in_lib and media else None,
                    "poster_path": media.poster_path if media else None,
                    "poster_url": None,
                    "in_watchlist": (target.media_type, target.tmdb_id) in watchlist_tmdbs,
                }
            )
        items.sort(key=lambda row: (row["rank"], row["title"]))
        return items

    rows = (
        await session.execute(
            select(DoubanChartEntry, MediaItem)
            .outerjoin(MediaItem, MediaItem.id == DoubanChartEntry.media_item_id)
            .where(DoubanChartEntry.chart_key == chart_key)
            .order_by(DoubanChartEntry.rank.asc(), DoubanChartEntry.id.asc())
        )
    ).all()
    items = []
    for entry, media in rows:
        in_lib = bool(media is not None and media.status == ItemStatus.active)
        tkey = (entry.media_type, entry.tmdb_id) if entry.tmdb_id else None
        items.append(
            {
                "rank": entry.rank,
                "douban_id": entry.douban_id,
                "title": media.title if in_lib and media else entry.title,
                "year": (media.year if in_lib and media else None) or entry.year,
                "rating": entry.rating,
                "media_type": entry.media_type.value,
                "tmdb_id": entry.tmdb_id,
                "in_library": in_lib,
                "media_item_id": media.id if in_lib and media else None,
                "poster_path": media.poster_path if in_lib and media else None,
                "poster_url": entry.poster_url,
                "in_watchlist": bool(tkey and tkey in watchlist_tmdbs),
            }
        )
    return items
