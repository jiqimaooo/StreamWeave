import type React from "react";
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, logoutSession } from "../lib/api";
import { Link, navigate, usePathname } from "../lib/router";
import { useTheme, type ThemeMode } from "../lib/theme";
import { ChangePasswordModal } from "./ChangePasswordModal";
import { CommandPalette } from "./CommandPalette";
import { GlobalEmptyLibraryBanner } from "./EmptyLibraryBanner";
import { Badge, IconButton, Segmented, StatusDot } from "./ui";
import LogsDrawer from "./LogsDrawer";
import {
  AlertTriangleIcon,
  BoltIcon,
  BrandMark,
  ChevronRightIcon,
  DownloadIcon,
  FilmIcon,
  GaugeIcon,
  InboxIcon,
  KeyIcon,
  LogoutIcon,
  MonitorIcon,
  MoonIcon,
  ScrollTextIcon,
  SearchIcon,
  SlidersIcon,
  SunIcon,
} from "./icons";

type NavItem = {
  to: string;
  matchPaths: string[];
  label: string;
  shortLabel: string;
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
  media_items_count?: number;
  seed_bootstrap?: {
    decision: string;
    cold_start_hold: boolean;
    busy: boolean;
    phase: string;
    metadata_imported: boolean;
    artwork_imported: boolean;
  };
  update_status?: {
    current_version: string;
    current_short_sha: string;
    install_mode: string;
    latest_version: string | null;
    latest_tag: string | null;
    update_available: boolean;
    checked_at: string | null;
  };
};

type MeResponse = {
  username: string;
  is_active: boolean;
};

/* 5 个清晰心智主入口，兼容全部历史路由；移动端同步映射为底部液态玻璃导航栏 */
const navItems: NavItem[] = [
  {
    to: "/",
    matchPaths: ["/"],
    label: "首页总览",
    shortLabel: "首页",
    hint: "最近入库与运行态势",
    icon: GaugeIcon,
  },
  {
    to: "/media",
    matchPaths: ["/media", "/directed-search", "/watchlist", "/douban-wish", "/douban-collections"],
    label: "影视中心",
    shortLabel: "影视",
    hint: "片库、搜片换源、追更与豆瓣合集",
    icon: FilmIcon,
  },
  {
    to: "/automation",
    matchPaths: ["/automation", "/search-sources"],
    label: "任务与源",
    shortLabel: "任务",
    hint: "自动任务、频道与审计",
    icon: BoltIcon,
  },
  {
    to: "/incidents",
    matchPaths: ["/incidents", "/logs", "/audit"],
    label: "消息与日志",
    shortLabel: "消息",
    hint: "异常处理、事件与审计",
    icon: InboxIcon,
  },
  {
    to: "/settings",
    matchPaths: ["/settings"],
    label: "系统设置",
    shortLabel: "设置",
    hint: "网盘、通知与运行参数",
    icon: SlidersIcon,
  },
];

const routeBreadcrumbs: Record<string, { section: string; sub?: string }> = {
  "/": { section: "首页总览" },
  "/media": { section: "影视中心", sub: "我的片库" },
  "/directed-search": { section: "影视中心", sub: "搜片与换源" },
  "/watchlist": { section: "影视中心", sub: "追更清单" },
  "/douban-wish": { section: "影视中心", sub: "豆瓣想看" },
  "/douban-collections": { section: "影视中心", sub: "豆瓣合集" },
  "/automation": { section: "任务与源", sub: "计划任务" },
  "/search-sources": { section: "任务与源", sub: "搜索来源" },
  "/incidents": { section: "消息与日志", sub: "待处理异常" },
  "/logs": { section: "消息与日志", sub: "系统日志" },
  "/audit": { section: "消息与日志", sub: "操作审计" },
  "/settings": { section: "系统设置" },
};

const themeOptions: Array<{ value: ThemeMode; label: React.ReactNode; title: string }> = [
  { value: "system", label: <MonitorIcon className="size-3.5" />, title: "跟随系统" },
  { value: "light", label: <SunIcon className="size-3.5" />, title: "浅色" },
  { value: "dark", label: <MoonIcon className="size-3.5" />, title: "深色" },
];

