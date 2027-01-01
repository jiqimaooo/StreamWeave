"""Douban-inspired vertical poster renderer for curated Emby BoxSet collections.

Uses 2x supersampling (1200x1800 -> 600x900 LANCZOS), optical bounding-box text
centering, and Noto Sans / Noto Serif CJK SC fonts for crisp mobile-first covers.
"""

from __future__ import annotations

from collections import OrderedDict
import colorsys
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import io
import json
import math
from pathlib import Path
import random
from typing import Any, Literal

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from internal.common.logging import get_logger

logger = get_logger(__name__)

PosterStyle = Literal["douban_list", "douban_stack", "douban_minimal", "emby_native"]

VALID_POSTER_STYLES: tuple[PosterStyle, ...] = (
    "douban_list",
    "douban_stack",
    "douban_minimal",
    "emby_native",
)

POSTER_STYLE_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "value": "douban_list",
        "label": "豆瓣列表卡",
        "description": "Apple 液态玻璃质感 + 深色高定渐变 + 金银铜金属排名角标与 Top 3 榜单面板",
    },
    {
        "value": "douban_stack",
        "label": "影院画廊卡",
        "description": "高定暗调柔光 + 光学居中大标题 + Top 3 立体扇形海报叠层（Apple TV+ 质感）",
    },
    {
        "value": "douban_minimal",
        "label": "艺术杂志卡",
        "description": "Top 1 全幅电影剧照 + 丝滑暗部压实 + 思源宋体主标题与代表作片名索引",
    },
    {
        "value": "emby_native",
        "label": "Emby 原生四宫格",
        "description": "使用 Emby 默认 2×2 海报拼图，不上传定制榜单封面",
    },
)

POSTER_RENDER_VERSION = "v3.2"
WISH_DEFAULT_POSTER_VERSION = "v1.0"
WISH_DEFAULT_POSTER_FINGERPRINT_PREFIX = "wish_default:"
POSTER_FINGERPRINT_REDIS_KEY = "douban:collections:poster_fingerprints"

POSTER_WIDTH = 600
POSTER_HEIGHT = 900
_SUPERSAMPLE = 2
_CANVAS_W = POSTER_WIDTH * _SUPERSAMPLE
_CANVAS_H = POSTER_HEIGHT * _SUPERSAMPLE

_LOCAL_POSTER_FINGERPRINT_MAX = 512
_local_poster_fingerprints: OrderedDict[str, str] = OrderedDict()


@dataclass(frozen=True)
class PosterTheme:
    badge: str
    eyebrow_en: str
    title: str
    subtitle: str
    tint: tuple[int, int, int]
    accent: tuple[int, int, int]
    dark_bg: tuple[int, int, int]
    dark_glow: tuple[int, int, int]
    gold_title: bool = False


@dataclass(frozen=True)
class PosterEntry:
    rank: int
    title: str
    rating: float | None = None
    year: int | None = None
    image_bytes: bytes | None = None
    source_key: str = ""


DOUBAN_POSTER_THEMES: dict[str, PosterTheme] = {
    # 一、经典与每周口碑榜
    "douban_top250": PosterTheme(
        badge="豆瓣电影 · 殿堂经典",
        eyebrow_en="DOUBAN CLASSIC",
        title="电影 Top250",
        subtitle="影史必看 · 250部经典",
        tint=(44, 34, 22),
        accent=(238, 204, 136),
        dark_bg=(22, 19, 16),
        dark_glow=(142, 106, 56),
        gold_title=True,
    ),
    "douban_movie_weekly": PosterTheme(
        badge="豆瓣周榜 · 每周五更新",
        eyebrow_en="WEEKLY PICKS",
        title="一周口碑电影",
        subtitle="本周热议高分佳片",
        tint=(46, 35, 62),
        accent=(240, 182, 198),
        dark_bg=(25, 16, 22),
        dark_glow=(136, 56, 80),
    ),
    "douban_tv_chinese_weekly": PosterTheme(
        badge="豆瓣周榜 · 每周三更新",
        eyebrow_en="CHINESE SERIES",
        title="华语口碑剧集",
        subtitle="近期热议华语好剧",
        tint=(26, 46, 54),
        accent=(168, 226, 224),
        dark_bg=(15, 24, 26),
        dark_glow=(48, 110, 116),
    ),
    "douban_tv_global_weekly": PosterTheme(
        badge="豆瓣周榜 · 每周三更新",
        eyebrow_en="GLOBAL SERIES",
        title="全球口碑剧集",
        subtitle="近期热议海外神剧",
        tint=(30, 38, 64),
        accent=(164, 204, 252),
        dark_bg=(15, 19, 31),
        dark_glow=(54, 84, 144),
    ),
    "douban_show_chinese_weekly": PosterTheme(
        badge="豆瓣周榜 · 每周一更新",
        eyebrow_en="CHINESE VARIETY",
        title="国内口碑综艺",
        subtitle="近期高分下饭综艺",
        tint=(54, 36, 24),
        accent=(248, 198, 140),
        dark_bg=(26, 19, 15),
        dark_glow=(138, 86, 48),
    ),
    "douban_show_global_weekly": PosterTheme(
        badge="豆瓣周榜 · 每周一更新",
        eyebrow_en="GLOBAL VARIETY",
        title="国外口碑综艺",
        subtitle="近期高分海外综艺",
        tint=(32, 46, 44),
        accent=(156, 226, 196),
        dark_bg=(15, 24, 22),
        dark_glow=(52, 114, 96),
    ),
    # 二、电影题材高分榜
    "douban_movie_scifi": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="SCI-FI ARCHIVE",
        title="高分科幻片",
        subtitle="浩瀚星海 · 脑洞神作",
        tint=(18, 38, 58),
        accent=(158, 208, 250),
        dark_bg=(13, 20, 30),
        dark_glow=(50, 96, 148),
    ),
    "douban_movie_suspense": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="SUSPENSE ARCHIVE",
        title="高分悬疑片",
        subtitle="高能反转 · 烧脑推理",
        tint=(22, 42, 44),
        accent=(146, 220, 218),
        dark_bg=(14, 22, 24),
        dark_glow=(46, 102, 106),
    ),
    "douban_movie_horror": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="HORROR ARCHIVE",
        title="高分恐怖片",
        subtitle="寒意入骨 · 惊悚经典",
        tint=(52, 22, 26),
        accent=(238, 138, 140),
        dark_bg=(22, 13, 15),
        dark_glow=(128, 38, 46),
    ),
    "douban_movie_thriller": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="THRILLER ARCHIVE",
        title="高分惊悚片",
        subtitle="心理压迫 · 全程紧绷",
        tint=(34, 38, 48),
        accent=(188, 206, 232),
        dark_bg=(17, 19, 25),
        dark_glow=(68, 82, 108),
    ),
    "douban_movie_crime": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="CRIME ARCHIVE",
        title="高分犯罪片",
        subtitle="黑帮罪案 · 高智商对决",
        tint=(42, 34, 32),
        accent=(234, 184, 146),
        dark_bg=(22, 18, 17),
        dark_glow=(112, 78, 60),
    ),
    "douban_movie_action": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="ACTION ARCHIVE",
        title="高分动作片",
        subtitle="硬核打斗 · 大银幕爽片",
        tint=(54, 30, 22),
        accent=(246, 174, 124),
        dark_bg=(25, 17, 14),
        dark_glow=(138, 72, 46),
    ),
    "douban_movie_comedy": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="COMEDY ARCHIVE",
        title="高分喜剧片",
        subtitle="轻松解压 · 笑中带泪",
        tint=(54, 42, 22),
        accent=(246, 210, 130),
        dark_bg=(24, 20, 14),
        dark_glow=(138, 104, 48),
    ),
    "douban_movie_love": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="ROMANCE ARCHIVE",
        title="高分爱情片",
        subtitle="浪漫动人 · 影史情书",
        tint=(56, 28, 40),
        accent=(244, 176, 200),
        dark_bg=(25, 16, 20),
        dark_glow=(136, 66, 94),
    ),
    "douban_movie_animation": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="ANIMATION ARCHIVE",
        title="高分动画片",
        subtitle="奇幻治愈 · 顶级动画长片",
        tint=(28, 42, 58),
        accent=(164, 218, 248),
        dark_bg=(15, 22, 30),
        dark_glow=(58, 106, 146),
    ),
    "douban_movie_fantasy": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="FANTASY ARCHIVE",
        title="高分奇幻片",
        subtitle="魔法史诗 · 异想世界",
        tint=(38, 28, 58),
        accent=(202, 180, 250),
        dark_bg=(19, 16, 28),
        dark_glow=(88, 66, 138),
    ),
    "douban_movie_war": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="WAR ARCHIVE",
        title="高分战争片",
        subtitle="铁血史诗 · 反战杰作",
        tint=(38, 42, 32),
        accent=(204, 214, 168),
        dark_bg=(19, 21, 17),
        dark_glow=(88, 96, 66),
    ),
    "douban_movie_disaster": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="DISASTER ARCHIVE",
        title="高分灾难片",
        subtitle="末日求生 · 震撼巨制",
        tint=(46, 30, 28),
        accent=(238, 168, 142),
        dark_bg=(23, 17, 16),
        dark_glow=(122, 72, 60),
    ),
    "douban_movie_wuxia": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="WUXIA ARCHIVE",
        title="高分武侠片",
        subtitle="快意江湖 · 侠义经典",
        tint=(30, 42, 36),
        accent=(180, 220, 190),
        dark_bg=(16, 22, 19),
        dark_glow=(64, 102, 82),
    ),
    "douban_movie_documentary": PosterTheme(
        badge="豆瓣题材榜 · 电影",
        eyebrow_en="DOCUMENTARY",
        title="高分纪录片",
        subtitle="真实影像 · 自然人文",
        tint=(26, 44, 42),
        accent=(168, 222, 210),
        dark_bg=(14, 23, 22),
        dark_glow=(54, 108, 100),
    ),
    # 三、剧集经典与地区高分榜
    "douban_tv_classic": PosterTheme(
        badge="豆瓣剧集 · 总榜",
        eyebrow_en="CLASSIC SERIES",
        title="高分经典剧集",
        subtitle="8分以上口碑神剧总榜",
        tint=(46, 36, 26),
        accent=(240, 202, 134),
        dark_bg=(22, 19, 16),
        dark_glow=(134, 100, 58),
        gold_title=True,
    ),
    "douban_tv_suspense": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="SUSPENSE SERIES",
        title="高分悬疑剧",
        subtitle="迷雾重重 · 停不下来",
        tint=(22, 38, 46),
        accent=(146, 216, 228),
        dark_bg=(14, 21, 25),
        dark_glow=(48, 96, 114),
    ),
    "douban_tv_scifi": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="SCI-FI SERIES",
        title="高分科幻剧",
        subtitle="未来世界 · 脑洞神剧",
        tint=(20, 32, 56),
        accent=(152, 202, 252),
        dark_bg=(13, 18, 29),
        dark_glow=(48, 82, 142),
    ),
    "douban_tv_crime": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="CRIME SERIES",
        title="高分犯罪剧",
        subtitle="高能罪案 · 暗黑神作",
        tint=(40, 32, 36),
        accent=(228, 176, 168),
        dark_bg=(21, 17, 19),
        dark_glow=(106, 70, 76),
    ),
    "douban_tv_domestic": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="C-DRAMA PICKS",
        title="高分国产剧",
        subtitle="口碑封神 · 必看国剧",
        tint=(48, 30, 28),
        accent=(242, 188, 152),
        dark_bg=(24, 17, 16),
        dark_glow=(128, 76, 62),
    ),
    "douban_tv_american": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="US SERIES PICKS",
        title="高分口碑美剧",
        subtitle="经典必追 · 硬核神剧",
        tint=(24, 38, 54),
        accent=(160, 206, 248),
        dark_bg=(14, 20, 28),
        dark_glow=(54, 92, 136),
    ),
    "douban_tv_korean": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="K-DRAMA PICKS",
        title="高分口碑韩剧",
        subtitle="治愈温情 · 高分必追",
        tint=(48, 30, 48),
        accent=(238, 198, 164),
        dark_bg=(24, 20, 18),
        dark_glow=(126, 88, 68),
    ),
    "douban_tv_japanese": PosterTheme(
        badge="豆瓣高分榜 · 剧集",
        eyebrow_en="J-DRAMA PICKS",
        title="高分口碑日剧",
        subtitle="细腻治愈 · 日剧神作",
        tint=(30, 40, 48),
        accent=(180, 214, 234),
        dark_bg=(16, 21, 25),
        dark_glow=(68, 96, 118),
    ),
    # 四、个人豆瓣想看默认空合集主题
    "douban_wish": PosterTheme(
        badge="豆瓣片单 · 个人专属",
        eyebrow_en="PERSONAL WISHLIST",
        title="豆瓣想看",
        subtitle="标记想看 · 自动追更同步",
        tint=(18, 52, 42),
        accent=(126, 232, 184),
        dark_bg=(12, 24, 20),
        dark_glow=(36, 124, 92),
    ),
}


