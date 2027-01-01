"""Shared title and path checks for Quark resource candidates."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from dataclasses import dataclass
from typing import Any


# These markers describe companion material rather than a playable movie or
# episode.  They are deliberately checked against the whole candidate context
# and every Quark relative path, not just the post title.
RESOURCE_EXCLUSION_MARKERS = (
    "书评",
    "读书",
    "书籍",
    "小说",
    "电子书",
    "有声书",
    "讲书",
    "影评",
    "解读",
    "解析",
    "评析",
    "讲解",
    "解说",
    "预告",
    "片花",
    "花絮",
    "采访",
    "访谈",
    "课程",
    "教程",
    "剪辑",
    "混剪",
    "書評",
    "讀書",
    "書籍",
    "電子書",
    "有聲書",
    "講書",
    "解讀",
    "講解",
    "解說",
    "預告",
    "採訪",
    "訪談",
    "課程",
)


_CUT_EDITION_RE = re.compile(
    r"(?:导演|加长|终极|完整|剧场|院线|特别|重制|未删减|原始|公映|国际|经典|修复)剪辑(?:版)?"
)
_OCCUPATION_WORD_RE = re.compile(r"小说家")


def _mask_allowed_aliases(text: str, allowed_aliases: tuple[str, ...] | set[str] | list[str]) -> str:
    if not allowed_aliases:
        return text
    masked = text
    for alias in allowed_aliases:
        alias_cf = str(alias or "").strip().casefold()
        if len(alias_cf) >= 2 and any(marker in alias_cf for marker in RESOURCE_EXCLUSION_MARKERS):
            masked = masked.replace(alias_cf, " ")
    return masked


def contains_excluded_marker(
    *values: object,
    allowed_aliases: tuple[str, ...] | set[str] | list[str] = (),
) -> bool:
    """Return whether any candidate context/path contains a blocked marker."""
    text = "\n".join(str(value or "") for value in values).casefold()
    text = _CUT_EDITION_RE.sub("版本", text)
    text = _OCCUPATION_WORD_RE.sub("作家", text)
    text = _mask_allowed_aliases(text, allowed_aliases)
    return any(marker in text for marker in RESOURCE_EXCLUSION_MARKERS)


_COMPANION_FILENAME_RE = re.compile(
    r"(?:片头曲?|片尾曲?|主题曲|插曲|预告片?|先导片|花絮|彩蛋|特辑|幕后|番外|宣传片)",
    re.I,
)
_COMPANION_DIR_RE = re.compile(
    r"^(?:合集篇|总集篇|精华合集|合集版|纯享版|花絮|番外|特辑|预告|彩蛋|extras?|specials?|bonus|sp)$",
    re.I,
)


def is_companion_video_path(*values: object) -> bool:
    """Return True when a video's filename or dedicated parent folder is a non-episode clip."""
    for value in values:
        if not value:
            continue
        parts = [p for p in PurePosixPath(str(value).replace("\\", "/")).parts if p]
        if not parts:
            continue
        for parent_dir in parts[:-1]:
            if _COMPANION_DIR_RE.match(parent_dir.strip()):
                return True
        name = parts[-1]
        stem = PurePosixPath(name).stem
        if not stem:
            continue
        cleaned = re.sub(r"无\s*(?:片头|片尾|广告|水印)", "", stem)
        if _COMPANION_FILENAME_RE.search(cleaned):
            return True
    return False


