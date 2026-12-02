"""Classify permanent source failures without treating network errors as expiry."""

from __future__ import annotations

import re


_URL_RE = re.compile(r"https?://\S+", re.I)
_ID_PARAM_RE = re.compile(
    r"\b(?:pwd_id|pdir_fid|fid|stoken|task_id|share_id|file_id)\s*[:=]\s*[^\s,'\";)&]+",
    re.I,
)
_TRANSIENT_HTTP_OR_NET_ERROR = re.compile(
    r"(?:(?:client|server)\s+error\s*['\"]?(?:401|403|408|429|5\d{2})|"
    r"\bhttp(?:\s+status)?\s*[:=]?\s*(?:401|403|408|429|5\d{2})\b|"
    r"too\s+many\s+requests|rate\s*limit|timed?\s*out|timeout|readerror|"
    r"connecterror|network|connection\s+(?:reset|refused|aborted|closed)|"
    r"cookie\s+is\s+(?:invalid|expired)|unauthorized)",
    re.I,
)
_PERMANENT_SOURCE_ERROR = re.compile(
    r"(?:分享.*(?:失效|取消|不存在|删除)|(?:取消|删除).*分享|文件.*(?:不存在|删除)|"
    r"share.*(?:expired|invalid|cancelled|deleted|not\s+found|unavailable)|"
    r"file.*(?:deleted|not\s+found)|"
    r"no verified video file found|demo share marked invalid|"
    r"^\s*(?:expired|invalid|not\s+found)\s*$|"
    r"(?:client\s+error\s*['\"]?404\b|http(?:\s+status)?\s*[:=]?\s*404\b|"
    r"status(?:\s+code)?\s*[:=]?\s*404\b|\b404\s+not\s+found\b|^\s*404\s*$))",
    re.I,
)


def is_permanent_source_error(error: object) -> bool:
    """Return true only for errors that explicitly mean the share/file is gone."""
    raw = str(error or "")
    sanitized = _ID_PARAM_RE.sub("", _URL_RE.sub("", raw))
    if _TRANSIENT_HTTP_OR_NET_ERROR.search(sanitized):
        return False
    return bool(_PERMANENT_SOURCE_ERROR.search(sanitized))