export default function Layout({ children }: { children: React.ReactNode }) {
  const client = useQueryClient();
  const pathname = usePathname().replace(/\/+$/, "") || "/";
  const [logsOpen, setLogsOpen] = useState(false);
  const [cmdOpen, setCmdOpen] = useState(false);
  const [passwordModalOpen, setPasswordModalOpen] = useState(false);
  const [accountMenuOpen, setAccountMenuOpen] = useState(false);
  const accountMenuRef = useRef<HTMLDivElement>(null);
  const { mode, setMode } = useTheme();
  const crumb = routeBreadcrumbs[pathname] || { section: "控制台" };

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
  const username = meQuery.data?.username;
  const userInitial = (username || "A").slice(0, 1).toUpperCase();

  /* 全局 Cmd+K / Ctrl+K 唤起搜片与命令面板 */
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setCmdOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  /* 路由切换时关闭移动端账号浮层 */
  useEffect(() => {
    setAccountMenuOpen(false);
  }, [pathname]);

  /* 点击外部或按 Esc 关闭移动端账号浮层 */
  useEffect(() => {
    if (!accountMenuOpen) return;
    const onPointerDown = (event: MouseEvent | TouchEvent) => {
      if (accountMenuRef.current && !accountMenuRef.current.contains(event.target as Node)) {
        setAccountMenuOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setAccountMenuOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("touchstart", onPointerDown, { passive: true });
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("touchstart", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [accountMenuOpen]);

  const logout = async () => {
    setAccountMenuOpen(false);
    await logoutSession();
    client.clear();
    navigate("/login", true);
  };

  return (
    <div className="min-h-[100dvh] bg-canvas text-ink">
      {/* 桌面端固定左侧边栏 */}
      <Sidebar
        pathname={pathname}
        username={username}
        summary={summary}
        onOpenPassword={() => setPasswordModalOpen(true)}
        onLogout={() => void logout()}
      />

      <div className="lg:pl-sidebar">
        <header className="sw-liquid-header sticky top-0 z-30 border-b border-line pt-[env(safe-area-inset-top)] lg:bg-canvas/85 lg:pt-0">
          <div className="flex h-14 items-center gap-2.5 px-3.5 sm:px-6 lg:h-topbar lg:gap-3 lg:px-8">
            {/* 移动端品牌黑白微标（替代旧版汉堡菜单） */}
            <Link
              to="/"
              aria-label="返回首页"
              className="sw-focus grid size-7 shrink-0 place-items-center rounded-[0.55rem] bg-solid text-solid-ink lg:hidden"
            >
              <BrandMark variant="mono" className="size-5" />
            </Link>

            <nav aria-label="面包屑" className="flex min-w-0 items-center gap-1.5 text-sm">
              <span className="truncate font-semibold text-ink">{crumb.section}</span>
              {crumb.sub && (
                <>
                  <ChevronRightIcon className="hidden size-3.5 shrink-0 text-ink-faint sm:inline" />
                  <span className="hidden truncate text-xs text-ink-soft sm:inline">{crumb.sub}</span>
                </>
              )}
            </nav>

            {/* 桌面/平板端快捷搜片与指令触发栏 */}
            <button
              type="button"
              onClick={() => setCmdOpen(true)}
              className="sw-focus ml-2 hidden h-9 w-full max-w-xs items-center gap-2 rounded-field border border-line bg-surface px-3 text-left text-xs text-ink-faint shadow-inset transition hover:border-line-strong hover:text-ink-soft md:flex lg:ml-6 lg:max-w-sm"
            >
              <SearchIcon className="size-3.5 shrink-0" />
              <span className="min-w-0 flex-1 truncate">搜片库、找新片或跳转页面…</span>
              <kbd className="rounded border border-line bg-fill px-1.5 py-0.5 font-mono text-3xs text-ink-faint">
                ⌘K
              </kbd>
            </button>

            <div className="ml-auto flex shrink-0 items-center gap-1.5 sm:gap-2">
              {summary && !summary.worker?.ok && (
                <button
                  type="button"
                  onClick={() => navigate("/automation")}
                  className="sw-focus inline-flex items-center gap-1.5 rounded-full border border-critical-line bg-critical-soft px-2 py-1 text-2xs font-medium text-critical-ink transition hover:opacity-85 sm:px-2.5"
                  title={summary.worker?.message || "后台 Worker 离线"}
                >
                  <StatusDot tone="danger" />
                  <span className="hidden sm:inline">Worker 离线</span>
                </button>
              )}
              {summary?.update_status?.update_available && (
                <button
                  type="button"
                  onClick={() => navigate("/settings?section=update")}
                  className="sw-focus inline-flex items-center gap-1.5 rounded-full border border-accent-line bg-accent-soft px-2 py-1 text-2xs font-medium text-accent-ink transition hover:opacity-85 sm:px-2.5"
                  title={`发现新版本 ${summary.update_status.latest_version || summary.update_status.latest_tag || ""}，点击前往系统更新`}
                >
                  <DownloadIcon className="size-3.5" />
                  <span className="hidden sm:inline">有新版本</span>
                </button>
              )}
              {summary?.quark_cookie_expired && (
                <button
                  type="button"
                  onClick={() => navigate("/settings?section=quark")}
                  className="sw-focus inline-flex items-center gap-1.5 rounded-full border border-caution-line bg-caution-soft px-2 py-1 text-2xs font-medium text-caution-ink transition hover:opacity-85 sm:px-2.5"
                  title="夸克账号凭据已过期，点击前往系统设置重新扫码登录"
                >
                  <AlertTriangleIcon className="size-3.5" />
                  <span className="hidden sm:inline">夸克凭据过期</span>
                </button>
              )}
              {summary && summary.active_tasks.length > 0 && (
                <button
                  type="button"
                  onClick={() => navigate("/automation")}
                  className="sw-focus hidden items-center gap-1.5 rounded-full border border-accent-line bg-accent-soft px-2.5 py-1 text-2xs font-medium text-accent-ink transition hover:opacity-85 xl:inline-flex"
                  title={summary.active_tasks.map((t) => `${t.label}：${t.phase || t.status}`).join("；")}
                >
                  <StatusDot tone="info" pulse />
                  {summary.active_tasks.length === 1
                    ? `${summary.active_tasks[0].label}中`
                    : `${summary.active_tasks.length} 项任务运行中`}
                </button>
              )}

              <IconButton
                label="快速搜索"
                onClick={() => setCmdOpen(true)}
                className="border border-line bg-surface/90 shadow-card md:hidden"
              >
                <SearchIcon className="size-4" />
              </IconButton>

              {/* 桌面端直接显示三段主题切换 */}
              <div className="hidden lg:block">
                <Segmented
                  value={mode}
                  options={themeOptions}
                  onChange={setMode}
                  label="界面主题"
                  size="sm"
                />
              </div>

              <IconButton
                label="实时日志"
                onClick={() => setLogsOpen(true)}
                className="border border-line bg-surface/90 shadow-card"
              >
                <ScrollTextIcon className="size-4" />
              </IconButton>

              {/* 移动端账号与外观液态玻璃浮层触发器 */}
              <div ref={accountMenuRef} className="relative lg:hidden">
                <button
                  type="button"
                  aria-label="账号与外观设置"
                  aria-expanded={accountMenuOpen}
                  aria-haspopup="menu"
                  onClick={() => setAccountMenuOpen((open) => !open)}
                  className="sw-focus grid size-9 place-items-center rounded-full border border-line bg-surface/95 text-xs font-semibold text-ink shadow-card transition active:scale-95"
                >
                  {userInitial}
                </button>

                {accountMenuOpen && (
                  <div
                    role="menu"
                    className="sw-liquid-popover absolute right-0 top-[calc(100%+0.5rem)] z-50 w-60 animate-pop rounded-panel p-3"
                  >
                    <div className="border-b border-line/70 pb-2.5">
                      <div className="truncate text-sm font-semibold text-ink">
                        {username || "管理员"}
                      </div>
                      <div className="mt-0.5 truncate text-3xs text-ink-faint">
                        {summary?.quark_adapter_mode === "mock" ? "沙盒 mock 模式" : "私人云端影库管理员"}
                      </div>
                    </div>

                    <div className="flex items-center justify-between gap-2 border-b border-line/70 py-2.5">
                      <span className="text-xs text-ink-soft">外观主题</span>
                      <Segmented
                        value={mode}
                        options={themeOptions}
                        onChange={setMode}
                        label="界面主题"
                        size="sm"
                      />
                    </div>

                    <div className="mt-1.5 space-y-1">
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setAccountMenuOpen(false);
                          setPasswordModalOpen(true);
                        }}
                        className="sw-focus flex min-h-10 w-full items-center gap-2.5 rounded-field px-2.5 text-sm text-ink transition active:bg-fill/80 hover:bg-fill/70"
                      >
                        <KeyIcon className="size-4 shrink-0 text-ink-faint" />
                        修改管理员密码
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => void logout()}
                        className="sw-focus flex min-h-10 w-full items-center gap-2.5 rounded-field px-2.5 text-sm text-critical-ink transition active:bg-critical-soft/80 hover:bg-critical-soft/70"
                      >
                        <LogoutIcon className="size-4 shrink-0" />
                        退出登录
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>
        </header>

        <main className="mx-auto w-full max-w-shell px-4 pb-[calc(6.75rem+env(safe-area-inset-bottom))] pt-5 sm:px-6 sm:pt-7 lg:px-8 lg:pb-16 lg:pt-8">
          <GlobalEmptyLibraryBanner summary={summary} />
          {children}
        </main>
      </div>

      {/* 移动端 iOS 液态玻璃底部悬浮导航栏 */}
      <MobileLiquidDock pathname={pathname} summary={summary} />

      {logsOpen && <LogsDrawer onClose={() => setLogsOpen(false)} />}
      {cmdOpen && (
        <CommandPalette
          onClose={() => setCmdOpen(false)}
          onOpenLogs={() => setLogsOpen(true)}
          onOpenPassword={() => setPasswordModalOpen(true)}
        />
      )}
      {passwordModalOpen && (
        <ChangePasswordModal
          username={username || "admin"}
          onClose={() => setPasswordModalOpen(false)}
        />
      )}
    </div>
  );
}

function MobileLiquidDock({
  pathname,
  summary,
}: {
  pathname: string;
  summary?: GlobalSummary;
}) {
  const activeIndex = navItems.findIndex((item) => item.matchPaths.includes(pathname));
  const [hidden, setHidden] = useState(false);

  /* 切换页面时立即恢复底部导航栏展示 */
  useEffect(() => {
    setHidden(false);
  }, [pathname]);

  /* 手指上滑浏览内容（页面下滚）时自动收起，手指下滑回看（页面上滚）时平滑重现 */
  useEffect(() => {
    let lastY = window.scrollY;
    let accDelta = 0;
    let rafId: number | null = null;

    const evaluate = () => {
      rafId = null;
      if (document.body.style.overflow === "hidden") return;

      const y = Math.max(0, window.scrollY);
      const maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);

      /* 处于页面顶部保护区（含 iOS 橡皮筋回弹）始终显示 */
      if (y <= 48) {
        accDelta = 0;
        lastY = y;
        setHidden(false);
        return;
      }

      /* 处于页面最底部橡皮筋回弹区，忽略回弹方向抖动 */
      if (maxScroll > 0 && y >= maxScroll - 24) {
        lastY = y;
        return;
      }

      const delta = y - lastY;
      lastY = y;
      if (delta === 0) return;

      if ((delta > 0 && accDelta < 0) || (delta < 0 && accDelta > 0)) {
        accDelta = 0;
      }
      accDelta += delta;

      if (accDelta >= 18 && y > 72) {
        setHidden(true);
        accDelta = 0;
      } else if (accDelta <= -10) {
        setHidden(false);
        accDelta = 0;
      }
    };

    const onScroll = () => {
      if (rafId !== null) return;
      rafId = window.requestAnimationFrame(evaluate);
    };

    window.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      window.removeEventListener("scroll", onScroll);
      if (rafId !== null) window.cancelAnimationFrame(rafId);
    };
  }, []);

  return (
    <>
      {/* 屏幕底缘极轻渐变垫底，随底栏隐藏同步淡出 */}
      <div
        aria-hidden="true"
        className={`sw-mobile-bottom-fade pointer-events-none fixed inset-x-0 bottom-0 z-30 h-[calc(4.75rem+env(safe-area-inset-bottom))] lg:hidden ${
          hidden ? "opacity-0" : "opacity-100"
        }`}
      />

      <nav
        aria-label="底部主导航"
        className={`sw-dock-shell pointer-events-none fixed inset-x-0 bottom-0 z-40 px-3.5 pb-[calc(env(safe-area-inset-bottom)+10px)] pt-2 lg:hidden ${
          hidden ? "is-hidden" : ""
        }`}
      >
        <div
          className={`sw-liquid-dock mx-auto max-w-[26.5rem] p-[5px] ${
            hidden ? "pointer-events-none" : "pointer-events-auto"
          }`}
        >
          {activeIndex >= 0 && (
            <span
              aria-hidden="true"
              className="sw-liquid-pill"
              style={{
                width: `calc((100% - 10px) / ${navItems.length})`,
                transform: `translate3d(${activeIndex * 100}%, 0, 0)`,
              }}
            />
          )}

          <div className="relative z-10 grid grid-cols-5">
            {navItems.map((item) => {
              const Icon = item.icon;
              const active = item.matchPaths.includes(pathname);
              const incidentBadge =
                item.to === "/incidents" && summary && summary.open_incidents_count > 0
                  ? summary.open_incidents_count
                  : 0;
              const watchlistBadge =
                item.to === "/media" && summary && summary.watchlist_waiting_count > 0
                  ? summary.watchlist_waiting_count
                  : 0;
              const activeTaskBadge =
                item.to === "/automation" && summary && summary.active_tasks.length > 0
                  ? summary.active_tasks.length
                  : 0;

              return (
                <button
                  key={item.to}
                  type="button"
                  aria-current={active ? "page" : undefined}
                  onClick={() => {
                    if (active && pathname === item.to) {
                      window.scrollTo({ top: 0, behavior: "smooth" });
                    } else {
                      navigate(item.to);
                    }
                  }}
                  className={`sw-focus relative flex min-h-[3.35rem] flex-col items-center justify-center rounded-full px-1 transition duration-200 active:scale-[0.92] ${
                    active ? "text-ink" : "text-ink-soft hover:text-ink"
                  }`}
                >
                  <span className="relative grid place-items-center">
                    <Icon
                      className={`size-[1.22rem] transition-transform duration-200 ${
                        active ? "scale-[1.06] text-accent" : "text-ink-soft"
                      }`}
                    />
                    {incidentBadge > 0 && (
                      <span className="sw-num absolute -right-3 -top-1.5 min-w-[1.05rem] rounded-full bg-critical px-1 text-center text-[0.625rem] font-semibold leading-[1.05rem] text-white shadow-xs">
                        {incidentBadge > 99 ? "99+" : incidentBadge}
                      </span>
                    )}
                    {activeTaskBadge > 0 && (
                      <span className="absolute -right-1.5 -top-1">
                        <StatusDot tone="info" pulse />
                      </span>
                    )}
                    {watchlistBadge > 0 && (
                      <span
                        className="absolute -right-1.5 -top-0.5 size-1.5 rounded-full bg-accent/85"
                        aria-hidden="true"
                      />
                    )}
                  </span>
                  <span
                    className={`mt-0.5 truncate text-[0.6875rem] leading-tight tracking-[-0.01em] ${
                      active ? "font-semibold text-ink" : "font-medium text-ink-soft"
                    }`}
                  >
                    {item.shortLabel}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      </nav>
    </>
  );
}

function Sidebar({
  pathname,
  username,
  summary,
  onOpenPassword,
  onLogout,
}: {
  pathname: string;
  username?: string;
  summary?: GlobalSummary;
  onOpenPassword: () => void;
  onLogout: () => void;
}) {
  return (
    <aside
      className="fixed inset-y-0 left-0 z-30 hidden w-[17rem] flex-col border-r border-line bg-surface lg:flex"
      aria-label="主导航"
    >
      <div className="flex h-topbar shrink-0 items-center gap-2.5 border-b border-line px-4">
        <span className="grid size-8 shrink-0 place-items-center rounded-field bg-solid text-solid-ink">
          <BrandMark variant="mono" className="size-6" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm font-semibold tracking-[-0.01em] text-ink">StreamWeave</div>
          <div className="truncate text-3xs uppercase tracking-eyebrow text-ink-faint">
            私人云端影库
          </div>
        </div>
      </div>

      <nav className="min-h-0 flex-1 space-y-1.5 overflow-y-auto px-3 py-4">
        {navItems.map((item) => {
          const Icon = item.icon;
          const active = item.matchPaths.includes(pathname);
          const incidentBadge =
            item.to === "/incidents" && summary && summary.open_incidents_count > 0
              ? summary.open_incidents_count
              : 0;
          const watchlistBadge =
            item.to === "/media" && summary && summary.watchlist_waiting_count > 0
              ? summary.watchlist_waiting_count
              : 0;
          const activeTaskBadge =
            item.to === "/automation" && summary && summary.active_tasks.length > 0
              ? summary.active_tasks.length
              : 0;

          return (
            <Link
              key={item.to}
              to={item.to}
              aria-current={active ? "page" : undefined}
              className={`sw-nav-item !min-h-11 py-2 ${active ? "is-active" : ""}`}
            >
              <Icon className={`size-4 shrink-0 ${active ? "text-accent" : "text-ink-faint"}`} />
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm leading-5">{item.label}</span>
                <span className="block truncate text-3xs leading-4 text-ink-faint">{item.hint}</span>
              </span>
              {incidentBadge > 0 && (
                <Badge tone="danger" className="sw-num px-1.5 py-0 text-3xs">
                  {incidentBadge > 99 ? "99+" : incidentBadge}
                </Badge>
              )}
              {activeTaskBadge > 0 && (
                <StatusDot tone="info" pulse />
              )}
              {watchlistBadge > 0 && (
                <Badge tone="default" className="sw-num px-1.5 py-0 text-3xs" title={`${watchlistBadge} 部追更查找中`}>
                  {watchlistBadge > 99 ? "99+" : watchlistBadge}
                </Badge>
              )}
            </Link>
          );
        })}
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