def normalize_poster_style(raw: str | None) -> PosterStyle:
    cleaned = str(raw or "").strip().lower()
    if cleaned in VALID_POSTER_STYLES:
        return cleaned  # type: ignore[return-value]
    return "douban_list"


def get_poster_theme(chart_key: str, fallback_name: str = "豆瓣榜单") -> PosterTheme:
    theme = DOUBAN_POSTER_THEMES.get(chart_key)
    if theme is not None:
        return theme
    short = fallback_name.replace("豆瓣", "").strip() or fallback_name
    return PosterTheme(
        badge="豆瓣精选榜单",
        eyebrow_en="DOUBAN COLLECTION",
        title=short[:7],
        subtitle="豆瓣高分口碑推荐",
        tint=(34, 38, 48),
        accent=(228, 204, 148),
        dark_bg=(18, 20, 26),
        dark_glow=(84, 92, 118),
    )


def _find_ttc_sc_index(path_str: str) -> int:
    sc_idx = 0
    for idx in range(8):
        try:
            font = ImageFont.truetype(path_str, size=24, index=idx)
            name = " ".join(str(part or "") for part in font.getname()).upper()
            if "SC" in name:
                sc_idx = idx
                break
        except OSError:
            break
    return sc_idx


@lru_cache(maxsize=4)
def _resolve_font_spec(bold: bool) -> tuple[str | None, int]:
    """Locate the best CJK sans-serif font path and TTC face index for the current host."""
    linux_candidates = (
        (
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansSC-Bold.ttf",
        )
        if bold
        else (
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf",
        )
    )
    for path_str in linux_candidates:
        if not Path(path_str).exists():
            continue
        if path_str.endswith(".ttc"):
            return path_str, _find_ttc_sc_index(path_str)
        return path_str, 0

    hiragino = "/System/Library/Fonts/Hiragino Sans GB.ttc"
    if Path(hiragino).exists():
        return hiragino, 2 if bold else 0

    for fallback in (
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if Path(fallback).exists():
            return fallback, 0

    return None, 0


@lru_cache(maxsize=4)
def _resolve_serif_font_spec(bold: bool) -> tuple[str | None, int]:
    """Locate the best CJK serif font (Noto Serif CJK SC / Songti SC) with sans fallback."""
    linux_candidates = (
        (
            "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
            "/usr/share/fonts/noto-cjk/NotoSerifCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSerifSC-Bold.ttf",
        )
        if bold
        else (
            "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSerifCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSerifSC-Regular.ttf",
        )
    )
    for path_str in linux_candidates:
        if not Path(path_str).exists():
            continue
        if path_str.endswith(".ttc"):
            return path_str, _find_ttc_sc_index(path_str)
        return path_str, 0

    songti = "/System/Library/Fonts/Supplemental/Songti.ttc"
    if Path(songti).exists():
        # Index 1 = Songti SC Bold, Index 4 = STSong Regular
        return songti, 1 if bold else 4

    return _resolve_font_spec(bold)


@lru_cache(maxsize=4)
def _resolve_latin_font_spec(bold: bool = False) -> tuple[str | None, int]:
    """Locate clean geometric sans font for uppercase English eyebrows."""
    avenir = "/System/Library/Fonts/Avenir Next.ttc"
    if Path(avenir).exists():
        # Index 2 = Demi Bold, Index 5 = Medium
        return avenir, 2 if bold else 5
    return _resolve_font_spec(bold)


@lru_cache(maxsize=96)
def _load_font(
    size: int,
    *,
    bold: bool = False,
    family: Literal["sans", "serif", "latin"] = "sans",
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if family == "serif":
        path_str, idx = _resolve_serif_font_spec(bold)
    elif family == "latin":
        path_str, idx = _resolve_latin_font_spec(bold)
    else:
        path_str, idx = _resolve_font_spec(bold)
    if path_str:
        try:
            return ImageFont.truetype(path_str, size=size, index=idx)
        except OSError:
            logger.debug("Font load failed path=%s idx=%s", path_str, idx)
    return ImageFont.load_default()


# ---------- 像素级光学居中与排版工具 ----------


def _measure_tracked(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    tracking: float = 0.0,
) -> tuple[float, float, float, float]:
    if not text:
        return (0.0, 0.0, 0.0, 0.0)
    if tracking == 0.0:
        b = font.getbbox(text)
        return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
    widths: list[float] = []
    min_y = 1e9
    max_y = -1e9
    for ch in text:
        b = font.getbbox(ch)
        widths.append(float(font.getlength(ch)))
        min_y = min(min_y, float(b[1]))
        max_y = max(max_y, float(b[3]))
    total_w = sum(widths) + tracking * max(0, len(text) - 1)
    first_x0 = float(font.getbbox(text[0])[0])
    return (first_x0, min_y, first_x0 + total_w, max_y)


def _draw_tracked(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, ...],
    tracking: float = 0.0,
    stroke_width: int = 0,
) -> None:
    kwargs: dict[str, Any] = {}
    if stroke_width > 0:
        kwargs["stroke_width"] = stroke_width
        kwargs["stroke_fill"] = fill
    if tracking == 0.0:
        draw.text((x, y), text, font=font, fill=fill, **kwargs)
        return
    cur = float(x)
    for ch in text:
        draw.text((cur, y), ch, font=font, fill=fill, **kwargs)
        cur += float(font.getlength(ch)) + tracking


def _draw_optical_centered(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, ...],
    *,
    tracking: float = 0.0,
    stroke_width: int = 0,
) -> tuple[float, float, float, float]:
    """Draw text centered by its true optical glyph bounding box."""
    x0, y0, x1, y1 = _measure_tracked(text, font, tracking=tracking)
    ox = cx - (x0 + x1) / 2.0
    oy = cy - (y0 + y1) / 2.0
    _draw_tracked(draw, ox, oy, text, font, fill, tracking=tracking, stroke_width=stroke_width)
    return (ox + x0, oy + y0, ox + x1, oy + y1)


def _draw_optical_left(
    draw: ImageDraw.ImageDraw,
    x: float,
    cy: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, ...],
    *,
    tracking: float = 0.0,
    stroke_width: int = 0,
) -> tuple[float, float, float, float]:
    """Draw text left-aligned at x and vertically centered at cy."""
    x0, y0, x1, y1 = _measure_tracked(text, font, tracking=tracking)
    ox = x - x0
    oy = cy - (y0 + y1) / 2.0
    _draw_tracked(draw, ox, oy, text, font, fill, tracking=tracking, stroke_width=stroke_width)
    return (ox + x0, oy + y0, ox + x1, oy + y1)


