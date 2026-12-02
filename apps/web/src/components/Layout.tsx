import type React from "react";
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, logoutSession } from "../lib/api";
import { Link, navigate, usePathname } from "../lib/router";
import { useTheme, type ThemeMode } from "../lib/theme";
import { ChangePasswordModal } from "./ChangePasswordModal";
import { Badge, IconButton, Segmented, StatusDot } from "./ui";
import LogsDrawer from "./LogsDrawer";
import {
  AlertTriangleIcon,
  BrandMark,
  ChevronRightIcon,
  ClockIcon,
  CloseIcon,
  CrosshairIcon,
  FilmIcon,
  GaugeIcon,
  InboxIcon,
  KeyIcon,
  LogoutIcon,
  MenuIcon,
  MonitorIcon,
  MoonIcon,
  RadarIcon,
  ScrollTextIcon,
  SlidersIcon,
  SunIcon,
} from "./icons";

type NavItem = {
  to: string;
  label: string;
  hint: string;
  icon: React.ComponentType<{ className?: string }>;
};

export type GlobalSummary = {
  open_incidents_count: number;
  quark_cookie_expired: boolean;
  watchlist_waiting_count: number;
  active_tasks: Array<{
    key: string;
    label: string;
    status: string;
    phase?: string;
    completed: number;
    total: number;
  }>;
  worker: { ok: boolean; message: string; age_seconds: number | null };
  quark_adapter_mode: string;
};

type MeResponse = {
  username: string;
  is_active: boolean;
};

const navGroups: Array<{ label: string; items: NavItem[] }> = [
  {
    label: "概览",
    items: [{ to: "/", label: "仪表盘", hint: "资源库与计划任务", icon: GaugeIcon }],
  },
  {
    label: "资源发现",
    items: [
      { to: "/media", label: "媒体资源", hint: "资源详情与纠错", icon: FilmIcon },
      { to: "/search-sources", label: "搜索来源", hint: "频道目录与健康度", icon: RadarIcon },
      { to: "/directed-search", label: "定向搜索", hint: "补齐与升级资源", icon: CrosshairIcon },
      { to: "/watchlist", label: "持续找资源", hint: "关注影片与后续补搜", icon: ClockIcon },
    ],
  },
  {
    label: "系统",
    items: [
      { to: "/incidents", label: "待处理异常", hint: "定位问题与跟进处理", icon: InboxIcon },
      { to: "/settings", label: "系统设置", hint: "服务凭据与参数", icon: SlidersIcon },
    ],
  },
];

/* 面包屑用的页面元数据：/logs 不在侧栏（入口在顶栏日志面板），但保留完整页路由 */
const pageMeta: NavItem[] = [
  ...navGroups.flatMap((group) => group.items),
  { to: "/logs", label: "系统日志", hint: "事件与异常追溯", icon: ScrollTextIcon },
];

const themeOptions: Array<{ value: ThemeMode; label: React.ReactNode; title: string }> = [
  { value: "system", label: <MonitorIcon className="size-3.5" />, title: "跟随系统" },
  { value: "light", label: <SunIcon className="size-3.5" />, title: "浅色" },
  { value: "dark", label: <MoonIcon className="size-3.5" />, title: "深色" },
];