_STRONG_VIDEO_SPEC_RE = re.compile(
    r"(?:(?<![a-z0-9])(?:2160p|1080p|720p|4k|8k|uhd|remux|bluray|blu-?ray|bdmv|bdrip|"
    r"web-?dl|webrip|hdr10\+?|dolby\s*vision|dv|hevc|x265|x264)(?![a-z0-9])|"
    r"蓝光原盘|蓝光|原盘|杜比视界|高码|国粤双语|中英双字|中文字幕|内封字幕|"
    r"(?:全|更|更新至?)\s*\d+\s*(?:集|期)|(?<![a-z0-9])s\d{1,2}e\d{1,3}(?![a-z0-9]))",
    re.I,
)
_NOVEL_ADAPTATION_PROSE = re.compile(
    r"((?:(?:影片|本片|该片|电影|本剧|该剧|剧集|动画|本作|故事|作品|《[^》\r\n]{1,30}》)\s*)?"
    r"(?:改编自|根据|基于|摘自)[^\r\n。！？!?；;：:/\\]{0,80})小说"
    r"(?=[。！？!?；;，,\s《“\"（(]|改编|创作|$)"
)
_CRITIC_AWARD_PROSE = re.compile(r"影评人(?:协会|奖|选择奖|推荐|口碑)")
_BUNDLED_BONUS_RE = re.compile(
    r"(?:(?:\+|＋|/|&)\s*|(?:^|[\s(\[【（，,])(?:内?含|附赠?|带|送|赠)\s*)"
    r"(?:完整|全套|官方|原版|原著|精彩|幕后|独家|超清|高清)?\s*"
    r"(?:花絮|彩蛋|特辑|预告片?|电子书|原著小说|小说|OST|原声带?)",
    re.I,
)
_NO_COMMENTARY_RE = re.compile(r"无\s*(?:旁白|解说)")
_DESC_START_RE = re.compile(
    r"^(?:描述|简介|剧情简介|内容简介|剧情介绍|内容介绍|资源描述|资源简介|电影简介|剧集简介|故事简介|介绍)\s*[\]】\)）]?\s*[:：]",
    re.I,
)
_INLINE_DESC_SPLIT_RE = re.compile(
    r"(?:\||｜)\s*(?:描述|简介|剧情简介|内容简介|剧情介绍|内容介绍|资源描述|资源简介|电影简介|剧集简介|故事简介|介绍)\s*[\]】\)）]?\s*[:：]",
    re.I,
)
_HEADER_RESUME_RE = re.compile(
    r"^(?:链接|夸克|百度|迅雷|阿里|uc|网盘|标签|标\s*签|类\s*型|大小|格式|清晰度|画质|版本|分类|类型|名称|片名|剧名|标题|资源名称|更多资源|下载地址|来\s*自|频\s*道|群\s*组|搜资源|投稿)\s*[\]】\)）]?\s*[:：]",
    re.I,
)
_DOWNLOAD_BANNER_RE = re.compile(r"下载地址", re.I)
_CHANNEL_PROMO_FOOTER_RE = re.compile(
    r"(?:短剧搜索群|搜片神器|(?:最新|免费|热门|每日)?短剧(?:资源)?(?:搜索)?群)",
    re.I,
)
_DESC_HARD_EXCLUSION_RE = re.compile(
    r"(?:本课程|课程内容|系统教学|精读课程|网课|教程合集|视频教程|"
    r"电子书下载|原著小说下载|全本小说|txt\s*下载|有声书|听书|讲书|"
    r"电影解说|剧集解说|深度解说|一口气看完|几分钟看完|影评合集|书评合集|"
    r"混剪合集|剪辑素材|视频素材|纯预告|先导预告|定档预告)",
    re.I,
)
_DESC_NO_SPEC_EXCLUSION_RE = re.compile(
    r"(?:电子书|有声书|书评|讲书|解说|教程|课程|混剪|電子書|有聲書|書評|講書|解說|課程)",
    re.I,
)
_COLLECTION_POST_RE = re.compile(
    r"(?:全\s*[2-9]\d*\s*[部季]|"
    r"(?:[1-9]\s*[-~～至到]\s*[2-9]\d*)\s*[部季]|"
    r"[\[【(（]\s*1\s*[-~～至到]\s*[2-9]\d*\s*(?:部|季)?\s*[\]】)）]|"
    r"附\s*(?:1\s*[-~～至到]\s*\d+|前\s*[0-9一二两三四五六七八九十]+\s*[部季]|第\s*[0-9一二两三四五六七八九十]+\s*[部季])|"
    r"(?:两|二|三|四|五|六|七|八|九|十)部(?:曲|合集)|"
    r"(?:系列|全系列|电影|全集)(?:超全)?合集|"
    r"(?<![a-z0-9])s0?1\s*[-~～至到]\s*s?0?[2-9]\d*(?![a-z0-9]))",
    re.I,
)
_HARD_GAME_OR_APP_NOISE_RE = re.compile(
    r"(?:免安装(?:绿色)?(?:中文)?版|pc\s*游戏|单机游戏|安卓游戏|主机游戏|switch\s*游戏|ns\s*游戏|"
    r"steam\s*移植|全\s*dlc|含\s*dlc|整合\s*dlc|风灵月影|修改器|内置菜单|无限金币|"
    r"解锁会员版|去广告版|破解版(?:软件|游戏|apk)|绿色便携版|官方安装包|"
    r"(?<![a-z0-9])(?:\.?(?:apk|exe|dmg|ipa|nsp|xci|cia))\b|"
    r"\bbuild\.\d{6,}\b|"
    r"\bv\d+\.\d+\.\d+[^\r\n]{0,24}(?:中文版|免安装|全\s*dlc|p2p|repack|pc版|安卓版|直装版))",
    re.I,
)
_PURE_AUDIO_NOISE_RE = re.compile(
    r"(?:无损音乐|无损专辑|母带\s*wav|sq\s*无损|hi-?res\s*(?:flac|音乐|无损)|"
    r"dsd\s*(?:64|128|256|无损)|flac\s*(?:\+|/|&)\s*(?:mp3|wav|ape)|"
    r"(?:alac|flac)\s*24bit|24bit\s*\d+\s*khz|"
    r"网易云无损|车载(?:dj|音乐|u盘)|音乐合集)",
    re.I,
)
_PURE_DOC_OR_EXAM_NOISE_RE = re.compile(
    r"(?:(?:epub|mobi|azw3)\s*(?:\+|/|,|、)\s*(?:epub|mobi|azw3|pdf)|"
    r"[\[【(（]\s*(?:epub|mobi|azw3|azw)\s*[\]】)）]|"
    r"[\[【]\s*(?:人文社科|历史传记|歷史人物|文學\s*[·・]\s*傳記|文学\s*[·・]\s*传记|"
    r"成功勵志|成功励志|经济管理|經濟管理|社会科学|社會科學|心理成长|心理成長|"
    r"哲学宗教|哲學宗教|商业财经|商業財經|计算机科学|計算機科學|文学小说|文學小說)\s*[\]】]|"
    r"全格式电子书|套装共?\s*\d+\s*册|"
    r"考公|公务员(?:考试|资料|行测|申论)|考研(?:英语|政治|数学|真题|资料)|"
    r"教资(?:笔试|面试)|法考|一建|二建|注会\s*cpa|行测|申论|"
    r"学而思|猿辅导|作业帮|小初高|中小学(?:资料|试卷|课件)|ppt\s*模板)",
    re.I,
)
_SHORT_DRAMA_NOISE_RE = re.compile(
    r"(?:短剧|微短剧|竖屏短剧|红果短剧|抖音短剧|快手短剧|短剧合集|每日短剧|热门短剧|短剧更新)",
    re.I,
)


