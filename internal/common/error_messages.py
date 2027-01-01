"""Translate technical/English runtime errors into concise, user-friendly Chinese."""

from __future__ import annotations

import re

from internal.common.logging import redact_text

_SQL_TAIL_RE = re.compile(r"\s*(?:\[SQL:.*|\[parameters:.*|Background on this error at:.*)", re.S | re.I)
_HTTPX_DOC_RE = re.compile(r"\s*For more information check:\s*https?://\S+", re.I)
_SQLALCHEMY_PREFIX_RE = re.compile(r"\(sqlalchemy\.[^)]+\)\s*:?\s*", re.I)
_ASYNCPG_CLASS_RE = re.compile(r"<class\s+'[^']+'>\s*:?\s*", re.I)
_HTTP_CODE_RE = re.compile(r"(?:HTTP|status[_\s-]?code|Client error|Server error)\s*['\"]?(\d{3})['\"]?", re.I)
_PLAYBACK_HTTP_PREFIX_RE = re.compile(r"^playback_http_(\d{3})(?:\s*:\s*(.*))?$", re.I | re.S)
_PLAYBACK_INTERNAL_PREFIX_RE = re.compile(r"^playback_internal_error(?:\s*:\s*(.*))?$", re.I | re.S)
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_EXACT_CODE_MAP: dict[str, str] = {
    "upstream_stream_ended_early": "上游网盘视频流提前中断",
    "upstream_stream_interrupted": "上游网盘视频流传输中断",
    "parallel_segment_failed": "并发拉流分片失败",
    "parallel_source_refresh_failed": "并发拉流刷新直链失败",
    "stream_source_refresh_failed": "续传拉流刷新直链失败",
    "stream_continuation_failed": "上游视频流续传失败",
    "resource is busy": "资源正在转存或处理中，请几秒后重试",
    "playback temporarily unavailable": "当前播放暂时不可用，已自动加入修复队列",
    "playback temporarily unavailable; automatic repair queued": "当前播放暂时不可用，已自动加入修复队列",
    "playback coordination unavailable": "播放并发协调服务暂不可用，请稍后重试",
    "tmdb metadata unavailable": "TMDB 影视元数据暂时无法获取（请检查网络或代理）",
    "media file not found": "媒体文件记录不存在",
    "all quark sources invalid": "当前绑定的所有夸克分享源均已失效",
    "no available source": "当前没有可用的有效夸克来源",
    "no valid source": "当前没有可用的有效夸克来源",
}

_STATUS_LABEL_MAP: dict[str, str] = {
    "queued": "排队中",
    "running": "执行中",
    "deferred": "等待重试",
    "retry": "等待重试",
    "partial": "部分完成",
    "success": "成功",
    "failed": "失败",
    "stopped": "已停止",
    "cancelled": "已取消",
    "interrupted": "已中断",
    "expired": "已过期",
    "unknown": "未知状态",
}


def translate_status_label(status: str | None) -> str:
    key = str(status or "").strip().lower()
    return _STATUS_LABEL_MAP.get(key, key or "未知状态")


def _clean_technical_noise(text: str) -> str:
    cleaned = _SQL_TAIL_RE.sub("", text)
    cleaned = _HTTPX_DOC_RE.sub("", cleaned)
    cleaned = _SQLALCHEMY_PREFIX_RE.sub("", cleaned)
    cleaned = _ASYNCPG_CLASS_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _http_status_zh(code: int) -> str:
    mapping = {
        400: "请求参数异常（HTTP 400）",
        401: "上游登录凭据未授权或已过期（HTTP 401）",
        403: "上游接口拒绝访问或触发风控限流（HTTP 403）",
        404: "目标资源或接口不存在（HTTP 404）",
        408: "上游接口请求超时（HTTP 408）",
        429: "请求过于频繁，触发上游限流（HTTP 429），请稍后重试",
        500: "服务端或上游接口内部错误（HTTP 500）",
        502: "上游网盘或播放网关暂时不可用（HTTP 502）",
        503: "服务暂时不可用或正忙（HTTP 503），请稍后重试",
        504: "上游网盘网关响应超时（HTTP 504）",
    }
    return mapping.get(code, f"上游接口返回异常状态（HTTP {code}）")


