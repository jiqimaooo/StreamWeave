"""Interactive and scripted CLI for Quark QR login & seed bundle bootstrap.

Used both standalone and from ``scripts/install.sh`` via:
    docker exec -it sw-api python -m scripts.seed_bootstrap_cli interactive
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import sys
import time
from typing import Any

from adapters.quark.qr_login import QuarkQRLoginManager
from internal.catalog.seed_bootstrap import (
    ensure_seed_bootstrap_state,
    query_quark_member_summary,
    seed_bootstrap_manager,
)
from internal.catalog.seed_bundle import SeedBundleError, resolve_seed_share_url
from internal.common.qrcode_svg import render_qr_terminal
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory, init_db
from internal.db.models import SystemSetting
from internal.incidents import resolve_incident
from internal.monitoring import add_event
from internal.security.audit import record_audit_log
from internal.security.auth import encrypt_secret


def _fmt_bytes(num: int | float | None) -> str:
    val = max(0.0, float(num or 0))
    if val < 1024:
        return f"{int(val)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if val >= 10 else f"{val:.2f} {unit}"
    return f"{val:.2f} TB"


def _fmt_eta(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "计算中"
    if seconds < 60:
        return f"约 {max(1, seconds)} 秒"
    if seconds < 3600:
        return f"约 {seconds // 60} 分 {seconds % 60} 秒"
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    return f"约 {hours} 小时 {mins} 分"


def _member_label(member_type: str | None, is_vip: bool | None) -> str:
    if is_vip is True:
        raw = (member_type or "VIP").upper()
        if raw in {"SUPER_VIP", "SVIP"}:
            return "超级会员 (SVIP)"
        if raw == "Z_VIP":
            return "Z-VIP 会员"
        return f"夸克会员 ({raw})"
    if is_vip is False:
        return "普通非会员账号"
    return "会员状态未知"


def _prompt(text: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{text}{suffix}: ").strip()
    except EOFError:
        return default
    return ans or default


def _prompt_yes_no(text: str, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    try:
        ans = input(f"{text} {hint}: ").strip().lower()
    except EOFError:
        return default
    if not ans:
        return default
    return ans in {"y", "yes"}


async def _qr_login_interactive() -> bool:
    """Display a compact terminal QR code and wait for Quark App confirmation."""
    manager = QuarkQRLoginManager()
    factory = get_session_factory()

    while True:
        print("\n正在向夸克申请登录二维码…")
        try:
            session = await manager.start_session()
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 获取夸克二维码失败：{exc}")
            if not _prompt_yes_no("是否重试获取二维码？", default=True):
                return False
            continue

        print("\n请打开手机「夸克 App」→ 扫一扫下方二维码并确认登录：")
        print("(如果当前终端显示异常，可按 Ctrl+C 跳过，随后在 Web 后台扫码)\n")
        print(render_qr_terminal(session.qr_url, quiet_zone=2))
        print("")

        deadline = time.monotonic() + 295
        while time.monotonic() < deadline:
            remaining = max(0, int(deadline - time.monotonic()))
            sys.stdout.write(f"\r等待扫码确认中…（剩余 {remaining:3d} 秒，Ctrl+C 跳过）")
            sys.stdout.flush()
            await asyncio.sleep(2.0)
            try:
                poll = await manager.poll_session(session.session_id)
            except Exception as exc:  # noqa: BLE001
                sys.stdout.write(f"\r轮询异常（将重试）：{str(exc)[:60]:<60}")
                sys.stdout.flush()
                continue

            if poll.status == "confirmed" and poll.cookie:
                print("\n")
                async with factory() as db:
                    row = await db.get(SystemSetting, "quark_cookie")
                    if row is None:
                        row = SystemSetting(key="quark_cookie")
                        db.add(row)
                    row.is_secret = True
                    row.value = encrypt_secret(poll.cookie)
                    await resolve_incident(db, "quark:cookie_expired", reset_fingerprint=True)
                    await record_audit_log(
                        db,
                        actor="cli-installer",
                        action="quark.qr_login_succeeded",
                        detail={"nickname": poll.nickname, "channel": "cli"}
                        if poll.nickname
                        else {"channel": "cli"},
                    )
                    await add_event(
                        db,
                        level="info",
                        module="settings",
                        event_type="quark.qr_login_succeeded",
                        message=(
                            f"通过安装向导扫码登录夸克账号（{poll.nickname}）"
                            if poll.nickname
                            else "通过安装向导扫码登录夸克账号"
                        ),
                        detail={"channel": "cli"},
                    )
                    await db.commit()
                label = f"（{poll.nickname}）" if poll.nickname else ""
                print(f"[成功] 夸克扫码登录成功{label}，Cookie 已加密保存！")
                return True

            if poll.status == "expired":
                print("\n[提示] 二维码已过期。")
                if _prompt_yes_no("是否刷新二维码继续扫码？", default=True):
                    break
                return False

            if poll.status == "error":
                print(f"\n[错误] 扫码状态异常：{poll.message}")
                if _prompt_yes_no("是否重新生成二维码？", default=True):
                    break
                return False
        else:
            print("\n[提示] 二维码已超时。")
            if not _prompt_yes_no("是否刷新二维码继续扫码？", default=True):
                return False


async def _run_pipeline_with_terminal_progress(
    *,
    mode: str,
    keep_quark_copy: bool,
    share_url: str | None = None,
    share_password: str | None = None,
) -> int:
    last_line_len = 0

    def _on_update(phase: str, prog: dict[str, Any]) -> None:
        nonlocal last_line_len
        stage = str(prog.get("stage") or "")
        done = int(prog.get("downloaded_bytes") or 0)
        total = int(prog.get("total_bytes") or 0)
        speed = int(prog.get("speed_bps") or 0)
        eta = prog.get("eta_seconds")
        ext_done = int(prog.get("extracted_files") or 0)
        ext_total = int(prog.get("total_extract_files") or 0)

        if stage.startswith("downloading") and total > 0:
            pct = min(100.0, done * 100.0 / total)
            line = (
                f"[{pct:5.1f}%] {phase} | {_fmt_bytes(done)} / {_fmt_bytes(total)}"
                f" | {_fmt_bytes(speed)}/s | 剩余 {_fmt_eta(eta)}"
            )
        elif stage == "extracting_artwork" and ext_total > 0:
            pct = min(100.0, ext_done * 100.0 / ext_total)
            line = f"[{pct:5.1f}%] 正在校验并解压本地图片 ({ext_done}/{ext_total})"
        else:
            line = f"[进度] {phase}"

        pad = max(0, last_line_len - len(line))
        sys.stdout.write(f"\r{line}{' ' * pad}")
        sys.stdout.flush()
        last_line_len = len(line)

    try:
        summary = await seed_bootstrap_manager.run_import_pipeline(
            mode=mode,  # type: ignore[arg-type]
            keep_quark_copy=keep_quark_copy,
            share_url=share_url,
            share_password=share_password,
            publish=True,
            actor="cli-installer",
            on_update=_on_update,
        )
        print("\n")
        print("[完成] 种子数据包导入并建库成功！")
        if summary.get("metadata_imported"):
            mc = summary["metadata_imported"]
            print(
                f"  - 目录导入：新增作品 {mc.get('media_item', 0)} 部，"
                f"剧集 {mc.get('media_episode', 0)} 集，"
                f"夸克资源源 {mc.get('media_source', 0)} 条"
            )
        if summary.get("artwork_extracted"):
            ac = summary["artwork_extracted"]
            print(
                f"  - 图片解压：写入 {ac.get('extracted', 0)} 张"
                f"（含单集剧照 {ac.get('episode_thumbs_extracted', 0)} 张），"
                f"跳过已存在 {ac.get('skipped_existing', 0)} 张"
            )
        if summary.get("published"):
            pub = summary["published"]
            print(
                f"  - 媒体库生成：STRM {pub.get('strm_files', 0)} 个，"
                f"NFO {pub.get('nfo_files', 0)} 个"
            )
        return 0
    except KeyboardInterrupt:
        print("\n\n[提示] 已暂停下载（断点缓存已保留，后续可在 Web 后台一键续传）。")
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"\n\n[失败] {exc}")
        return 1


async def _cmd_interactive(args: argparse.Namespace) -> int:
    await init_db()
    factory = get_session_factory()

    print("============================================================")
    print("   StreamWeave 夸克扫码登录与种子数据包快速初始化")
    print("============================================================")

    async with factory() as db:
        state = await ensure_seed_bootstrap_state(db)
        settings = await get_effective_settings(db)
        await db.commit()

    if settings.quark_adapter_mode == "mock":
        print("[提示] 当前处于 mock 沙盒模式，跳过夸克扫码与种子包下载。")
        return 0

    if state["decision"] == "existing_library" and not args.force:
        print("[提示] 检测到当前实例已有片库数据，跳过开箱种子引导（如需增量更新可在 Web 后台「系统设置 → 目录快照」操作）。")
        return 0

    if not settings.quark_cookie:
        try:
            ok = await _qr_login_interactive()
        except KeyboardInterrupt:
            print("\n[提示] 已跳过终端扫码，可稍后打开 Web 管理后台完成扫码与种子包导入。")
            return 0
        if not ok:
            print("[提示] 尚未完成夸克登录，可稍后在 Web 管理后台继续。")
            return 0
        async with factory() as db:
            settings = await get_effective_settings(db)

    print("\n正在检测夸克会员身份与网盘剩余空间…")
    profile = await query_quark_member_summary(settings)
    if profile.get("error"):
        print(f"[警告] 夸克账号信息查询异常：{profile['error']}")
    else:
        print(
            f"  - 当前账号 : {profile.get('nickname') or '夸克用户'} | "
            f"{_member_label(profile.get('member_type'), profile.get('is_vip'))}"
        )
        if profile.get("total_bytes"):
            print(
                f"  - 网盘空间 : 剩余 {_fmt_bytes(profile.get('free_bytes'))} / "
                f"总计 {_fmt_bytes(profile.get('total_bytes'))}"
            )

    share_url = ""
    try:
        share_url = resolve_seed_share_url(settings, args.share_url)
    except SeedBundleError as exc:
        print(f"[警告] {exc}")
    share_password = args.share_password if args.share_password is not None else (settings.seed_bundle_share_password or "")

    if not share_url:
        print("\n[提示] 当前未配置默认种子包链接。")
        entered = _prompt("请输入夸克公开分享文件夹链接或 HTTP/HTTPS 直链目录（直接回车跳过，稍后在 Web 后台配置）")
        if not entered:
            print("[提示] 已跳过种子包导入，自动刮削任务保持暂缓待命，可随时在 Web 后台配置并导入。")
            return 0
        share_url = entered
        share_password = _prompt("如有提取码请输入（无提取码直接回车）")
        async with factory() as db:
            await seed_bootstrap_manager.update_source(
                db,
                share_url=share_url,
                share_password=share_password,
                actor="cli-installer",
            )
            await db.commit()

    print("\n正在读取夸克分享目录与版本清单…")
    try:
        async with factory() as db:
            info = await seed_bootstrap_manager.inspect_source(
                db,
                share_url=share_url,
                share_password=share_password,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[警告] 读取种子包信息失败：{exc}")
        print("[提示] 你仍可稍后在 Web 管理后台重试，或选择自行刮削。")
        return 1

    meta_info = info.get("metadata")
    art_info = info.get("artwork")
    est = info.get("estimates") or {}
    manifest = info.get("manifest")

    print("\n检测到可用种子数据包：")
    if info.get("selected_version"):
        vers = info.get("available_versions") or []
        ver_extra = f"（共检测到 {len(vers)} 个版本：{', '.join(vers[:5])}）" if len(vers) > 1 else ""
        print(f"  - 自动选中 : {info['selected_version']}{ver_extra}")
    if manifest:
        counts = manifest.get("counts") or {}
        print(
            f"  - 版本说明 : {manifest.get('label')}（生成于 {manifest.get('generated_at') or '未知'}）"
        )
        if counts:
            print(
                f"  - 收录规模 : 作品 {counts.get('media_item', 0)} 部 | "
                f"剧集 {counts.get('media_episode', 0)} 集 | "
                f"资源源 {counts.get('media_source', 0)} 条 | "
                f"图片 {counts.get('artwork_files', 0)} 张"
            )
    if meta_info:
        print(f"  - 元数据包 : {meta_info['filename']} ({_fmt_bytes(meta_info['size_bytes'])})")
    if art_info:
        print(f"  - 图片大包 : {art_info['filename']} ({_fmt_bytes(art_info['size_bytes'])})")
    for w in info.get("warnings") or []:
        print(f"  [注意] {w}")

    is_vip = profile.get("is_vip")
    print("")
    if is_vip is True:
        print(
            f"[高速通道] 已识别为夸克会员，预计下载全量包仅需 {_fmt_eta(est.get('full_vip_seconds'))}！"
        )
        print("  1) 立即下载全量包（元数据 + 全部海报/背景图/剧照）[推荐]")
        print("  2) 仅下载元数据小包（图片由本地或 Emby 后续按需拉取）")
        print("  3) 后续再下载（暂缓自动刮削，稍后在 Web 后台一键继续）")
        print("  4) 不下载，自行刮削（立即开启常规自动刮削任务）")
        choice = _prompt("请选择操作 (1-4)", "1")
        mode_map = {"1": "full", "2": "metadata_only", "3": "defer", "4": "skip"}
    else:
        print(
            "[限速提醒] 当前夸克账号非会员（或未检测到会员），下载大体积图片包会受限速影响较慢："
        )
        if meta_info:
            print(f"  - 仅下元数据小包参考耗时：{_fmt_eta(est.get('metadata_non_vip_seconds'))}")
        if art_info:
            print(f"  - 全量下载（含图片）参考耗时：{_fmt_eta(est.get('full_non_vip_seconds'))}")
        print("")
        print("  1) 仅先下载元数据小包（推荐：体积小、快，免去全网搜源，后续可补下图片包）")
        print("  2) 立即下载完整包（元数据 + 全部图片，较慢但支持断点续传）")
        print("  3) 后续再下载（暂缓自动刮削，稍后在 Web 后台一键继续）")
        print("  4) 不下载，自行刮削（立即开启常规自动刮削任务）")
        choice = _prompt("请选择操作 (1-4)", "1")
        mode_map = {"1": "metadata_only", "2": "full", "3": "defer", "4": "skip"}

    selected = mode_map.get(choice, "defer")
    if selected == "defer":
        async with factory() as db:
            await seed_bootstrap_manager.record_decision(db, action="defer", actor="cli-installer")
            await db.commit()
        print("\n[已延后] 已为您暂缓自动刮削任务，随时可在 Web 管理后台首页或「系统设置 → 目录快照」一键继续下载。")
        return 0
    if selected == "skip":
        async with factory() as db:
            await seed_bootstrap_manager.record_decision(
                db, action="skip_self_scrape", actor="cli-installer"
            )
            await db.commit()
        print("\n[已跳过] 已切换为自行刮削模式，后台日常定时任务将自动启动。")
        return 0

    keep_copy = _prompt_yes_no(
        "下载校验完成后，是否在您的夸克网盘保留临时压缩包副本？（选 N 将自动清理临时文件节省空间）",
        default=False,
    )
    print("")
    return await _run_pipeline_with_terminal_progress(
        mode=selected,
        keep_quark_copy=keep_copy,
        share_url=share_url,
        share_password=share_password,
    )


async def _cmd_status(_args: argparse.Namespace) -> int:
    await init_db()
    factory = get_session_factory()
    async with factory() as db:
        st = await seed_bootstrap_manager.get_status(db, include_quark_profile=True)
    import json

    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


async def _cmd_download(args: argparse.Namespace) -> int:
    await init_db()
    return await _run_pipeline_with_terminal_progress(
        mode=args.mode,
        keep_quark_copy=args.keep_quark_copy,
        share_url=args.share_url,
        share_password=args.share_password,
    )


async def _cmd_logout_quark() -> int:
    from adapters.quark.direct import DirectQuarkAdapter
    from adapters.quark.factory import reset_quark_adapter

    await init_db()
    factory = get_session_factory()
    async with factory() as db:
        eff = await get_effective_settings(db)
        had_cookie = bool(eff.quark_cookie)
        remote_revoked = False
        if had_cookie and eff.quark_adapter_mode == "direct":
            adapter = DirectQuarkAdapter(eff)
            try:
                remote_revoked = await adapter.logout_session()
            except Exception:  # noqa: BLE001
                remote_revoked = False
            finally:
                await adapter.aclose()

        row = await db.get(SystemSetting, "quark_cookie")
        if row is None:
            row = SystemSetting(key="quark_cookie", is_secret=True, value="")
            db.add(row)
        else:
            row.is_secret = True
            row.value = ""
        await add_event(
            db,
            level="info",
            module="settings",
            event_type="quark.logout",
            message="通过命令行退出夸克网盘账号并清除本机凭据",
            detail={"remote_revoked": remote_revoked, "channel": "cli"},
        )
        await db.commit()
    reset_quark_adapter()
    if had_cookie:
        status_note = "已同步请求注销网页会话" if remote_revoked else "本机凭据已清空"
        print(f"[成功] 已退出夸克账号并清除本机保存的登录凭据（{status_note}，未删除夸克网盘任何文件）。")
    else:
        print("[提示] 当前实例未保存夸克登录凭据，无需退出。")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="StreamWeave Quark seed bundle bootstrap CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_int = sub.add_parser("interactive", help="Interactive QR login + membership detection + seed download")
    p_int.add_argument("--share-url", default=None)
    p_int.add_argument("--share-password", default=None)
    p_int.add_argument("--force", action="store_true", help="Run even if library already contains media")

    sub.add_parser("status", help="Print JSON bootstrap status")

    p_dl = sub.add_parser("download", help="Non-interactive seed download and import")
    p_dl.add_argument("--mode", choices=("full", "metadata_only", "artwork_only"), default="full")
    p_dl.add_argument("--keep-quark-copy", action="store_true")
    p_dl.add_argument("--share-url", default=None)
    p_dl.add_argument("--share-password", default=None)

    sub.add_parser("logout-quark", help="Revoke Quark web session (best-effort) and clear local credentials")

    args = parser.parse_args()
    try:
        if args.command == "interactive":
            code = asyncio.run(_cmd_interactive(args))
        elif args.command == "status":
            code = asyncio.run(_cmd_status(args))
        elif args.command == "logout-quark":
            code = asyncio.run(_cmd_logout_quark())
        else:
            code = asyncio.run(_cmd_download(args))
    except KeyboardInterrupt:
        print("\n已中断。")
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
