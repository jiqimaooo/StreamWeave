"""Feishu Card JSON 2.0 view renderers for interactive control panels and search."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from internal.feishu.client import (
    build_card_v2,
    v2_button,
    v2_button_row,
    v2_confirm,
    v2_form,
    v2_hr,
    v2_img,
    v2_input,
    v2_kpi_bar,
    v2_markdown,
    v2_poster_section,
    v2_select_static,
)

_CN_TZ = timezone(timedelta(hours=8))

MEDIA_TYPE_LABELS = {
    "movie": "电影",
    "tv": "剧集",
    "anime": "动漫",
    "documentary": "纪录片",
}


def fmt_size(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return "未知大小"
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
    return f"{size_bytes / (1024 ** 2):.1f} MB"


def fmt_cn_time(dt: datetime | None) -> str:
    if dt is None:
        return "从未"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_CN_TZ).strftime("%m-%d %H:%M")


def fmt_count(value: int) -> str:
    return f"{int(value):,}"


def _pagination_row(
    *,
    page: int,
    total_pages: int,
    prev_value: dict[str, Any],
    next_value: dict[str, Any],
    extra_buttons: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    buttons: list[dict[str, Any]] = []
    if total_pages > 1:
        buttons.append(
            v2_button(
                "上一页",
                prev_value,
                disabled=(page <= 1),
            )
        )
        buttons.append(
            v2_button(
                f"{page} / {total_pages}",
                {"action": "noop"},
                disabled=True,
            )
        )
        buttons.append(
            v2_button(
                "下一页",
                next_value,
                disabled=(page >= total_pages),
            )
        )
    rows = v2_button_row(buttons, max_per_row=3) if buttons else []
    if extra_buttons:
        rows.extend(v2_button_row(extra_buttons, max_per_row=2))
    return rows


# ---------------------------------------------------------------------------
# 1. 主控制面板（Home Dashboard）
# ---------------------------------------------------------------------------

def render_home_panel(
    *,
    movie_count: int,
    tv_count: int,
    anime_count: int,
    doc_count: int,
    open_incidents: int,
    repair_pending: int,
    playing_count: int | None,
    watchlist_waiting: int,
    quark_expired: bool,
    bound_receive_id: str,
) -> dict[str, Any]:
    play_val = fmt_count(playing_count) if playing_count is not None else "—"
    play_color = "blue" if (playing_count or 0) > 0 else None
    kpi_bar = v2_kpi_bar(
        [
            (fmt_count(movie_count + doc_count), "电影", None),
            (fmt_count(tv_count), "剧集", None),
            (fmt_count(anime_count), "动漫", None),
            (play_val, "在播", play_color),
        ]
    )

    inc_label = f"🚨 告警中心 · {open_incidents}" if open_incidents else "🚨 告警中心"
    rep_label = f"🔧 修复队列 · {repair_pending}" if repair_pending else "🔧 修复队列"
    play_label = f"📺 正在播放 · {playing_count}" if playing_count else "📺 正在播放"
    wl_label = f"⭐ 想看清单 · {watchlist_waiting}" if watchlist_waiting else "⭐ 想看清单"

    nav_buttons = [
        v2_button(
            inc_label,
            {"action": "nav_panel", "panel": "incidents", "page": 1, "status_filter": "open"},
            type="danger" if open_incidents else "default",
        ),
        v2_button(
            rep_label,
            {"action": "nav_panel", "panel": "repairs", "page": 1},
            type="primary" if repair_pending else "default",
        ),
        v2_button(play_label, {"action": "nav_panel", "panel": "playing"}),
        v2_button(wl_label, {"action": "nav_panel", "panel": "watchlist", "page": 1}),
        v2_button("📊 系统状态", {"action": "nav_panel", "panel": "status"}),
        v2_button("⚙️ 设置", {"action": "nav_panel", "panel": "settings"}),
    ]

    updated_label = f"更新于 {fmt_cn_time(datetime.now(timezone.utc))}"
    if not bound_receive_id:
        footer_elements: list[dict[str, Any]] = [
            v2_hr(),
            *v2_button_row(
                [
                    v2_button("🔗 绑定当前会话", {"action": "bind_here"}, type="primary"),
                    v2_button("🔄 刷新面板", {"action": "nav_panel", "panel": "home"}, type="default"),
                ],
                max_per_row=2,
            ),
        ]
    else:
        footer_elements = [
            v2_hr(),
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "small",
                "background_style": "default",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 3,
                        "vertical_align": "center",
                        "elements": [
                            v2_markdown(
                                f"<font color='grey'>{updated_label}</font>",
                                text_size="notation",
                            )
                        ],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 2,
                        "vertical_align": "center",
                        "elements": [
                            v2_button(
                                "🔄 刷新面板",
                                {"action": "nav_panel", "panel": "home"},
                                type="default",
                                size="small",
                                width="fill",
                            )
                        ],
                    },
                ],
            },
        ]

    quick_tips = v2_markdown(
        "<font color='grey'>💡 快捷操作：直接发片名搜片 · 修复 片名 · 在播 · 告警 · 想看 · 状态 · 设置</font>",
        text_size="notation",
    )

    elements: list[dict[str, Any]] = [
        kpi_bar,
        *v2_button_row(nav_buttons, max_per_row=2),
        *footer_elements,
        quick_tips,
    ]
    return build_card_v2(
        title="StreamWeave 控制台",
        subtitle="私人云端影库 · 汇云端好片，织私人影院",
        template="blue",
        elements=elements,
        vertical_spacing="medium",
    )


# ---------------------------------------------------------------------------
# 2. 系统状态面板（Status Panel）
# ---------------------------------------------------------------------------

def render_status_panel(
    *,
    movie_count: int,
    tv_count: int,
    anime_count: int,
    doc_count: int,
    open_incidents: int,
    playing_count: int | None,
    watchlist_waiting: int,
    quark_expired: bool,
    repairs: list[dict[str, Any]],
) -> dict[str, Any]:
    play_val = fmt_count(playing_count) if playing_count is not None else "—"
    kpi_bar = v2_kpi_bar(
        [
            (fmt_count(movie_count), "电影", None),
            (fmt_count(tv_count), "剧集", None),
            (fmt_count(anime_count), "动漫", None),
            (play_val, "在播", "blue" if (playing_count or 0) > 0 else None),
        ]
    )

    detail_lines: list[str] = []
    if doc_count:
        detail_lines.append(f"**纪录片**：{fmt_count(doc_count)} 部")
    detail_lines.append(
        f"**未处理告警**：{open_incidents} 条  ·  **想看等待**：{watchlist_waiting} 部"
    )
    if quark_expired:
        detail_lines.append("<font color='red'>**夸克凭据已过期**：请前往网页端「系统设置」重新登录</font>")

    repair_lines: list[str] = []
    quick_actions: list[dict[str, Any]] = []
    for rep in repairs[:5]:
        repair_lines.append(
            f"• **{rep['label']}** · {rep['status_zh']}（第 {rep['attempts']} 次）\n"
            f"  <font color='grey'>{rep['reason'][:100]}</font>"
        )
        if len(quick_actions) < 2 and rep["status"] in {"retry", "stopped"}:
            quick_actions.append(
                v2_button(
                    f"重修 {rep['title'][:10] or '此项'}",
                    {
                        "action": "retry_repair",
                        "media_file_id": rep["media_file_id"],
                        "title": rep["title"],
                        "from_panel": "status",
                    },
                    type="primary" if not quick_actions else "default",
                )
            )

    summary = (
        "\n".join(detail_lines)
        + "\n\n**播放修复队列**\n"
        + ("\n".join(repair_lines) if repair_lines else "<font color='grey'>当前无积压或失败的播放修复任务</font>")
    )

    elements: list[dict[str, Any]] = [kpi_bar, v2_markdown(summary)]
    if quick_actions:
        elements.extend(v2_button_row(quick_actions, max_per_row=2))

    elements.append(v2_hr())
    nav_row = [
        v2_button("告警中心", {"action": "nav_panel", "panel": "incidents", "page": 1, "status_filter": "open"}),
        v2_button("修复队列", {"action": "nav_panel", "panel": "repairs", "page": 1}),
        v2_button("正在播放", {"action": "nav_panel", "panel": "playing"}),
        v2_button("绑定当前会话", {"action": "bind_here"}),
        v2_button("刷新状态", {"action": "nav_panel", "panel": "status"}),
        v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}),
    ]
    elements.extend(v2_button_row(nav_row, max_per_row=2))

    return build_card_v2(
        title="系统状态",
        template="red" if quark_expired else ("orange" if (repair_lines or open_incidents) else "blue"),
        elements=elements,
        note=f"更新于 {fmt_cn_time(datetime.now(timezone.utc))}",
        vertical_spacing="medium",
    )


# ---------------------------------------------------------------------------
# 3. 正在播放面板（Now Playing Panel）
# ---------------------------------------------------------------------------

def render_playing_panel(
    *,
    emby_enabled: bool,
    sessions: list[dict[str, Any]],
    lead_poster_img_key: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    if error_message:
        elements.append(v2_markdown(f"获取 Emby 播放会话失败：{error_message}"))
        template = "orange"
    elif not emby_enabled:
        elements.append(v2_markdown("尚未配置 Emby 服务地址或 API Key，请在网页端「系统设置 → Emby」中配置。"))
        template = "grey"
    elif not sessions:
        elements.append(
            v2_markdown(
                "当前没有正在进行的观影会话。\n"
                "<font color='grey'>有人在 Emby 开始播放时，点击下方「刷新在播」即可查看。</font>"
            )
        )
        template = "blue"
    else:
        template = "indigo"
        first = sessions[0]
        state_badge = "已暂停" if first.get("is_paused") else "播放中"
        first_lines = [
            f"**{first['media_label']}**",
            f"<font color='grey'>{state_badge} · {first['user_name']} · {first['device_label']}</font>",
        ]
        meta_parts = [p for p in (first.get("spec_label"), first.get("progress_text")) if p]
        if meta_parts:
            first_lines.append(" · ".join(meta_parts))
        elements.append(
            v2_poster_section(
                lead_poster_img_key,
                "\n".join(first_lines),
                alt=first["media_label"][:40],
            )
        )
        if len(sessions) > 1:
            elements.append(v2_hr())
            rest_lines: list[str] = []
            for idx, s in enumerate(sessions[1:8], start=2):
                badge = "暂停" if s.get("is_paused") else "在播"
                extra = " · ".join(p for p in (s.get("spec_label"), s.get("progress_text")) if p)
                extra_str = f" · {extra}" if extra else ""
                rest_lines.append(
                    f"**{idx}. {s['media_label']}**\n"
                    f"<font color='grey'>{badge} · {s['user_name']} · {s['device_label']}{extra_str}</font>"
                )
            elements.append(v2_markdown("\n".join(rest_lines)))

    elements.append(v2_hr())
    elements.extend(
        v2_button_row(
            [
                v2_button("刷新在播", {"action": "nav_panel", "panel": "playing"}, type="primary"),
                v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}),
            ],
            max_per_row=2,
        )
    )
    title = f"Emby 正在播放（{len(sessions)}）" if emby_enabled and not error_message and sessions else "Emby 正在播放"
    return build_card_v2(
        title=title,
        template=template,
        elements=elements,
        note=f"更新于 {fmt_cn_time(datetime.now(timezone.utc))}",
    )


# ---------------------------------------------------------------------------
# 4. 告警中心面板（Incidents Panel，带分页 + 原地处理 + 二次确认）
# ---------------------------------------------------------------------------

def render_incidents_panel(
    *,
    items: list[dict[str, Any]],
    page: int,
    total_pages: int,
    total_count: int,
    status_filter: str = "open",
) -> dict[str, Any]:
    filter_label = "未处理" if status_filter == "open" else "已忽略"
    elements: list[dict[str, Any]] = [
        v2_select_static(
            "incident_status_filter",
            "筛选告警状态",
            [("未处理告警", "open"), ("已确认 / 忽略", "acknowledged")],
            initial_option=status_filter,
            value={"action": "nav_panel", "panel": "incidents", "page": 1},
        )
    ]

    if not items:
        empty_msg = (
            "当前系统运行正常，没有未处理的报错或告警。"
            if status_filter == "open"
            else "暂无已确认或忽略的历史告警记录。"
        )
        elements.append(v2_markdown(empty_msg))
        template = "green" if status_filter == "open" else "blue"
    else:
        template = "red" if status_filter == "open" else "orange"
        for idx, inc in enumerate(items):
            if idx > 0:
                elements.append(v2_hr())
            sev = str(inc.get("severity") or "error").lower()
            dot = "🔴" if sev in {"critical", "error"} else ("🟡" if sev == "warning" else "🔵")
            occ = int(inc.get("occurrences") or 1)
            occ_str = f" · {occ} 次" if occ > 1 else ""
            seen_str = fmt_cn_time(inc.get("last_seen_at"))
            msg = str(inc.get("message") or "").replace("\n", " ")[:160]
            elements.append(
                v2_markdown(
                    f"{dot} **{inc['title']}**\n"
                    f"{msg}\n"
                    f"<font color='grey'>{seen_str}{occ_str}</font>"
                )
            )
            row_btns: list[dict[str, Any]] = [
                v2_button(
                    "已解决",
                    {
                        "action": "incident_action",
                        "incident_id": inc["id"],
                        "op": "resolve",
                        "page": page,
                        "status_filter": status_filter,
                    },
                    type="primary",
                    size="small",
                )
            ]
            if status_filter == "open":
                row_btns.append(
                    v2_button(
                        "忽略",
                        {
                            "action": "incident_action",
                            "incident_id": inc["id"],
                            "op": "acknowledge",
                            "page": page,
                            "status_filter": status_filter,
                        },
                        size="small",
                    )
                )
            ctx = inc.get("context") or {}
            if inc["kind"] == "playback_repair" and ctx.get("media_file_id"):
                row_btns.append(
                    v2_button(
                        "重修",
                        {
                            "action": "retry_repair",
                            "media_file_id": str(ctx["media_file_id"]),
                            "title": str(ctx.get("title") or ""),
                            "from_panel": "incidents",
                            "page": page,
                        },
                        size="small",
                    )
                )
            elements.extend(v2_button_row(row_btns, max_per_row=3))

    elements.append(v2_hr())
    footer_extras: list[dict[str, Any]] = []
    if status_filter == "open" and total_count > 0:
        footer_extras.append(
            v2_button(
                "全部忽略",
                {"action": "incidents_acknowledge_all"},
                type="primary",
                confirm=v2_confirm(
                    "确认全部忽略？",
                    f"将把当前全部 {total_count} 条未处理告警移入「已确认 / 忽略」并停止重试推送，后续仍可在筛选中查看。",
                ),
            )
        )
    footer_extras.append(
        v2_button(
            "刷新",
            {"action": "nav_panel", "panel": "incidents", "page": page, "status_filter": status_filter},
        )
    )
    footer_extras.append(v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}))

    elements.extend(
        _pagination_row(
            page=page,
            total_pages=total_pages,
            prev_value={"action": "nav_panel", "panel": "incidents", "page": max(1, page - 1), "status_filter": status_filter},
            next_value={"action": "nav_panel", "panel": "incidents", "page": min(total_pages, page + 1), "status_filter": status_filter},
            extra_buttons=footer_extras,
        )
    )

    return build_card_v2(
        title=f"告警中心 · {filter_label}（共 {total_count} 条）",
        template=template,
        elements=elements,
    )


# ---------------------------------------------------------------------------
# 5. 修复队列面板（Repairs Panel，带分页）
# ---------------------------------------------------------------------------

def render_repairs_panel(
    *,
    items: list[dict[str, Any]],
    page: int,
    total_pages: int,
    total_count: int,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    if not items:
        elements.append(v2_markdown("当前播放自动修复队列为空，所有视频源均状态良好。"))
        template = "green"
    else:
        template = "orange"
        for idx, rep in enumerate(items):
            if idx > 0:
                elements.append(v2_hr())
            elements.append(
                v2_markdown(
                    f"**{rep['label']}**\n"
                    f"状态：{rep['status_zh']}（第 {rep['attempts']} 次尝试）\n"
                    f"<font color='grey'>{rep['reason'][:140]}</font>"
                )
            )
            btns = [
                v2_button(
                    "立即重修",
                    {
                        "action": "retry_repair",
                        "media_file_id": rep["media_file_id"],
                        "title": rep["title"],
                        "from_panel": "repairs",
                        "page": page,
                    },
                    type="primary",
                    size="small",
                )
            ]
            if rep.get("title"):
                btns.append(
                    v2_button(
                        "搜替代源",
                        {
                            "action": "search_title",
                            "title": rep["title"],
                            "media_item_id": rep.get("media_item_id") or "",
                        },
                        size="small",
                    )
                )
            elements.extend(v2_button_row(btns, max_per_row=2))

    elements.append(v2_hr())
    elements.extend(
        _pagination_row(
            page=page,
            total_pages=total_pages,
            prev_value={"action": "nav_panel", "panel": "repairs", "page": max(1, page - 1)},
            next_value={"action": "nav_panel", "panel": "repairs", "page": min(total_pages, page + 1)},
            extra_buttons=[
                v2_button("刷新", {"action": "nav_panel", "panel": "repairs", "page": page}),
                v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}),
            ],
        )
    )
    return build_card_v2(
        title=f"播放修复队列（共 {total_count} 项）",
        template=template,
        elements=elements,
    )


# ---------------------------------------------------------------------------
# 6. 想看 / 追更清单面板（Watchlist Panel，带分页 + 原地操作）
# ---------------------------------------------------------------------------

def render_watchlist_panel(
    *,
    items: list[dict[str, Any]],
    page: int,
    total_pages: int,
    total_count: int,
) -> dict[str, Any]:
    status_badges = {
        "waiting": "等待找源",
        "found": "已找到入库",
        "paused": "已暂停",
        "stopped": "已停止",
    }
    elements: list[dict[str, Any]] = []
    if not items:
        elements.append(
            v2_markdown(
                "想看清单目前为空。\n"
                "<font color='grey'>搜片暂时未找到源时，可点击「加入想看清单」，后台将持续巡检补源。</font>"
            )
        )
    else:
        for idx, row in enumerate(items):
            if idx > 0:
                elements.append(v2_hr())
            t_label = MEDIA_TYPE_LABELS.get(str(row.get("media_type") or ""), "影视")
            year_part = f" ({row['year']})" if row.get("year") else ""
            badge = status_badges.get(str(row.get("status") or ""), str(row.get("status") or ""))
            attempts = int(row.get("search_attempts") or 0)
            elements.append(
                v2_markdown(
                    f"**[{t_label}] 《{row['title']}》{year_part}**\n"
                    f"<font color='grey'>{badge} · 已搜 {attempts} 次</font>"
                )
            )
            btns: list[dict[str, Any]] = []
            if row.get("status") != "found":
                btns.append(
                    v2_button(
                        "立即催搜",
                        {"action": "watchlist_action", "entry_id": row["id"], "op": "search_now", "page": page},
                        type="primary",
                        size="small",
                    )
                )
            if row.get("paused"):
                btns.append(
                    v2_button(
                        "恢复",
                        {"action": "watchlist_action", "entry_id": row["id"], "op": "resume", "page": page},
                        size="small",
                    )
                )
            else:
                btns.append(
                    v2_button(
                        "暂停",
                        {"action": "watchlist_action", "entry_id": row["id"], "op": "pause", "page": page},
                        size="small",
                    )
                )
            btns.append(
                v2_button(
                    "移除",
                    {"action": "watchlist_action", "entry_id": row["id"], "op": "remove", "page": page},
                    type="danger",
                    size="small",
                    confirm=v2_confirm(
                        "确认移出想看清单？",
                        f"将停止持续追踪《{row['title']}》，不会删除媒体库中已入库的作品。",
                    ),
                )
            )
            elements.extend(v2_button_row(btns, max_per_row=3))

    elements.append(v2_hr())
    elements.extend(
        _pagination_row(
            page=page,
            total_pages=total_pages,
            prev_value={"action": "nav_panel", "panel": "watchlist", "page": max(1, page - 1)},
            next_value={"action": "nav_panel", "panel": "watchlist", "page": min(total_pages, page + 1)},
            extra_buttons=[
                v2_button("刷新", {"action": "nav_panel", "panel": "watchlist", "page": page}),
                v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}),
            ],
        )
    )
    return build_card_v2(
        title=f"想看清单（共 {total_count} 部）",
        template="blue",
        elements=elements,
    )


# ---------------------------------------------------------------------------
# 7. 后台任务面板（Tasks Panel）
# ---------------------------------------------------------------------------

def render_tasks_panel(*, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    for idx, t in enumerate(tasks):
        if idx > 0:
            elements.append(v2_hr())
        running = t["status"] == "running" or bool(t.get("run_requested"))
        paused_tag = " · 定时已暂停" if t.get("paused") else ""
        last_str = fmt_cn_time(t.get("last_finished_at"))
        phase_line = f"\n<font color='grey'>当前阶段：{t['phase'][:80]}</font>" if t.get("phase") else ""
        elements.append(
            v2_markdown(
                f"**{t['label']}**\n"
                f"<font color='grey'>{t['status_zh']}{paused_tag} · 上次完成：{last_str}</font>{phase_line}"
            )
        )
        elements.extend(
            v2_button_row(
                [
                    v2_button(
                        "执行中 / 已排队" if running else "立即执行",
                        {"action": "run_task", "task_key": t["key"]},
                        type="default" if running else "primary",
                        disabled=running,
                        size="small",
                        confirm=None
                        if running
                        else v2_confirm(
                            "确认立即触发后台任务？",
                            f"将把「{t['label']}」排入 Worker 执行队列，稍后可在系统状态查看结果。",
                        ),
                    )
                ],
                max_per_row=1,
            )
        )

    elements.append(v2_hr())
    elements.extend(
        v2_button_row(
            [
                v2_button("刷新", {"action": "nav_panel", "panel": "tasks"}),
                v2_button("返回设置", {"action": "nav_panel", "panel": "settings"}),
                v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}),
            ],
            max_per_row=3,
        )
    )
    return build_card_v2(
        title="后台定时任务",
        template="blue",
        elements=elements,
    )


# ---------------------------------------------------------------------------
# 7b. 设置面板（Settings Panel：普通用户邀请口令 + 后台任务入口 + 会话绑定）
# ---------------------------------------------------------------------------

def render_settings_panel(
    *,
    admin_count: int,
    search_only_count: int,
    bound_receive_id: str,
    active_invite_expires_at: str | None = None,
    issued_invite_code: str | None = None,
    issued_invite_expires_at: str | None = None,
    douban_status_text: str | None = None,
) -> dict[str, Any]:
    def _fmt_iso_cn(raw: str | None) -> str:
        if not raw:
            return ""
        try:
            dt = datetime.fromisoformat(raw)
            return fmt_cn_time(dt)
        except ValueError:
            return raw

    elements: list[dict[str, Any]] = []

    if issued_invite_code:
        exp_str = _fmt_iso_cn(issued_invite_expires_at or active_invite_expires_at)
        exp_hint = f"有效期至 **{exp_str}**（30 分钟内单次有效，用完即焚）" if exp_str else "30 分钟内单次有效，用完即焚"
        elements.append(
            v2_markdown(
                f"🔑 **已生成普通用户邀请口令**\n"
                f"口令：`{issued_invite_code}`\n"
                f"发送给好友的指令：`加入 {issued_invite_code}`\n"
                f"<font color='grey'>已单独发送纯文本指令消息，长按下方消息即可一键复制或转发。{exp_hint}；对方发送指令或 8 位口令后将加入「普通用户（仅搜片入库）」白名单。</font>"
            )
        )
        elements.append(v2_hr())

    bind_state = "已绑定主动推送会话" if bound_receive_id else "尚未绑定主动推送会话"
    lines = [
        f"**成员白名单**：管理员 `{admin_count}` 人 · 普通用户（仅搜片入库）`{search_only_count}` 人",
        f"**通知接收**：{bind_state}",
    ]
    if douban_status_text:
        lines.append(f"**豆瓣想看**：{douban_status_text}")
    if not issued_invite_code:
        if active_invite_expires_at:
            exp_str = _fmt_iso_cn(active_invite_expires_at)
            lines.append(
                f"**邀请口令**：当前已有 1 个未使用的普通用户口令（有效期至 `{exp_str}`），再次点击「获取口令」会刷新作废旧口令"
            )
        else:
            lines.append(
                "<font color='grey'>点击下方「获取口令」可生成 30 分钟单次有效的普通用户邀请口令（仅授予搜片入库权限）。</font>"
            )
    elements.append(v2_markdown("\n".join(lines)))

    elements.append(v2_hr())
    elements.extend(
        v2_button_row(
            [
                v2_button(
                    "🔑 获取口令",
                    {"action": "issue_member_invite_code"},
                    type="primary",
                ),
                v2_button(
                    "🎬 豆瓣想看",
                    {"action": "nav_panel", "panel": "douban_wish"},
                ),
                v2_button(
                    "⚙️ 后台任务",
                    {"action": "nav_panel", "panel": "tasks"},
                ),
                v2_button(
                    "🔗 绑定当前会话",
                    {"action": "bind_here"},
                ),
                v2_button(
                    "🔄 刷新设置",
                    {"action": "nav_panel", "panel": "settings"},
                ),
                v2_button(
                    "返回控制台",
                    {"action": "nav_panel", "panel": "home"},
                ),
            ],
            max_per_row=2,
        )
    )
    return build_card_v2(
        title="⚙️ 设置",
        subtitle="邀请口令管理 · 豆瓣想看同步 · 后台定时任务",
        template="green" if issued_invite_code else "blue",
        elements=elements,
        note=f"更新于 {fmt_cn_time(datetime.now(timezone.utc))}",
        vertical_spacing="medium",
    )


# ---------------------------------------------------------------------------
# 7c. 豆瓣想看设置页 / 扫码登录 / 参数编辑 / 想看清单分页
# ---------------------------------------------------------------------------

_DOUBAN_WISH_STATE_BADGES = {
    "synced": ("✅ 已入合集", "green"),
    "pending_emby": ("⏳ 待入合集", "orange"),
    "watching": ("🔍 追更找源中", "blue"),
    "unmatched": ("⚠️ 待匹配 TMDB", "red"),
    "removed": ("🚫 已移出", "grey"),
}


def render_douban_wish_panel(
    *,
    douban_user_id: str,
    cookie_configured: bool,
    collection_name: str,
    emby_user_id: str,
    emby_user_label: str,
    emby_users: list[dict[str, Any]],
    emby_enabled: bool,
    auto_subscribe: bool,
    sync_removals: bool,
    max_items: int,
    task_enabled: bool,
    task_status_zh: str,
    task_cron: str,
    task_next_run_at: datetime | None,
    task_last_finished_at: datetime | None,
    task_last_error: str | None,
    auth_incident_open: bool,
    counts: dict[str, int],
    feedback_message: str | None = None,
    feedback_tone: str = "info",
) -> dict[str, Any]:
    active_count = int(counts.get("active", 0))
    synced_count = int(counts.get("synced", 0))
    pending_emby_count = int(counts.get("pending_emby", 0))
    watching_count = int(counts.get("watching", 0))
    unmatched_count = int(counts.get("unmatched", 0))
    removed_count = int(counts.get("removed", 0))
    pending_total = pending_emby_count + unmatched_count

    kpi_bar = v2_kpi_bar(
        [
            (fmt_count(active_count), "当前想看", None),
            (fmt_count(synced_count), "已入合集", "green" if synced_count else None),
            (fmt_count(watching_count), "追更找源", "blue" if watching_count else None),
            (fmt_count(pending_total), "待入/待匹", "orange" if pending_total else None),
        ]
    )

    elements: list[dict[str, Any]] = [kpi_bar]

    if feedback_message:
        color_map = {"success": "green", "warning": "orange", "error": "red", "info": "blue"}
        icon_map = {"success": "✅", "warning": "⚠️", "error": "❌", "info": "ℹ️"}
        fb_color = color_map.get(feedback_tone, "blue")
        fb_icon = icon_map.get(feedback_tone, "ℹ️")
        elements.append(
            v2_markdown(f"<font color='{fb_color}'>{fb_icon} {feedback_message[:400]}</font>")
        )

    uid_text = f"`{douban_user_id}`" if douban_user_id else "<font color='orange'>未绑定（请扫码或填写 ID）</font>"
    cookie_text = "<font color='green'>已加密保存</font>" if cookie_configured else "<font color='grey'>未配置</font>"
    task_toggle_text = "<font color='green'>已启用</font>" if task_enabled else "<font color='grey'>已暂停</font>"
    next_run_text = fmt_cn_time(task_next_run_at) if (task_enabled and task_next_run_at) else "—"
    last_run_text = fmt_cn_time(task_last_finished_at)

    summary_lines = [
        f"**豆瓣账号**：{uid_text} · Cookie：{cookie_text}",
        f"**Emby 合集**：《{collection_name}》 · 目标用户：{emby_user_label} · 上限 `{max_items}` 部",
        f"**定时同步**：{task_toggle_text}（`{task_cron}` · {task_status_zh} · 下次 {next_run_text} · 上次 {last_run_text}）",
        (
            f"<font color='grey'>统计明细：待入合集 {pending_emby_count} · 待匹配 TMDB {unmatched_count}"
            + (f" · 已移出 {removed_count}" if removed_count else "")
            + "</font>"
        ),
    ]
    if auth_incident_open:
        summary_lines.append(
            "<font color='red'>⚠️ 豆瓣认证或风控告警尚未解除，建议点击下方「扫码登录 / 更新 Cookie」刷新凭据。</font>"
        )
    elif task_last_error:
        summary_lines.append(
            f"<font color='orange'>最近错误：{task_last_error[:140]}</font>"
        )
    elements.append(v2_markdown("\n".join(summary_lines)))

    # Primary actions
    qr_btn_type = "primary_filled" if (not douban_user_id or not cookie_configured or auth_incident_open) else "primary"
    elements.extend(
        v2_button_row(
            [
                v2_button("📱 扫码登录 / 更新", {"action": "douban_qr_start"}, type=qr_btn_type),
                v2_button(
                    "📋 查看想看清单",
                    {"action": "nav_panel", "panel": "douban_wish_items", "page": 1, "status_filter": "all"},
                ),
                v2_button("🔄 立即同步豆瓣", {"action": "douban_wish_sync_now"}),
                v2_button("📦 仅同步合集", {"action": "douban_wish_sync_emby"}),
            ],
            max_per_row=2,
        )
    )

    elements.append(v2_hr())

    # Toggle switches + connection test
    elements.extend(
        v2_button_row(
            [
                v2_button(
                    f"⏰ 定时同步：{'开' if task_enabled else '关'}",
                    {"action": "douban_wish_toggle", "key": "task_enabled"},
                    type="primary" if task_enabled else "default",
                ),
                v2_button(
                    f"🔍 自动追更：{'开' if auto_subscribe else '关'}",
                    {"action": "douban_wish_toggle", "key": "douban_wish_auto_subscribe"},
                    type="primary" if auto_subscribe else "default",
                ),
                v2_button(
                    f"🧹 同步移出：{'开' if sync_removals else '关'}",
                    {"action": "douban_wish_toggle", "key": "douban_wish_sync_removals"},
                    type="primary" if sync_removals else "default",
                ),
                v2_button("🧪 测试连接", {"action": "douban_wish_test"}),
            ],
            max_per_row=2,
        )
    )

    # Emby target user selector
    user_options: list[tuple[str, str]] = [("Emby 用户：自动选择（首个管理员）", "__auto__")]
    seen_ids: set[str] = set()
    for user in emby_users:
        uid = str(user.get("id") or "").strip()
        if not uid or uid in seen_ids:
            continue
        seen_ids.add(uid)
        name = str(user.get("name") or uid)
        suffix = ""
        if user.get("is_admin"):
            suffix += "（管理员）"
        if user.get("disabled"):
            suffix += "（已禁用）"
        user_options.append((f"Emby 用户：{name}{suffix}"[:40], uid))
    clean_emby_uid = str(emby_user_id or "").strip()
    if clean_emby_uid and clean_emby_uid not in seen_ids:
        user_options.append((f"Emby 用户：已配置 ({clean_emby_uid[:16]})", clean_emby_uid))

    if emby_enabled or len(user_options) > 1 or clean_emby_uid:
        elements.append(
            v2_select_static(
                "douban_wish_emby_user_select",
                "选择 Emby 目标用户",
                user_options,
                initial_option=clean_emby_uid or "__auto__",
                value={"action": "douban_wish_set_emby_user"},
            )
        )

    elements.append(v2_hr())
    elements.extend(
        v2_button_row(
            [
                v2_button("✏️ 编辑合集与上限", {"action": "nav_panel", "panel": "douban_wish_config"}),
                v2_button("🔄 刷新状态", {"action": "nav_panel", "panel": "douban_wish"}),
                v2_button("返回设置", {"action": "nav_panel", "panel": "settings"}),
                v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}),
            ],
            max_per_row=2,
        )
    )

    if auth_incident_open or feedback_tone == "error":
        template = "red"
    elif feedback_tone == "success":
        template = "green"
    elif feedback_tone == "warning" or not douban_user_id:
        template = "orange"
    else:
        template = "blue"

    return build_card_v2(
        title="🎬 豆瓣想看设置",
        subtitle="豆瓣 App 扫码接入 · 追更搜源 · Emby 原生合集同步",
        template=template,
        elements=elements,
        note=f"更新于 {fmt_cn_time(datetime.now(timezone.utc))}",
        vertical_spacing="medium",
    )


def render_douban_qr_card(
    *,
    status: str,
    message: str,
    qr_img_key: str | None = None,
    remaining_seconds: int | None = None,
) -> dict[str, Any]:
    """Render Douban mobile-app QR login card across loading/pending/scanned/terminal states."""
    template_map = {
        "loading": "blue",
        "pending": "blue",
        "scanned": "indigo",
        "confirmed": "green",
        "expired": "orange",
        "cancelled": "orange",
        "error": "red",
    }
    title_map = {
        "loading": "⏳ 正在生成豆瓣登录二维码…",
        "pending": "📱 豆瓣 App 扫码登录",
        "scanned": "📲 已扫码，请在手机端确认登录",
        "confirmed": "✅ 豆瓣扫码登录成功",
        "expired": "⏰ 豆瓣二维码已过期",
        "cancelled": "🚫 已取消豆瓣扫码登录",
        "error": "❌ 豆瓣扫码登录异常",
    }
    elements: list[dict[str, Any]] = []
    if qr_img_key and status in {"pending", "scanned"}:
        elements.append(
            v2_img(
                qr_img_key,
                alt="豆瓣 App 扫码登录二维码",
                mode="fit_horizontal",
                preview=True,
                corner_radius="8px",
            )
        )

    lines = [message]
    if remaining_seconds is not None and status in {"pending", "scanned"}:
        sec = max(0, int(remaining_seconds))
        mins, rem = divmod(sec, 60)
        countdown = f"{mins} 分 {rem:02d} 秒" if mins > 0 else f"{rem} 秒"
        lines.append(f"<font color='grey'>二维码剩余有效时间约 {countdown} · 请使用手机「豆瓣 App → 左上角扫一扫」识别（点图片可放大）。</font>")
    elif status in {"pending", "scanned"}:
        lines.append("<font color='grey'>请使用手机「豆瓣 App → 左上角扫一扫」识别上方二维码，确认后卡片会自动更新。</font>")
    elements.append(v2_markdown("\n".join(lines)))

    elements.append(v2_hr())
    refresh_type = "primary_filled" if status in {"expired", "cancelled", "error"} else "primary"
    btns: list[dict[str, Any]] = []
    if status != "loading":
        btns.append(
            v2_button(
                "🔄 重新生成二维码" if status in {"expired", "cancelled", "error"} else "🔄 刷新二维码",
                {"action": "douban_qr_start"},
                type=refresh_type,
            )
        )
    btns.append(v2_button("返回豆瓣想看", {"action": "nav_panel", "panel": "douban_wish"}))
    elements.extend(v2_button_row(btns, max_per_row=2))

    return build_card_v2(
        title=title_map.get(status, "📱 豆瓣 App 扫码登录"),
        subtitle="凭据将自动加密保存，绝不在聊天中回显明文 Cookie",
        template=template_map.get(status, "blue"),
        elements=elements,
        vertical_spacing="medium",
    )


def render_douban_wish_config_panel(
    *,
    douban_user_id: str,
    cookie_configured: bool,
    collection_name: str,
    max_items: int,
    error_message: str | None = None,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    if error_message:
        elements.append(v2_markdown(f"<font color='red'>❌ {error_message[:300]}</font>"))

    elements.append(
        v2_markdown(
            "修改下方参数后点击「💾 保存配置」立即生效；Cookie 请优先使用豆瓣 App 扫码登录自动加密保存。"
        )
    )
    elements.append(
        v2_form(
            "douban_wish_config_form",
            [
                v2_input(
                    "douban_user_id",
                    "豆瓣数字 ID、个性域名或个人主页链接",
                    label="豆瓣用户 ID / 主页链接",
                    required=False,
                    default_value=douban_user_id,
                    max_length=120,
                ),
                v2_input(
                    "collection_name",
                    "默认：豆瓣想看",
                    label="Emby 目标合集名称",
                    required=False,
                    default_value=collection_name,
                    max_length=60,
                ),
                v2_input(
                    "max_items",
                    "范围 10 ~ 2000，默认 500",
                    label="单次同步上限",
                    required=False,
                    default_value=str(max_items),
                    max_length=10,
                ),
                *v2_button_row(
                    [
                        v2_button(
                            "💾 保存配置",
                            {"action": "douban_wish_save_config"},
                            type="primary_filled",
                            form_action_type="submit",
                            name="douban_wish_config_submit",
                        )
                    ],
                    max_per_row=1,
                ),
            ],
        )
    )

    elements.append(v2_hr())
    extra_btns: list[dict[str, Any]] = []
    if cookie_configured:
        extra_btns.append(
            v2_button(
                "🗑️ 清空豆瓣 Cookie",
                {"action": "douban_wish_clear_cookie"},
                type="danger",
                confirm=v2_confirm(
                    "确认清空已保存的豆瓣 Cookie？",
                    "清空后仅尝试公开通道抓取想看，可能受豆瓣风控或私密设置限制；随时可通过扫码登录重新写入。",
                ),
            )
        )
    extra_btns.append(v2_button("返回豆瓣想看", {"action": "nav_panel", "panel": "douban_wish"}))
    elements.extend(v2_button_row(extra_btns, max_per_row=2))

    return build_card_v2(
        title="✏️ 编辑豆瓣想看参数",
        subtitle="豆瓣账号 ID · Emby 合集名称 · 同步上限",
        template="red" if error_message else "blue",
        elements=elements,
        vertical_spacing="medium",
    )


def render_douban_wish_items_panel(
    *,
    items: list[dict[str, Any]],
    page: int,
    total_pages: int,
    total_count: int,
    status_filter: str = "all",
    collection_name: str = "豆瓣想看",
    feedback_message: str | None = None,
    feedback_tone: str = "info",
) -> dict[str, Any]:
    filter_options = [
        ("全部想看", "all"),
        ("已入合集", "synced"),
        ("待入合集", "pending_emby"),
        ("追更找源中", "watching"),
        ("待匹配 TMDB", "unmatched"),
        ("已移出", "removed"),
    ]
    filter_labels = {val: label for label, val in filter_options}

    elements: list[dict[str, Any]] = [
        v2_select_static(
            "douban_wish_status_filter",
            "按状态筛选想看清单",
            filter_options,
            initial_option=status_filter,
            value={"action": "nav_panel", "panel": "douban_wish_items", "page": 1},
        )
    ]

    if feedback_message:
        color_map = {"success": "green", "warning": "orange", "error": "red", "info": "blue"}
        fb_color = color_map.get(feedback_tone, "blue")
        elements.append(v2_markdown(f"<font color='{fb_color}'>{feedback_message[:300]}</font>"))

    if not items:
        elements.append(
            v2_markdown(
                f"当前筛选（{filter_labels.get(status_filter, status_filter)}）下暂无豆瓣想看条目。\n"
                "<font color='grey'>如尚未同步，可返回豆瓣想看设置页点击「立即同步豆瓣」。</font>"
            )
        )
    else:
        for idx, item in enumerate(items):
            if idx > 0:
                elements.append(v2_hr())
            state = str(item.get("state") or "")
            badge_text, badge_color = _DOUBAN_WISH_STATE_BADGES.get(state, (state, "grey"))
            t_label = MEDIA_TYPE_LABELS.get(str(item.get("media_type") or item.get("douban_type") or ""), "影视")
            year_part = f" ({item['year']})" if item.get("year") else ""
            meta_parts: list[str] = [f"豆瓣 #{item.get('douban_id') or '-'}"]
            if item.get("tmdb_id"):
                meta_parts.append(f"TMDB #{item['tmdb_id']}")
            if state == "watching":
                attempts = int(item.get("search_attempts") or 0)
                meta_parts.append(f"已追更搜源 {attempts} 次")
            if item.get("match_error") and state == "unmatched":
                meta_parts.append(str(item["match_error"])[:60])

            elements.append(
                v2_markdown(
                    f"**[{t_label}] 《{item['title']}》{year_part}** · <font color='{badge_color}'>{badge_text}</font>\n"
                    f"<font color='grey'>{' · '.join(meta_parts)}</font>"
                )
            )
            if state == "unmatched":
                elements.extend(
                    v2_button_row(
                        [
                            v2_button(
                                "🔄 重试匹配 TMDB",
                                {
                                    "action": "douban_wish_retry_match",
                                    "wish_id": item["id"],
                                    "page": page,
                                    "status_filter": status_filter,
                                },
                                type="primary",
                                size="small",
                            )
                        ],
                        max_per_row=1,
                    )
                )

    elements.append(v2_hr())
    elements.extend(
        _pagination_row(
            page=page,
            total_pages=total_pages,
            prev_value={
                "action": "nav_panel",
                "panel": "douban_wish_items",
                "page": max(1, page - 1),
                "status_filter": status_filter,
            },
            next_value={
                "action": "nav_panel",
                "panel": "douban_wish_items",
                "page": min(total_pages, page + 1),
                "status_filter": status_filter,
            },
            extra_buttons=[
                v2_button(
                    "刷新",
                    {
                        "action": "nav_panel",
                        "panel": "douban_wish_items",
                        "page": page,
                        "status_filter": status_filter,
                    },
                ),
                v2_button("返回豆瓣想看", {"action": "nav_panel", "panel": "douban_wish"}),
            ],
        )
    )
    return build_card_v2(
        title=f"📋 豆瓣想看清单 · {filter_labels.get(status_filter, '全部')}（共 {total_count} 部）",
        subtitle=f"Emby 目标合集：《{collection_name}》",
        template="blue",
        elements=elements,
    )


# ---------------------------------------------------------------------------
# 8. 普通用户专属卡片（搜片助手欢迎卡 / 已在库防误换提示卡）
# ---------------------------------------------------------------------------

def render_search_guest_welcome_card(*, just_joined: bool = False) -> dict[str, Any]:
    intro = (
        "欢迎加入！你的飞书账号已绑定为 **普通用户（仅搜片入库）**。\n\n"
        if just_joined
        else "你的当前身份为 **普通用户（仅搜片入库）**。\n\n"
    )
    body = (
        intro
        + "**使用方式**\n"
        "1. 直接在下方输入框发送片名（如 `沙丘`、`庆余年`）或 `搜 片名`\n"
        "2. 在候选作品列表中点击 **「选择此作品」**\n"
        "3. 从检索到的夸克片源中选择版本点击 **「入库」**，完成后即可去 Emby 观看\n\n"
        "<font color='grey'>💡 说明：普通用户仅支持搜索新片并入库；若媒体库中已有该作品，系统会自动提示前往 Emby 观看，不会覆盖已有片源。</font>"
    )
    return build_card_v2(
        title="🎉 已加入 StreamWeave 搜片助手" if just_joined else "🎬 StreamWeave 搜片助手",
        subtitle="私人云端影库 · 直接发送片名即可搜片入库",
        template="green" if just_joined else "blue",
        elements=[v2_markdown(body)],
    )


def render_already_in_library_card(
    *,
    title: str,
    year: int | None,
    media_type_value: str | None,
    poster_img_key: str | None = None,
    is_admin: bool = False,
) -> dict[str, Any]:
    year_part = f" ({year})" if year else ""
    t_label = MEDIA_TYPE_LABELS.get(str(media_type_value or ""), "")
    type_tag = f"[{t_label}] " if t_label else ""
    body = (
        f"**{type_tag}《{title}》{year_part}** 已在媒体库中，可以直接打开 Emby 搜索观看，无需重复入库。\n\n"
        "<font color='grey'>普通用户不支持替换或覆盖媒体库中已有片源；如需更换画质版本，请联系管理员处理。</font>"
    )
    elements: list[dict[str, Any]] = [
        v2_poster_section(poster_img_key, body, alt=title[:40]),
    ]
    if is_admin:
        elements.append(v2_hr())
        elements.extend(
            v2_button_row(
                [v2_button("返回控制台", {"action": "nav_panel", "panel": "home"})],
                max_per_row=1,
            )
        )
    else:
        elements.append(v2_hr())
        elements.append(
            v2_markdown(
                "<font color='grey'>💡 如需搜索其他新片，直接发送片名即可。</font>",
                text_size="notation",
            )
        )
    return build_card_v2(
        title=f"✅ 媒体库中已有：《{title}》{year_part}",
        template="green",
        elements=elements,
    )


# ---------------------------------------------------------------------------
# 9. 搜片交互卡片组（TMDB 候选 + 片源分页/筛选/原生 confirm + 空态加想看）
# ---------------------------------------------------------------------------

def render_media_candidates_card(
    *,
    job_id: str,
    query_title: str,
    candidates: list[dict[str, Any]],
    page: int = 1,
    total_pages: int = 1,
    total_count: int | None = None,
    lead_poster_img_key: str | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    total = total_count if total_count is not None else len(candidates)

    for idx_in_page, cand in enumerate(candidates):
        if idx_in_page > 0:
            elements.append(v2_hr())
        rank = int(cand.get("_rank") or (idx_in_page + 1))
        c_title = str(cand.get("title") or cand.get("name") or "未知")
        parsed_year = cand.get("_parsed_year")
        c_year = str(parsed_year) if parsed_year is not None else "未知年份"
        c_type = str(cand.get("media_type") or "")
        t_label = MEDIA_TYPE_LABELS.get(c_type, c_type or "影视")
        rating = cand.get("vote_average")
        rating_str = f" · ⭐ {float(rating):.1f} 分" if isinstance(rating, (int, float)) and rating > 0 else ""
        in_library = bool(cand.get("_in_library"))
        in_lib_tag = " · <font color='green'>已在库</font>" if in_library else ""
        overview = str(cand.get("overview") or "").strip().replace("\n", " ")

        item_md = (
            f"**{rank}. [{t_label}] 《{c_title}》**\n"
            f"<font color='grey'>{c_year}{rating_str}</font>{in_lib_tag}"
            + (f"\n<font color='grey'>{overview[:36]}{'…' if len(overview) > 36 else ''}</font>" if overview else "")
        )
        btn_label = "已在库（去 Emby 看）" if (in_library and not is_admin) else "选择此作品"
        btn_type = "primary_filled" if (rank == 1 and not (in_library and not is_admin)) else "default"
        select_btn = v2_button(
            btn_label,
            {
                "action": "select_media",
                "job_id": job_id,
                "tmdb_id": str(cand.get("id") or ""),
                "media_type": c_type or None,
                "poster_path": str(cand.get("poster_path") or ""),
            },
            type=btn_type,
            size="small",
        )
        poster_img_key = str(cand.get("_poster_img_key") or "").strip() or None
        if not poster_img_key and idx_in_page == 0 and lead_poster_img_key:
            poster_img_key = lead_poster_img_key

        if poster_img_key:
            elements.append(
                v2_poster_section(
                    poster_img_key,
                    item_md,
                    alt=c_title[:40],
                    img_weight=1,
                    text_weight=4,
                    extra_right_elements=[select_btn],
                )
            )
        else:
            elements.append(v2_markdown(item_md))
            elements.extend(v2_button_row([select_btn], max_per_row=1))

    elements.append(v2_hr())
    extra_btns = [v2_button("取消", {"action": "cancel_card"})]
    if is_admin:
        extra_btns.append(v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}))
    elements.extend(
        _pagination_row(
            page=page,
            total_pages=total_pages,
            prev_value={
                "action": "media_candidates_view",
                "job_id": job_id,
                "page": max(1, page - 1),
            },
            next_value={
                "action": "media_candidates_view",
                "job_id": job_id,
                "page": min(total_pages, page + 1),
            },
            extra_buttons=extra_btns,
        )
    )
    subtitle = (
        f"共匹配 {total} 部作品 · 第 {page}/{total_pages} 页，请选择要搜索的一部"
        if total_pages > 1
        else f"共匹配 {total} 部作品，请选择要搜索的一部"
    )
    return build_card_v2(
        title=f"请确认作品：《{query_title}》",
        subtitle=subtitle,
        template="blue",
        elements=elements,
    )


def render_search_results_card(
    *,
    job_id: str,
    title: str,
    year: int | None,
    mode_label: str,
    media_type_value: str | None,
    tmdb_id: str | None,
    poster_img_key: str | None,
    page_items: list[dict[str, Any]],
    total_all: int,
    total_filtered: int,
    page: int,
    total_pages: int,
    filter_mode: str = "all",
    has_complete: bool = False,
    is_admin: bool = True,
) -> dict[str, Any]:
    year_part = f" ({year})" if year else ""
    t_label = MEDIA_TYPE_LABELS.get(str(media_type_value or ""), "")
    type_tag = f"[{t_label}] " if t_label else ""

    header_md = (
        f"**{type_tag}《{title}》{year_part}**\n"
        f"模式：{mode_label}\n"
        f"可用候选：共 `{total_all}` 条（当前筛选命中 `{total_filtered}` 条）"
    )
    elements: list[dict[str, Any]] = [
        v2_poster_section(poster_img_key, header_md, alt=title[:40]),
        v2_select_static(
            "search_result_filter",
            "筛选片源",
            [
                ("全部可用候选", "all"),
                ("仅完整可入库", "complete"),
                ("仅 4K 超清源", "4k"),
            ],
            initial_option=filter_mode,
            value={"action": "search_results_view", "job_id": job_id, "page": 1},
        ),
    ]

    if not page_items:
        elements.append(v2_markdown("当前筛选条件下没有匹配的候选源，请切换上方筛选器查看全部候选。"))
    else:
        for idx_in_page, item in enumerate(page_items):
            elements.append(v2_hr())
            rank_num = item["rank"]
            elements.append(
                v2_markdown(
                    f"**{rank_num}. [{item['qual']}]** {item['filename'][:70]}\n"
                    f"{item['badge']} · {item['size_text']}{item['cov_text']}\n"
                    f"<font color='grey'>来源：{item['source_title'][:48]}</font>"
                )
            )
            if item["is_complete"]:
                btn = v2_button(
                    f"入库第 {rank_num} 个 ({item['res_tag'][:8]})",
                    {
                        "action": "apply_result",
                        "job_id": job_id,
                        "result_id": item["id"],
                        "allow_partial": False,
                    },
                    type="primary_filled" if idx_in_page == 0 else "default",
                    size="small",
                )
                elements.extend(v2_button_row([btn], max_per_row=1))
            elif item["can_partial_apply"]:
                ep_hint = item["ep_hint"]
                miss_detail = item["miss_detail"]
                btn = v2_button(
                    f"缺集先入库第 {rank_num} 个 ({ep_hint})",
                    {
                        "action": "apply_result",
                        "job_id": job_id,
                        "result_id": item["id"],
                        "allow_partial": True,
                    },
                    type="primary_filled" if (not has_complete and idx_in_page == 0) else "default",
                    size="small",
                    confirm=v2_confirm(
                        f"确认缺集先入库《{title[:16]}》？",
                        f"当前覆盖 {ep_hint}{miss_detail}。确认后将先入库已有集数并刷新 Emby，同时后台继续留意补齐缺失集。",
                    ),
                )
                elements.extend(v2_button_row([btn], max_per_row=1))

    elements.append(v2_hr())
    extra_btns: list[dict[str, Any]] = []
    if is_admin:
        if tmdb_id and media_type_value in {"movie", "tv", "anime"} and not has_complete:
            extra_btns.append(
                v2_button(
                    "加入想看持续找源",
                    {
                        "action": "watchlist_add",
                        "tmdb_id": str(tmdb_id),
                        "media_type": str(media_type_value),
                        "title": title[:60],
                    },
                )
            )
        extra_btns.append(v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}))
    else:
        extra_btns.append(v2_button("取消", {"action": "cancel_card"}))

    elements.extend(
        _pagination_row(
            page=page,
            total_pages=total_pages,
            prev_value={
                "action": "search_results_view",
                "job_id": job_id,
                "page": max(1, page - 1),
                "filter_mode": filter_mode,
            },
            next_value={
                "action": "search_results_view",
                "job_id": job_id,
                "page": min(total_pages, page + 1),
                "filter_mode": filter_mode,
            },
            extra_buttons=extra_btns,
        )
    )

    card_template = "green" if has_complete else "orange"
    return build_card_v2(
        title=f"《{title}》{year_part} · 找到 {total_all} 个候选源",
        template=card_template,
        elements=elements,
    )


def render_search_empty_card(
    *,
    title: str,
    year: int | None,
    reason: str,
    tmdb_id: str | None,
    media_type_value: str | None,
    poster_img_key: str | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    year_part = f" ({year})" if year else ""
    body = f"**搜索结果**：0 条可用候选\n**说明**：{reason}"
    elements: list[dict[str, Any]] = [
        v2_poster_section(poster_img_key, body, alt=title[:40]),
        v2_hr(),
    ]
    if is_admin:
        btns: list[dict[str, Any]] = []
        if tmdb_id and media_type_value in {"movie", "tv", "anime"}:
            btns.append(
                v2_button(
                    "加入想看清单",
                    {
                        "action": "watchlist_add",
                        "tmdb_id": str(tmdb_id),
                        "media_type": str(media_type_value),
                        "title": title[:60],
                    },
                    type="primary_filled",
                )
            )
        btns.append(v2_button("返回控制台", {"action": "nav_panel", "panel": "home"}))
        elements.extend(v2_button_row(btns, max_per_row=2))
    else:
        elements.append(
            v2_markdown(
                "<font color='grey'>💡 暂未找到可用片源，可尝试发送更完整的片名重试，或联系管理员关注补源。</font>",
                text_size="notation",
            )
        )
    return build_card_v2(
        title=f"未找到可用片源：《{title}》{year_part}",
        template="orange",
        elements=elements,
    )


def render_push_incident_handled_card(
    *,
    title: str,
    action_label: str,
    detail: str,
    template: str = "green",
) -> dict[str, Any]:
    return build_card_v2(
        title=f"{action_label}：{title}",
        template=template,
        elements=[
            v2_markdown(detail),
            v2_hr(),
            *v2_button_row(
                [
                    v2_button("告警中心", {"action": "nav_panel", "panel": "incidents", "page": 1, "status_filter": "open"}),
                    v2_button("打开控制台", {"action": "nav_panel", "panel": "home"}),
                ],
                max_per_row=2,
            ),
        ],
        note=f"处理时间：{fmt_cn_time(datetime.now(timezone.utc))}",
    )
