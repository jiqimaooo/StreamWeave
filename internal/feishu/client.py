"""Async Feishu OpenAPI client and Card JSON 2.0 builders."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import httpx

DEFAULT_FEISHU_API_BASE = "https://open.feishu.cn"

# Feishu OpenAPI permission error codes (missing scope such as im:resource)
_FEISHU_PERMISSION_ERROR_CODES = {99991668, 99991672, 99991679}

# In-process token cache keyed by (api_base, app_id, secret_digest) -> (token, expires_monotonic)
_TOKEN_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_TOKEN_CACHE_MAX_SIZE = 64
_TOKEN_LOCK: asyncio.Lock | None = None


class FeishuPermissionError(ValueError):
    """Raised when the Feishu self-built app lacks the required OpenAPI scope."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def _get_token_lock() -> asyncio.Lock:
    global _TOKEN_LOCK
    if _TOKEN_LOCK is None:
        _TOKEN_LOCK = asyncio.Lock()
    return _TOKEN_LOCK


def infer_receive_id_type(receive_id: str) -> str:
    value = str(receive_id or "").strip()
    if value.startswith("oc_"):
        return "chat_id"
    if value.startswith("ou_"):
        return "open_id"
    if value.startswith("on_"):
        return "union_id"
    if "@" in value:
        return "email"
    return "open_id"


# ---------------------------------------------------------------------------
# Card JSON 2.0 component primitives
# ---------------------------------------------------------------------------

def v2_markdown(
    content: str,
    *,
    text_size: str | None = None,
    text_align: str | None = None,
) -> dict[str, Any]:
    el: dict[str, Any] = {
        "tag": "markdown",
        "content": str(content or "").strip()[:3800],
    }
    if text_size:
        el["text_size"] = text_size
    if text_align in {"left", "center", "right"}:
        el["text_align"] = text_align
    return el


def v2_kpi_bar(
    metrics: list[tuple[str, str, str | None]],
    *,
    background_style: str = "grey",
) -> dict[str, Any]:
    """Render an evenly spaced Card 2.0 KPI strip (value + muted label per column)."""
    columns: list[dict[str, Any]] = []
    for value_text, label, color in metrics:
        val_md = (
            f"<font color='{color}'>**{value_text}**</font>"
            if color
            else f"**{value_text}**"
        )
        columns.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "vertical_spacing": "2px",
                "padding": "8px 2px 8px 2px",
                "elements": [
                    v2_markdown(val_md, text_align="center"),
                    v2_markdown(
                        f"<font color='grey'>{label}</font>",
                        text_size="notation",
                        text_align="center",
                    ),
                ],
            }
        )
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "small",
        "background_style": background_style,
        "columns": columns,
    }


def v2_div(
    content: str,
    *,
    text_size: str = "normal",
    text_color: str | None = None,
) -> dict[str, Any]:
    text_obj: dict[str, Any] = {
        "tag": "plain_text",
        "content": str(content or "")[:1000],
        "text_size": text_size,
    }
    if text_color:
        text_obj["text_color"] = text_color
    return {"tag": "div", "text": text_obj}


def v2_hr() -> dict[str, Any]:
    return {"tag": "hr"}


def v2_img(
    img_key: str,
    *,
    alt: str = "图片",
    mode: str = "fit_horizontal",
    preview: bool = True,
    corner_radius: str | None = "6px",
    scale_type: str | None = None,
) -> dict[str, Any]:
    el: dict[str, Any] = {
        "tag": "img",
        "img_key": str(img_key),
        "alt": {"tag": "plain_text", "content": str(alt or "图片")[:80]},
        "mode": mode,
        "preview": preview,
    }
    if corner_radius:
        el["corner_radius"] = corner_radius
    if scale_type:
        el["scale_type"] = scale_type
    return el


def v2_confirm(title: str, text: str) -> dict[str, Any]:
    return {
        "title": {"tag": "plain_text", "content": str(title)[:60]},
        "text": {"tag": "plain_text", "content": str(text)[:300]},
    }


