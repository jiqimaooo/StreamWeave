import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { navigate } from "../lib/router";
import { reopenOnboardingWizard } from "./OnboardingWizard";
import type { GlobalSummary } from "./Layout";
import { Badge, Button, Card, ConfirmModal, EmptyState, StatusDot } from "./ui";
import {
  ChevronDownIcon,
  CloudIcon,
  DownloadIcon,
  FilmIcon,
  SparkleIcon,
} from "./icons";
import { useToast } from "./Toast";

const COLLAPSE_KEY = "streamweave_empty_lib_banner_collapsed_v1";

export type EmptyLibraryStage =
  | "none"
  | "importing"
  | "pending_seed"
  | "self_scrape_empty";

export function resolveEmptyLibraryStage(summary?: GlobalSummary): EmptyLibraryStage {
  if (!summary?.seed_bootstrap) return "none";
  const sb = summary.seed_bootstrap;
  if (sb.busy) return "importing";
  const count = summary.media_items_count ?? 0;
  if (count > 0) return "none";
  if (sb.cold_start_hold || sb.decision === "pending" || sb.decision === "deferred") {
    return "pending_seed";
  }
  if (sb.decision === "skipped_self_scrape") {
    return "self_scrape_empty";
  }
  return "none";
}

export function focusSeedBootstrapPanel() {
  reopenOnboardingWizard();
  if (window.location.pathname !== "/") {
    navigate("/");
  }
  window.setTimeout(() => {
    const el = document.getElementById("seed-bootstrap-section");
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
    } else {
      window.scrollTo({ top: 0, behavior: "smooth" });
    }
  }, 120);
}

function useSkipSelfScrapeMutation(onDone?: () => void) {
  const client = useQueryClient();
  const toast = useToast();
  return useMutation({
    mutationFn: () =>
      api("/api/v1/seed-bootstrap/decision", {
        method: "POST",
        body: JSON.stringify({ action: "skip_self_scrape" }),
      }),
    onSuccess: () => {
      toast.success(
        "已切换为自行刮削模式",
        "后台定时刮削任务将在几秒内自动恢复，完成 TMDB 与搜索来源配置后即可同步入库。",
      );
      client.invalidateQueries({ queryKey: ["global-summary"] });
      client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] });
      client.invalidateQueries({ queryKey: ["dashboard-onboarding"] });
      client.invalidateQueries({ queryKey: ["tasks"] });
      onDone?.();
    },
    onError: (err: Error) => {
      toast.error("切换模式失败", err.message || "请稍后重试");
    },
  });
}

/**
 * 全站顶部常驻空库 / 冷启动轻提示横幅：
 * - 区分待导入、导入中、已选自行刮削但尚未抓取 3 种状态；
 * - 明确告知在导入或抓取前 Web 管理后台与 Emby 媒体库均为空；
 * - 冷启动待命期间允许折叠为单行但不可永久隐藏，片库有影片或导入完成后自动消失。
 */
