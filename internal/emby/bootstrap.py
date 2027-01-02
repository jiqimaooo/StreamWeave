"""Emby Server first-run initialization and automatic API key provisioning.

Supports two flows verified against official Emby Server 4.9.5.0:

1. **Fresh bundled Emby bootstrap**: detects an uninitialized server via
   ``GET /emby/Startup/Configuration`` (200 = wizard active, 401 = already
   configured), completes the official startup wizard with Chinese locale and
   the requested administrator credentials, authenticates, issues (or reuses)
   a dedicated ``StreamWeave`` permanent API key, and logs out the temporary
   login session.
2. **Existing / external Emby auto-key**: authenticates with an administrator's
   username and password, verifies administrator privileges, issues or reuses
   the dedicated ``StreamWeave`` permanent API key, and immediately discards
   the password and temporary session token.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from internal.common.logging import get_logger, redact_text

logger = get_logger(__name__)

DEFAULT_EMBY_ADMIN_USERNAME = "admin"
DEFAULT_EMBY_ADMIN_PASSWORD = "admin"
DEFAULT_EMBY_APP_NAME = "StreamWeave"

_EMBY_AUTH_HEADER = (
    'MediaBrowser Client="StreamWeave", '
    'Device="Server", '
    'DeviceId="streamweave-bootstrap", '
    'Version="1.0.0"'
)


class EmbyBootstrapError(RuntimeError):
    """Raised when Emby initialization or API key issuance fails."""


@dataclass
class EmbyBootstrapResult:
    ok: bool
    emby_url: str
    api_key: str
    server_name: str = ""
    version: str = ""
    username: str = ""
    wizard_completed: bool = False
    key_created: bool = False
    message: str = ""

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a secret-free summary safe for API responses and audit logs."""
        return {
            "ok": self.ok,
            "emby_url": self.emby_url,
            "server_name": self.server_name,
            "version": self.version,
            "username": self.username,
            "wizard_completed": self.wizard_completed,
            "key_created": self.key_created,
            "message": self.message,
        }


def normalize_emby_url(raw_url: str) -> str:
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned:
        raise EmbyBootstrapError("请先填写 Emby 服务地址（例如 http://emby:8096）")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise EmbyBootstrapError("Emby 服务地址必须是有效的 http:// 或 https:// 地址")
    return cleaned


async def wait_for_emby_ready(
    emby_url: str,
    *,
    timeout_seconds: float = 60.0,
    poll_interval: float = 1.5,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Poll ``/emby/System/Info/Public`` until Emby responds or timeout expires."""
    base = normalize_emby_url(emby_url)
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    last_err: str = "连接超时"
    async with httpx.AsyncClient(timeout=8.0, transport=transport) as client:
        while True:
            try:
                resp = await client.get(
                    f"{base}/emby/System/Info/Public",
                    headers={"Accept": "application/json"},
                )
                if resp.status_code == 200:
                    data = resp.json() if resp.content else {}
                    if isinstance(data, dict):
                        return data
                    return {}
                last_err = f"HTTP {resp.status_code}"
            except Exception as exc:  # noqa: BLE001
                last_err = type(exc).__name__
            if time.monotonic() >= deadline:
                raise EmbyBootstrapError(
                    f"等待 Emby 服务启动就绪超时（{base}，最后状态：{last_err}）"
                )
            await asyncio.sleep(poll_interval)


async def is_startup_wizard_active(
    client: httpx.AsyncClient,
    base_url: str,
) -> bool:
    """Return True iff Emby's unauthenticated first-run wizard endpoint is open."""
    resp = await client.get(
        f"{base_url}/emby/Startup/Configuration",
        headers={"Accept": "application/json"},
    )
    return resp.status_code == 200


async def _complete_startup_wizard(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    username: str,
    password: str,
    ui_culture: str = "zh-CN",
    country_code: str = "CN",
) -> None:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}

    r_cfg = await client.post(
        f"{base_url}/emby/Startup/Configuration",
        headers=headers,
        json={
            "UICulture": ui_culture,
            "MetadataCountryCode": country_code,
            "PreferredMetadataLanguage": ui_culture,
        },
    )
    if r_cfg.status_code >= 400:
        raise EmbyBootstrapError(
            f"Emby 初始化语言与区域设置失败（HTTP {r_cfg.status_code}）"
        )

    r_user = await client.post(
        f"{base_url}/emby/Startup/User",
        headers=headers,
        json={"Name": username, "Password": password},
    )
    if r_user.status_code >= 400:
        raise EmbyBootstrapError(
            f"Emby 初始化管理员账号失败（HTTP {r_user.status_code}）"
        )

    r_remote = await client.post(
        f"{base_url}/emby/Startup/RemoteAccess",
        headers=headers,
        json={
            "EnableRemoteAccess": True,
            "EnableAutomaticPortMapping": False,
        },
    )
    if r_remote.status_code >= 400:
        raise EmbyBootstrapError(
            f"Emby 初始化远程访问配置失败（HTTP {r_remote.status_code}）"
        )

    r_done = await client.post(
        f"{base_url}/emby/Startup/Complete",
        headers=headers,
        json={},
    )
    if r_done.status_code >= 400:
        raise EmbyBootstrapError(
            f"Emby 完成首次初始化向导失败（HTTP {r_done.status_code}）"
        )


