"""CLI helper to automatically bootstrap bundled Emby and persist its API key.

Invoked by ``scripts/install.sh`` after containers come up:
    docker exec sw-api python -m scripts.emby_bootstrap_cli auto --ensure-libraries

Secrets (Emby password and API key) are NEVER printed to stdout/stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory, init_db
from internal.db.models import SystemSetting
from internal.emby.bootstrap import (
    DEFAULT_EMBY_ADMIN_PASSWORD,
    DEFAULT_EMBY_ADMIN_USERNAME,
    DEFAULT_EMBY_APP_NAME,
    EmbyBootstrapError,
    bootstrap_emby,
    normalize_emby_url,
    wait_for_emby_ready,
)
from internal.emby.client import EmbyClient
from internal.monitoring import add_event
from internal.security.audit import record_audit_log
from internal.security.auth import encrypt_secret


async def _run_auto(args: argparse.Namespace) -> dict[str, Any]:
    await init_db()
    factory = get_session_factory()

    async with factory() as db:
        settings = await get_effective_settings(db)
        target_url = normalize_emby_url(args.emby_url or settings.emby_url or "http://emby:8096")

        # 1) If a working Emby API key is already configured, keep it and optionally ensure libraries.
        if settings.emby_api_key and not args.force:
            existing_client = EmbyClient(settings)
            probe = await existing_client.test_connection()
            if probe.ok:
                lib_res: dict[str, Any] | None = None
                if args.ensure_libraries:
                    lib_res = await existing_client.ensure_default_libraries(refresh=args.refresh)
                return {
                    "ok": True,
                    "status": "already_configured",
                    "emby_url": target_url,
                    "server_name": probe.server_name or "",
                    "version": probe.version or "",
                    "wizard_completed": False,
                    "key_created": False,
                    "libraries": lib_res,
                    "message": "检测到 Emby API Key 已配置且连通正常，已保留现有密钥",
                }

    # 2) Wait for bundled Emby HTTP listener to come up.
    if args.wait_seconds > 0:
        await wait_for_emby_ready(target_url, timeout_seconds=float(args.wait_seconds))

    # 3) Run wizard (if fresh) + admin auth + issue/reuse StreamWeave API key.
    result = await bootstrap_emby(
        target_url,
        username=args.username,
        password=args.password,
        allow_wizard=not args.no_wizard,
        app_name=args.app_name,
    )

    # 4) Persist emby_url and encrypted emby_api_key into SystemSetting (never store password).
    async with factory() as db:
        url_row = await db.get(SystemSetting, "emby_url")
        if url_row is None:
            url_row = SystemSetting(key="emby_url")
            db.add(url_row)
        url_row.is_secret = False
        url_row.value = result.emby_url

        key_row = await db.get(SystemSetting, "emby_api_key")
        if key_row is None:
            key_row = SystemSetting(key="emby_api_key")
            db.add(key_row)
        key_row.is_secret = True
        key_row.value = encrypt_secret(result.api_key)

        await record_audit_log(
            db,
            actor="installer",
            action="emby.auto_configured",
            detail=result.to_safe_dict(),
        )
        await add_event(
            db,
            level="info",
            module="settings",
            event_type="emby.auto_configured",
            message=f"安装向导已自动完成 Emby 对接：{result.message}",
            detail=result.to_safe_dict(),
        )
        await db.commit()

        lib_res = None
        if args.ensure_libraries:
            eff = await get_effective_settings(db)
            lib_res = await EmbyClient(eff).ensure_default_libraries(refresh=args.refresh)

    return {
        **result.to_safe_dict(),
        "status": "bootstrapped" if result.wizard_completed else "linked",
        "libraries": lib_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="StreamWeave Emby 自动初始化与 API Key 配置工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auto = sub.add_parser("auto", help="自动初始化全新内置 Emby 并获取保存 API Key")
    p_auto.add_argument("--emby-url", default="", help="Emby 服务地址（默认读配置，回退 http://emby:8096）")
    p_auto.add_argument(
        "--username",
        default=os.getenv("EMBY_BOOTSTRAP_USERNAME") or DEFAULT_EMBY_ADMIN_USERNAME,
        help="Emby 管理员用户名（默认 admin）",
    )
    p_auto.add_argument(
        "--password",
        default=os.getenv("EMBY_BOOTSTRAP_PASSWORD") or DEFAULT_EMBY_ADMIN_PASSWORD,
        help="Emby 管理员密码（默认 admin）",
    )
    p_auto.add_argument("--app-name", default=DEFAULT_EMBY_APP_NAME, help="签发 API Key 的应用名称")
    p_auto.add_argument("--wait-seconds", type=int, default=60, help="等待 Emby 启动就绪的最大秒数")
    p_auto.add_argument("--no-wizard", action="store_true", help="禁用自动走首次初始化向导")
    p_auto.add_argument("--ensure-libraries", action="store_true", help="自动补全 StreamWeave 标准媒体库")
    p_auto.add_argument("--refresh", action="store_true", help="补全媒体库后立即触发扫描")
    p_auto.add_argument("--force", action="store_true", help="即使已配置 API Key 也重新校验并签发")
    p_auto.add_argument("--json", action="store_true", dest="as_json", help="输出脱敏 JSON 结果")

    args = parser.parse_args(argv)
    try:
        payload = asyncio.run(_run_auto(args))
    except EmbyBootstrapError as exc:
        err_payload = {"ok": False, "status": "failed", "message": str(exc)}
        if args.as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            print(f"[WARN] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        err_payload = {"ok": False, "status": "failed", "message": str(exc) or type(exc).__name__}
        if args.as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            print(f"[WARN] Emby 自动初始化异常：{err_payload['message']}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        libs = payload.get("libraries") or {}
        created_libs = libs.get("created") or []
        lib_note = f"；已自动创建 {len(created_libs)} 个媒体库（{'、'.join(created_libs)}）" if created_libs else ""
        print(f"[ OK ] {payload.get('message', 'Emby 自动对接完成')}{lib_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