def v2_button(
    label: str,
    value: dict[str, Any] | None = None,
    *,
    type: str = "default",
    confirm: dict[str, Any] | None = None,
    disabled: bool = False,
    width: str = "fill",
    size: str = "medium",
    form_action_type: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    btn_type = str(type or "default")
    if btn_type not in {
        "default",
        "primary",
        "danger",
        "primary_filled",
        "danger_filled",
        "primary_text",
        "danger_text",
        "text",
        "laser",
    }:
        btn_type = "default"
    btn: dict[str, Any] = {
        "tag": "button",
        "type": btn_type,
        "size": size,
        "width": width,
        "text": {"tag": "plain_text", "content": str(label)[:40]},
    }
    if name:
        btn["name"] = name
    if disabled:
        btn["disabled"] = True
    if form_action_type:
        btn["form_action_type"] = form_action_type
        if value is not None:
            btn["value"] = value
    elif value is not None:
        btn["behaviors"] = [{"type": "callback", "value": value}]
    if confirm:
        btn["confirm"] = confirm
    return btn


def v2_button_row(
    buttons: list[dict[str, Any]],
    *,
    max_per_row: int = 3,
    horizontal_spacing: str = "small",
    vertical_spacing: str = "small",
) -> list[dict[str, Any]]:
    """Arrange Card 2.0 buttons cleanly into horizontal column_set rows."""
    cleaned = [b for b in buttons if isinstance(b, dict)]
    if not cleaned:
        return []
    per_row = max(1, min(int(max_per_row), 4))
    rows: list[dict[str, Any]] = []
    for start in range(0, len(cleaned), per_row):
        chunk = cleaned[start : start + per_row]
        columns = [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [btn],
            }
            for btn in chunk
        ]
        rows.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": horizontal_spacing,
                "background_style": "default",
                "columns": columns,
            }
        )
    return rows