def _truncate_text(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
    *,
    tracking: float = 0.0,
) -> str:
    x0, _, x1, _ = _measure_tracked(text, font, tracking=tracking)
    if (x1 - x0) <= max_width:
        return text
    cur = text
    while len(cur) > 1:
        cand = cur[:-1].rstrip() + "…"
        cx0, _, cx1, _ = _measure_tracked(cand, font, tracking=tracking)
        if (cx1 - cx0) <= max_width:
            return cand
        cur = cur[:-1]
    return "…"


def _fit_title_font(
    title: str,
    base_size: int,
    max_width: float,
    *,
    family: Literal["sans", "serif"] = "sans",
    min_size: int = 72,
    tracking: float = 0.0,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = base_size
    while size > min_size:
        font = _load_font(size, bold=True, family=family)
        x0, _, x1, _ = _measure_tracked(title, font, tracking=tracking)
        if (x1 - x0) <= max_width:
            return font
        size -= 4
    return _load_font(min_size, bold=True, family=family)


# ---------- 图像与光影合成工具 ----------


def _open_image_safe(data: bytes | None) -> Image.Image | None:
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            return im.convert("RGB")
    except Exception:  # noqa: BLE001
        return None


def _fit_cover(img: Image.Image, tw: int, th: int) -> Image.Image:
    iw, ih = img.size
    if iw <= 0 or ih <= 0:
        return Image.new(img.mode, (tw, th))
    scale = max(tw / iw, th / ih)
    nw = max(tw, int(round(iw * scale)))
    nh = max(th, int(round(ih * scale)))
    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    left = max(0, (nw - tw) // 2)
    top = max(0, (nh - th) // 2)
    return resized.crop((left, top, left + tw, top + th))


def _blend_rgb(
    c1: tuple[int, int, int],
    c2: tuple[int, int, int],
    t: float,
) -> tuple[int, int, int]:
    return (
        int(round(c1[0] * (1.0 - t) + c2[0] * t)),
        int(round(c1[1] * (1.0 - t) + c2[1] * t)),
        int(round(c1[2] * (1.0 - t) + c2[2] * t)),
    )


def _extract_soft_color(
    img: Image.Image,
    fallback: tuple[int, int, int],
) -> tuple[int, int, int]:
    small = img.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    getter = getattr(small, "get_flattened_data", small.getdata)
    for r, g, b in getter():
        if max(r, g, b) > 40 and min(r, g, b) < 235:
            rs.append(r)
            gs.append(g)
            bs.append(b)
    if not rs:
        return fallback
    return (int(sum(rs) / len(rs)), int(sum(gs) / len(gs)), int(sum(bs) / len(bs)))


def _add_film_grain(img: Image.Image, amount: int = 5, seed: int = 42) -> Image.Image:
    """Add subtle photographic grain to prevent gradient banding."""
    rng = random.Random(seed)
    gw = max(1, img.width // 3)
    gh = max(1, img.height // 3)
    noise = Image.new("L", (gw, gh))
    noise.putdata([128 + rng.randint(-amount, amount) for _ in range(gw * gh)])
    noise_rgb = noise.resize(img.size, Image.Resampling.BILINEAR).convert("RGB")
    return ImageChops.soft_light(img.convert("RGB"), noise_rgb)


def _vertical_gradient(
    w: int,
    h: int,
    stops: list[tuple[float, tuple[int, int, int, int]]],
    *,
    smooth: bool = True,
) -> Image.Image:
    ordered = sorted(stops, key=lambda s: s[0])
    grad = Image.new("RGBA", (1, h))
    px = grad.load()
    for y in range(h):
        t = y / max(1, h - 1)
        if t <= ordered[0][0]:
            rgba = ordered[0][1]
        elif t >= ordered[-1][0]:
            rgba = ordered[-1][1]
        else:
            rgba = ordered[-1][1]
            for i in range(len(ordered) - 1):
                t0, c0 = ordered[i]
                t1, c1 = ordered[i + 1]
                if t0 <= t <= t1:
                    u = (t - t0) / max(1e-6, t1 - t0)
                    if smooth:
                        u = u * u * (3.0 - 2.0 * u)
                    rgba = (
                        int(round(c0[0] + (c1[0] - c0[0]) * u)),
                        int(round(c0[1] + (c1[1] - c0[1]) * u)),
                        int(round(c0[2] + (c1[2] - c0[2]) * u)),
                        int(round(c0[3] + (c1[3] - c0[3]) * u)),
                    )
                    break
        px[0, y] = rgba
    return grad.resize((w, h), Image.Resampling.NEAREST)


def _make_radial_glow(
    size: tuple[int, int],
    center: tuple[float, float],
    radius: float,
    color: tuple[int, int, int],
    peak_alpha: int,
) -> Image.Image:
    w, h = size
    sw, sh = max(1, w // 4), max(1, h // 4)
    cx, cy = center[0] / 4.0, center[1] / 4.0
    rad = max(1.0, radius / 4.0)
    layer = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    pix = layer.load()
    r, g, b = color
    for y in range(sh):
        dy = (y - cy) / rad
        dy2 = dy * dy
        if dy2 >= 1.0:
            continue
        for x in range(sw):
            dx = (x - cx) / rad
            d2 = dx * dx + dy2
            if d2 < 1.0:
                a = int(round(peak_alpha * ((1.0 - d2) ** 2.2)))
                if a > 0:
                    pix[x, y] = (r, g, b, a)
    return layer.resize((w, h), Image.Resampling.BICUBIC)


def _rounded_poster_card(
    img: Image.Image,
    tw: int,
    th: int,
    radius: int,
    *,
    border_rgba: tuple[int, int, int, int] = (255, 255, 255, 48),
    brightness: float = 1.0,
) -> Image.Image:
    card = _fit_cover(img, tw, th).convert("RGBA")
    if brightness != 1.0:
        card = ImageEnhance.Brightness(card.convert("RGB")).enhance(brightness).convert("RGBA")
    mask = Image.new("L", (tw, th), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, tw - 1, th - 1), radius=radius, fill=255)
    out = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    out.paste(card, (0, 0), mask)
    if border_rgba and border_rgba[3] > 0:
        bd = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        ImageDraw.Draw(bd).rounded_rectangle(
            (1, 1, tw - 2, th - 2),
            radius=max(1, radius - 1),
            outline=border_rgba,
            width=2,
        )
        out = Image.alpha_composite(out, bd)
    return out


def _paste_card_with_shadow(
    canvas: Image.Image,
    card: Image.Image,
    cx: int,
    cy: int,
    *,
    angle: float = 0.0,
    shadow_alpha: int = 125,
    shadow_blur: int = 42,
    shadow_offset: tuple[int, int] = (0, 26),
) -> None:
    pad = shadow_blur * 3 + 60
    cw, ch = card.size
    box = Image.new("RGBA", (cw + pad * 2, ch + pad * 2), (0, 0, 0, 0))
    alpha_mask = card.split()[3]

    sh_ambient = Image.new("RGBA", box.size, (0, 0, 0, 0))
    sh_ambient.paste(
        (0, 0, 0, shadow_alpha),
        (pad + shadow_offset[0], pad + shadow_offset[1]),
        alpha_mask,
    )
    sh_ambient = sh_ambient.filter(ImageFilter.GaussianBlur(shadow_blur))

    sh_contact = Image.new("RGBA", box.size, (0, 0, 0, 0))
    sh_contact.paste(
        (0, 0, 0, int(shadow_alpha * 0.7)),
        (pad + shadow_offset[0] // 3, pad + shadow_offset[1] // 3),
        alpha_mask,
    )
    sh_contact = sh_contact.filter(ImageFilter.GaussianBlur(max(6, shadow_blur // 3)))

    box = Image.alpha_composite(box, sh_ambient)
    box = Image.alpha_composite(box, sh_contact)
    box.alpha_composite(card, (pad, pad))

    if abs(angle) > 0.01:
        box = box.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)

    px = int(round(cx - box.width / 2.0))
    py = int(round(cy - box.height / 2.0))
    canvas.alpha_composite(box, (px, py))


def _placeholder_poster(
    tw: int,
    th: int,
    tint: tuple[int, int, int],
    accent: tuple[int, int, int],
    rank: int,
) -> Image.Image:
    r, g, b = tint
    top_c = (min(255, r + 42), min(255, g + 42), min(255, b + 42), 255)
    bot_c = (max(0, int(r * 0.5)), max(0, int(g * 0.5)), max(0, int(b * 0.5)), 255)
    grad = _vertical_gradient(tw, th, [(0.0, top_c), (1.0, bot_c)])
    draw = ImageDraw.Draw(grad)
    f = _load_font(max(36, tw // 3), bold=True)
    _draw_optical_centered(draw, tw / 2.0, th / 2.0, f"#{rank}", f, (*accent, 185))
    return grad.convert("RGB")


def _first_valid_image(entries: list[PosterEntry]) -> Image.Image | None:
    for entry in entries:
        im = _open_image_safe(entry.image_bytes)
        if im is not None:
            return im
    return None


def _extract_poster_glass_palette(
    img: Image.Image | None,
    theme: PosterTheme,
) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    """Sample dominant hue from lead poster and map it into deep liquid-glass tones.

    Returns (deep_bg_rgb, deep_glow_rgb, luminous_accent_rgb), preserving the
    poster's color identity while strictly keeping the backdrop deep and refined.
    """
    if img is None:
        return theme.dark_bg, theme.dark_glow, theme.accent

    small = img.convert("RGB").resize((24, 36), Image.Resampling.BILINEAR)
    getter = getattr(small, "get_flattened_data", small.getdata)

    # Accumulate chromatic pixels weighted by vibrancy so washed-out whites/blacks don't dominate.
    sin_h = 0.0
    cos_h = 0.0
    s_sum = 0.0
    w_sum = 0.0
    for r, g, b in getter():
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        if s < 0.16 or v < 0.12 or v > 0.96:
            continue
        weight = (s ** 1.35) * (0.4 + 0.6 * v)
        rad = h * 2.0 * math.pi
        sin_h += math.sin(rad) * weight
        cos_h += math.cos(rad) * weight
        s_sum += s * weight
        w_sum += weight

    if w_sum < 1.5:
        # Monochrome / ultra-neutral poster (e.g. black-and-white classic): keep curated theme palette.
        return theme.dark_bg, theme.dark_glow, theme.accent

    hue = (math.atan2(sin_h, cos_h) / (2.0 * math.pi)) % 1.0
    avg_s = s_sum / w_sum

    # Clamp saturation & value into deep luxury glass tones (deep burgundy, abyss blue, olive ink, dark gold).
    bg_s = max(0.28, min(0.50, avg_s * 0.72))
    bg_v = 0.125
    glow_s = max(0.36, min(0.58, avg_s * 0.82))
    glow_v = 0.46
    acc_s = max(0.38, min(0.58, avg_s * 0.85))
    acc_v = 0.92

    def _hsv_rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
        rf, gf, bf = colorsys.hsv_to_rgb(h, s, v)
        return (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255)))

    sampled_bg = _hsv_rgb(hue, bg_s, bg_v)
    sampled_glow = _hsv_rgb(hue, glow_s, glow_v)
    sampled_accent = _hsv_rgb(hue, acc_s, acc_v)

    # Blend gently with curated theme tint (75% poster color + 25% theme anchor) for harmonious balance.
    deep_bg = _blend_rgb(sampled_bg, theme.dark_bg, 0.25)
    deep_glow = _blend_rgb(sampled_glow, theme.dark_glow, 0.25)
    luminous_accent = theme.accent if theme.gold_title else _blend_rgb(sampled_accent, theme.accent, 0.20)
    return deep_bg, deep_glow, luminous_accent


def _make_liquid_glass_bg_2x(
    lead_image: Image.Image | None,
    theme: PosterTheme,
) -> tuple[Image.Image, tuple[int, int, int], tuple[int, int, int]]:
    """Deep, low-saturation liquid-glass atmosphere backdrop sampled from the lead poster."""
    deep_bg, glow_rgb, accent_rgb = _extract_poster_glass_palette(lead_image, theme)
    dr, dg, db = deep_bg
    deep_top = (min(255, dr + 14), min(255, dg + 14), min(255, db + 15), 255)
    deep_mid = (dr, dg, db, 255)
    deep_bot = (max(6, dr - 10), max(6, dg - 10), max(8, db - 10), 255)

    base = _vertical_gradient(
        _CANVAS_W,
        _CANVAS_H,
        [
            (0.0, deep_top),
            (0.48, deep_mid),
            (1.0, deep_bot),
        ],
    )

    if lead_image is not None:
        # Preserve lead poster blurred color atmosphere while keeping tones deep and sophisticated.
        ambient = _fit_cover(lead_image, _CANVAS_W // 4, _CANVAS_H // 4).filter(
            ImageFilter.GaussianBlur(radius=30)
        )
        ambient = ImageEnhance.Color(ambient).enhance(0.84)
        ambient = ImageEnhance.Brightness(ambient).enhance(0.44)
        ambient = ambient.resize((_CANVAS_W, _CANVAS_H), Image.Resampling.BICUBIC).convert("RGBA")
        ambient.putalpha(96)
        base = Image.alpha_composite(base, ambient)

    # Rich deep color blooms matching the sampled poster hue
    base = Image.alpha_composite(
        base,
        _make_radial_glow(
            (_CANVAS_W, _CANVAS_H),
            (_CANVAS_W * 0.28, _CANVAS_H * 0.10),
            _CANVAS_W * 1.12,
            glow_rgb,
            136,
        ),
    )
    base = Image.alpha_composite(
        base,
        _make_radial_glow(
            (_CANVAS_W, _CANVAS_H),
            (_CANVAS_W * 0.88, _CANVAS_H * 0.78),
            _CANVAS_W * 0.90,
            glow_rgb,
            56,
        ),
    )

    # Soft liquid-glass surface specular sheen (gentle top-left glaze + subtle top edge glaze)
    base = Image.alpha_composite(
        base,
        _make_radial_glow(
            (_CANVAS_W, _CANVAS_H),
            (_CANVAS_W * 0.18, _CANVAS_H * 0.02),
            _CANVAS_W * 0.95,
            (255, 255, 255),
            28,
        ),
    )
    top_glaze = _vertical_gradient(
        _CANVAS_W,
        _CANVAS_H,
        [
            (0.0, (255, 255, 255, 34)),
            (0.008, (255, 255, 255, 18)),
            (0.09, (255, 255, 255, 6)),
            (0.24, (255, 255, 255, 0)),
            (0.96, (255, 255, 255, 0)),
            (1.0, (255, 255, 255, 14)),
        ],
    )
    base = Image.alpha_composite(base, top_glaze)

    # Deepen bottom for crisp glass panel separation
    depth_scrim = _vertical_gradient(
        _CANVAS_W,
        _CANVAS_H,
        [
            (0.0, (0, 0, 0, 12)),
            (0.36, (0, 0, 0, 28)),
            (0.75, (4, 6, 10, 102)),
            (1.0, (4, 5, 9, 162)),
        ],
    )
    return Image.alpha_composite(base, depth_scrim), glow_rgb, accent_rgb


def _composite_liquid_glass_surface(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int,
    tint_rgba: tuple[int, int, int, int],
    blur_radius: int = 26,
    border_alpha: int = 28,
    top_rim_alpha: int = 86,
    sheen_alpha: int = 24,
    brighten: float = 1.04,
    shadow: bool = True,
    shadow_alpha: int = 96,
    shadow_blur: int = 34,
    shadow_offset_y: int = 18,
) -> Image.Image:
    """Composite a true backdrop-blurred Liquid Glass surface with specular rim and soft elevation."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w <= 2 or h <= 2:
        return canvas

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)

    # 1. Soft elevated shadow underneath
    if shadow:
        pad = shadow_blur * 2 + 24
        sh = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        sh.paste((0, 0, 0, shadow_alpha), (pad, pad + shadow_offset_y), mask)
        sh = sh.filter(ImageFilter.GaussianBlur(radius=shadow_blur))

        sh_c = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        sh_c.paste((0, 0, 0, int(shadow_alpha * 0.65)), (pad, pad + max(4, shadow_offset_y // 3)), mask)
        sh_c = sh_c.filter(ImageFilter.GaussianBlur(radius=max(6, shadow_blur // 3)))
        sh = Image.alpha_composite(sh, sh_c)

        sh_full = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        sh_full.paste(sh, (x0 - pad, y0 - pad))
        canvas = Image.alpha_composite(canvas, sh_full)

    # 2. Local backdrop blur with padded crop so blur edges stay clean
    bpad = blur_radius * 2
    cx0, cy0 = max(0, x0 - bpad), max(0, y0 - bpad)
    cx1, cy1 = min(canvas.width, x1 + bpad), min(canvas.height, y1 + bpad)
    backdrop = canvas.crop((cx0, cy0, cx1, cy1)).convert("RGB")
    backdrop = backdrop.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    if brighten != 1.0:
        backdrop = ImageEnhance.Brightness(backdrop).enhance(brighten)
    backdrop = ImageEnhance.Color(backdrop).enhance(1.12)
    cropped = backdrop.crop((x0 - cx0, y0 - cy0, x0 - cx0 + w, y0 - cy0 + h)).convert("RGBA")

    # 3. Translucent glass tint + subtle glossy top gradient sheen
    tint_layer = Image.new("RGBA", (w, h), tint_rgba)
    glass = Image.alpha_composite(cropped, tint_layer)

    if sheen_alpha > 0:
        sheen = _vertical_gradient(
            w,
            h,
            [
                (0.0, (255, 255, 255, sheen_alpha)),
                (0.28, (255, 255, 255, max(0, sheen_alpha // 3))),
                (0.55, (255, 255, 255, 0)),
                (1.0, (255, 255, 255, max(0, sheen_alpha // 5))),
            ],
        )
        glass = Image.alpha_composite(glass, sheen)
        # Diagonal glass glint from top-left
        glint = _make_radial_glow(
            (w, h),
            (w * 0.22, h * 0.0),
            max(w, h) * 0.72,
            (255, 255, 255),
            max(10, sheen_alpha),
        )
        glass = Image.alpha_composite(glass, glint)

    # 4. Crisp 1px@1x (2px@2x) translucent border + top specular rim highlight
    rim_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(rim_layer).rounded_rectangle(
        (1, 1, w - 2, h - 2),
        radius=max(1, radius - 1),
        outline=(255, 255, 255, border_alpha),
        width=2,
    )
    if top_rim_alpha > 0:
        # Bright specular top edge fading smoothly down the sides for real glass thickness
        top_edge = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(top_edge).rounded_rectangle(
            (1, 1, w - 2, h - 2),
            radius=max(1, radius - 1),
            outline=(255, 255, 255, top_rim_alpha),
            width=2,
        )
        fade_mask = _vertical_gradient(
            w,
            h,
            [
                (0.0, (255, 255, 255, 255)),
                (0.18, (255, 255, 255, 115)),
                (0.45, (255, 255, 255, 0)),
                (0.84, (255, 255, 255, 0)),
                (1.0, (255, 255, 255, 65)),
            ],
        ).split()[3]
        top_alpha = ImageChops.multiply(top_edge.split()[3], fade_mask)
        top_edge.putalpha(top_alpha)
        rim_layer = Image.alpha_composite(rim_layer, top_edge)

    glass = Image.alpha_composite(glass, rim_layer)

    clipped = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    clipped.paste(glass, (0, 0), mask)
    full = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    full.paste(clipped, (x0, y0))
    return Image.alpha_composite(canvas, full)


def _draw_hairline_divider_2x(
    canvas: Image.Image,
    x0: int,
    x1: int,
    y: int,
    *,
    peak_alpha: int = 28,
) -> Image.Image:
    """Draw a 0.5px@1x (1px@2x) horizontal hairline that softly fades at both ends."""
    length = max(2, x1 - x0)
    line = Image.new("RGBA", (length, 1), (0, 0, 0, 0))
    px = line.load()
    fade_span = max(1, int(length * 0.08))
    for i in range(length):
        if i < fade_span:
            factor = i / fade_span
        elif i >= length - fade_span:
            factor = (length - 1 - i) / fade_span
        else:
            factor = 1.0
        px[i, 0] = (255, 255, 255, int(round(peak_alpha * factor)))
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(line, (x0, y))
    return Image.alpha_composite(canvas, layer)


def _make_metallic_rank_badge_2x(rank: int, size: int = 62) -> Image.Image:
    """Render a Gold/Silver/Bronze metallic rank badge with diagonal sheen and optical centering."""
    palettes = {
        1: ((255, 236, 174), (232, 182, 78), (176, 122, 34), (44, 28, 6)),
        2: ((248, 252, 255), (200, 210, 224), (138, 150, 170), (24, 30, 40)),
        3: ((250, 206, 168), (208, 138, 88), (146, 82, 46), (44, 20, 8)),
    }
    c_hi, c_mid, c_lo, text_rgb = palettes.get(rank, palettes[3])

    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = grad.load()
    denom = max(1.0, (size - 1) * 1.0)
    for y in range(size):
        ny = y / denom
        for x in range(size):
            nx = x / denom
            t = max(0.0, min(1.0, 0.58 * nx + 0.42 * ny))
            if t < 0.5:
                u = t * 2.0
                rgb = _blend_rgb(c_hi, c_mid, u)
            else:
                u = (t - 0.5) * 2.0
                rgb = _blend_rgb(c_mid, c_lo, u)
            px[x, y] = (*rgb, 255)

    # Diagonal metallic specular glint across top-left corner
    glint = _make_radial_glow((size, size), (size * 0.24, size * 0.14), size * 0.72, (255, 255, 255), 95)
    grad = Image.alpha_composite(grad, glint)

    radius = max(12, int(round(size * 0.25)))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)

    badge = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    badge.paste(grad, (0, 0), mask)

    # Crisp specular top rim + subtle metallic outline
    rim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(rim).rounded_rectangle(
        (1, 1, size - 2, size - 2),
        radius=max(1, radius - 1),
        outline=(255, 255, 255, 115),
        width=2,
    )
    badge = Image.alpha_composite(badge, rim)

    draw = ImageDraw.Draw(badge)
    font = _load_font(max(28, int(round(size * 0.62))), bold=True, family="latin")
    # Subtle embossed highlight underneath + centered dark engraved numeral
    _draw_optical_centered(draw, size / 2.0, size / 2.0 + 1.5, str(rank), font, (255, 255, 255, 72))
    _draw_optical_centered(draw, size / 2.0, size / 2.0, str(rank), font, (*text_rgb, 245))
    return badge


def _draw_five_point_star(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    outer_r: float,
    fill: tuple[int, int, int, int],
) -> None:
    """Draw a crisp 5-point vector star at 2x supersampling."""
    inner_r = outer_r * 0.43
    pts: list[tuple[float, float]] = []
    for i in range(10):
        angle = -math.pi / 2.0 + i * math.pi / 5.0
        r = outer_r if i % 2 == 0 else inner_r
        pts.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    draw.polygon(pts, fill=fill)


# ---------- 三套高定渲染器 ----------


def _render_douban_list(theme: PosterTheme, entries: list[PosterEntry]) -> Image.Image:
    """Style A (Apple TV / iOS Liquid Glass edition): Deep liquid glass card with metallic top-3 list."""
    shown = entries[:3]
    canvas, glow_rgb, accent_rgb = _make_liquid_glass_bg_2x(_first_valid_image(shown), theme)

    pad_x = 64
    max_content_w = _CANVAS_W - pad_x * 2

    # 1. Top Liquid Glass pill badge (1.5x readable typography + true backdrop blur + optical center)
    badge_size = 54
    f_badge = _load_font(badge_size, bold=False, family="sans")
    bx0_t, _, bx1_t, _ = _measure_tracked(theme.badge, f_badge, tracking=2)
    while (bx1_t - bx0_t) + 76 > max_content_w and badge_size > 38:
        badge_size -= 2
        f_badge = _load_font(badge_size, bold=False, family="sans")
        bx0_t, _, bx1_t, _ = _measure_tracked(theme.badge, f_badge, tracking=2)
    pill_w = int(round(bx1_t - bx0_t)) + 76
    pill_h = 94
    pill_x0, pill_y0 = pad_x, 68
    pill_tint = (*_blend_rgb(glow_rgb, (255, 255, 255), 0.25), 42)
    canvas = _composite_liquid_glass_surface(
        canvas,
        (pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h),
        radius=pill_h // 2,
        tint_rgba=pill_tint,
        blur_radius=20,
        border_alpha=46,
        top_rim_alpha=125,
        sheen_alpha=36,
        brighten=1.14,
        shadow=True,
        shadow_alpha=58,
        shadow_blur=18,
        shadow_offset_y=8,
    )
    draw = ImageDraw.Draw(canvas)
    badge_text_color = (*_blend_rgb(accent_rgb, (255, 255, 255), 0.45), 245)
    _draw_optical_centered(
        draw,
        pill_x0 + pill_w / 2.0,
        pill_y0 + pill_h / 2.0,
        theme.badge,
        f_badge,
        badge_text_color,
        tracking=2,
        stroke_width=1,
    )

    # 2. Bold large title (~1.4x-1.5x) + crisp readable subtitle (1.5x) + glowing accent bar
    f_title = _fit_title_font(theme.title, 174, max_content_w, min_size=110)
    title_color = (
        (*_blend_rgb(accent_rgb, (255, 246, 224), 0.35), 255)
        if theme.gold_title
        else (248, 250, 254, 252)
    )
    title_shadow = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (0, 0, 0, 0))
    _draw_optical_left(
        ImageDraw.Draw(title_shadow),
        pad_x,
        282,
        theme.title,
        f_title,
        (0, 0, 0, 88),
    )
    title_shadow = title_shadow.filter(ImageFilter.GaussianBlur(radius=14))
    canvas = Image.alpha_composite(canvas, title_shadow)
    draw = ImageDraw.Draw(canvas)
    _draw_optical_left(draw, pad_x, 274, theme.title, f_title, title_color)

    sub_size = 62
    f_sub = _load_font(sub_size, bold=False, family="sans")
    sx0_t, _, sx1_t, _ = _measure_tracked(theme.subtitle, f_sub, tracking=1)
    while (sx1_t - sx0_t) > max_content_w and sub_size > 44:
        sub_size -= 2
        f_sub = _load_font(sub_size, bold=False, family="sans")
        sx0_t, _, sx1_t, _ = _measure_tracked(theme.subtitle, f_sub, tracking=1)
    _draw_optical_left(draw, pad_x + 2, 416, theme.subtitle, f_sub, (235, 240, 248, 162), tracking=1)

    # Subtle glowing accent underline bar (same hue luminous accent derived from card palette)
    bar_x0, bar_y0, bar_w, bar_h = pad_x + 2, 476, 128, 10
    bar_glow = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (0, 0, 0, 0))
    ImageDraw.Draw(bar_glow).rounded_rectangle(
        (bar_x0 - 4, bar_y0 - 4, bar_x0 + bar_w + 4, bar_y0 + bar_h + 4),
        radius=9,
        fill=(*accent_rgb, 118),
    )
    bar_glow = bar_glow.filter(ImageFilter.GaussianBlur(radius=12))
    canvas = Image.alpha_composite(canvas, bar_glow)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + bar_h),
        radius=bar_h // 2,
        fill=(*accent_rgb, 244),
    )

    # 3. Embedded Liquid Glass chart panel (dark translucent + 1px 10% white rim + soft shadow)
    px0, py0, px1, py1 = 44, 524, _CANVAS_W - 44, _CANVAS_H - 44
    canvas = _composite_liquid_glass_surface(
        canvas,
        (px0, py0, px1, py1),
        radius=52,
        tint_rgba=(8, 10, 16, 142),
        blur_radius=30,
        border_alpha=26,  # ~10% white 1px@1x border
        top_rim_alpha=78,
        sheen_alpha=20,
        brighten=0.98,
        shadow=True,
        shadow_alpha=112,
        shadow_blur=36,
        shadow_offset_y=20,
    )
    draw = ImageDraw.Draw(canvas)

    if not shown:
        f_empty = _load_font(68, bold=False, family="sans")
        _draw_optical_centered(
            draw,
            _CANVAS_W / 2.0,
            (py0 + py1) / 2.0,
            "精选高分片单同步中",
            f_empty,
            (235, 240, 248, 176),
        )
        final = _add_film_grain(canvas.convert("RGB"), amount=4, seed=17)
        return final.resize((POSTER_WIDTH, POSTER_HEIGHT), Image.Resampling.LANCZOS)

    # 4. Top-3 rows inside glass panel: 1.5x readable typography, uniform radii, 0.5px hairlines
    panel_pad_y = 32
    inner_h = (py1 - py0) - panel_pad_y * 2
    row_slot_h = inner_h / max(1, len(shown))
    thumb_w, thumb_h = 188, 282
    thumb_x = px0 + 36
    text_x = thumb_x + thumb_w + 38
    max_tw = (px1 - 38) - text_x

    # Medium weight feel for titles via Regular + 1px@2x (=0.5px@1x) same-color stroke
    f_name = _load_font(86, bold=False, family="sans")
    f_score = _load_font(70, bold=True, family="latin")
    f_year = _load_font(62, bold=False, family="latin")
    gold_star_rgb = (246, 198, 92, 252)
    year_gray_rgb = (182, 190, 204, 165)

    for idx, entry in enumerate(shown):
        row_cy = py0 + panel_pad_y + row_slot_h * (idx + 0.5)
        thumb_y = int(round(row_cy - thumb_h / 2.0))

        # 0.5px@1x (1px@2x) low-opacity fading divider between rows
        if idx > 0:
            div_y = int(round(py0 + panel_pad_y + row_slot_h * idx))
            canvas = _draw_hairline_divider_2x(canvas, px0 + 36, px1 - 36, div_y, peak_alpha=28)

        # Uniform rounded poster thumbnail with subtle elevation shadow & glass rim
        raw_img = _open_image_safe(entry.image_bytes) or _placeholder_poster(
            thumb_w, thumb_h, theme.tint, theme.accent, entry.rank
        )
        thumb = _rounded_poster_card(
            raw_img,
            thumb_w,
            thumb_h,
            radius=26,
            border_rgba=(255, 255, 255, 42),
        )
        _paste_card_with_shadow(
            canvas,
            thumb,
            cx=thumb_x + thumb_w // 2,
            cy=thumb_y + thumb_h // 2,
            shadow_alpha=110,
            shadow_blur=18,
            shadow_offset=(0, 12),
        )

        # Gold / Silver / Bronze metallic rank badge at top-left of thumbnail
        badge = _make_metallic_rank_badge_2x(entry.rank, size=76)
        badge_x = thumb_x + 8
        badge_y = thumb_y + 8
        # Soft drop shadow under badge so it sits crisply above bright posters
        b_sh = Image.new("RGBA", (badge.width + 24, badge.height + 24), (0, 0, 0, 0))
        b_sh.paste((0, 0, 0, 120), (12, 16), badge.split()[3])
        b_sh = b_sh.filter(ImageFilter.GaussianBlur(radius=6))
        canvas.alpha_composite(b_sh, (badge_x - 12, badge_y - 12))
        canvas.alpha_composite(badge, (badge_x, badge_y))

        draw = ImageDraw.Draw(canvas)

        # Vertical pair centered cleanly on row_cy: title above, ★ rating · year below
        title_cy = row_cy - 58
        meta_cy = row_cy + 62

        name_txt = _truncate_text(entry.title, f_name, max_tw)
        _draw_optical_left(
            draw,
            text_x,
            title_cy,
            name_txt,
            f_name,
            (246, 248, 253, 248),
            stroke_width=1,
        )

        rating_val = float(entry.rating or 0.0)
        if rating_val > 0:
            star_r = 26.0
            _draw_five_point_star(draw, text_x + star_r, meta_cy - 1, star_r, gold_star_rgb)
            score_box = _draw_optical_left(
                draw,
                text_x + star_r * 2 + 16,
                meta_cy,
                f"{rating_val:.1f}",
                f_score,
                gold_star_rgb,
            )
            cursor_x = score_box[2]
        else:
            fallback_font = _load_font(60, bold=False, family="sans")
            score_box = _draw_optical_left(
                draw,
                text_x,
                meta_cy,
                "豆瓣精选",
                fallback_font,
                gold_star_rgb,
            )
            cursor_x = score_box[2]

        if entry.year:
            dot_box = _draw_optical_left(
                draw,
                cursor_x + 26,
                meta_cy,
                "·",
                f_year,
                (182, 190, 204, 115),
            )
            _draw_optical_left(
                draw,
                dot_box[2] + 24,
                meta_cy,
                str(entry.year),
                f_year,
                year_gray_rgb,
            )

    # Subtle outer glass rim sheen on the card perimeter (top edge catches light)
    card_rim = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (0, 0, 0, 0))
    ImageDraw.Draw(card_rim).rectangle((1, 1, _CANVAS_W - 2, _CANVAS_H - 2), outline=(255, 255, 255, 36), width=2)
    rim_fade = _vertical_gradient(
        _CANVAS_W,
        _CANVAS_H,
        [
            (0.0, (255, 255, 255, 255)),
            (0.22, (255, 255, 255, 90)),
            (0.60, (255, 255, 255, 25)),
            (1.0, (255, 255, 255, 0)),
        ],
    ).split()[3]
    card_rim.putalpha(ImageChops.multiply(card_rim.split()[3], rim_fade))
    canvas = Image.alpha_composite(canvas, card_rim)

    final = _add_film_grain(canvas.convert("RGB"), amount=4, seed=17)
    return final.resize((POSTER_WIDTH, POSTER_HEIGHT), Image.Resampling.LANCZOS)


def _render_douban_stack(theme: PosterTheme, entries: list[PosterEntry]) -> Image.Image:
    """Style B (new gallery design): Cinema gallery card with optical centered title and fanned top-3 posters."""
    shown = entries[:3]
    p1 = _first_valid_image(shown)

    base = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (*theme.dark_bg, 255))
    if p1 is not None:
        ambient = _fit_cover(p1, _CANVAS_W // 4, _CANVAS_H // 4).filter(ImageFilter.GaussianBlur(28))
        ambient = ImageEnhance.Brightness(ImageEnhance.Color(ambient).enhance(0.85)).enhance(0.45)
        ambient = ambient.resize((_CANVAS_W, _CANVAS_H), Image.Resampling.BICUBIC).convert("RGBA")
        ambient.putalpha(62)
        base = Image.alpha_composite(base, ambient)

    glow_color = (
        _blend_rgb(theme.dark_glow, _extract_soft_color(p1, theme.dark_glow), 0.25)
        if p1 is not None
        else theme.dark_glow
    )
    base = Image.alpha_composite(
        base,
        _make_radial_glow((_CANVAS_W, _CANVAS_H), (_CANVAS_W * 0.5, _CANVAS_H * 0.14), _CANVAS_W * 1.15, glow_color, 138),
    )
    base = Image.alpha_composite(
        base,
        _make_radial_glow((_CANVAS_W, _CANVAS_H), (_CANVAS_W * 0.5, _CANVAS_H * 0.72), _CANVAS_W * 0.85, glow_color, 55),
    )
    base = Image.alpha_composite(
        base,
        _vertical_gradient(
            _CANVAS_W,
            _CANVAS_H,
            [
                (0.0, (*theme.dark_bg, 55)),
                (0.35, (*theme.dark_bg, 12)),
                (0.76, (*theme.dark_bg, 85)),
                (1.0, (10, 10, 13, 210)),
            ],
        ),
    )

    draw = ImageDraw.Draw(base)
    f_eye = _load_font(27, bold=False, family="latin")
    f_title = _fit_title_font(theme.title, 114, _CANVAS_W - 170, family="sans", min_size=76, tracking=2)

    eye_color = (*_blend_rgb(theme.accent, (255, 255, 255), 0.35), 185)
    _draw_optical_centered(draw, _CANVAS_W / 2.0, 224, theme.eyebrow_en, f_eye, eye_color, tracking=10)
    title_color = (*theme.accent, 252) if theme.gold_title else (248, 249, 252, 252)
    _draw_optical_centered(draw, _CANVAS_W / 2.0, 368, theme.title, f_title, title_color, tracking=2)

    def _entry_img(entry: PosterEntry, pw: int, ph: int) -> Image.Image:
        return _open_image_safe(entry.image_bytes) or _placeholder_poster(
            pw, ph, theme.tint, theme.accent, entry.rank
        )

    center_y = 1170
    if len(shown) >= 3:
        side_w, side_h = 420, 630
        main_w, main_h = 530, 795
        c2 = _rounded_poster_card(_entry_img(shown[1], side_w, side_h), side_w, side_h, radius=36, border_rgba=(255, 255, 255, 44), brightness=0.80)
        _paste_card_with_shadow(base, c2, cx=int(_CANVAS_W * 0.26), cy=center_y + 44, angle=9.0, shadow_alpha=125, shadow_blur=42)
        c3 = _rounded_poster_card(_entry_img(shown[2], side_w, side_h), side_w, side_h, radius=36, border_rgba=(255, 255, 255, 44), brightness=0.80)
        _paste_card_with_shadow(base, c3, cx=int(_CANVAS_W * 0.74), cy=center_y + 44, angle=-9.0, shadow_alpha=125, shadow_blur=42)
        c1 = _rounded_poster_card(_entry_img(shown[0], main_w, main_h), main_w, main_h, radius=42, border_rgba=(255, 255, 255, 82), brightness=1.02)
        _paste_card_with_shadow(base, c1, cx=int(_CANVAS_W * 0.50), cy=center_y - 12, angle=0.0, shadow_alpha=170, shadow_blur=56, shadow_offset=(0, 34))
    elif len(shown) == 2:
        side_w, side_h = 440, 660
        main_w, main_h = 520, 780
        c2 = _rounded_poster_card(_entry_img(shown[1], side_w, side_h), side_w, side_h, radius=36, border_rgba=(255, 255, 255, 44), brightness=0.86)
        _paste_card_with_shadow(base, c2, cx=int(_CANVAS_W * 0.68), cy=center_y + 28, angle=-7.0, shadow_alpha=125, shadow_blur=42)
        c1 = _rounded_poster_card(_entry_img(shown[0], main_w, main_h), main_w, main_h, radius=42, border_rgba=(255, 255, 255, 82), brightness=1.02)
        _paste_card_with_shadow(base, c1, cx=int(_CANVAS_W * 0.40), cy=center_y - 10, angle=3.5, shadow_alpha=165, shadow_blur=54, shadow_offset=(0, 32))
    elif len(shown) == 1:
        main_w, main_h = 560, 840
        c1 = _rounded_poster_card(_entry_img(shown[0], main_w, main_h), main_w, main_h, radius=42, border_rgba=(255, 255, 255, 82), brightness=1.02)
        _paste_card_with_shadow(base, c1, cx=int(_CANVAS_W * 0.50), cy=center_y - 10, angle=0.0, shadow_alpha=170, shadow_blur=56, shadow_offset=(0, 34))
    else:
        f_empty = _load_font(48, bold=False)
        _draw_optical_centered(draw, _CANVAS_W / 2.0, center_y, theme.subtitle, f_empty, (235, 238, 245, 165))

    final = _add_film_grain(base.convert("RGB"), amount=5, seed=11)
    return final.resize((POSTER_WIDTH, POSTER_HEIGHT), Image.Resampling.LANCZOS)


def _render_douban_minimal(theme: PosterTheme, entries: list[PosterEntry]) -> Image.Image:
    """Style C (new editorial magazine design): Full-bleed lead poster + smooth dark scrim + Noto Serif title."""
    shown = entries[:3]
    p1 = _first_valid_image(shown)

    if p1 is not None:
        bg = _fit_cover(p1, _CANVAS_W, _CANVAS_H)
        bg = ImageEnhance.Color(ImageEnhance.Contrast(bg).enhance(1.05)).enhance(0.92)
        base = bg.convert("RGBA")
    else:
        base = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (*theme.dark_bg, 255))
        base = Image.alpha_composite(
            base,
            _make_radial_glow((_CANVAS_W, _CANVAS_H), (_CANVAS_W * 0.5, _CANVAS_H * 0.25), _CANVAS_W * 1.1, theme.dark_glow, 155),
        )

    dr, dg, db = theme.dark_bg
    deep = (max(6, dr - 8), max(6, dg - 8), max(8, db - 8))
    grad = _vertical_gradient(
        _CANVAS_W,
        _CANVAS_H,
        [
            (0.00, (*deep, 30)),
            (0.40, (*deep, 0)),
            (0.55, (*deep, 165)),
            (0.67, (*deep, 245)),
            (0.76, (*deep, 255)),
            (1.00, (*deep, 255)),
        ],
    )
    base = Image.alpha_composite(base, grad)
    base = Image.alpha_composite(
        base,
        _make_radial_glow((_CANVAS_W, _CANVAS_H), (_CANVAS_W * 0.16, _CANVAS_H * 0.88), _CANVAS_W * 0.90, theme.dark_glow, 78),
    )

    draw = ImageDraw.Draw(base)
    pad_x = 96

    accent_bar_y = 1280
    draw.rectangle((pad_x, accent_bar_y, pad_x + 60, accent_bar_y + 5), fill=(*theme.accent, 235))
    f_eye = _load_font(26, bold=False, family="latin")
    _draw_optical_left(draw, pad_x + 84, accent_bar_y + 2, theme.eyebrow_en, f_eye, (*theme.accent, 215), tracking=8)

    f_title = _fit_title_font(theme.title, 128, _CANVAS_W - pad_x * 2, family="serif", min_size=82, tracking=2)
    title_color = (
        (*_blend_rgb(theme.accent, (255, 248, 232), 0.45), 255)
        if theme.gold_title
        else (250, 250, 252, 255)
    )
    _draw_optical_left(draw, pad_x, 1430, theme.title, f_title, title_color, tracking=2)

    draw.line((pad_x, 1554, _CANVAS_W - pad_x, 1554), fill=(255, 255, 255, 36), width=2)

    f_sub = _load_font(36, bold=False, family="sans")
    titles = [entry.title.strip() for entry in shown if entry.title.strip()]
    line = "  /  ".join(titles) if titles else theme.subtitle
    line = _truncate_text(line, f_sub, _CANVAS_W - pad_x * 2)
    _draw_optical_left(draw, pad_x, 1632, line, f_sub, (226, 230, 238, 200))

    final = _add_film_grain(base.convert("RGB"), amount=5, seed=22)
    return final.resize((POSTER_WIDTH, POSTER_HEIGHT), Image.Resampling.LANCZOS)


def render_collection_poster(
    *,
    chart_key: str,
    chart_name: str,
    style: str,
    entries: list[PosterEntry],
) -> bytes:
    """Render a 600x900 Douban-styled vertical JPEG poster for an Emby BoxSet collection."""
    normalized = normalize_poster_style(style)
    if normalized == "emby_native":
        raise ValueError("emby_native style uses Emby native collage and does not render a custom poster")

    theme = get_poster_theme(chart_key, fallback_name=chart_name)
    if normalized == "douban_stack":
        img = _render_douban_stack(theme, entries)
    elif normalized == "douban_minimal":
        img = _render_douban_minimal(theme, entries)
    else:
        img = _render_douban_list(theme, entries)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True, progressive=True)
    return buf.getvalue()


def compute_poster_fingerprint(
    *,
    chart_key: str,
    style: str,
    entries: list[PosterEntry],
) -> str:
    """Compute a stable SHA256 fingerprint for idempotent poster upload."""
    payload = {
        "v": POSTER_RENDER_VERSION,
        "chart_key": chart_key,
        "style": normalize_poster_style(style),
        "entries": [
            {
                "rank": entry.rank,
                "title": entry.title,
                "rating": round(float(entry.rating or 0.0), 1),
                "year": entry.year,
                "source_key": entry.source_key,
            }
            for entry in entries[:3]
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_wish_default_poster_fingerprint(fingerprint: str | None) -> bool:
    """Return True if a stored fingerprint corresponds to the empty Douban Wish default poster."""
    return str(fingerprint or "").startswith(WISH_DEFAULT_POSTER_FINGERPRINT_PREFIX)


def compute_wish_default_poster_fingerprint(collection_name: str = "豆瓣想看") -> str:
    """Compute a stable prefixed fingerprint for the empty Douban Wish default cover."""
    cleaned_name = str(collection_name or "").strip() or "豆瓣想看"
    payload = {
        "v": WISH_DEFAULT_POSTER_VERSION,
        "render_v": POSTER_RENDER_VERSION,
        "kind": "douban_wish_default",
        "title": cleaned_name,
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return f"{WISH_DEFAULT_POSTER_FINGERPRINT_PREFIX}{digest}"


def _draw_wish_bookmark_emblem(
    canvas: Image.Image,
    cx: float,
    cy: float,
    *,
    glow_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
) -> Image.Image:
    """Composite a luminous liquid-glass bookmark & star emblem for empty Wish covers."""
    emblem_size = 248
    half = emblem_size // 2
    ex0, ey0 = int(round(cx - half)), int(round(cy - half))
    ex1, ey1 = ex0 + emblem_size, ey0 + emblem_size

    # Ambient emerald halo behind the emblem medallion
    canvas = Image.alpha_composite(
        canvas,
        _make_radial_glow(
            (_CANVAS_W, _CANVAS_H),
            (cx, cy),
            260.0,
            accent_rgb,
            72,
        ),
    )
    canvas = _composite_liquid_glass_surface(
        canvas,
        (ex0, ey0, ex1, ey1),
        radius=68,
        tint_rgba=(*_blend_rgb(glow_rgb, (255, 255, 255), 0.16), 72),
        blur_radius=18,
        border_alpha=56,
        top_rim_alpha=138,
        sheen_alpha=44,
        brighten=1.16,
        shadow=True,
        shadow_alpha=92,
        shadow_blur=26,
        shadow_offset_y=14,
    )

    draw = ImageDraw.Draw(canvas)
    # Crisp bookmark ribbon silhouette centered in medallion
    bm_w = 104
    bm_h = 132
    bx0 = cx - bm_w / 2.0
    bx1 = cx + bm_w / 2.0
    by0 = cy - bm_h / 2.0 + 4
    by1 = cy + bm_h / 2.0 + 4
    notch_y = by1 - 30
    bookmark_pts = [
        (bx0, by0 + 16),
        (bx0 + 16, by0),
        (bx1 - 16, by0),
        (bx1, by0 + 16),
        (bx1, by1),
        (cx, notch_y),
        (bx0, by1),
    ]
    bm_fill = (*_blend_rgb(accent_rgb, (255, 255, 255), 0.18), 52)
    bm_outline = (*_blend_rgb(accent_rgb, (255, 255, 255), 0.45), 235)
    draw.polygon(bookmark_pts, fill=bm_fill)
    draw.line(bookmark_pts + [bookmark_pts[0]], fill=bm_outline, width=6, joint="curve")

    # Five-point star centered inside the bookmark
    _draw_five_point_star(
        draw,
        cx,
        by0 + 50,
        24.0,
        (*_blend_rgb(accent_rgb, (255, 255, 255), 0.50), 248),
    )
    return canvas


def _render_douban_wish_default_image(collection_name: str = "豆瓣想看") -> Image.Image:
    """Render a 600x900 emerald liquid-glass default cover for an empty Douban Wish collection."""
    base_theme = DOUBAN_POSTER_THEMES["douban_wish"]
    title = str(collection_name or "").strip() or base_theme.title
    theme = PosterTheme(
        badge=base_theme.badge,
        eyebrow_en=base_theme.eyebrow_en,
        title=title,
        subtitle=base_theme.subtitle,
        tint=base_theme.tint,
        accent=base_theme.accent,
        dark_bg=base_theme.dark_bg,
        dark_glow=base_theme.dark_glow,
        gold_title=base_theme.gold_title,
    )

    canvas, glow_rgb, accent_rgb = _make_liquid_glass_bg_2x(None, theme)
    # Extra soft emerald sheen in center-lower quadrant for empty-state balance
    canvas = Image.alpha_composite(
        canvas,
        _make_radial_glow(
            (_CANVAS_W, _CANVAS_H),
            (_CANVAS_W * 0.5, _CANVAS_H * 0.60),
            _CANVAS_W * 0.82,
            accent_rgb,
            42,
        ),
    )

    pad_x = 64
    max_content_w = _CANVAS_W - pad_x * 2

    # 1. Top Liquid Glass pill badge
    badge_size = 52
    f_badge = _load_font(badge_size, bold=False, family="sans")
    bx0_t, _, bx1_t, _ = _measure_tracked(theme.badge, f_badge, tracking=2)
    while (bx1_t - bx0_t) + 76 > max_content_w and badge_size > 36:
        badge_size -= 2
        f_badge = _load_font(badge_size, bold=False, family="sans")
        bx0_t, _, bx1_t, _ = _measure_tracked(theme.badge, f_badge, tracking=2)
    pill_w = int(round(bx1_t - bx0_t)) + 76
    pill_h = 92
    pill_x0, pill_y0 = pad_x, 68
    pill_tint = (*_blend_rgb(glow_rgb, (255, 255, 255), 0.25), 48)
    canvas = _composite_liquid_glass_surface(
        canvas,
        (pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h),
        radius=pill_h // 2,
        tint_rgba=pill_tint,
        blur_radius=20,
        border_alpha=48,
        top_rim_alpha=128,
        sheen_alpha=38,
        brighten=1.15,
        shadow=True,
        shadow_alpha=58,
        shadow_blur=18,
        shadow_offset_y=8,
    )
    draw = ImageDraw.Draw(canvas)
    badge_text_color = (*_blend_rgb(accent_rgb, (255, 255, 255), 0.45), 248)
    _draw_optical_centered(
        draw,
        pill_x0 + pill_w / 2.0,
        pill_y0 + pill_h / 2.0,
        theme.badge,
        f_badge,
        badge_text_color,
        tracking=2,
        stroke_width=1,
    )

    # 2. Bold large title + subtitle + glowing accent bar
    f_title = _fit_title_font(theme.title, 174, max_content_w, min_size=104)
    title_shadow = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (0, 0, 0, 0))
    _draw_optical_left(
        ImageDraw.Draw(title_shadow),
        pad_x,
        282,
        theme.title,
        f_title,
        (0, 0, 0, 88),
    )
    title_shadow = title_shadow.filter(ImageFilter.GaussianBlur(radius=14))
    canvas = Image.alpha_composite(canvas, title_shadow)
    draw = ImageDraw.Draw(canvas)
    _draw_optical_left(draw, pad_x, 274, theme.title, f_title, (248, 252, 250, 252))

    sub_size = 60
    f_sub = _load_font(sub_size, bold=False, family="sans")
    sx0_t, _, sx1_t, _ = _measure_tracked(theme.subtitle, f_sub, tracking=1)
    while (sx1_t - sx0_t) > max_content_w and sub_size > 42:
        sub_size -= 2
        f_sub = _load_font(sub_size, bold=False, family="sans")
        sx0_t, _, sx1_t, _ = _measure_tracked(theme.subtitle, f_sub, tracking=1)
    _draw_optical_left(draw, pad_x + 2, 416, theme.subtitle, f_sub, (226, 242, 236, 176), tracking=1)

    bar_x0, bar_y0, bar_w, bar_h = pad_x + 2, 476, 136, 10
    bar_glow = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (0, 0, 0, 0))
    ImageDraw.Draw(bar_glow).rounded_rectangle(
        (bar_x0 - 4, bar_y0 - 4, bar_x0 + bar_w + 4, bar_y0 + bar_h + 4),
        radius=9,
        fill=(*accent_rgb, 128),
    )
    bar_glow = bar_glow.filter(ImageFilter.GaussianBlur(radius=12))
    canvas = Image.alpha_composite(canvas, bar_glow)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + bar_h),
        radius=bar_h // 2,
        fill=(*accent_rgb, 246),
    )

    # 3. Embedded Liquid Glass empty-state card
    px0, py0, px1, py1 = 44, 536, _CANVAS_W - 44, _CANVAS_H - 44
    canvas = _composite_liquid_glass_surface(
        canvas,
        (px0, py0, px1, py1),
        radius=52,
        tint_rgba=(8, 18, 15, 148),
        blur_radius=30,
        border_alpha=34,
        top_rim_alpha=88,
        sheen_alpha=24,
        brighten=0.98,
        shadow=True,
        shadow_alpha=112,
        shadow_blur=36,
        shadow_offset_y=20,
    )

    cx = _CANVAS_W / 2.0
    canvas = _draw_wish_bookmark_emblem(
        canvas,
        cx,
        py0 + 324,
        glow_rgb=glow_rgb,
        accent_rgb=accent_rgb,
    )

    draw = ImageDraw.Draw(canvas)
    f_empty_title = _load_font(74, bold=True, family="sans")
    f_empty_desc = _load_font(48, bold=False, family="sans")
    f_eye = _load_font(30, bold=False, family="latin")

    _draw_optical_centered(
        draw,
        cx,
        py0 + 586,
        "暂无已入库影片",
        f_empty_title,
        (246, 252, 249, 242),
        tracking=2,
    )
    _draw_optical_centered(
        draw,
        cx,
        py0 + 706,
        "在豆瓣标记「想看」后将自动同步",
        f_empty_desc,
        (206, 228, 220, 184),
        tracking=1,
    )
    _draw_optical_centered(
        draw,
        cx,
        py0 + 784,
        "缺片内容将默认加入自动追更",
        f_empty_desc,
        (178, 214, 200, 152),
        tracking=1,
    )

    canvas = _draw_hairline_divider_2x(canvas, px0 + 130, px1 - 130, py1 - 156, peak_alpha=40)
    draw = ImageDraw.Draw(canvas)
    _draw_optical_centered(
        draw,
        cx,
        py1 - 84,
        theme.eyebrow_en,
        f_eye,
        (*_blend_rgb(accent_rgb, (255, 255, 255), 0.35), 178),
        tracking=10,
    )

    # Outer subtle glass rim sheen
    card_rim = Image.new("RGBA", (_CANVAS_W, _CANVAS_H), (0, 0, 0, 0))
    ImageDraw.Draw(card_rim).rectangle((1, 1, _CANVAS_W - 2, _CANVAS_H - 2), outline=(255, 255, 255, 38), width=2)
    rim_fade = _vertical_gradient(
        _CANVAS_W,
        _CANVAS_H,
        [
            (0.0, (255, 255, 255, 255)),
            (0.22, (255, 255, 255, 92)),
            (0.60, (255, 255, 255, 24)),
            (1.0, (255, 255, 255, 0)),
        ],
    ).split()[3]
    card_rim.putalpha(ImageChops.multiply(card_rim.split()[3], rim_fade))
    canvas = Image.alpha_composite(canvas, card_rim)

    final = _add_film_grain(canvas.convert("RGB"), amount=4, seed=29)
    return final.resize((POSTER_WIDTH, POSTER_HEIGHT), Image.Resampling.LANCZOS)


def render_douban_wish_default_poster(collection_name: str = "豆瓣想看") -> bytes:
    """Render a 600x900 vertical JPEG default cover for an empty Douban Wish collection."""
    img = _render_douban_wish_default_image(collection_name=collection_name)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True, progressive=True)
    return buf.getvalue()


async def get_poster_fingerprint(
    collection_id: str,
    *,
    redis: Any = None,
) -> str | None:
    cid = str(collection_id or "").strip()
    if not cid:
        return None
    try:
        client = redis
        if client is None:
            from internal.common.redis import get_redis_client

            client = await get_redis_client()
        raw = await client.hget(POSTER_FINGERPRINT_REDIS_KEY, cid)
        if raw is None:
            cached = _local_poster_fingerprints.get(cid)
            if cached is not None:
                _local_poster_fingerprints.move_to_end(cid)
            return cached
        return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    except Exception:  # noqa: BLE001
        cached = _local_poster_fingerprints.get(cid)
        if cached is not None:
            _local_poster_fingerprints.move_to_end(cid)
        return cached


async def set_poster_fingerprint(
    collection_id: str,
    fingerprint: str,
    *,
    redis: Any = None,
) -> None:
    cid = str(collection_id or "").strip()
    if not cid:
        return
    _local_poster_fingerprints[cid] = fingerprint
    _local_poster_fingerprints.move_to_end(cid)
    while len(_local_poster_fingerprints) > _LOCAL_POSTER_FINGERPRINT_MAX:
        _local_poster_fingerprints.popitem(last=False)
    try:
        client = redis
        if client is None:
            from internal.common.redis import get_redis_client

            client = await get_redis_client()
        await client.hset(POSTER_FINGERPRINT_REDIS_KEY, cid, fingerprint)
    except Exception:  # noqa: BLE001
        logger.debug("Poster fingerprint Redis write skipped cid=%s", cid)


async def clear_poster_fingerprint(
    collection_id: str,
    *,
    redis: Any = None,
) -> None:
    cid = str(collection_id or "").strip()
    if not cid:
        return
    _local_poster_fingerprints.pop(cid, None)
    try:
        client = redis
        if client is None:
            from internal.common.redis import get_redis_client

            client = await get_redis_client()
        await client.hdel(POSTER_FINGERPRINT_REDIS_KEY, cid)
    except Exception:  # noqa: BLE001
        logger.debug("Poster fingerprint Redis delete skipped cid=%s", cid)