export function GlobalEmptyLibraryBanner({ summary }: { summary?: GlobalSummary }) {
  const stage = resolveEmptyLibraryStage(summary);
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      return window.sessionStorage.getItem(COLLAPSE_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [confirmSkip, setConfirmSkip] = useState(false);
  const skipMut = useSkipSelfScrapeMutation(() => setConfirmSkip(false));

  if (stage === "none") return null;

  const toggleCollapse = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      if (next) window.sessionStorage.setItem(COLLAPSE_KEY, "1");
      else window.sessionStorage.removeItem(COLLAPSE_KEY);
    } catch {
      /* ignore */
    }
  };

  const phaseText = summary?.seed_bootstrap?.phase || "正在准备下载与建库…";

  const copy =
    stage === "importing"
      ? {
          badge: "数据导入中",
          badgeTone: "info" as const,
          shortLine: `正在导入预置影视数据包（${phaseText}），完成前 Web 后台与 Emby 暂不显示完整影片`,
          title: "正在导入预置影视数据包…",
          desc: `当前进度：${phaseText}。导入全部完成前，Web 管理后台与 Emby 媒体库暂不会显示完整片库，完成后会自动生成 STRM 并刷新 Emby。`,
          primaryLabel: "查看导入进度",
        }
      : stage === "pending_seed"
        ? {
            badge: "全新空库 · 自动刮削已暂缓",
            badgeTone: "warning" as const,
            shortLine: "尚未导入数据包或开启自行刮削，Web 后台与 Emby 目前均为空（属正常初始状态）",
            title: "为什么当前后台和 Emby 里面什么都没有？",
            desc: "这是全新安装的空库：为避免刚装好就耗费大量时间与流量全网刮削，系统已自动暂缓后台定时抓片。在导入预置数据包或选择自行刮削并抓取前，Web 管理后台与 Emby 媒体库均不会显示影片数据；导入完成后将自动生成 STRM 并刷新 Emby。",
            primaryLabel: "前往导入数据包",
          }
        : {
            badge: "自行刮削模式 · 等待首次同步",
            badgeTone: "info" as const,
            shortLine: "已开启自行刮削模式，完成配置并抓取前 Web 后台与 Emby 仍为空",
            title: "已开启自行刮削模式 · 尚未抓取到首批影片",
            desc: "请前往「系统设置」配置 TMDB 与 Emby，并在「搜索来源」启用频道后触发一次热门榜单同步；完成首次抓取前，Web 管理后台与 Emby 媒体库仍会保持为空。你也可以随时改用预置数据包快速建库。",
            primaryLabel: "去用预置数据包导入",
          };

  const containerToneClass =
    stage === "pending_seed"
      ? "border-caution-line bg-caution-soft/55"
      : "border-accent-line bg-accent-soft/45";

  return (
    <>
      <div
        role="status"
        aria-live="polite"
        className={`mb-5 rounded-card border transition-all ${containerToneClass}`}
      >
        {collapsed ? (
          <div className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5">
            <div className="flex min-w-0 items-center gap-2 text-xs text-ink">
              <StatusDot tone={stage === "pending_seed" ? "warning" : "info"} pulse={stage === "importing"} />
              <Badge tone={copy.badgeTone}>{copy.badge}</Badge>
              <span className="truncate text-ink-soft">{copy.shortLine}</span>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <Button size="sm" onClick={focusSeedBootstrapPanel}>
                <DownloadIcon className="size-3.5" />
                {copy.primaryLabel}
              </Button>
              <Button variant="ghost" size="sm" onClick={toggleCollapse}>
                展开说明
                <ChevronDownIcon className="size-3.5" />
              </Button>
            </div>
          </div>
        ) : (
          <div className="p-4 sm:px-5">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0 flex-1 space-y-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={copy.badgeTone} dot>
                    {copy.badge}
                  </Badge>
                  <h2 className="text-sm font-semibold text-ink">{copy.title}</h2>
                </div>
                <p className="text-xs leading-5 text-ink-soft">{copy.desc}</p>
              </div>
              <div className="flex shrink-0 flex-wrap items-center gap-2">
                <Button size="sm" onClick={focusSeedBootstrapPanel}>
                  <DownloadIcon className="size-3.5" />
                  {copy.primaryLabel}
                </Button>
                {stage === "pending_seed" && (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => setConfirmSkip(true)}
                  >
                    不下载，改为自行刮削
                  </Button>
                )}
                {stage === "self_scrape_empty" && (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => navigate("/settings")}
                  >
                    前往系统设置
                  </Button>
                )}
                <Button variant="ghost" size="sm" onClick={toggleCollapse}>
                  收起为单行
                </Button>
              </div>
            </div>
          </div>
        )}
      </div>

      {confirmSkip && (
        <ConfirmModal
          title="确认跳过预置数据包，改为自行刮削？"
          confirmLabel="确认改为自行刮削"
          pending={skipMut.isPending}
          error={(skipMut.error as Error | null)?.message}
          onClose={() => setConfirmSkip(false)}
          onConfirm={() => skipMut.mutate()}
        >
          确认后系统将解除冷启动暂缓保护，后台定时榜单同步、元数据校验与资源补库任务会自动恢复调度。首次自行全网刮削耗时较长且会消耗一定网络流量，后续你仍可随时在「系统设置 → 目录快照」导入预置数据包。
        </ConfirmModal>
      )}
    </>
  );
}

/**
 * 页面级空态专属引导卡（用于首页最近入库、影视中心片库空态与任务页冷启动说明）。
 */