def v2_poster_section(
    img_key: str | None,
    markdown_content: str,
    *,
    alt: str = "海报",
    img_weight: int = 1,
    text_weight: int = 3,
    extra_right_elements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Render a left-poster + right-markdown layout when img_key is available."""
    if not img_key:
        return v2_markdown(markdown_content)
    right_elements: list[dict[str, Any]] = [v2_markdown(markdown_content)]
    if extra_right_elements:
        right_elements.extend(el for el in extra_right_elements if isinstance(el, dict))
    right_col: dict[str, Any] = {
        "tag": "column",
        "width": "weighted",
        "weight": text_weight,
        "vertical_align": "top",
        "elements": right_elements,
    }
    if extra_right_elements:
        right_col["vertical_spacing"] = "small"
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "default",
        "background_style": "default",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": img_weight,
                "vertical_align": "top",
                "elements": [
                    v2_img(img_key, alt=alt, mode="fit_horizontal", preview=True),
                ],
            },
            right_col,
        ],
    }


def v2_select_static(
    name: str,
    placeholder: str,
    options: list[tuple[str, str]],
    *,
    initial_option: str | None = None,
    value: dict[str, Any] | None = None,
    width: str = "fill",
    required: bool = False,
) -> dict[str, Any]:
    el: dict[str, Any] = {
        "tag": "select_static",
        "name": name,
        "width": width,
        "placeholder": {"tag": "plain_text", "content": str(placeholder)[:60]},
        "options": [
            {
                "text": {"tag": "plain_text", "content": str(label)[:40]},
                "value": str(val),
            }
            for label, val in options
        ],
    }
    if initial_option is not None:
        el["initial_option"] = str(initial_option)
    if required:
        el["required"] = True
    if value is not None:
        el["behaviors"] = [{"type": "callback", "value": value}]
    return el


def v2_input(
    name: str,
    placeholder: str,
    *,
    label: str | None = None,
    required: bool = True,
    default_value: str | None = None,
    width: str = "fill",
    max_length: int = 80,
) -> dict[str, Any]:
    el: dict[str, Any] = {
        "tag": "input",
        "name": name,
        "required": required,
        "width": width,
        "max_length": max_length,
        "placeholder": {"tag": "plain_text", "content": str(placeholder)[:80]},
    }
    if label:
        el["label"] = {"tag": "plain_text", "content": str(label)[:40]}
        el["label_position"] = "top"
    if default_value:
        el["default_value"] = str(default_value)[:max_length]
    return el


def v2_form(name: str, elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "tag": "form",
        "name": name,
        "direction": "vertical",
        "vertical_spacing": "small",
        "elements": elements,
    }


def _convert_legacy_element(el: dict[str, Any]) -> list[dict[str, Any]]:
    """Gracefully upgrade legacy Card 1.0 elements (action/note) into Card 2.0 elements."""
    tag = str(el.get("tag") or "")
    if tag == "action":
        raw_actions = el.get("actions") or []
        btns: list[dict[str, Any]] = []
        for raw in raw_actions:
            if not isinstance(raw, dict):
                continue
            if raw.get("tag") == "button":
                text_obj = raw.get("text")
                label = (
                    str(text_obj.get("content") or "")
                    if isinstance(text_obj, dict)
                    else str(text_obj or "")
                )
                val = raw.get("value")
                btns.append(
                    v2_button(
                        label,
                        val if isinstance(val, dict) else None,
                        type=str(raw.get("type") or "default"),
                        confirm=raw.get("confirm"),
                        disabled=bool(raw.get("disabled")),
                    )
                )
        return v2_button_row(btns)
    if tag == "note":
        parts = []
        for item in el.get("elements") or []:
            if isinstance(item, dict) and item.get("content"):
                parts.append(str(item["content"]))
        if parts:
            return [v2_div(" · ".join(parts), text_size="notation", text_color="grey")]
        return []
    return [el]


def build_card_v2(
    *,
    title: str,
    template: str = "blue",
    elements: list[dict[str, Any]],
    subtitle: str | None = None,
    note: str | None = None,
    vertical_spacing: str = "small",
) -> dict[str, Any]:
    """Build a Feishu Card JSON 2.0 payload."""
    body_elements: list[dict[str, Any]] = []
    for el in elements:
        if isinstance(el, dict):
            body_elements.extend(_convert_legacy_element(el))
    if note:
        body_elements.append(
            v2_div(str(note)[:200], text_size="notation", text_color="grey")
        )
    header: dict[str, Any] = {
        "template": template,
        "title": {"tag": "plain_text", "content": str(title)[:120]},
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": str(subtitle)[:120]}
    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "enable_forward": True,
            "update_multi": True,
            "width_mode": "fill",
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": vertical_spacing,
            "elements": body_elements,
        },
    }


def build_notification_card(
    *,
    title: str,
    message: str,
    severity: str = "info",
    kind: str = "system",
    context: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    note: str | None = None,
    poster_img_key: str | None = None,
    subtitle: str | None = None,
) -> dict[str, Any]:
    """Build a Feishu Card JSON 2.0 notification card with optional poster & action buttons."""
    sev = str(severity or "info").lower()
    if kind == "playback_start":
        template, icon = "indigo", "🎬"
    elif sev in {"critical", "error"}:
        template, icon = "red", "🔴"
    elif sev == "warning":
        template, icon = "orange", "🟡"
    elif sev == "success":
        template, icon = "green", "🟢"
    else:
        template, icon = "blue", "🔵"

    body_text = str(message or "").strip()[:3500]
    elements: list[dict[str, Any]] = [
        v2_poster_section(poster_img_key, body_text, alt=title[:40]),
    ]

    button_specs = list(actions or [])
    ctx = context or {}
    incident_id = str(ctx.get("incident_id") or "").strip()

    if not button_specs:
        if kind == "playback_repair" and sev in {"error", "warning"}:
            media_file_id = str(ctx.get("media_file_id") or "").strip()
            media_title = str(ctx.get("title") or "").strip()
            if media_file_id:
                button_specs.append(
                    {
                        "label": "立即重修",
                        "type": "primary_filled",
                        "value": {
                            "action": "retry_repair",
                            "media_file_id": media_file_id,
                            "title": media_title,
                            "incident_id": incident_id,
                        },
                    }
                )
            if media_title:
                button_specs.append(
                    {
                        "label": "搜替代源",
                        "type": "default",
                        "value": {
                            "action": "search_title",
                            "title": media_title,
                            "media_item_id": str(ctx.get("media_item_id") or ""),
                        },
                    }
                )
            if incident_id:
                button_specs.append(
                    {
                        "label": "已处理",
                        "type": "default",
                        "value": {
                            "action": "incident_action",
                            "incident_id": incident_id,
                            "op": "resolve",
                            "from_card": "push",
                        },
                    }
                )
        elif incident_id and sev in {"critical", "error", "warning"}:
            button_specs.append(
                {
                    "label": "已处理",
                    "type": "primary",
                    "value": {
                        "action": "incident_action",
                        "incident_id": incident_id,
                        "op": "resolve",
                        "from_card": "push",
                    },
                }
            )
            button_specs.append(
                {
                    "label": "忽略",
                    "type": "default",
                    "value": {
                        "action": "incident_action",
                        "incident_id": incident_id,
                        "op": "acknowledge",
                        "from_card": "push",
                    },
                }
            )
            button_specs.append(
                {
                    "label": "控制台",
                    "type": "default",
                    "value": {"action": "nav_panel", "panel": "home"},
                }
            )
        elif kind == "playback_start":
            button_specs.append(
                {
                    "label": "正在播放",
                    "type": "default",
                    "value": {"action": "nav_panel", "panel": "playing"},
                }
            )
            button_specs.append(
                {
                    "label": "打开控制台",
                    "type": "default",
                    "value": {"action": "nav_panel", "panel": "home"},
                }
            )
        elif kind in {"ingest_summary", "watchlist_found", "resource_found"}:
            button_specs.append(
                {
                    "label": "打开控制台",
                    "type": "default",
                    "value": {"action": "nav_panel", "panel": "home"},
                }
            )

    if button_specs:
        elements.append(v2_hr())
        v2_btns = [
            v2_button(
                str(btn["label"])[:40],
                btn.get("value"),
                type=str(btn.get("type") or "default"),
                confirm=btn.get("confirm"),
                disabled=bool(btn.get("disabled")),
            )
            for btn in button_specs[:6]
        ]
        elements.extend(v2_button_row(v2_btns, max_per_row=3))

    return build_card_v2(
        title=f"{icon} {title}",
        template=template,
        elements=elements,
        subtitle=subtitle,
        note=note,
    )


def build_interactive_card(
    *,
    title: str,
    template: str = "blue",
    sections: list[dict[str, Any]],
    subtitle: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Generic Feishu Card JSON 2.0 builder for bot conversations."""
    return build_card_v2(
        title=title,
        template=template,
        elements=sections,
        subtitle=subtitle,
        note=note,
    )


class FeishuAppClient:
    """Thin async Feishu OpenAPI client for self-built enterprise apps."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        api_base: str = DEFAULT_FEISHU_API_BASE,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.api_base = (api_base or DEFAULT_FEISHU_API_BASE).strip().rstrip("/")
        self.transport = transport
        self.timeout = timeout

    def _cache_key(self) -> tuple[str, str, str]:
        digest = hashlib.sha256(self.app_secret.encode("utf-8")).hexdigest()[:16]
        return (self.api_base, self.app_id, digest)

    async def get_tenant_access_token(self, *, force_refresh: bool = False) -> str:
        key = self._cache_key()
        now = time.monotonic()
        cached = _TOKEN_CACHE.get(key)
        if not force_refresh and cached is not None and cached[1] > now:
            return cached[0]

        async with _get_token_lock():
            now = time.monotonic()
            cached = _TOKEN_CACHE.get(key)
            if not force_refresh and cached is not None and cached[1] > now:
                return cached[0]

            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.post(
                    f"{self.api_base}/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": self.app_id, "app_secret": self.app_secret},
                )
            if not 200 <= response.status_code < 300:
                raise ValueError(f"飞书获取令牌失败：HTTP {response.status_code}")
            data = response.json()
            if data.get("code") != 0 or not data.get("tenant_access_token"):
                raise ValueError(f"飞书鉴权失败：{data.get('msg') or data.get('code')}")
            token = str(data["tenant_access_token"])
            expire = max(60, int(data.get("expire") or 7200) - 300)
            if len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX_SIZE:
                expired_keys = [k for k, (_, exp) in _TOKEN_CACHE.items() if exp <= now]
                for k in expired_keys:
                    _TOKEN_CACHE.pop(k, None)
                while len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX_SIZE:
                    _TOKEN_CACHE.pop(next(iter(_TOKEN_CACHE)))
            _TOKEN_CACHE[key] = (token, now + expire)
            return token

    async def _post_authed(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data_body: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        method: str = "POST",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        req_timeout = self.timeout if timeout is None else float(timeout)
        for attempt in range(2):
            token = await self.get_tenant_access_token(force_refresh=(attempt == 1))
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=req_timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                request_kwargs: dict[str, Any] = {
                    "params": params,
                    "headers": {"Authorization": f"Bearer {token}"},
                }
                if files is not None:
                    request_kwargs["data"] = data_body
                    request_kwargs["files"] = files
                else:
                    request_kwargs["json"] = json_body
                response = await client.request(
                    method,
                    f"{self.api_base}{path}",
                    **request_kwargs,
                )
            if response.status_code == 401 and attempt == 0:
                _TOKEN_CACHE.pop(self._cache_key(), None)
                continue
            try:
                data = response.json()
            except ValueError:
                data = None
            # Feishu frequently returns HTTP 400 with code 99991663 / 99991664 for expired token.
            if isinstance(data, dict) and data.get("code") in {99991663, 99991664} and attempt == 0:
                _TOKEN_CACHE.pop(self._cache_key(), None)
                continue
            code = data.get("code") if isinstance(data, dict) else None
            if response.status_code == 403 or (
                isinstance(code, int) and code in _FEISHU_PERMISSION_ERROR_CODES
            ):
                msg = (data.get("msg") if isinstance(data, dict) else None) or f"HTTP {response.status_code}"
                raise FeishuPermissionError(f"飞书接口权限不足({code or response.status_code})：{msg}", code=code)
            if not 200 <= response.status_code < 300:
                if isinstance(data, dict) and code is not None:
                    raise ValueError(
                        f"飞书接口返回 HTTP {response.status_code} ({code})：{data.get('msg') or '未知错误'}"
                    )
                raise ValueError(f"飞书接口返回 HTTP {response.status_code}")
            if not isinstance(data, dict):
                raise ValueError("飞书接口返回非 JSON 响应")
            if code != 0:
                raise ValueError(f"飞书接口错误({code})：{data.get('msg') or '未知错误'}")
            return data
        raise ValueError("飞书令牌重试失败")

    async def upload_image(
        self,
        image_bytes: bytes,
        *,
        filename: str = "image.jpg",
        content_type: str = "image/jpeg",
        image_type: str = "message",
        timeout: float = 8.0,
    ) -> str:
        """Upload an image to Feishu IM and return its ``image_key``."""
        if not image_bytes:
            raise ValueError("图片内容为空")
        if len(image_bytes) > 10 * 1024 * 1024:
            raise ValueError("图片超过飞书 10MB 上传限制")
        data = await self._post_authed(
            "/open-apis/im/v1/images",
            data_body={"image_type": image_type},
            files={"image": (filename, image_bytes, content_type)},
            timeout=timeout,
        )
        image_key = str((data.get("data") or {}).get("image_key") or "").strip()
        if not image_key:
            raise ValueError("飞书未返回有效的 image_key")
        return image_key

    async def send_card(
        self,
        receive_id: str,
        card: dict[str, Any],
        *,
        receive_id_type: str | None = None,
    ) -> str | None:
        rid = str(receive_id or "").strip()
        if not rid:
            raise ValueError("缺少飞书消息接收者 ID")
        id_type = receive_id_type or infer_receive_id_type(rid)
        data = await self._post_authed(
            "/open-apis/im/v1/messages",
            params={"receive_id_type": id_type},
            json_body={
                "receive_id": rid,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        return (data.get("data") or {}).get("message_id")

    async def send_text(
        self,
        receive_id: str,
        text: str,
        *,
        receive_id_type: str | None = None,
    ) -> str | None:
        rid = str(receive_id or "").strip()
        if not rid:
            raise ValueError("缺少飞书消息接收者 ID")
        id_type = receive_id_type or infer_receive_id_type(rid)
        data = await self._post_authed(
            "/open-apis/im/v1/messages",
            params={"receive_id_type": id_type},
            json_body={
                "receive_id": rid,
                "msg_type": "text",
                "content": json.dumps({"text": text[:4000]}, ensure_ascii=False),
            },
        )
        return (data.get("data") or {}).get("message_id")

    async def reply_card(self, message_id: str, card: dict[str, Any]) -> str | None:
        data = await self._post_authed(
            f"/open-apis/im/v1/messages/{message_id}/reply",
            json_body={
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        return (data.get("data") or {}).get("message_id")

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        await self._post_authed(
            f"/open-apis/im/v1/messages/{message_id}",
            method="PATCH",
            json_body={
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