def humanize_error_message(
    error: str | Exception | None,
    *,
    fallback: str = "操作执行失败，请稍后重试",
    max_length: int = 280,
) -> str:
    """Convert raw Python/SQLAlchemy/HTTP/Quark/TMDB errors into readable Chinese."""
    if error is None:
        return fallback
    raw_text = str(error) if not isinstance(error, Exception) else (str(error) or type(error).__name__)
    redacted = redact_text(raw_text).strip()
    if not redacted:
        return fallback

    # 1. Exact known internal codes / English phrases
    low_exact = redacted.lower().strip()
    if low_exact in _EXACT_CODE_MAP:
        return _EXACT_CODE_MAP[low_exact][:max_length]

    # 2. Structured playback prefixes (playback_http_500: ..., playback_internal_error: ...)
    m_pb_http = _PLAYBACK_HTTP_PREFIX_RE.match(redacted)
    if m_pb_http:
        code = int(m_pb_http.group(1))
        suffix = (m_pb_http.group(2) or "").strip()
        base_map = {
            500: "播放接口返回 HTTP 500（原分享源可能已失效或转存失败）",
            502: "上游网盘/播放网关返回 HTTP 502（直链获取或拉流失败）",
            504: "上游网盘响应超时（HTTP 504）",
        }
        if suffix:
            translated_suffix = humanize_error_message(suffix, fallback=suffix, max_length=180)
            if str(code) in translated_suffix:
                return translated_suffix[:max_length]
            return f"播放接口返回 HTTP {code}（{translated_suffix}）"[:max_length]
        return base_map.get(code, _http_status_zh(code))[:max_length]

    m_pb_int = _PLAYBACK_INTERNAL_PREFIX_RE.match(redacted)
    if m_pb_int:
        suffix = (m_pb_int.group(1) or "").strip()
        if suffix:
            inner = humanize_error_message(suffix, fallback=suffix, max_length=180)
            return f"播放链路内部异常：{inner}"[:max_length]
        return "播放链路内部异常，请稍后重试"

    cleaned = _clean_technical_noise(redacted)
    low = cleaned.lower()

    # 3. Database / SQLAlchemy / asyncpg / sqlite errors
    if (
        "duplicate key value violates unique constraint" in low
        or "unique constraint failed" in low
        or "uniqueviolationerror" in low
    ):
        if "uq_directed_search_candidate" in low:
            return "搜索结果写入时遇到重复候选记录（数据库唯一键冲突），请重新搜索一次"
        return "数据库写入冲突（存在重复记录），请稍后重试"
    if (
        "not null constraint failed" in low
        or "notnullviolationerror" in low
        or "violates not-null constraint" in low
    ):
        return "数据保存失败（关联字段缺失），系统已自动回滚，请稍后重试"
    if "foreign key constraint" in low or "foreignkeyviolationerror" in low:
        return "关联的媒体或任务记录已发生变动，请刷新后重试"
    if "deadlock" in low or "database is locked" in low or "could not obtain lock" in low:
        return "数据库正忙（并发锁等待），请稍后重试"
    if "integrityerror" in low:
        return "数据一致性校验冲突，请稍后重试"
    if "operationalerror" in low or "interfaceerror" in low or "connection does not exist" in low:
        return "数据库连接暂时中断，请稍后重试"

    # 4. Timeout & network errors (for mixed Chinese + raw exception tail, preserve Chinese prefix via step 6)
    has_cjk = bool(_HAS_CJK_RE.search(cleaned))
    if not has_cjk and (
        low == "timeouterror"
        or "timeouterror" in low
        or "readtimeout" in low
        or "connecttimeout" in low
        or "pooltimeout" in low
        or "timed out" in low
        or "deadline exceeded" in low
    ):
        return "请求上游接口超时（可能因网络波动、夸克限流或失效链接过多）"
    if not has_cjk and ("connecterror" in low or "connection refused" in low or "connection reset" in low):
        return "无法连接到上游服务（网络连接被拒绝或重置），请稍后重试"
    if "remoteprotocolerror" in low or "server disconnected" in low or "eof occurred" in low:
        return "上游服务器提前断开连接，请稍后重试"
    if "ssl" in low and ("error" in low or "certificate" in low or "handshake" in low):
        return "上游接口 HTTPS 安全握手失败，请稍后重试"
    if "name or service not known" in low or "temporary failure in name resolution" in low or "nodename nor servname" in low:
        return "域名解析失败，请检查服务器网络与 DNS 配置"

    # 5. HTTP status codes (httpx.HTTPStatusError / Client error '404' etc.)
    m_http = _HTTP_CODE_RE.search(cleaned)
    if m_http and ("client error" in low or "server error" in low or "httpstatuserror" in low or not _HAS_CJK_RE.search(cleaned)):
        code = int(m_http.group(1))
        if "quark" in low or "pan.quark.cn" in low or "drive-pc.quark.cn" in low:
            if code == 404:
                return "夸克分享链接已失效或文件已被删除（HTTP 404）"
            if code in {403, 429}:
                return f"夸克接口触发风控限流或拒绝访问（HTTP {code}），请稍后重试"
            if code == 401:
                return "夸克账号登录态已过期，请前往后台重新扫码登录（HTTP 401）"
        if "themoviedb" in low or "tmdb" in low:
            return f"TMDB 影视元数据接口请求失败（HTTP {code}），请检查网络或代理"
        return _http_status_zh(code)

    # 6. Domain-specific English phrases (including mixed strings)
    phrase_replacements = [
        ("TMDB metadata unavailable", "TMDB 影视元数据暂时无法获取"),
        ("ConnectError", "上游网络连接失败"),
        ("TimeoutError", "请求上游接口超时"),
        ("ReadTimeout", "上游接口读取超时"),
        ("ConnectTimeout", "上游接口连接超时"),
        ("All Quark sources invalid", "当前已绑定的所有夸克分享源均已失效"),
        ("All sources failed", "所有候选夸克分享源均转存失败"),
        ("Share expired", "夸克分享链接已失效"),
        ("share expired", "夸克分享链接已失效"),
        ("file not found", "网盘内对应文件不存在"),
        ("File not found", "网盘内对应文件不存在"),
        ("not found", "目标资源不存在"),
        ("Transfer failed", "夸克网盘转存失败"),
        ("transfer failed", "夸克网盘转存失败"),
        ("cookie expired", "夸克账号登录态已过期"),
        ("unauthorized", "登录凭据未授权或已过期"),
        ("Permission denied", "权限不足"),
        ("Resource is busy", "资源正在处理中，请几秒后重试"),
        ("Directed search ownership changed", "搜索任务已被其他后台进程接管"),
    ]
    translated = cleaned
    for eng, zh in phrase_replacements:
        if eng in translated:
            translated = translated.replace(eng, zh)

    # 7. Strip embedded httpx English boilerplate inside Chinese sentences
    if "Client error '" in translated or "Server error '" in translated:
        translated = re.sub(
            r"(?:Client|Server) error '(\d{3})[^']*' for url '[^']*'",
            lambda m: _http_status_zh(int(m.group(1))),
            translated,
        )

    # 8. If the remaining message is still pure technical English with no Chinese characters,
    # provide a clean Chinese explanation while preserving a short concise code hint if useful.
    if not _HAS_CJK_RE.search(translated):
        if "keyerror" in low or "attributeerror" in low or "typeerror" in low:
            return "后台处理数据时出现内部异常，请稍后重试"
        if "valueerror" in low:
            detail_match = re.search(r"valueerror\s*[:(]\s*([^)\n]{1,120})", translated, re.I)
            if detail_match and detail_match.group(1).strip():
                return f"参数或数据校验失败（{detail_match.group(1).strip()}）"[:max_length]
            return "后台处理数据时出现参数异常，请稍后重试"
        if "cancellederror" in low:
            return "任务已被取消或中断"
        if "permission" in low or "forbidden" in low:
            return "访问被拒绝或权限不足"
        if "memory" in low:
            return "系统内存不足，操作被中止"
        if any(
            marker in low
            for marker in (
                "invalid keyword argument",
                "unexpected keyword argument",
                "has no attribute",
                "is not defined",
                "missing 1 required",
                "missing required",
                "takes no arguments",
                "positional argument",
                "object is not callable",
                "object is not subscriptable",
            )
        ):
            return "后台程序内部错误（代码缺陷，已记录日志，需修复后重试）"
        return f"操作出现异常（{translated[:100]}）"[:max_length]

    return translated[:max_length]