def is_collection_post(value: object) -> bool:
    """Return True when a post bundles multiple installments/seasons (e.g. 沙丘2 (2024) [1-2部])."""
    return bool(_COLLECTION_POST_RE.search(str(value or "")))


def candidate_is_non_video_noise(
    value: object,
    *,
    allowed_aliases: tuple[str, ...] | set[str] | list[str] = (),
) -> bool:
    """Reject PC/mobile games, software installers, lossless music, exam packs and short-drama dumps."""
    raw = str(value or "")
    if not raw.strip():
        return False
    header, _desc = _split_candidate_sections(raw)
    effective_lines = [
        line for line in header.splitlines() if not _CHANNEL_PROMO_FOOTER_RE.search(line)
    ]
    effective = "\n".join(effective_lines)
    if not effective.strip():
        return False
    text = effective.casefold()
    for alias in allowed_aliases:
        alias_cf = str(alias or "").strip().casefold()
        if len(alias_cf) >= 2:
            text = text.replace(alias_cf, " ")
    if _HARD_GAME_OR_APP_NOISE_RE.search(text):
        return True
    if _SHORT_DRAMA_NOISE_RE.search(text):
        return True
    if _STRONG_VIDEO_SPEC_RE.search(effective):
        return False
    if _PURE_AUDIO_NOISE_RE.search(text):
        return True
    if _PURE_DOC_OR_EXAM_NOISE_RE.search(text):
        return True
    return False