export default function Layout({ children }: { children: React.ReactNode }) {
  const client = useQueryClient();
  const pathname = usePathname().replace(/\/+$/, "") || "/";
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [logsOpen, setLogsOpen] = useState(false);
  const [passwordModalOpen, setPasswordModalOpen] = useState(false);
  const { mode, setMode } = useTheme();
  const current = pageMeta.find((item) => item.to === pathname);

  const meQuery = useQuery({
    queryKey: ["auth-me"],
    queryFn: () => api<MeResponse>("/api/v1/auth/me"),
    staleTime: 5 * 60_000,
    retry: false,
  });

  const summaryQuery = useQuery({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    refetchInterval: (q) => ((q.state.data?.active_tasks.length ?? 0) > 0 ? 5000 : 25000),
    staleTime: 4000,
  });

  const summary = summaryQuery.data;

  /* 切换页面后收起移动端抽屉 */
  useEffect(() => setDrawerOpen(false), [pathname]);

  useEffect(() => {
    if (!drawerOpen) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDrawerOpen(false);
    };
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [drawerOpen]);

  const logout = async () => {
    await logoutSession();
    client.clear();
    navigate("/login", true);
  };

  return (
    <div className="min-h-screen bg-canvas text-ink">
      {/* 移动端遮罩 */}
      {drawerOpen && (
        <div
          className="fixed inset-0 z-40 animate-fade bg-overlay/50 backdrop-blur-[2px] lg:hidden"
          onClick={() => setDrawerOpen(false)}
          aria-hidden="true"
        />
      )}

      <Sidebar
        pathname={pathname}
        open={drawerOpen}
        username={meQuery.data?.username}
        summary={summary}
        onClose={() => setDrawerOpen(false)}
        onOpenPassword={() => setPasswordModalOpen(true)}
        onLogout={() => void logout()}
      />

      <div className="lg:pl-sidebar">
        <header className="sticky top-0 z-30 flex h-topbar items-center gap-3 border-b border-line bg-canvas/85 px-4 backdrop-blur-md sm:px-6 lg:px-8">
          <IconButton label="打开导航" onClick={() => setDrawerOpen(true)} className="-ml-1.5 lg:hidden">
            <MenuIcon className="size-5" />
          </IconButton>

          <nav aria-label="面包屑" className="flex min-w-0 items-center gap-1.5 text-sm">
            <span className="hidden shrink-0 text-ink-faint sm:inline">StreamWeave</span>
            <ChevronRightIcon className="hidden size-3.5 shrink-0 text-ink-faint sm:inline" />
            <span className="truncate font-medium text-ink">{current?.label || "控制台"}</span>
            {current?.hint && (
              <>
                <span className="hidden shrink-0 text-line-strong md:inline">·</span>
                <span className="hidden truncate text-xs text-ink-faint md:inline">{current.hint}</span>
              </>
            )}
          </nav>

          <div className="ml-auto flex shrink-0 items-center gap-1.5 sm:gap-2">
            {/* 全局态势指示器：在任意页面都能第一时间看到关键异常或运行中任务 */}
            {summary && !summary.worker?.ok && (
              <button
                type="button"
                onClick={() => navigate("/")}
                className="sw-focus hidden items-center gap-1.5 rounded-full border border-critical-line bg-critical-soft px-2.5 py-1 text-2xs font-medium text-critical-ink transition hover:opacity-85 sm:inline-flex"
                title={summary.worker?.message || "后台 Worker 离线"}
              >
                <StatusDot tone="danger" />
                Worker 离线
              </button>
            )}
            {summary?.quark_cookie_expired && (
              <button
                type="button"
                onClick={() => navigate("/settings")}
                className="sw-focus inline-flex items-center gap-1.5 rounded-full border border-caution-line bg-caution-soft px-2.5 py-1 text-2xs font-medium text-caution-ink transition hover:opacity-85"
                title="夸克账号凭据已过期，点击前往系统设置重新扫码登录"
              >
                <AlertTriangleIcon className="size-3.5" />
                <span className="hidden sm:inline">夸克凭据过期</span>
              </button>
            )}
            {summary && summary.active_tasks.length > 0 && (
              <button
                type="button"
                onClick={() => navigate("/")}
                className="sw-focus hidden items-center gap-1.5 rounded-full border border-accent-line bg-accent-soft px-2.5 py-1 text-2xs font-medium text-accent-ink transition hover:opacity-85 md:inline-flex"
                title={summary.active_tasks.map((t) => `${t.label}：${t.phase || t.status}`).join("；")}
              >
                <StatusDot tone="info" pulse />
                {summary.active_tasks.length === 1
                  ? `${summary.active_tasks[0].label}进行中`
                  : `${summary.active_tasks.length} 项任务运行中`}
              </button>
            )}

            <Segmented
              value={mode}
              options={themeOptions}
              onChange={setMode}
              label="界面主题"
              size="sm"
            />
            <IconButton
              label="实时日志"
              onClick={() => setLogsOpen(true)}
              className="border border-line bg-surface shadow-card"
            >
              <ScrollTextIcon className="size-4" />
            </IconButton>
          </div>
        </header>

        <main className="mx-auto w-full max-w-shell px-4 pb-16 pt-6 sm:px-6 sm:pt-8 lg:px-8">
          {children}
        </main>
      </div>

      {logsOpen && <LogsDrawer onClose={() => setLogsOpen(false)} />}
      {passwordModalOpen && (
        <ChangePasswordModal
          username={meQuery.data?.username || "admin"}
          onClose={() => setPasswordModalOpen(false)}
        />
      )}
    </div>
  );
}