async def _find_app_api_key(
    client: httpx.AsyncClient,
    base_url: str,
    session_token: str,
    app_name: str,
) -> str:
    resp = await client.get(
        f"{base_url}/emby/Auth/Keys",
        headers={"X-Emby-Token": session_token, "Accept": "application/json"},
    )
    if resp.status_code in {401, 403}:
        raise EmbyBootstrapError("当前 Emby 账号缺少管理员权限，无法读取或创建 API Key")
    if resp.status_code >= 400:
        raise EmbyBootstrapError(f"查询 Emby API Key 列表失败（HTTP {resp.status_code}）")
    payload = resp.json() if resp.content else {}
    items = payload.get("Items") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        return ""
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("AppName") or "").strip().lower() == app_name.lower():
            token = str(item.get("AccessToken") or "").strip()
            if token:
                return token
    return ""


async def bootstrap_emby(
    emby_url: str,
    *,
    username: str = DEFAULT_EMBY_ADMIN_USERNAME,
    password: str = DEFAULT_EMBY_ADMIN_PASSWORD,
    allow_wizard: bool = True,
    app_name: str = DEFAULT_EMBY_APP_NAME,
    transport: httpx.AsyncBaseTransport | None = None,
) -> EmbyBootstrapResult:
    """Initialize a fresh Emby (if wizard is active) and issue/reuse a permanent API key."""
    base = normalize_emby_url(emby_url)
    clean_user = str(username or "").strip()
    if not clean_user:
        raise EmbyBootstrapError("请填写 Emby 管理员用户名")
    clean_pass = str(password or "")
    clean_app = str(app_name or DEFAULT_EMBY_APP_NAME).strip() or DEFAULT_EMBY_APP_NAME

    wizard_completed = False
    session_token = ""

    async with httpx.AsyncClient(timeout=20.0, transport=transport) as client:
        # 1) Check server reachability
        try:
            pub_resp = await client.get(
                f"{base}/emby/System/Info/Public",
                headers={"Accept": "application/json"},
            )
            if pub_resp.status_code >= 400:
                raise EmbyBootstrapError(
                    f"无法连接 Emby 服务（HTTP {pub_resp.status_code}），请核对服务地址"
                )
            pub_info = pub_resp.json() if pub_resp.content else {}
        except EmbyBootstrapError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise EmbyBootstrapError(
                f"无法连接 Emby 服务（{redact_text(str(exc) or type(exc).__name__)[:160]}）"
            ) from exc

        # 2) Complete first-run Startup Wizard if open and permitted
        if allow_wizard and await is_startup_wizard_active(client, base):
            await _complete_startup_wizard(
                client,
                base,
                username=clean_user,
                password=clean_pass,
            )
            wizard_completed = True

        # 3) Authenticate with admin credentials
        auth_resp = await client.post(
            f"{base}/emby/Users/AuthenticateByName",
            headers={
                "X-Emby-Authorization": _EMBY_AUTH_HEADER,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json={"Username": clean_user, "Pw": clean_pass},
        )
        if auth_resp.status_code in {401, 403}:
            raise EmbyBootstrapError("Emby 管理员用户名或密码错误，请核对后重试")
        if auth_resp.status_code >= 400:
            raise EmbyBootstrapError(
                f"登录 Emby 验证管理员身份失败（HTTP {auth_resp.status_code}）"
            )
        auth_data = auth_resp.json() if auth_resp.content else {}
        session_token = str(auth_data.get("AccessToken") or "").strip()
        if not session_token:
            raise EmbyBootstrapError("Emby 登录成功但未返回有效会话令牌")

        user_obj = auth_data.get("User") if isinstance(auth_data, dict) else {}
        policy = user_obj.get("Policy") if isinstance(user_obj, dict) else {}
        if isinstance(policy, dict) and policy.get("IsAdministrator") is False:
            with suppress(Exception):
                await client.post(
                    f"{base}/emby/Sessions/Logout",
                    headers={"X-Emby-Token": session_token},
                )
            raise EmbyBootstrapError(
                f"账号「{clean_user}」不是 Emby 管理员，无法创建 API Key，请改用管理员账号"
            )

        try:
            # 4) Reuse existing StreamWeave API key or create a new permanent key
            key_created = False
            api_key = await _find_app_api_key(client, base, session_token, clean_app)
            if not api_key:
                create_resp = await client.post(
                    f"{base}/emby/Auth/Keys",
                    headers={"X-Emby-Token": session_token, "Accept": "application/json"},
                    params={"App": clean_app},
                )
                if create_resp.status_code in {401, 403}:
                    raise EmbyBootstrapError("当前 Emby 账号缺少创建 API Key 的管理员权限")
                if create_resp.status_code >= 400:
                    raise EmbyBootstrapError(
                        f"创建 Emby API Key 失败（HTTP {create_resp.status_code}）"
                    )
                key_created = True
                api_key = await _find_app_api_key(client, base, session_token, clean_app)

            if not api_key:
                raise EmbyBootstrapError("已向 Emby 申请 API Key，但未能从密钥列表读取到新密钥")

            # 5) Verify the permanent API key actually works against /System/Info
            verify_resp = await client.get(
                f"{base}/emby/System/Info",
                headers={"X-Emby-Token": api_key, "Accept": "application/json"},
            )
            if verify_resp.status_code >= 400:
                raise EmbyBootstrapError(
                    f"新获取的 Emby API Key 连通验证失败（HTTP {verify_resp.status_code}）"
                )
            info = verify_resp.json() if verify_resp.content else {}
            server_name = str(
                info.get("ServerName")
                or (pub_info.get("ServerName") if isinstance(pub_info, dict) else "")
                or ""
            )
            version = str(
                info.get("Version")
                or (pub_info.get("Version") if isinstance(pub_info, dict) else "")
                or ""
            )
        finally:
            if session_token:
                with suppress(Exception):
                    await client.post(
                        f"{base}/emby/Sessions/Logout",
                        headers={"X-Emby-Token": session_token},
                    )

    action_parts: list[str] = []
    if wizard_completed:
        action_parts.append("已自动完成 Emby 首次初始化向导")
    action_parts.append(
        f"已签发新的 {clean_app} 专属 API Key"
        if key_created
        else f"已复用现有的 {clean_app} 专属 API Key"
    )
    return EmbyBootstrapResult(
        ok=True,
        emby_url=base,
        api_key=api_key,
        server_name=server_name,
        version=version,
        username=clean_user,
        wizard_completed=wizard_completed,
        key_created=key_created,
        message="，".join(action_parts),
    )