def _split_candidate_sections(raw: str) -> tuple[str, str]:
    """Split a Telegram post into heading/tag metadata vs structured synopsis prose."""
    header_lines: list[str] = []
    desc_lines: list[str] = []
    in_desc = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        cleaned = re.sub(r"^[^0-9a-zA-Z\u4e00-\u9fff#]+", "", stripped)
        if _DESC_START_RE.match(cleaned):
            in_desc = True
            body = _DESC_START_RE.sub("", cleaned, count=1).strip()
            if body:
                desc_lines.append(body)
            continue
        inline_match = _INLINE_DESC_SPLIT_RE.search(stripped)
        if inline_match is not None:
            head = stripped[: inline_match.start()].strip()
            body = stripped[inline_match.end() :].strip()
            if head:
                header_lines.append(head)
            if body:
                desc_lines.append(body)
            in_desc = True
            continue
        if in_desc:
            if (
                _HEADER_RESUME_RE.match(cleaned)
                or _DOWNLOAD_BANNER_RE.search(cleaned)
                or "pan.quark.cn/s/" in stripped.casefold()
                or stripped.count("#") >= 2
            ):
                in_desc = False
                header_lines.append(stripped)
            else:
                desc_lines.append(stripped)
            continue
        header_lines.append(stripped)
    return "\n".join(header_lines), "\n".join(desc_lines)


def candidate_title_header(value: object) -> str:
    """Return heading/tag lines excluding structured synopsis prose (``描述：``/``简介：``).

    Title and year matching must run against the resource header rather than plot
    descriptions so a synopsis mentioning words like "信号" or "不夜城" cannot
    hijack unrelated shows.
    """
    raw = str(value or "")
    if not raw.strip():
        return ""
    header, _desc = _split_candidate_sections(raw)
    return header


def candidate_has_excluded_content(
    value: object,
    *,
    allowed_aliases: tuple[str, ...] | set[str] | list[str] = (),
) -> bool:
    """Reject companion/non-feature posts without falsely killing film synopses.

    Structured synopsis lines (``描述：`` / ``简介：``) frequently mention source
    novels, interviews, reading or film-critic awards as plot/background prose.
    Header/tag lines and unstructured text remain strict, while video-path
    checks (``contains_excluded_marker``) are never relaxed.
    """
    raw = str(value or "")
    if not raw.strip():
        return False
    header, desc = _split_candidate_sections(raw)
    has_strong_video = bool(_STRONG_VIDEO_SPEC_RE.search(header))

    header_checked = _NOVEL_ADAPTATION_PROSE.sub(r"\1原作", header)
    header_checked = _CRITIC_AWARD_PROSE.sub("奖项", header_checked)
    if has_strong_video:
        header_checked = _BUNDLED_BONUS_RE.sub(" ", header_checked)
        header_checked = _NO_COMMENTARY_RE.sub("纯享", header_checked)
    if contains_excluded_marker(header_checked, allowed_aliases=allowed_aliases):
        return True

    if desc:
        desc_masked = _mask_allowed_aliases(desc.casefold(), allowed_aliases)
        if _DESC_HARD_EXCLUSION_RE.search(desc_masked):
            return True
        if not has_strong_video and not _STRONG_VIDEO_SPEC_RE.search(desc):
            if _DESC_NO_SPEC_EXCLUSION_RE.search(desc_masked):
                return True
    return False


def normalize_resource_text(value: object) -> str:
    # ``str.isalnum`` keeps CJK and Hangul titles while still stripping the
    # punctuation and spacing commonly added by release names.  The previous
    # ASCII/CJK-only regex silently erased Korean originals such as ``군체``.
    return "".join(
        char for char in str(value or "").casefold() if char.isalnum()
    )