function Sidebar({
  pathname,
  open,
  username,
  summary,
  onClose,
  onOpenPassword,
  onLogout,
}: {
  pathname: string;
  open: boolean;
  username?: string;
  summary?: GlobalSummary;
  onClose: () => void;
  onOpenPassword: () => void;
  onLogout: () => void;
}) {
  return (
    <aside
      className={`fixed inset-y-0 left-0 z-50 flex w-[17rem] max-w-[85vw] flex-col border-r border-line bg-surface transition-transform duration-300 ease-emphasis
        lg:z-30 lg:translate-x-0
        ${open ? "translate-x-0 shadow-modal" : "-translate-x-full shadow-none"}`}
      aria-label="主导航"
    >
      <div className="flex h-topbar shrink-0 items-center gap-2.5 border-b border-line px-4">
        <span className="grid size-8 shrink-0 place-items-center rounded-field bg-solid text-solid-ink">
          <BrandMark className="size-5" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm font-semibold tracking-[-0.01em] text-ink">StreamWeave</div>
          <div className="truncate text-3xs uppercase tracking-eyebrow text-ink-faint">
            媒体资源控制台
          </div>
        </div>
        <IconButton label="收起导航" onClick={onClose} size="sm" className="lg:hidden">
          <CloseIcon className="size-4" />
        </IconButton>
      </div>

      <nav className="min-h-0 flex-1 space-y-5 overflow-y-auto px-3 py-4">
        {navGroups.map((group) => (
          <div key={group.label}>
            <div className="mb-1.5 px-2.5 text-3xs font-semibold uppercase tracking-eyebrow text-ink-faint">
              {group.label}
            </div>
            <div className="space-y-0.5">
              {group.items.map((item) => {
                const Icon = item.icon;
                const active = pathname === item.to;
                const incidentBadge =
                  item.to === "/incidents" && summary && summary.open_incidents_count > 0
                    ? summary.open_incidents_count
                    : 0;
                const watchlistBadge =
                  item.to === "/watchlist" && summary && summary.watchlist_waiting_count > 0
                    ? summary.watchlist_waiting_count
                    : 0;
                return (
                  <Link
                    key={item.to}
                    to={item.to}
                    aria-current={active ? "page" : undefined}
                    className={`sw-nav-item ${active ? "is-active" : ""}`}
                  >
                    <Icon className={`size-4 shrink-0 ${active ? "text-accent" : "text-ink-faint"}`} />
                    <span className="min-w-0 flex-1 truncate">{item.label}</span>
                    {incidentBadge > 0 && (
                      <Badge tone="danger" className="sw-num px-1.5 py-0 text-3xs">
                        {incidentBadge > 99 ? "99+" : incidentBadge}
                      </Badge>
                    )}
                    {watchlistBadge > 0 && (
                      <Badge tone="default" className="sw-num px-1.5 py-0 text-3xs">
                        {watchlistBadge > 99 ? "99+" : watchlistBadge}
                      </Badge>
                    )}
                  </Link>
                );
              })}
            </div>
          </div>
        ))}
      </nav>

      <div className="shrink-0 space-y-1 border-t border-line p-3">
        {username && (
          <div className="mb-1 flex items-center justify-between gap-2 rounded-field bg-fill/70 px-2.5 py-2">
            <div className="min-w-0">
              <div className="truncate text-xs font-medium text-ink">{username}</div>
              <div className="truncate text-3xs text-ink-faint">
                {summary?.quark_adapter_mode === "mock" ? "沙盒 mock 模式" : "管理员"}
              </div>
            </div>
            <IconButton label="修改管理员密码" size="sm" onClick={onOpenPassword}>
              <KeyIcon className="size-3.5" />
            </IconButton>
          </div>
        )}
        <button
          type="button"
          onClick={onLogout}
          className="sw-focus flex min-h-9 w-full items-center gap-2.5 rounded-field px-2.5 text-sm text-ink-soft transition duration-150 hover:bg-fill hover:text-ink"
        >
          <LogoutIcon className="size-4 shrink-0 text-ink-faint" />
          退出登录
        </button>
      </div>
    </aside>
  );
}
