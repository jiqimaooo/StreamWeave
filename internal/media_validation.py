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


def validate_video_header(filename: str | None, header: bytes) -> tuple[str, str]:
    """Return ``(status, reason)`` for a bounded media prefix.

    ``status`` is one of ``valid``, ``invalid`` or ``unknown``.  Unknown is
    reserved for extensions whose container cannot be checked safely; it must
    not be presented as a confirmed media format.  The check deliberately
    rejects a known image signature before checking the filename extension.
    """

    if not header:
        return "unknown", "未读取到文件头"

    for signature, label in _IMAGE_SIGNATURES:
        if header.startswith(signature):
            # RIFF can be either AVI (a valid video container) or WebP (an
            # image), so inspect the subtype before rejecting it.
            if signature == b"RIFF" and len(header) >= 12 and header[8:12] == b"AVI ":
                break
            if signature == b"RIFF" and len(header) >= 12 and header[8:12] == b"WEBP":
                return "invalid", "视频文件实际是 WebP 图片"
            return "invalid", f"视频文件实际以 {label} 图片头开始"

    suffix = PurePosixPath(filename or "").suffix.lower()
    if suffix in {".mkv", ".webm"}:
        if header.startswith(b"\x1a\x45\xdf\xa3"):
            return "valid", "Matroska 文件头正常"
        return "invalid", "MKV/WebM 文件头不是 Matroska 格式"
    if suffix in {".mp4", ".m4v", ".mov", ".3gp", ".3g2"}:
        # A normal ISO-BMFF file has an ftyp/styp box near the beginning.  A
        # small amount of leading metadata is tolerated, but not arbitrary
        # image/error bytes.
        if b"ftyp" in header[:64] or b"styp" in header[:64]:
            return "valid", "ISO-BMFF 文件头正常"
        return "invalid", "MP4/MOV 文件头缺少 ftyp/styp 标识"
    if suffix == ".avi":
        if header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"AVI ":
            return "valid", "AVI 文件头正常"
        return "invalid", "AVI 文件头不符合 RIFF/AVI 格式"
    if suffix == ".flv":
        if header.startswith(b"FLV"):
            return "valid", "FLV 文件头正常"
        return "invalid", "FLV 文件头不符合格式"
    if suffix == ".ts":
        if header[:1] == b"\x47" or (len(header) > 188 and header[188:189] == b"\x47"):
            return "valid", "MPEG-TS 文件头正常"
        return "invalid", "TS 文件头未找到 MPEG-TS 同步字节"
    if suffix in {".m2ts", ".mts"}:
        # BDAV MPEG-TS uses 192-byte packets (4-byte arrival timestamp + 0x47 sync byte);
        # some remuxed streams also start directly on 0x47.
        if (len(header) >= 5 and header[4:5] == b"\x47") or header[:1] == b"\x47":
            return "valid", "BDAV MPEG-TS 文件头正常"
        return "invalid", "M2TS/MTS 文件头未找到 MPEG-TS 同步字节"

    return "unknown", "暂不支持该扩展名的文件头校验"
