"""Lightweight validation for media container signatures.

The resource catalog only has a filename and a byte count until playback (or a
transfer) is attempted.  A small prefix check catches files that are named as
videos but actually begin with an image/error payload, without downloading the
media body.
"""

from __future__ import annotations

from pathlib import PurePosixPath


_IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"\xff\xd8\xff", "JPEG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"BM", "BMP"),
    (b"RIFF", "RIFF"),  # WebP is handled below; AVI is allowed explicitly.
)


def recoverable_video_prefix_bytes(filename: str | None, header: bytes) -> int:
    """Return a safe leading-byte offset for one known container corruption.

    Some shared files have an accidental PNG signature directly prepended to a
    complete Matroska stream.  The eight bytes are outside the container and
    can be removed by a range-aware proxy without altering the source file.
    Any other corruption remains invalid.
    """

    suffix = PurePosixPath(filename or "").suffix.lower()
    if (
        suffix in {".mkv", ".webm"}
        and header.startswith(b"\x89PNG\r\n\x1a\n\x1a\x45\xdf\xa3")
    ):
        return 8
    return 0


def _detect_video_container(header: bytes) -> str | None:
    """Detect high-confidence video container signatures regardless of extension.

    Anti-censorship shares frequently rename a valid Matroska (.mkv) file to
    .mp4 (or vice versa).  Players probe by container magic bytes, so any
    unambiguous video container header should pass validation after image
    headers have already been ruled out.
    """

    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "Matroska"
    if b"ftyp" in header[:64] or b"styp" in header[:64]:
        return "ISO-BMFF"
    if header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"AVI ":
        return "AVI"
    if header.startswith(b"FLV") and len(header) >= 4 and header[3] == 0x01:
        return "FLV"
    return None


def validate_video_header(filename: str | None, header: bytes) -> tuple[str, str]:
    """Return ``(status, reason)`` for a bounded media prefix.

    ``status`` is one of ``valid``, ``invalid`` or ``unknown``.  Unknown is
    reserved for extensions whose container cannot be checked safely; it must
    not be presented as a confirmed media format.  The check deliberately
    rejects a known image signature before checking the filename extension.
    """

    if not header:
        return "unknown", "未读取到文件头"

    suffix = PurePosixPath(filename or "").suffix.lower()
    if suffix in {".m2ts", ".mts"}:
        # BDAV MPEG-TS prefixes each 188-byte packet with a 4-byte arrival
        # timestamp whose first two bytes can legally equal b"BM" (0x42 0x4d).
        if (len(header) >= 5 and header[4:5] == b"\x47") or header[:1] == b"\x47":
            return "valid", "BDAV MPEG-TS 文件头正常"

    for signature, label in _IMAGE_SIGNATURES:
        if header.startswith(signature):
            # RIFF can be either AVI (a valid video container) or WebP (an
            # image), so inspect the subtype before rejecting it.
            if signature == b"RIFF" and len(header) >= 12 and header[8:12] == b"AVI ":
                break
            if signature == b"RIFF" and len(header) >= 12 and header[8:12] == b"WEBP":
                return "invalid", "视频文件实际是 WebP 图片"
            if signature == b"BM" and len(header) >= 14 and header[6:10] != b"\x00\x00\x00\x00":
                continue
            return "invalid", f"视频文件实际以 {label} 图片头开始"

    detected = _detect_video_container(header)

    if suffix in {".mkv", ".webm"}:
        if detected == "Matroska":
            return "valid", "Matroska 文件头正常"
        if detected is not None:
            return "valid", f"{detected} 视频容器文件头正常（扩展名为 {suffix}）"
        return "invalid", "MKV/WebM 文件头不是 Matroska 格式"
    if suffix in {".mp4", ".m4v", ".mov", ".3gp", ".3g2"}:
        # A normal ISO-BMFF file has an ftyp/styp box near the beginning.  A
        # small amount of leading metadata is tolerated, but not arbitrary
        # image/error bytes.  Cross-container renames (e.g. MKV renamed to .mp4)
        # are also playable by ffmpeg/Emby and must not be rejected.
        if detected == "ISO-BMFF":
            return "valid", "ISO-BMFF 文件头正常"
        if detected is not None:
            return "valid", f"{detected} 视频容器文件头正常（扩展名为 {suffix}）"
        return "invalid", "MP4/MOV 文件头缺少 ftyp/styp 标识"
    if suffix == ".avi":
        if detected == "AVI":
            return "valid", "AVI 文件头正常"
        if detected is not None:
            return "valid", f"{detected} 视频容器文件头正常（扩展名为 {suffix}）"
        return "invalid", "AVI 文件头不符合 RIFF/AVI 格式"
    if suffix == ".flv":
        if header.startswith(b"FLV"):
            return "valid", "FLV 文件头正常"
        if detected is not None:
            return "valid", f"{detected} 视频容器文件头正常（扩展名为 {suffix}）"
        return "invalid", "FLV 文件头不符合格式"
    if suffix == ".ts":
        if (
            header[:1] == b"\x47"
            or (len(header) >= 5 and header[4:5] == b"\x47")
            or (len(header) > 188 and header[188:189] == b"\x47")
        ):
            return "valid", "MPEG-TS 文件头正常"
        if detected is not None:
            return "valid", f"{detected} 视频容器文件头正常（扩展名为 {suffix}）"
        if len(header) <= 188 and not header.lstrip().startswith((b"<", b"{", b"HTTP/")):
            return "unknown", "TS 样本不足 189 字节，无法确认是否存在偏移同步字节"
        return "invalid", "TS 文件头未找到 MPEG-TS 同步字节"
    if suffix in {".m2ts", ".mts"}:
        if detected is not None:
            return "valid", f"{detected} 视频容器文件头正常（扩展名为 {suffix}）"
        return "invalid", "M2TS/MTS 文件头未找到 MPEG-TS 同步字节"

    return "unknown", "暂不支持该扩展名的文件头校验"