_TECHNICAL_ERROR_LINE_RE = re.compile(
    r"(?:traceback|exception|error|timeout|timed\s+out|failed|invalid|unauthorized|forbidden|"
    r"not\s+found|refused|disconnected|sqlalchemy|asyncpg|httpx|playback_http_|playback_internal_|"
    r"client\s+error\s*'|server\s+error\s*'|http\s+[45]\d{2}\b|status[_\s-]?code|constraint\s+failed|"
    r"duplicate\s+key|deadlock|is\s+not\s+defined|has\s+no\s+attribute|keyword\s+argument)",
    re.I,
)


def _looks_like_technical_error_line(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    low = stripped.lower()
    if low in _EXACT_CODE_MAP:
        return True
    if stripped.startswith(("http://", "https://", "/", "```")):
        return False
    return bool(_TECHNICAL_ERROR_LINE_RE.search(stripped))


def translate_notification_text(text: str | None, *, max_length: int = 3500) -> str:
    """Translate embedded English/technical errors line-by-line while keeping Markdown layout."""
    raw = redact_text(str(text or "")).strip()
    if not raw:
        return ""
    # If the whole text has no Chinese at all, translate only if it looks like an error message.
    if not _HAS_CJK_RE.search(raw):
        if _looks_like_technical_error_line(raw):
            return humanize_error_message(raw, fallback=raw, max_length=max_length)
        return raw[:max_length]
    lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append("")
            continue
        low = stripped.lower()
        needs_translation = (
            (not _HAS_CJK_RE.search(stripped) and _looks_like_technical_error_line(stripped))
            or "sqlalchemy." in low
            or "duplicate key value" in low
            or "not null constraint" in low
            or "client error '" in low
            or "server error '" in low
            or "for more information check:" in low
            or "tmdb metadata unavailable" in low
            or "all quark sources invalid" in low
            or "timeouterror" in low
            or "connecterror" in low
            or "readtimeout" in low
            or "connecttimeout" in low
            or "playback_http_" in low
        )
        if needs_translation:
            # Preserve bold field label prefix like "**具体原因**：..."
            m_label = re.match(r"^(\*\*[^*]+\*\*[：:]\s*)(.+)$", stripped)
            if m_label:
                lines.append(m_label.group(1) + humanize_error_message(m_label.group(2), max_length=max_length))
            else:
                lines.append(humanize_error_message(stripped, max_length=max_length))
        else:
            lines.append(line)
    return "\n".join(lines)[:max_length]