_EAST_ASIAN_CHAR = r"\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af"
_CJK_MEDIA_SUFFIX_RE = (
    r"(?:全\d*集|全集|合集|第[一二三四五六七八九十百\d]+[季部集期]|"
    r"电影|剧版|大电影|剧场版|特别篇|番外|番剧|动漫|综艺|纪录片|"
    r"国语|粤语|日语|英语|韩语|双语|中字|中英|字幕|高清|超清|蓝光|原盘|"
    r"未删减|珍藏|典藏|修复|重制|大结局|完结|更新)"
)


def resource_text_contains_alias(value: object, alias: object) -> bool:
    """Match an alias without accepting short substrings inside unrelated words."""
    normalized = normalize_resource_text(alias)
    if not normalized:
        return False
    raw = str(value or "").casefold()
    if normalized.isdigit():
        return bool(
            re.search(
                rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])",
                raw,
            )
        )
    if normalized.isascii() and len(normalized) < 4:
        # Support dotted initialisms like "E.T." / "A.I." while still requiring
        # ASCII word boundaries so short tokens never match inside other words.
        dotted = r"\.?".join(re.escape(ch) for ch in normalized) + r"\.?"
        return bool(
            re.search(
                rf"(?<![a-z0-9]){dotted}(?![a-z0-9])",
                raw,
            )
        )
    if len(normalized) > 3 or normalized.isascii():
        return normalized in normalize_resource_text(value)
    if not all(re.fullmatch(f"[{_EAST_ASIAN_CHAR}]", char) for char in normalized):
        return normalized in normalize_resource_text(value)
    separated = r"[\W_]*".join(re.escape(char) for char in normalized)
    return bool(
        re.search(
            rf"(?<![{_EAST_ASIAN_CHAR}]){separated}(?:(?![{_EAST_ASIAN_CHAR}])|(?={_CJK_MEDIA_SUFFIX_RE}))",
            raw,
        )
    )


_RESOLUTION_OR_RATE_RE = re.compile(
    r"(?<!\d)\d{3,4}\s*[x×*]\s*\d{3,4}(?!\d)|\b\d{3,5}\s*(?:kbps|mbps|hz|khz)\b",
    re.I,
)


def extract_years(*values: object) -> set[int]:
    years: set[int] = set()
    for raw in values:
        cleaned = _RESOLUTION_OR_RATE_RE.sub(" ", str(raw or ""))
        for value in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", cleaned):
            years.add(int(value))
    return years


def tmdb_title_aliases(
    details: dict[str, Any],
    *,
    fallback_title: str | None = None,
) -> tuple[str, ...]:
    """Collect localized, original and alternative TMDB names."""
    primary: list[str] = []
    for key in ("title", "name", "original_title", "original_name"):
        value = str(details.get(key) or "").strip()
        if value:
            primary.append(value)
    if fallback_title:
        primary.append(fallback_title)

    secondary: list[str] = []
    alternative_titles = details.get("alternative_titles") or {}
    for row in alternative_titles.get("titles") or alternative_titles.get("results") or []:
        if isinstance(row, dict):
            value = str(row.get("title") or row.get("name") or "").strip()
            if value:
                secondary.append(value)
    for key in ("aliases", "also_known_as"):
        raw = details.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        for value in raw:
            value = str(value or "").strip()
            if value:
                secondary.append(value)

    seen: set[str] = set()
    result: list[str] = []
    for value in primary:
        normalized = normalize_resource_text(value)
        if not normalized:
            continue
        # Primary titles may legitimately be pure years/numbers (1917, 2012, 300),
        # short ASCII names (F1, Up, Her), or single CJK characters (影); boundary
        # matching in resource_text_contains_alias prevents prose false hits.
        if normalized.isdigit() and len(normalized) < 3:
            continue
        if normalized.isascii() and not normalized.isdigit() and len(normalized) < 2:
            continue
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)

    for value in secondary:
        normalized = normalize_resource_text(value)
        if (
            not normalized
            or normalized.isdigit()
            or (normalized.isascii() and len(normalized) < 4)
            or (not normalized.isascii() and len(normalized) < 2)
        ):
            continue
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return tuple(result)