export function EmptyLibraryNotice({
  summary,
  context,
}: {
  summary?: GlobalSummary;
  context: "dashboard" | "media" | "automation";
}) {
  const stage = resolveEmptyLibraryStage(summary);
  const [confirmSkip, setConfirmSkip] = useState(false);
  const skipMut = useSkipSelfScrapeMutation(() => setConfirmSkip(false));

  if (stage === "none") return null;

  if (context === "automation") {
    if (stage !== "pending_seed" && stage !== "importing") return null;
    return (
      <>
        <div className="mb-4 rounded-card border border-caution-line bg-caution-soft/50 p-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={stage === "importing" ? "info" : "warning"} dot>
                  {stage === "importing" ? "预置包导入中" : "冷启动保护生效中"}
                </Badge>
                <span className="text-xs font-semibold text-ink">
                  {stage === "importing"
                    ? "预置数据包导入期间，重型自动刮削任务已暂时挂起"
                    : "4 项重型定时刮削任务当前自动暂缓待命"}
                </span>
              </div>
              <p className="text-xs leading-5 text-ink-soft">
                热门影视同步、元数据与剧集校验、搜索索引预抓取、资源自动补库将在完成预置数据包导入或选择「改为自行刮削」后 5 秒内自动恢复日常调度，避免新机未导入数据时白白全网抓取。
              </p>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              <Button size="sm" onClick={focusSeedBootstrapPanel}>
                <CloudIcon className="size-3.5" />
                {stage === "importing" ? "查看导入进度" : "前往导入数据包"}
              </Button>
              {stage === "pending_seed" && (
                <Button variant="secondary" size="sm" onClick={() => setConfirmSkip(true)}>
                  不下载，改为自行刮削
                </Button>
              )}
            </div>
          </div>
        </div>
        {confirmSkip && (
          <ConfirmModal
            title="确认跳过预置数据包，改为自行刮削？"
            confirmLabel="确认解除暂缓并自行刮削"
            pending={skipMut.isPending}
            error={(skipMut.error as Error | null)?.message}
            onClose={() => setConfirmSkip(false)}
            onConfirm={() => skipMut.mutate()}
          >
            确认后将立即解除冷启动保护并恢复全部定时任务调度；完成 TMDB 与搜索来源配置后即可自动抓取入库。
          </ConfirmModal>
        )}
      </>
    );
  }

  const title =
    stage === "importing"
      ? "正在导入预置影视数据包…"
      : stage === "pending_seed"
        ? "当前尚未导入数据包，片库暂无数据"
        : "已开启自行刮削，等待首批影片入库";

  const desc =
    stage === "importing"
      ? `当前进度：${summary?.seed_bootstrap?.phase || "正在下载与解压建库"}。全部完成后，这里和 Emby 媒体库将自动展示完整海报墙与片源。`
      : stage === "pending_seed"
        ? "新装系统默认不会在未导入预置数据包或未选择自行刮削前自动抓取影视，因此当前 Web 后台与 Emby 媒体库均为空。建议先导入预置数据包秒速建库，或切换为自行刮削。"
        : "你已选择不下载预置包、改为自行刮削。请先在「系统设置」配置 TMDB 与 Emby、在「搜索来源」启用频道并触发一次热门榜单同步，或随时通过定向搜索添加影片。";

  const content = (
    <>
      <EmptyState
        icon={
          stage === "importing" ? (
            <SparkleIcon className="size-5 text-accent-ink" />
          ) : (
            <FilmIcon className="size-5" />
          )
        }
        title={title}
        desc={desc}
        action={
          <div className="flex flex-wrap items-center justify-center gap-2">
            <Button onClick={focusSeedBootstrapPanel}>
              <DownloadIcon className="size-4" />
              {stage === "importing"
                ? "查看导入进度"
                : stage === "pending_seed"
                  ? "前往导入数据包"
                  : "改用预置数据包导入"}
            </Button>
            {stage === "pending_seed" ? (
              <Button variant="secondary" onClick={() => setConfirmSkip(true)}>
                不下载，改为自行刮削
              </Button>
            ) : (
              <Button variant="secondary" onClick={() => navigate("/directed-search")}>
                去定向搜索影片
              </Button>
            )}
          </div>
        }
      />
      {confirmSkip && (
        <ConfirmModal
          title="确认跳过预置数据包，改为自行刮削？"
          confirmLabel="确认改为自行刮削"
          pending={skipMut.isPending}
          error={(skipMut.error as Error | null)?.message}
          onClose={() => setConfirmSkip(false)}
          onConfirm={() => skipMut.mutate()}
        >
          确认后将解除冷启动暂缓保护，后台定时刮削任务会自动恢复调度。你仍可随时在「系统设置 → 目录快照」导入预置数据包。
        </ConfirmModal>
      )}
    </>
  );

  if (context === "dashboard") {
    return <Card>{content}</Card>;
  }
  return content;
}
