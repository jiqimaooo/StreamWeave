import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { createPortal } from "react-dom";
import { api } from "../lib/api";
import { mediaTypeLabels, resolvePosterUrl } from "../lib/format";
import { useDebouncedValue } from "../lib/hooks";
import { navigate } from "../lib/router";
import { useTheme } from "../lib/theme";
import {
  BookmarkIcon,
  ChevronRightIcon,
  ClockIcon,
  CloseIcon,
  CrosshairIcon,
  FilmIcon,
  GaugeIcon,
  InboxIcon,
  KeyIcon,
  MoonIcon,
  RadarIcon,
  RefreshIcon,
  ScrollTextIcon,
  SearchIcon,
  ServerIcon,
  SlidersIcon,
  SparkleIcon,
  SunIcon,
} from "./icons";
import { useToast } from "./Toast";
import { Badge } from "./ui";

type QuickMedia = {
  id: string;
  title: string;
  year: number | null;
  media_type: string;
  poster_path?: string | null;
  poster_url?: string | null;
  resolution?: string | null;
  warning_file_count?: number;
};

export function CommandPalette({
  onClose,
  onOpenLogs,
  onOpenPassword,
}: {
  onClose: () => void;
  onOpenLogs: () => void;
  onOpenPassword: () => void;
}) {
  const toast = useToast();
  const { mode, setMode } = useTheme();
  const [input, setInput] = useState("");
  const keyword = useDebouncedValue(input.trim(), 220);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const mediaQuery = useQuery({
    queryKey: ["cmd-media-search", keyword],
    enabled: keyword.length >= 1,
    queryFn: () =>
      api<{ items: QuickMedia[]; total: number }>(
        `/api/v1/media/items?query=${encodeURIComponent(keyword)}&limit=6`,
      ),
  });

  const refreshEmby = useMutation({
    mutationFn: () => api<{ ok?: boolean; message?: string }>("/api/v1/system/emby/refresh", { method: "POST" }),
    onSuccess: (res) => {
      if (res.ok === false) toast.warning("Emby 刷新告警", res.message);
      else toast.success("已触发 Emby 媒体库刷新");
      onClose();
    },
    onError: (err: Error) => toast.error("刷新失败", err.message),
  });

  const go = (path: string) => {
    navigate(path);
    onClose();
  };

  const quickNav = [
    { label: "首页总览", hint: "海报墙与系统运行态势", to: "/", icon: GaugeIcon },
    { label: "影视中心 · 我的片库", hint: "浏览海报墙、查看来源与纠错", to: "/media", icon: FilmIcon },
    { label: "影视中心 · 搜片与换源", hint: "定向搜索新片、升级画质或替换单集", to: "/directed-search", icon: CrosshairIcon },
    { label: "影视中心 · 追更清单", hint: "按片名关注缺失影片，自动持续查找", to: "/watchlist", icon: ClockIcon },
    { label: "影视中心 · 豆瓣想看", hint: "豆瓣个人想看同步状态与 Emby 合集联动", to: "/douban-wish", icon: BookmarkIcon },
    { label: "影视中心 · 豆瓣合集", hint: "自由开关 Emby 合集中的豆瓣经典与题材高分榜单", to: "/douban-collections", icon: SparkleIcon },
    { label: "任务与源 · 计划任务", hint: "调度全库维护、榜单更新与缓存清理", to: "/automation", icon: RefreshIcon },
    { label: "任务与源 · 搜索来源", hint: "盘搜频道、自定义源与健康度管理", to: "/search-sources", icon: RadarIcon },
    { label: "消息与日志 · 待处理异常", hint: "批量跟进异常与通知推送", to: "/incidents", icon: InboxIcon },
    { label: "消息与日志 · 系统日志", hint: "按模块、任务和关键词回溯事件", to: "/logs", icon: ScrollTextIcon },
    { label: "系统设置", hint: "夸克扫码登录、Emby、通知与播放参数", to: "/settings", icon: SlidersIcon },
  ];

  const matchedNav = keyword
    ? quickNav.filter(
        (item) =>
          item.label.toLowerCase().includes(keyword.toLowerCase()) ||
          item.hint.toLowerCase().includes(keyword.toLowerCase()),
      )
    : quickNav;

  return createPortal(
    <div
      className="fixed inset-0 z-[70] flex animate-fade items-start justify-center bg-overlay/55 px-3.5 pb-[calc(1rem+env(safe-area-inset-bottom))] pt-[calc(env(safe-area-inset-top)+0.75rem)] backdrop-blur-[4px] sm:px-4 sm:pt-[10vh]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="全局快速搜索与指令"
        className="w-full max-w-xl animate-pop overflow-hidden rounded-panel border border-line bg-raised shadow-modal"
      >
        <div className="flex items-center gap-3 border-b border-line px-4 py-3">
          <SearchIcon className="size-4 shrink-0 text-accent" />
          <input
            ref={inputRef}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="输入片名搜片库 / 找新片，或搜索功能页面…"
            className="min-w-0 flex-1 bg-transparent text-sm text-ink outline-hidden placeholder:text-ink-faint"
          />
          {input && (
            <button
              type="button"
              onClick={() => setInput("")}
              className="rounded px-1.5 py-0.5 text-2xs text-ink-faint hover:bg-fill hover:text-ink"
            >
              清空
            </button>
          )}
          <button
            type="button"
            aria-label="关闭搜索面板"
            onClick={onClose}
            className="grid size-7 place-items-center rounded-field text-ink-faint hover:bg-fill hover:text-ink"
          >
            <CloseIcon className="size-4" />
          </button>
        </div>

        <div className="max-h-[min(62dvh,calc(100dvh-10rem))] overflow-y-auto p-2">
          {/* 输入关键词时的搜片快捷动作 */}
          {keyword && (
            <div className="mb-2">
              <div className="px-2.5 py-1.5 text-3xs font-semibold uppercase tracking-eyebrow text-ink-faint">
                即时找片与追更
              </div>
              <button
                type="button"
                onClick={() => go(`/directed-search?title=${encodeURIComponent(keyword)}`)}
                className="sw-focus flex w-full items-center gap-3 rounded-field px-2.5 py-2.5 text-left transition hover:bg-accent-soft/60"
              >
                <span className="grid size-8 shrink-0 place-items-center rounded-field bg-accent-soft text-accent-ink">
                  <CrosshairIcon className="size-4" />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium text-ink">
                    定向搜索「{keyword}」
                  </span>
                  <span className="block text-2xs text-ink-faint">
                    全频道查找 4K / 蓝光资源并一键入库或升级画质
                  </span>
                </span>
                <ChevronRightIcon className="size-4 shrink-0 text-ink-faint" />
              </button>
            </div>
          )}

          {/* 命中的片库条目 */}
          {keyword && (
            <div className="mb-2">
              <div className="flex items-center justify-between px-2.5 py-1.5 text-3xs font-semibold uppercase tracking-eyebrow text-ink-faint">
                <span>库内已有影片</span>
                {mediaQuery.data && mediaQuery.data.total > 0 && (
                  <span className="sw-num">共 {mediaQuery.data.total} 部</span>
                )}
              </div>
              {mediaQuery.isLoading ? (
                <p className="px-3 py-3 text-xs text-ink-faint">正在检索媒体库…</p>
              ) : mediaQuery.data?.items.length ? (
                <div className="space-y-0.5">
                  {mediaQuery.data.items.map((item) => {
                    const poster = resolvePosterUrl(item, "thumb");
                    return (
                      <button
                        key={item.id}
                        type="button"
                        onClick={() => go(`/media?item=${encodeURIComponent(item.id)}`)}
                        className="sw-focus flex w-full items-center gap-3 rounded-field px-2.5 py-2 text-left transition hover:bg-fill"
                      >
                        <div className="grid h-10 w-7 shrink-0 place-items-center overflow-hidden rounded bg-fill text-ink-faint">
                          {poster ? (
                            <img
                              src={poster}
                              alt=""
                              loading="lazy"
                              onError={(e) => {
                                e.currentTarget.style.display = "none";
                              }}
                              className="size-full object-cover"
                            />
                          ) : (
                            <FilmIcon className="size-3.5" />
                          )}
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-2">
                            <span className="truncate text-sm font-medium text-ink">{item.title}</span>
                            {item.resolution && <Badge tone="accent">{item.resolution}</Badge>}
                            {(item.warning_file_count || 0) > 0 && (
                              <Badge tone="danger" dot>异常</Badge>
                            )}
                          </div>
                          <div className="text-2xs text-ink-faint">
                            {mediaTypeLabels[item.media_type] || item.media_type} · {item.year || "年份未知"}
                          </div>
                        </div>
                        <ChevronRightIcon className="size-4 shrink-0 text-ink-faint" />
                      </button>
                    );
                  })}
                </div>
              ) : (
                <p className="px-3 py-2.5 text-xs text-ink-faint">
                  库中暂未找到「{keyword}」，可点击上方“定向搜索”查找资源。
                </p>
              )}
            </div>
          )}

          {/* 快捷运维动作（无输入时） */}
          {!keyword && (
            <div className="mb-2">
              <div className="px-2.5 py-1.5 text-3xs font-semibold uppercase tracking-eyebrow text-ink-faint">
                快捷操作
              </div>
              <div className="grid grid-cols-2 gap-1.5 px-1 sm:grid-cols-4">
                <button
                  type="button"
                  disabled={refreshEmby.isPending}
                  onClick={() => refreshEmby.mutate()}
                  className="sw-focus flex flex-col items-start gap-1.5 rounded-field border border-line bg-surface p-2.5 text-left transition hover:border-line-strong hover:bg-fill"
                >
                  <ServerIcon className="size-4 text-accent" />
                  <span className="text-xs font-medium text-ink">
                    {refreshEmby.isPending ? "刷新中…" : "刷新 Emby"}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    onClose();
                    onOpenLogs();
                  }}
                  className="sw-focus flex flex-col items-start gap-1.5 rounded-field border border-line bg-surface p-2.5 text-left transition hover:border-line-strong hover:bg-fill"
                >
                  <ScrollTextIcon className="size-4 text-accent" />
                  <span className="text-xs font-medium text-ink">实时日志</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setMode(mode === "dark" ? "light" : "dark");
                    onClose();
                  }}
                  className="sw-focus flex flex-col items-start gap-1.5 rounded-field border border-line bg-surface p-2.5 text-left transition hover:border-line-strong hover:bg-fill"
                >
                  {mode === "dark" ? (
                    <SunIcon className="size-4 text-caution" />
                  ) : (
                    <MoonIcon className="size-4 text-accent" />
                  )}
                  <span className="text-xs font-medium text-ink">
                    切换{mode === "dark" ? "浅色" : "深色"}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    onClose();
                    onOpenPassword();
                  }}
                  className="sw-focus flex flex-col items-start gap-1.5 rounded-field border border-line bg-surface p-2.5 text-left transition hover:border-line-strong hover:bg-fill"
                >
                  <KeyIcon className="size-4 text-ink-soft" />
                  <span className="text-xs font-medium text-ink">修改密码</span>
                </button>
              </div>
            </div>
          )}

          {/* 页面跳转 */}
          {matchedNav.length > 0 && (
            <div>
              <div className="px-2.5 py-1.5 text-3xs font-semibold uppercase tracking-eyebrow text-ink-faint">
                前往页面
              </div>
              <div className="space-y-0.5">
                {matchedNav.map((item) => {
                  const Icon = item.icon;
                  return (
                    <button
                      key={item.to}
                      type="button"
                      onClick={() => go(item.to)}
                      className="sw-focus flex w-full items-center gap-3 rounded-field px-2.5 py-2 text-left transition hover:bg-fill"
                    >
                      <Icon className="size-4 shrink-0 text-ink-faint" />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium text-ink">{item.label}</span>
                        <span className="block truncate text-2xs text-ink-faint">{item.hint}</span>
                      </span>
                      <ChevronRightIcon className="size-3.5 shrink-0 text-ink-faint" />
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>

        <div className="flex items-center justify-between border-t border-line bg-fill/50 px-4 py-2 text-2xs text-ink-faint">
          <span>支持随时按 ⌘K / Ctrl+K 呼出</span>
          <span>ESC 关闭</span>
        </div>
      </div>
    </div>,
    document.body,
  );
}