def series_video_matches(
    details: dict[str, Any], *, fallback_title: str | None,
    fallback_year: int | None, candidate_context: str,
    video: dict[str, Any], season: int,
) -> bool:
    """Check each episode's identity; a new heading cannot mask an old file."""
    filename = str(video.get("file_name") or video.get("filename") or "")
    path = str(video.get("relative_path") or filename)
    aliases = tmdb_title_aliases(details, fallback_title=fallback_title)
    if (
        candidate_has_excluded_content(candidate_context, allowed_aliases=aliases)
        or contains_excluded_marker(filename, path, allowed_aliases=aliases)
    ):
        return False
    title_header = candidate_title_header(candidate_context)
    if not any(resource_text_contains_alias(f"{title_header}\n{path}", alias)
               for alias in aliases):
        return False
    premiere = str(details.get("first_air_date") or "")[:4]
    expected_year = int(premiere) if premiere.isdigit() else fallback_year
    allowed_years = {expected_year} if expected_year else set()
    series_known_years = set(allowed_years)
    last_air = str(details.get("last_air_date") or "")[:4]
    if last_air.isdigit():
        series_known_years.add(int(last_air))
    season_year_known = False
    for row in details.get("seasons") or []:
        year = str(row.get("air_date") or "")[:4]
        if year.isdigit():
            series_known_years.add(int(year))
            if row.get("season_number") == season:
                allowed_years.add(int(year))
                season_year_known = True
    title_years = extract_years(*aliases)
    # Prefer the actual file year to a collection folder or channel-post year.
    file_years = (extract_years(filename) - title_years) or (extract_years(path) - title_years)
    if allowed_years and file_years and not file_years.intersection(allowed_years):
        # Cached item metadata can omit season premiere dates. Later seasons
        # may use a later release year, but cannot predate the series itself.
        if season <= 1 or season_year_known or min(file_years) < min(allowed_years):
            return False
    # Multi-season collection shares (e.g. "武动乾坤 第七季 (2026) 附前6季") label the
    # post with the latest season's year; accept context_years matching any known
    # season year of this same TMDB series while still rejecting different-year remakes.
    context_years = extract_years(title_header) - title_years
    context_allowed = series_known_years or allowed_years
    if context_allowed and not file_years and context_years and not context_years.intersection(context_allowed):
        if season <= 1 or season_year_known or min(context_years) < min(context_allowed):
            return False
    return True


@dataclass(frozen=True)
class MovieVideoMatch:
    video: dict[str, Any]
    score: int
    path_match: bool


_SERIES_MARKERS = re.compile(
    r"短剧|微剧|(?:第\s*)?[0-9零〇一二两三四五六七八九十百]+\s*集"
    r"|(?<![a-z0-9])s\d{1,2}[ ._-]*e\d{1,3}(?!\d)"
    r"|(?<![a-z0-9])ep[ ._-]*\d{1,3}(?!\d)", re.I,
)


def _bdmv_stream_root(video: dict[str, Any]) -> str | None:
    """Return the BDMV disc root path for a Blu-ray stream .m2ts/.mts file."""
    filename = str(video.get("file_name") or video.get("name") or "").lower()
    rel = str(video.get("relative_path") or filename).replace("\\", "/")
    if not (filename.endswith((".m2ts", ".mts")) or rel.lower().endswith((".m2ts", ".mts"))):
        return None
    match = re.search(r"(^|/)bdmv/stream/", rel, re.I)
    if not match:
        return None
    return rel[: match.start()].rstrip("/").casefold()


_NUMBERED_EPISODE_STEM_RE = re.compile(
    r"^(?:ep|e|第)?\s*\d{1,3}(?:[_.\-\s]*(?:集|话|60fps|120fps|4k|2160p|1080p|720p|hdr|dv|国语|粤语|英语|日语|韩语|中字|双语|原声|hq|修复|版))*$",
    re.I,
)


