"""Path sanitization and media library path helpers."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

# Characters illegal on most filesystems / media servers
_ILLEGAL = re.compile(r'[/\\:*?"<>|]')
_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MULTI_SPACE = re.compile(r"\s+")
_TITLE_PREFIX = re.compile(
    r"^(?:(?:\d+|名称|片名|剧名|电影|电视剧|动漫|综艺|称)\s*[：:]\s*)+",
    re.I,
)
_RELEASE_NOISE = re.compile(
    r"\s*[\[【（(]?(?:✨|"
    r"(?<![a-z0-9])(?:4K|8K|2160P|1080P|720P|BluRay|WEB[- .]?DL|HDR10?|EDR|"
    r"10Bit|DVDISO)(?![a-z0-9])|HQ超高码|高码率|杜比(?:音效|全景声)?|内[嵌封]中字|"
    r"(?:更|更新)\s*(?:EP)?\d+\s*[集话期]?|补链).*?$",
    re.I,
)
_COMMON_SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐"
    "费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于傅皮卞齐康伍余元卜顾孟平黄"
    "和穆萧尹姚邵汪祁毛禹狄米贝明臧计伏成戴宋茅庞熊纪舒屈项祝董梁杜"
    "阮蓝闵席季麻强贾路娄危江童颜郭梅盛林钟徐邱骆高夏蔡田樊胡凌霍虞"
    "万支柯管卢莫经房裘缪干解应宗丁宣邓郁单杭洪包诸左石崔吉龚程嵇邢"
    "裴陆荣翁荀羊甄曲封芮储靳汲邴糜松井段富巫乌焦巴弓牧隗山谷车侯宓白肖岳"
    "蓬全郗班仰秋仲伊宫宁仇栾暴甘钭厉戎祖武符刘景詹束龙叶幸司韶黎乔"
)


def explicit_release_year(name: str) -> int | None:
    """Return a bracketed release year without mistaking a title number for a year."""
    match = re.search(r"[\[【（(]\s*((?:19|20)\d{2})(?=\s*[\]】）)·.])", name)
    return int(match.group(1)) if match else None


def clean_media_title(name: str, year: int | None = None) -> str:
    """Remove release-post noise while preserving the actual media title."""
    cleaned = _TITLE_PREFIX.sub("", name.strip())
    cleaned = re.sub(r"^(?:【(?:原盘|国漫|电影|电视剧|动漫|综艺)】\s*)+", "", cleaned)
    bracket_title = re.match(r"^\[([^\]]+)\]\s*\[(?:19|20)\d{2}\]", cleaned)
    if bracket_title:
        cleaned = bracket_title.group(1)
    cleaned = re.sub(r"\[夸克网盘\]", "", cleaned, flags=re.I)
    if year:
        y = re.escape(str(year))
        marker = re.search(rf"\s*[\[【（(]\s*{y}(?=\s*[\]】）)·.])", cleaned)
        if marker and marker.start() > 0:
            cleaned = cleaned[: marker.start()]
        cleaned = re.sub(rf"\s*[（(]\s*{y}[·.][^）)]*[）)]", "", cleaned)
        cleaned = re.sub(rf"\s*[（(\[]\s*{y}\s*[）)\]]", "", cleaned)
        cleaned = re.sub(rf"(?:[.\s_-]+{y})$", "", cleaned)
    cleaned = re.sub(r"\s*[（(]?\d+\s*[-—]\s*\d+\s*季合集.*$", "", cleaned)
    cleaned = re.sub(r"\s*(?:未删减版|完整版)\s*\d*\s*集全\s*$", "", cleaned)
    cleaned = _RELEASE_NOISE.sub("", cleaned)
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip(" .-_—【】[]（）()")
    return cleaned or name.strip() or "Unknown"


def clean_short_drama_title(name: str) -> str:
    """Remove channel release copy and cast suffixes from a short-drama title."""
    quoted = re.match(r"^\s*\d+\s*集.*?】?《([^》]+)》", name)
    cleaned = quoted.group(1) if quoted else clean_media_title(name)
    cleaned = re.sub(r"\s*[（(]\s*\d+\s*集\s*[）)].*$", "", cleaned)
    actor_parts = re.split(r"\s*[＆&]\s*", cleaned)
    if len(actor_parts) >= 2 and all(
        re.fullmatch(r"[\u4e00-\u9fff]{2,4}", part or "")
        for part in actor_parts[1:]
    ):
        left = actor_parts[0]
        for length in (3, 2):
            candidate = left[-length:]
            if len(candidate) == length and candidate[0] in _COMMON_SURNAMES:
                cleaned = left[:-length]
                break
    cleaned = re.sub(
        r"\s*(?:AI真人版|动态漫版|未删减版本|完整版|超清版|高清版)\s*$",
        "",
        cleaned,
        flags=re.I,
    )
    if "&" in cleaned or "＆" in cleaned:
        parts = re.split(r"\s*[＆&]\s*", cleaned, maxsplit=1)
        if len(parts) == 2:
            compact = lambda value: re.sub(  # noqa: E731
                r"[^0-9a-z\u4e00-\u9fff]", "", value.lower()
            )
            if compact(parts[0]) == compact(parts[1]):
                cleaned = parts[1]
    return _MULTI_SPACE.sub(" ", cleaned).strip(" .-_—【】[]（）()！!") or "Unknown"


def sanitize_name(name: str, *, max_len: int = 180, max_bytes: int = 180) -> str:
    """Remove illegal path characters without destroying years or episode tags."""
    cleaned = _ILLEGAL.sub("", name)
    cleaned = _CTRL_CHARS.sub("", cleaned)
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "Unknown"
    cleaned = cleaned[:max_len]
    encoded = cleaned.encode("utf-8")
    if len(encoded) > max_bytes:
        encoded = encoded[:max_bytes]
        while encoded:
            try:
                cleaned = encoded.decode("utf-8")
                break
            except UnicodeDecodeError:
                encoded = encoded[:-1]
    return cleaned.rstrip(" .") or "Unknown"


def season_folder(season_number: int) -> str:
    return f"Season {season_number}"


def episode_basename(
    title: str, season: int, episode: int, year: int | None = None
) -> str:
    safe = sanitize_name(clean_media_title(title, year))
    year_part = f".{year}" if year else ""
    return f"{safe}{year_part}.S{season:02d}E{episode:02d}"


def movie_folder(title: str, year: int | None) -> str:
    safe = sanitize_name(clean_media_title(title, year))
    if year:
        return f"{safe} ({year})"
    return safe


def movie_strm_name(title: str, year: int | None) -> str:
    safe = sanitize_name(clean_media_title(title, year))
    return f"{safe}.{year}.strm" if year else f"{safe}.strm"


def media_type_root(media_type: str) -> str:
    mapping = {
        "movie": "电影",
        "tv": "电视剧",
        "variety": "综艺",
        "short_drama": "短剧",
        "anime": "动漫",
        "documentary": "纪录片",
    }
    return mapping.get(media_type, "电影")


def tmdb_folder(tmdb_id: str | None, fallback_id: str | None = None) -> str:
    if not tmdb_id:
        return f"{{streamweave-{sanitize_name(fallback_id or 'unmatched')}}}"
    value = sanitize_name(tmdb_id)
    if value.lower().startswith("tmdb-"):
        value = value[5:]
    return f"{{tmdb-{value}}}"


def ensure_within(base: Path, target: Path) -> Path:
    """Resolve target and ensure it stays under base (path traversal guard)."""
    base_r = base.resolve()
    target_r = (base_r / target).resolve() if not target.is_absolute() else target.resolve()
    if not target_r.is_relative_to(base_r):
        raise ValueError(f"Path escapes media library root: {target}")
    return target_r


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
