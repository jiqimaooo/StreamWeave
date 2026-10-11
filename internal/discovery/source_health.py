"""Classify permanent source failures without treating network errors as expiry."""

from __future__ import annotations

import re


_PERMANENT_SOURCE_ERROR = re.compile(
    r"(?:分享.*(?:失效|取消|不存在|删除)|(?:取消|删除).*分享|文件.*(?:不存在|删除)|"
    r"share.*(?:expired|invalid|cancelled|deleted|not\s+found|unavailable)|"
    r"file.*(?:deleted|not\s+found)|"
    r"no verified video file found|demo share marked invalid|"
    r"^\s*(?:expired|invalid|not\s+found)\s*$|"
    r"(?:^|\D)404(?:\D|$))",
    re.I,
)


def is_permanent_source_error(error: object) -> bool:
    """Return true only for errors that explicitly mean the share/file is gone."""
    return bool(_PERMANENT_SOURCE_ERROR.search(str(error or "")))