def movie_video_is_serialized(candidate_context: str, video: dict[str, Any]) -> bool:
    """A shared movie title does not turn a short series/episode into a feature."""
    filename = str(video.get("file_name") or video.get("name") or "")
    path = str(video.get("relative_path") or "")
    if _SERIES_MARKERS.search(f"{candidate_context}\n{filename}\n{path}"):
        return True
    if _bdmv_stream_root(video) is not None:
        return False
    return bool(_NUMBERED_EPISODE_STEM_RE.fullmatch(PurePosixPath(filename or path).stem.strip()))


def match_movie_video(
    details: dict[str, Any],
    *,
    fallback_title: str | None,
    fallback_year: int | None,
    candidate_context: str,
    video: dict[str, Any],
) -> MovieVideoMatch | None:
    """Score a video against TMDB names and year, rejecting companion media."""
    file_name = video.get("file_name") or video.get("name") or ""
    relative_path = video.get("relative_path") or ""
    aliases = tmdb_title_aliases(details, fallback_title=fallback_title)
    if (
        candidate_has_excluded_content(candidate_context, allowed_aliases=aliases)
        or contains_excluded_marker(file_name, relative_path, allowed_aliases=aliases)
    ):
        return None
    if movie_video_is_serialized(candidate_context, video):
        return None

    title_header = candidate_title_header(candidate_context)
    path_context = f"{file_name}\n{relative_path}"
    context_matches = [
        alias for alias in aliases
        if resource_text_contains_alias(title_header, alias)
    ]
    path_matches = [
        alias for alias in aliases
        if resource_text_contains_alias(path_context, alias)
    ]
    if not context_matches and not path_matches:
        return None

    expected_year = fallback_year
    release_date = str(details.get("release_date") or details.get("first_air_date") or "")
    if release_date[:4].isdigit():
        expected_year = int(release_date[:4])
    # A collection mentioning several years cannot override this file's year.
    title_years = extract_years(*aliases)
    years = ((extract_years(file_name) - title_years) or (extract_years(relative_path) - title_years)
             or (extract_years(title_header) - title_years))
    if expected_year and years and expected_year not in years:
        return None

    best_alias = max(context_matches + path_matches, key=len)
    score = len(best_alias)
    if context_matches:
        score += 30
    if path_matches:
        score += 100
    if expected_year and expected_year in years:
        score += 20
    return MovieVideoMatch(video=video, score=score, path_match=bool(path_matches))


def select_movie_videos(
    details: dict[str, Any],
    *,
    fallback_title: str | None,
    fallback_year: int | None,
    candidate_context: str,
    videos: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return only semantically matching movie files from a share.

    A path/name match is required when a share contains multiple generic
    videos.  Once files are confirmed as the same title, quality selection may
    choose among them later; quality is never used to turn a review into a
    movie.
    """
    matches = [
        matched
        for video in videos
        if (matched := match_movie_video(
            details,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            candidate_context=candidate_context,
            video=video,
        ))
        is not None
    ]
    if not matches:
        return []
    # Collapse each BDMV/STREAM disc directory to its largest main feature .m2ts
    # so menu/trailer fragments neither trigger multi-file ambiguity nor win.
    collapsed: list[MovieVideoMatch] = []
    bdmv_best: dict[str, MovieVideoMatch] = {}
    for matched in matches:
        bdmv_root = _bdmv_stream_root(matched.video)
        if bdmv_root is None:
            collapsed.append(matched)
            continue
        existing = bdmv_best.get(bdmv_root)
        matched_size = int(matched.video.get("size") or matched.video.get("file_size") or 0)
        existing_size = (
            int(existing.video.get("size") or existing.video.get("file_size") or 0)
            if existing is not None
            else -1
        )
        if existing is None or matched_size > existing_size:
            bdmv_best[bdmv_root] = matched
    matches = collapsed + list(bdmv_best.values())
    path_matches = [matched for matched in matches if matched.path_match]
    if path_matches:
        matches = path_matches
    elif len(matches) > 1:
        # Multiple files are only described by a context title; without a
        # filename/path match we cannot safely tell a feature from commentary.
        return []
    return [matched.video for matched in sorted(matches, key=lambda row: row.score, reverse=True)]
