"""Classify permanent source failures without treating network errors as expiry."""

from __future__ import annotations

import re


_URL_RE = re.compile(r"https?://\S+", re.I)
_ID_PARAM_RE = re.compile(
    r"\b(?:pwd_id|pdir_fid|fid|stoken|task_id|share_id|file_id)\s*[:=]\s*[^\s,'\";)&]+",
    re.I,
)
_EXPLICIT_PERMANENT_QUARK_ERROR = re.compile(
    r"(?:分享者.*封禁|链接查看受限|文件涉及违规|涉及违规内容|"
    r"需要提取码|提取码错误|提取码无效|"
    r"\bcode\s*[:=]\s*410(?:04|06|08|09|10|11|12|13|14|15|20|21|31)\b)",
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
    r"(?:分享.*(?:失效|取消|不存在|删除|违规|过期|受限|封禁)|(?:取消|删除).*分享|文件.*(?:不存在|删除|违规)|"
    r"share.*(?:expired|invalid|cancelled|deleted|not\s+found|unavailable)|"
    r"file.*(?:deleted|not\s+found|missing)|"
    r"no verified video file found|demo share marked invalid|"
    r"^\s*(?:expired|invalid|not\s+found)\s*$|"
    r"(?:client\s+error\s*['\"]?404\b|http(?:\s+status)?\s*[:=]?\s*404\b|"
    r"status(?:\s+code)?\s*[:=]?\s*404\b|\b404\s+not\s+found\b|^\s*404\s*$))",
    re.I,
)


def is_permanent_source_error(error: object) -> bool:
    """Return true only for errors that explicitly mean the share/file is gone."""
    from adapters.quark.share_guard import QuarkSharePermanentError

    if isinstance(error, QuarkSharePermanentError):
        return True
    raw = str(error or "")
    sanitized = _ID_PARAM_RE.sub("", _URL_RE.sub("", raw))
    if _EXPLICIT_PERMANENT_QUARK_ERROR.search(sanitized):
        return True
    if _TRANSIENT_HTTP_OR_NET_ERROR.search(sanitized):
        return False
    return bool(_PERMANENT_SOURCE_ERROR.search(sanitized))
