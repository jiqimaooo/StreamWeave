import type React from "react";
import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatBytes, formatDateTime, formatDuration } from "../lib/format";
import { navigate, usePathname } from "../lib/router";
import {
  Alert,
  Badge,
  Button,
  ConfirmModal,
  Field,
  fieldClassLg,
  IconChip,
  MetricPill,
  Modal,
  PageHeader,
  Progress,
  SectionHeader,
  StatusDot,
  Switch,
  Tabs,
  type Tone,
} from "../components/ui";
import {
  AlertTriangleIcon,
  BoltIcon,
  BookmarkIcon,
  CalendarIcon,
  ChevronDownIcon,
  ClockIcon,
  FlameIcon,
  HardDriveIcon,
  PencilIcon,
  PlayIcon,
  RadarIcon,
  RefreshIcon,
  ScrollTextIcon,
  StopIcon,
  TrashIcon,
  WrenchIcon,
} from "../components/icons";
import { useToast } from "../components/Toast";
import { EmptyLibraryNotice } from "../components/EmptyLibraryBanner";
import type { GlobalSummary } from "../components/Layout";
import { QuarkStorageCard } from "../components/QuarkStorageCard";
import SearchSourcesPage from "./SearchSourcesPage";

type AutomationTab = "tasks" | "sources";
type ScheduleType = "daily" | "weekly" | "monthly" | "cron";

type QualityUpgradeLibraryMeta = {
  key: string;
  label: string;
  group: string;
  desc: string;
};

type QualityUpgradeConfig = {
  libraries: Record<string, boolean>;
  max_items_per_run: number;
  cooldown_days: number;
  use_remote_search: boolean;
};

type QualityUpgradeResult = {
  enabled_libraries: string[];
  scanned: number;
  upgraded_items: number;
  upgraded_files: number;
  mismatch_fixed: number;
  unchanged: number;
  skipped_playing: number;
  errors: number;
  stopped_early?: boolean;
  by_library?: Record<string, { scanned: number; upgraded: number; files: number }>;
  recent_upgrades?: Array<{
    library: string;
    library_label: string;
    title: string;
    year?: number | null;
    reason: string;
    from_spec: string;
    to_spec: string;
    upgraded_files: number;
  }>;
  finished_at?: string;
};

function makeQualityLibrary(
  libId: string,
  label: string,
  group: string,
  desc: string,
): QualityUpgradeLibraryMeta {
  return { key: libId, label, group, desc };
}

const FALLBACK_QUALITY_LIBRARIES: QualityUpgradeLibraryMeta[] = [
  makeQualityLibrary("douban_top250", "豆瓣电影 Top 250", "精选榜单", "豆瓣 Top 250 经典电影，优先冲 4K 原盘 / REMUX"),
  makeQualityLibrary("hot_movie", "豆瓣热门电影", "精选榜单", "每日同步的热门电影榜单（兼容 TMDB 热门电影）"),
  makeQualityLibrary("hot_tv", "豆瓣热门剧集", "精选榜单", "每日同步的热门电视剧榜单，按单集逐集升高清"),
  makeQualityLibrary("hot_variety", "豆瓣热门综艺", "精选榜单", "每日同步的热门综艺榜单，按期逐集升高清"),
  makeQualityLibrary("movie", "电影", "主媒体库", "全库已上架电影（STRM/电影）"),
  makeQualityLibrary("tv", "剧集", "主媒体库", "全库已上架电视剧（STRM/电视剧）"),
  makeQualityLibrary("variety", "综艺", "主媒体库", "全库已上架综艺节目（STRM/综艺）"),
  makeQualityLibrary("anime", "动漫", "主媒体库", "全库已上架番剧与动画电影（STRM/动漫）"),
  makeQualityLibrary("documentary", "纪录片", "主媒体库", "全库已上架纪录片（STRM/纪录片）"),
];

type Task = {
  key: string;
  label: string;
  status: string;
  stop_requested: boolean;
  phase?: string;
  completed: number;
  total: number;
  success_count: number;
  failure_count: number;
  rate_per_hour?: number;
  eta_seconds?: number;
  last_error?: string;
  last_started_at?: string;
  last_finished_at?: string;
  next_run_at?: string;
  description: string;
  enabled: boolean;
  schedule_type: ScheduleType;
  schedule_start_at?: string | null;
  cron_expression?: string | null;
  timezone: string;
  stages?: Array<{
    key: string;
    label: string;
    status: string;
    message?: string;
    summary?: { removed?: number; protected?: number; pending?: number };
  }>;
  catalog_update?: { auto_catalog: boolean } | null;
  resource_check?: {
    config: { batch_size: number; concurrency: number; auto_repair: boolean; check_saved_copies: boolean };
    result?: {
      checked_shares: number;
      cycle_checked_shares: number;
      share_total: number;
      checked_copies: number;
      invalid_sources: number;
      invalid_copies: number;
      repair_queued: number;
      unknown: number;
      share_cycle_complete: boolean;
    } | null;
  } | null;
  cache_cleanup?: {
    config: {
      mode: "time" | "after_playback" | "capacity";
      retention_hours: 24 | 72 | 168 | 720;
      playback_grace_hours: number;
      min_free_gb?: number;
      target_free_gb?: number;
      max_cache_gb?: number;
      target_cache_gb?: number;
      protect_recent_hours?: number;
    };
    result?: {
      dry_run: boolean;
      scanned: number;
      candidates: number;
      deleted: number;
      skipped: number;
      failed: number;
      skip_reasons: Record<string, number>;
      failure_reasons?: Record<string, number>;
      estimated_release_bytes: number;
      actual_release_bytes: number;
      cache_root: string;
      generated_at: string;
      storage_total_bytes?: number | null;
      storage_used_bytes?: number | null;
      storage_free_bytes?: number | null;
      cache_used_bytes?: number;
      target_release_bytes?: number;
      triggered_reasons?: string[];
      preview_token?: string;
      preview_expires_at?: string;
    } | null;
  } | null;
  quality_upgrade?: {
    config: QualityUpgradeConfig;
    libraries_meta?: QualityUpgradeLibraryMeta[];
    result?: QualityUpgradeResult | null;
  } | null;
  douban_wish?: {
    result?: {
      channel?: string;
      is_complete_snapshot?: boolean;
      fetched?: number;
      active_total?: number;
      in_library?: number;
      in_emby_collection?: number;
      watching?: number;
      unmatched?: number;
      subscribed_new?: number;
      removed?: number;
      emby_added?: number;
      emby_removed?: number;
      collection_name?: string;
      emby_user_name?: string | null;
      finished_at?: string;
    } | null;
  } | null;
};

type ResourceMatchFinding = {
  id: string;
  media_item_id?: string;
  source_url?: string;
  title: string;
  year?: number | null;
  media_type: string;
  indexed_title: string;
  reason: string;
};

type ResourceMatchAudit = {
  key: string;
  label: string;
  description: string;
  status: string;
  stop_requested: boolean;
  phase?: string;
  completed: number;
  total: number;
  success_count: number;
  failure_count: number;
  last_error?: string;
  last_started_at?: string;
  last_finished_at?: string;
  report?: {
    checked: number;
    suspects: number;
    unknown: number;
    truncated: boolean;
    findings: ResourceMatchFinding[];
  } | null;
  findings: ResourceMatchFinding[];
  repair?: {
    requested: number;
    repaired: number;
    skipped: number;
    errors: string[];
    queued_target_ids: string[];
  } | null;
};

const taskVisuals: Record<string, { icon: React.ComponentType<{ className?: string }>; tone: Tone }> = {
  tmdb_sync: { icon: FlameIcon, tone: "info" },
  resource_availability: { icon: WrenchIcon, tone: "info" },
  douban_wish_sync: { icon: BookmarkIcon, tone: "success" },
  quality_upgrade: { icon: BoltIcon, tone: "success" },
  quark_cache_cleanup: { icon: HardDriveIcon, tone: "warning" },
};

function taskVisual(key: string) {
  return taskVisuals[key] || { icon: BoltIcon, tone: "default" as Tone };
}

export default function AutomationHubPage() {
  const pathname = usePathname().replace(/\/+$/, "") || "/automation";
  const tab: AutomationTab = pathname === "/search-sources" ? "sources" : "tasks";

  const handleTab = (next: AutomationTab) => {
    navigate(next === "sources" ? "/search-sources" : "/automation");
  };

  return (
    <div>
      <PageHeader
        title="任务与源"
        desc="统一管理后台定时任务、数据校准维护以及公开搜索频道健康度。"
      />
      <Tabs
        value={tab}
        label="自动化视图"
        onChange={handleTab}
        options={[
          { value: "tasks", label: "计划任务与维护", icon: <BoltIcon className="size-4" /> },
          { value: "sources", label: "搜索来源", icon: <RadarIcon className="size-4" /> },
        ]}
      />
      {tab === "tasks" ? <TasksAndMaintenancePanel /> : <SearchSourcesPage embedded />}
    </div>
  );
}

function TasksAndMaintenancePanel() {
  const client = useQueryClient();
  const toast = useToast();
  const globalSummary = useQuery<GlobalSummary>({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    staleTime: 4000,
  });
  const [confirmRegenerate, setConfirmRegenerate] = useState(false);
  const [regenerateUnderstood, setRegenerateUnderstood] = useState(false);
  const [confirmRecommendedSchedule, setConfirmRecommendedSchedule] = useState(false);
  const [collapsedHintsFp, setCollapsedHintsFp] = useState<string>(() => {
    try {
      return localStorage.getItem("sw_schedule_hints_collapsed_fp") || "";
    } catch {
      return "";
    }
  });

  const tasks = useQuery({
    queryKey: ["tasks"],
    queryFn: () => api<Task[]>("/api/v1/tasks"),
    refetchInterval: (query) => {
      const rows = query.state.data;
      const active = rows?.some((row) => row.status === "queued" || row.status === "running");
      return active ? 2500 : 30_000;
    },
  });

  const audit = useQuery({
    queryKey: ["resource-match-audit"],
    queryFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit"),
    refetchInterval: (query) => {
      const current = query.state.data;
      const active = current && (current.status === "queued" || current.status === "running");
      return active ? 2500 : 30_000;
    },
  });

  const regenerate = useMutation({
    mutationFn: () =>
      api<{ strm_files: number; nfo_files: number; errors: string[] }>("/api/v1/catalog/regenerate", {
        method: "POST",
        timeoutMs: 180_000,
      }),
    onSuccess: (res) => {
      setConfirmRegenerate(false);
      client.invalidateQueries({ queryKey: ["dashboard"] });
      if (res.errors?.length) {
        toast.warning(
          "媒体库目录已重建（部分告警）",
          `生成 ${res.strm_files} 个 STRM、${res.nfo_files} 个 NFO，有 ${res.errors.length} 条告警。`,
        );
      } else {
        toast.success(
          "媒体库目录重建完成",
          `共生成 ${res.strm_files} 个 STRM、${res.nfo_files} 个 NFO 并已通知 Emby 刷新。`,
        );
      }
    },
    onError: (err: Error) => toast.error("重建目录失败", err.message),
  });

  const scheduleHints = (() => {
    const rows = tasks.data || [];
    const byKey = Object.fromEntries(rows.map((r) => [r.key, r])) as Record<string, Task | undefined>;
    const maint = byKey.resource_availability;
    const sync = byKey.tmdb_sync;
    const cache = byKey.quark_cache_cleanup;
    const issues: Array<{ key: string; text: string }> = [];
    if (maint?.enabled && sync?.enabled && maint.next_run_at && sync.next_run_at) {
      const diffHours = Math.abs(
        new Date(maint.next_run_at).getTime() - new Date(sync.next_run_at).getTime(),
      ) / 3_600_000;
      if (diffHours < 12) {
        issues.push({
          key: "clash_window",
          text: "「全库维护」与「影视更新与补库」下次执行间隔不足 12 小时，容易叠加触发夸克 403 风控限流，建议错开到不同日期的凌晨执行。",
        });
      }
    }
    if (sync?.enabled && (sync.schedule_type === "weekly" || sync.schedule_type === "monthly")) {
      issues.push({
        key: "slow_sync",
        text: "「影视更新与补库」当前为按周/月运行，热门榜单与追更刷新较慢，建议改为每日凌晨 02:30 轻量同步。",
      });
    }
    if (cache && !cache.enabled) {
      issues.push({
        key: "cache_disabled",
        text: "「夸克缓存清理」当前处于关闭状态；长期不清理可能占满夸克个人网盘空间，建议按需确认后在卡片中开启定时清理。",
      });
    }
    return issues;
  })();

  const hintsFingerprint = scheduleHints.map((item) => item.key).join(",");
  const hintsCollapsed = Boolean(hintsFingerprint && collapsedHintsFp === hintsFingerprint);
  const canApplyStaggeredPreset = scheduleHints.some(
    (item) => item.key === "clash_window" || item.key === "slow_sync",
  );

  const collapseScheduleHints = () => {
    setCollapsedHintsFp(hintsFingerprint);
    try {
      localStorage.setItem("sw_schedule_hints_collapsed_fp", hintsFingerprint);
    } catch {
      /* ignore */
    }
  };

  const expandScheduleHints = () => {
    setCollapsedHintsFp("");
    try {
      localStorage.removeItem("sw_schedule_hints_collapsed_fp");
    } catch {
      /* ignore */
    }
  };

  const applyRecommendedSchedules = useMutation({
    mutationFn: async () => {
      // 构造东八区未来最近的错峰起始时间：影视更新每日 02:30，全库维护每周日 03:30
      const now = new Date();
      const pad = (n: number) => String(n).padStart(2, "0");
      const shanghaiDate = new Date(now.getTime() + 8 * 3600_000);
      const y = shanghaiDate.getUTCFullYear();
      const m = shanghaiDate.getUTCMonth();
      const d = shanghaiDate.getUTCDate();
      const tomorrow = new Date(Date.UTC(y, m, d + 1));
      const dailyStart = `${tomorrow.getUTCFullYear()}-${pad(tomorrow.getUTCMonth() + 1)}-${pad(
        tomorrow.getUTCDate(),
      )}T02:30:00+08:00`;
      const dayOfWeek = shanghaiDate.getUTCDay();
      const daysToSunday = dayOfWeek === 0 ? 7 : 7 - dayOfWeek;
      const nextSunday = new Date(Date.UTC(y, m, d + daysToSunday));
      const weeklyStart = `${nextSunday.getUTCFullYear()}-${pad(nextSunday.getUTCMonth() + 1)}-${pad(
        nextSunday.getUTCDate(),
      )}T03:30:00+08:00`;

      await api("/api/v1/tasks/tmdb_sync/schedule", {
        method: "PATCH",
        body: JSON.stringify({
          enabled: true,
          schedule_type: "daily",
          schedule_start_at: dailyStart,
        }),
      });
      await api("/api/v1/tasks/resource_availability/schedule", {
        method: "PATCH",
        body: JSON.stringify({
          enabled: true,
          schedule_type: "weekly",
          schedule_start_at: weeklyStart,
        }),
      });
    },
    onSuccess: () => {
      setConfirmRecommendedSchedule(false);
      client.invalidateQueries({ queryKey: ["tasks"] });
      toast.success(
        "已应用错峰推荐排期",
        "影视更新：每日 02:30；全库维护：每周日 03:30（夸克缓存清理需手动确认开启）。",
      );
    },
    onError: (err: Error) => toast.error("应用推荐排期失败", err.message),
  });

  return (
    <div>
      <section aria-labelledby="scheduled-tasks-title">
        <SectionHeader
          id="scheduled-tasks-title"
          title="计划任务"
          desc="日常定时开关与执行进度，高级参数与调度时间点「配置」修改"
          action={
            scheduleHints.length > 0 && hintsCollapsed ? (
              <button
                type="button"
                onClick={expandScheduleHints}
                title={`当前有 ${scheduleHints.length} 项排期优化建议，点击展开查看`}
                className="sw-focus inline-flex items-center gap-1.5 rounded-full border border-caution-line bg-caution-soft/75 px-2.5 py-1 text-2xs font-medium text-caution-ink transition hover:bg-caution-soft"
              >
                <StatusDot tone="warning" />
                排期建议 · {scheduleHints.length}
              </button>
            ) : undefined
          }
        />
        <EmptyLibraryNotice summary={globalSummary.data} context="automation" />
        {scheduleHints.length > 0 && !hintsCollapsed && (
          <div className="mb-4 rounded-card border border-caution-line bg-caution-soft/50 p-4">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0 flex-1 space-y-1">
                <p className="text-xs font-semibold text-caution-ink">
                  定时排期体检建议（发现 {scheduleHints.length} 项可优化）
                </p>
                <ul className="list-disc space-y-1 pl-4 text-xs leading-5 text-ink-soft">
                  {scheduleHints.map((hint) => (
                    <li key={hint.key}>{hint.text}</li>
                  ))}
                </ul>
              </div>
              <div className="flex shrink-0 flex-wrap items-center gap-2">
                {canApplyStaggeredPreset && (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => setConfirmRecommendedSchedule(true)}
                  >
                    一键应用错峰排期
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={collapseScheduleHints}
                >
                  收起
                </Button>
              </div>
            </div>
          </div>
        )}
        {tasks.error ? (
          <Alert tone="danger">{(tasks.error as Error).message}</Alert>
        ) : (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {(tasks.data || []).map((task) => (
              <TaskCard key={task.key} task={task} />
            ))}
          </div>
        )}
      </section>

      <ResourceMatchAuditSection
        audit={audit.data}
        error={audit.error as Error | null}
        onOpenRegenerate={() => {
          setRegenerateUnderstood(false);
          setConfirmRegenerate(true);
        }}
      />

      {confirmRegenerate && (
        <Modal
          title="谨慎操作：全量重建媒体库目录"
          onClose={() => {
            if (!regenerate.isPending) setConfirmRegenerate(false);
          }}
          footer={
            <>
              <Button
                variant="secondary"
                disabled={regenerate.isPending}
                onClick={() => setConfirmRegenerate(false)}
              >
                取消
              </Button>
              <Button
                variant="danger"
                loading={regenerate.isPending}
                disabled={regenerate.isPending || !regenerateUnderstood}
                onClick={() => regenerate.mutate()}
              >
                开始全量重建
              </Button>
            </>
          }
        >
          <div className="space-y-3.5 text-sm">
            <Alert tone="warning" title="非必要请勿轻易点击">
              该操作会按数据库从头校验并重写整个媒体库的 STRM、NFO 与海报目录，并可能联网补全缺失资料。若片库资源较多（例如上万部影片），极可能耗时数小时甚至数天，期间大概率会导致页面等待超时，并持续占用服务器磁盘与网络资源。
            </Alert>
            <div className="rounded-field border border-line bg-fill/40 p-3 text-xs leading-5 text-ink-soft">
              <p className="font-semibold text-ink">仅建议在以下情况执行：</p>
              <ul className="mt-1.5 list-disc space-y-1 pl-4">
                <li>迁移服务器、更换了播放 Token 或 API 访问地址，需要整库重写所有 `.strm` 入口；</li>
                <li>服务器本地 `STRM/` 目录文件被意外误删或损坏，需要按数据库整库恢复。</li>
              </ul>
              <p className="mt-2 text-2xs text-ink-faint">
                日常影视更新与目录校准由上方「计划任务」自动完成，无需手动全量重建；本操作不会删除夸克网盘中的任何原始视频文件。
              </p>
            </div>
            {regenerate.error && (
              <Alert tone="danger">{(regenerate.error as Error).message}</Alert>
            )}
            <label className="flex cursor-pointer items-start gap-2.5 text-xs leading-5 text-ink">
              <input
                type="checkbox"
                className="mt-0.5 accent-accent"
                checked={regenerateUnderstood}
                onChange={(e) => setRegenerateUnderstood(e.target.checked)}
              />
              我已明确了解该操作的用途与耗时风险，确认需要执行全量重建。
            </label>
          </div>
        </Modal>
      )}

      {confirmRecommendedSchedule && (
        <ConfirmModal
          title="应用推荐错峰排期？"
          desc="避开夸克高峰限流，保证热门榜单每日准时刷新"
          confirmLabel="确认应用"
          pending={applyRecommendedSchedules.isPending}
          error={(applyRecommendedSchedules.error as Error | null)?.message}
          onClose={() => setConfirmRecommendedSchedule(false)}
          onConfirm={() => applyRecommendedSchedules.mutate()}
        >
          <ul className="list-disc space-y-1 pl-4 text-xs leading-5">
            <li>
              <strong>影视更新与补库</strong>：调整为<strong>每日 02:30</strong>（及时刷新热门榜单与追更）
            </li>
            <li>
              <strong>全库维护</strong>：调整为<strong>每周日 03:30</strong>（凌晨低峰巡检并避开高峰撞车）
            </li>
            <li>
              <strong>夸克缓存清理</strong>：保持当前开关状态不变，如需自动释放网盘空间请在其卡片内确认后开启
            </li>
          </ul>
        </ConfirmModal>
      )}
    </div>
  );
}

type GroupedAuditFinding = {
  groupKey: string;
  media_item_id?: string;
  title: string;
  year?: number | null;
  indexed_title: string;
  reason: string;
  highConfidence: boolean;
  findingIds: string[];
};

function isHighConfidenceMismatch(reason: string): boolean {
  return reason !== "来源索引标题与媒体标题及 TMDB 原名均不一致";
}

function ResourceMatchAuditSection({
  audit,
  error,
  onOpenRegenerate,
}: {
  audit?: ResourceMatchAudit;
  error: Error | null;
  onOpenRegenerate: () => void;
}) {
  const client = useQueryClient();
  const toast = useToast();
  const [expanded, setExpanded] = useState(false);
  const [showReport, setShowReport] = useState(false);
  const [reasonFilter, setReasonFilter] = useState<"all" | "high" | "title">("all");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [confirmOpen, setConfirmOpen] = useState(false);

  const active = audit?.status === "queued" || audit?.status === "running";
  const findings = audit?.findings || [];
  const findingsKey = findings.map((f) => f.id).join(",");
  const report = audit?.report;
  const canRepair = !active && findings.length > 0 && !audit?.repair;

  useEffect(() => {
    // 默认不勾选，避免误伤正常影片；重新扫描产生新结果时重置勾选状态
    setSelectedIds([]);
  }, [findingsKey]);

  useEffect(() => {
    if (active || canRepair) {
      setExpanded(true);
    }
  }, [active, canRepair]);

  const groupedFindings = useMemo<GroupedAuditFinding[]>(() => {
    const map = new Map<string, GroupedAuditFinding>();
    for (const f of findings) {
      const key = `${f.media_item_id || f.title}::${f.source_url || f.indexed_title || f.reason}`;
      const existing = map.get(key);
      if (existing) {
        existing.findingIds.push(f.id);
      } else {
        map.set(key, {
          groupKey: key,
          media_item_id: f.media_item_id,
          title: f.title,
          year: f.year,
          indexed_title: f.indexed_title,
          reason: f.reason,
          highConfidence: isHighConfidenceMismatch(f.reason),
          findingIds: [f.id],
        });
      }
    }
    return [...map.values()].sort((a, b) => Number(b.highConfidence) - Number(a.highConfidence));
  }, [findings]);

  const highCount = useMemo(
    () => groupedFindings.filter((g) => g.highConfidence).length,
    [groupedFindings],
  );
  const titleOnlyCount = groupedFindings.length - highCount;

  const visibleGroups = useMemo(() => {
    if (reasonFilter === "high") return groupedFindings.filter((g) => g.highConfidence);
    if (reasonFilter === "title") return groupedFindings.filter((g) => !g.highConfidence);
    return groupedFindings;
  }, [groupedFindings, reasonFilter]);

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);
  const selectedGroupCount = useMemo(
    () => groupedFindings.filter((g) => g.findingIds.some((id) => selectedSet.has(id))).length,
    [groupedFindings, selectedSet],
  );

  const toggleGroup = (group: GroupedAuditFinding) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      const allChecked = group.findingIds.every((id) => next.has(id));
      if (allChecked) {
        group.findingIds.forEach((id) => next.delete(id));
      } else {
        group.findingIds.forEach((id) => next.add(id));
      }
      return [...next];
    });
  };

  const selectVisibleGroups = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      visibleGroups.forEach((g) => g.findingIds.forEach((id) => next.add(id)));
      return [...next];
    });
  };

  const scan = useMutation({
    mutationFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit/scan", { method: "POST" }),
    onSuccess: (updated) => {
      client.setQueryData(["resource-match-audit"], updated);
      toast.info("已启动历史资源匹配审计扫描");
    },
    onSettled: () => {
      client.invalidateQueries({ queryKey: ["resource-match-audit"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
    },
  });

  const repair = useMutation({
    mutationFn: (findingIds: string[]) =>
      api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit/repair", {
        method: "POST",
        body: JSON.stringify({ confirm: true, finding_ids: findingIds }),
      }),
    onSuccess: (updated) => {
      setConfirmOpen(false);
      client.setQueryData(["resource-match-audit"], updated);
      toast.success(
        "已提交审计修复任务",
        `已将 ${selectedGroupCount} 部影片（${selectedIds.length} 条来源）重新入队补搜。`,
      );
    },
    onSettled: () => {
      client.invalidateQueries({ queryKey: ["resource-match-audit"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
    },
  });

  const stop = useMutation({
    mutationFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit/stop", { method: "POST" }),
    onSuccess: (updated) => {
      client.setQueryData(["resource-match-audit"], updated);
      toast.info("已请求停止审计任务");
    },
    onSettled: () => client.invalidateQueries({ queryKey: ["resource-match-audit"] }),
  });

  const interactionError = scan.error || repair.error || stop.error;

  return (
    <section className="mt-8" aria-labelledby="maintenance-title">
      <div className="sw-card overflow-hidden">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          className="sw-focus flex w-full items-center justify-between gap-3 px-4 py-3.5 text-left transition hover:bg-fill/40 sm:px-5"
        >
          <div className="flex min-w-0 items-center gap-3">
            <IconChip tone={canRepair ? "warning" : "default"} size="sm">
              <WrenchIcon className="size-4" />
            </IconChip>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 id="maintenance-title" className="text-sm font-semibold text-ink">
                  高级维护工具
                </h2>
                {active && <TaskBadge status="running" />}
                {canRepair && (
                  <Badge tone="warning" dot>
                    待复核 · {groupedFindings.length} 部
                  </Badge>
                )}
              </div>
              <p className="mt-0.5 truncate text-xs text-ink-faint">
                历史错配审计 · 全量重建目录（低频手动维护，日常无需操作）
              </p>
            </div>
          </div>
          <span className="flex shrink-0 items-center gap-1.5 text-xs text-ink-faint">
            <span>{expanded ? "收起" : "展开"}</span>
            <ChevronDownIcon
              className={`size-4 transition-transform duration-150 ${expanded ? "rotate-180" : ""}`}
            />
          </span>
        </button>

        {expanded && (
          <div className="border-t border-line p-4 sm:p-5">
            {error ? (
              <Alert tone="danger">{error.message}</Alert>
            ) : (
              <div className="space-y-4">
                <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <h3 className="text-sm font-semibold text-ink">历史资源匹配审计</h3>
                      <TaskBadge status={active ? "running" : audit?.status || "idle"} />
                    </div>
                    <p className="mt-1 max-w-3xl text-xs leading-5 text-ink-faint">
                      检查老片来源与影片身份是否一致（单部错片建议直接在「影视中心」换源，更精准）。
                    </p>
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                    <MetricPill
                      label="检查"
                      value={report?.checked?.toLocaleString() || 0}
                      title="本次核验的「单文件可用来源」总数（多集剧的每一集各计 1 条）"
                    />
                    <MetricPill
                      label="疑似错配"
                      value={report?.suspects?.toLocaleString() || 0}
                      tone="warning"
                      title="来源帖子标题或文件名与影片名、原名或年份不符，可能挂羊头卖狗肉；单批明细上限 2,000 条"
                    />
                    <MetricPill
                      label="无法判断"
                      value={report?.unknown?.toLocaleString() || 0}
                      title="本地搜索索引中缺少该分享的原始标题记录（如早期导入），无法自动比对，系统不会修改"
                    />
                  </div>
                </div>

                {/* 已完成修复的旧报告：干净收口，只提供只读回看，不再误导显示空复选框 */}
                {audit?.repair && (
                  <div className="rounded-field border border-positive-line bg-positive-soft/50 p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <p className="text-xs leading-5 text-positive-ink">
                        上次审计已将 {audit.repair.repaired.toLocaleString()} 条来源标记失效并重新放入补库队列
                        {groupedFindings.length > 0 ? `（涉及 ${groupedFindings.length} 部影片）` : ""}
                        {audit.repair.skipped > 0 ? `，跳过 ${audit.repair.skipped.toLocaleString()} 条已变化记录` : ""}
                        。如需继续复查剩余记录，请点击下方「重新扫描」。
                      </p>
                      {groupedFindings.length > 0 && (
                        <button
                          type="button"
                          onClick={() => setShowReport((v) => !v)}
                          className="sw-focus shrink-0 rounded px-1 text-2xs font-medium text-positive-ink underline underline-offset-2"
                        >
                          {showReport ? "收起上次明细" : "查看上次明细（只读）"}
                        </button>
                      )}
                    </div>
                    {showReport && (
                      <ol className="mt-2.5 max-h-60 space-y-1.5 overflow-auto border-t border-positive-line/60 pt-2.5">
                        {groupedFindings.slice(0, 100).map((group) => (
                          <li
                            key={group.groupKey}
                            className="rounded-md bg-surface/90 px-2.5 py-2 text-2xs"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="font-medium text-ink">
                                {group.title}
                                {group.year ? ` (${group.year})` : ""}
                              </span>
                              <div className="flex items-center gap-1.5">
                                <Badge tone="default">含 {group.findingIds.length} 个文件</Badge>
                                <Badge tone={group.highConfidence ? "danger" : "default"}>
                                  {group.highConfidence ? "高置信错配" : "标题不一致"}
                                </Badge>
                              </div>
                            </div>
                            {group.indexed_title && (
                              <p
                                title={group.indexed_title}
                                className="mt-1 line-clamp-2 break-words text-ink-faint"
                              >
                                来源：{group.indexed_title}
                              </p>
                            )}
                          </li>
                        ))}
                      </ol>
                    )}
                  </div>
                )}

                {/* 全新未修复的报告：按影片合并分组 + 高置信筛选 + 就近放置「修复已选」操作按钮 */}
                {canRepair && groupedFindings.length > 0 && (
                  <div className="rounded-field border border-caution-line bg-caution-soft/50 p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 text-xs font-medium text-caution-ink">
                        <AlertTriangleIcon className="size-3.5 shrink-0" />
                        <span>
                          待复核 {groupedFindings.length.toLocaleString()} 部影片（共 {findings.length.toLocaleString()} 条文件来源
                          {report?.truncated ? "，已按单批上限截断" : ""}）
                        </span>
                      </div>
                      <button
                        type="button"
                        className="sw-focus rounded px-1 text-2xs font-medium text-caution-ink underline underline-offset-2 transition hover:opacity-75"
                        onClick={() => setShowReport((value) => !value)}
                      >
                        {showReport ? "收起复核列表" : "展开按影片复核"}
                      </button>
                    </div>

                    {showReport && (
                      <div className="mt-2.5 space-y-2.5 border-t border-caution-line pt-2.5">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            {highCount > 0 && titleOnlyCount > 0 && (
                              <>
                                <button
                                  type="button"
                                  onClick={() => setReasonFilter("all")}
                                  className={`rounded-full px-2.5 py-0.5 text-2xs font-medium transition ${
                                    reasonFilter === "all"
                                      ? "bg-solid text-solid-ink"
                                      : "bg-surface text-ink-soft hover:bg-fill"
                                  }`}
                                >
                                  全部（{groupedFindings.length} 部）
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setReasonFilter("high")}
                                  className={`rounded-full px-2.5 py-0.5 text-2xs font-medium transition ${
                                    reasonFilter === "high"
                                      ? "bg-critical text-white"
                                      : "bg-surface text-critical-ink hover:bg-fill"
                                  }`}
                                >
                                  高置信错配（{highCount} 部）
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setReasonFilter("title")}
                                  className={`rounded-full px-2.5 py-0.5 text-2xs font-medium transition ${
                                    reasonFilter === "title"
                                      ? "bg-solid text-solid-ink"
                                      : "bg-surface text-ink-soft hover:bg-fill"
                                  }`}
                                >
                                  仅标题不一致（{titleOnlyCount} 部）
                                </button>
                              </>
                            )}
                          </div>
                          <div className="flex flex-wrap items-center gap-2">
                            <button
                              type="button"
                              className="sw-focus rounded px-1 text-2xs font-medium text-caution-ink underline underline-offset-2"
                              onClick={selectVisibleGroups}
                            >
                              勾选当前 {visibleGroups.length} 部
                            </button>
                            {selectedIds.length > 0 && (
                              <button
                                type="button"
                                className="sw-focus rounded px-1 text-2xs font-medium text-ink-soft underline underline-offset-2"
                                onClick={() => setSelectedIds([])}
                              >
                                清空勾选
                              </button>
                            )}
                            <Button
                              size="sm"
                              variant="danger"
                              disabled={repair.isPending || selectedIds.length === 0}
                              loading={repair.isPending}
                              onClick={() => {
                                repair.reset();
                                setConfirmOpen(true);
                              }}
                            >
                              <WrenchIcon className="size-3.5" />
                              修复已选（{selectedGroupCount} 部）
                            </Button>
                          </div>
                        </div>

                        <ol className="max-h-72 space-y-1.5 overflow-auto pr-0.5">
                          {visibleGroups.slice(0, 100).map((group) => {
                            const checked = group.findingIds.every((id) => selectedSet.has(id));
                            return (
                              <li key={group.groupKey} className="rounded-md bg-surface/95 px-2.5 py-2 text-2xs">
                                <div className="flex items-start gap-2">
                                  <input
                                    type="checkbox"
                                    aria-label={`勾选 ${group.title}`}
                                    className="mt-0.5 accent-accent"
                                    checked={checked}
                                    onChange={() => toggleGroup(group)}
                                  />
                                  <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center justify-between gap-2">
                                      <div className="flex flex-wrap items-center gap-1.5">
                                        {group.media_item_id ? (
                                          <button
                                            type="button"
                                            onClick={() => navigate(`/media?item=${encodeURIComponent(group.media_item_id!)}`)}
                                            className="sw-focus rounded font-medium text-ink hover:text-accent-ink"
                                          >
                                            {group.title}
                                            {group.year ? ` (${group.year})` : ""}
                                          </button>
                                        ) : (
                                          <span className="font-medium text-ink">
                                            {group.title}
                                            {group.year ? ` (${group.year})` : ""}
                                          </span>
                                        )}
                                        <Badge tone="default">含 {group.findingIds.length} 个文件</Badge>
                                      </div>
                                      <Badge tone={group.highConfidence ? "danger" : "warning"}>
                                        {group.highConfidence ? "高置信错配" : "仅标题不一致"}
                                      </Badge>
                                    </div>
                                    <p className="mt-0.5 text-ink-soft">{group.reason}</p>
                                    {group.indexed_title && (
                                      <p
                                        title={group.indexed_title}
                                        className="mt-0.5 line-clamp-2 break-words text-ink-faint"
                                      >
                                        来源标题：{group.indexed_title}
                                      </p>
                                    )}
                                  </div>
                                </div>
                              </li>
                            );
                          })}
                          {visibleGroups.length > 100 && (
                            <li className="text-2xs text-caution-ink">
                              当前仅展示前 100 部影片，建议优先处理高置信错配后重新扫描。
                            </li>
                          )}
                        </ol>
                      </div>
                    )}
                  </div>
                )}

                {(audit?.last_error || interactionError) && (
                  <Alert tone="danger">
                    {(interactionError as Error | null)?.message || audit?.last_error}
                  </Alert>
                )}

                <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3.5">
                  <span className="inline-flex items-center gap-1.5 text-2xs text-ink-faint">
                    <ClockIcon className="size-3.5" />
                    {audit?.last_finished_at ? `上次扫描：${formatDateTime(audit.last_finished_at)}` : "尚未运行过审计"}
                  </span>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button variant="secondary" size="sm" onClick={onOpenRegenerate}>
                      <RefreshIcon className="size-3.5" />
                      全量重建目录
                    </Button>
                    {active ? (
                      <Button
                        size="sm"
                        variant="danger"
                        disabled={stop.isPending}
                        loading={stop.isPending}
                        onClick={() => stop.mutate()}
                      >
                        <StopIcon className="size-3.5" />
                        {stop.isPending ? "正在停止…" : "停止扫描"}
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="primary"
                        disabled={scan.isPending || repair.isPending}
                        loading={scan.isPending}
                        onClick={() => scan.mutate()}
                      >
                        <RadarIcon className="size-3.5" />
                        {scan.isPending ? "提交中…" : audit?.repair ? "重新扫描" : "开始扫描"}
                      </Button>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {confirmOpen && (
        <ConfirmModal
          title="确认修复已选的疑似错配来源？"
          confirmLabel={`确认修复（${selectedGroupCount} 部 / ${selectedIds.length} 条）`}
          tone="danger"
          pending={repair.isPending}
          error={(repair.error as Error | null)?.message}
          onClose={() => setConfirmOpen(false)}
          onConfirm={() => repair.mutate(selectedIds)}
        >
          将把已勾选的 {selectedGroupCount} 部影片（共 {selectedIds.length.toLocaleString()} 条文件来源）标记为失效并拉黑对应错误分享，同时重新放入资源补库队列。不会删除夸克个人网盘原文件。
        </ConfirmModal>
      )}
    </section>
  );
}

function TaskCard({ task }: { task: Task }) {
  const client = useQueryClient();
  const toast = useToast();
  const [enabled, setEnabled] = useState(task.enabled);
  const [editing, setEditing] = useState(false);
  const [confirmEnableCleanup, setConfirmEnableCleanup] = useState(false);
  const [confirmingCleanup, setConfirmingCleanup] = useState(false);

  useEffect(() => {
    setEnabled(task.enabled);
  }, [task.enabled]);

  const command = useMutation({
    mutationFn: (action: string) => api<Task>(`/api/v1/tasks/${task.key}/${action}`, { method: "POST" }),
    onSuccess: (updated: Task) => {
      client.setQueryData<Task[]>(["tasks"], (current) =>
        current?.map((row) => (row.key === updated.key ? updated : row)),
      );
      client.invalidateQueries({ queryKey: ["tasks"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
      toast.info(`已提交「${task.label}」操作`);
    },
    onError: (err: Error) => toast.error(`「${task.label}」操作失败`, err.message),
  });

  const toggle = useMutation({
    mutationFn: (nextEnabled: boolean) =>
      api(`/api/v1/tasks/${task.key}/schedule`, {
        method: "PATCH",
        body: JSON.stringify({
          enabled: nextEnabled,
          ...(task.key === "quark_cache_cleanup" && nextEnabled ? { confirm_destructive: true } : {}),
        }),
      }),
    onSuccess: (_, nextEnabled) => {
      setConfirmEnableCleanup(false);
      toast.success(`「${task.label}」已${nextEnabled ? "启用" : "停用"}`);
    },
    onError: (err: Error) => {
      setEnabled(task.enabled);
      toast.error("更新任务开关失败", err.message);
    },
    onSettled: () => client.invalidateQueries({ queryKey: ["tasks"] }),
  });

  const confirmCleanup = useMutation({
    mutationFn: (previewToken: string) =>
      api<Task>("/api/v1/tasks/quark_cache_cleanup/cache-cleanup/confirm", {
        method: "POST",
        body: JSON.stringify({ preview_token: previewToken }),
      }),
    onSuccess: (updated: Task) => {
      client.setQueryData<Task[]>(["tasks"], (current) =>
        current?.map((row) => (row.key === updated.key ? updated : row)),
      );
      client.invalidateQueries({ queryKey: ["tasks"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
      client.invalidateQueries({ queryKey: ["quark-storage"] });
      toast.success("已提交夸克缓存删除任务");
    },
  });

  const active = task.status === "queued" || task.status === "running";
  const stopping = active && task.stop_requested;
  const quarkCleanup = task.key === "quark_cache_cleanup";
  const qualityUpgrade = task.key === "quality_upgrade";
  const cleanupResult = task.cache_cleanup?.result;
  const quConfig = task.quality_upgrade?.config;
  const quLibsMeta = task.quality_upgrade?.libraries_meta || FALLBACK_QUALITY_LIBRARIES;
  const quResult = task.quality_upgrade?.result;
  const quEnabledCount = quConfig
    ? quLibsMeta.filter((lib) => Boolean(quConfig.libraries?.[lib.key])).length
    : 0;

  const toggleQualityLibrary = useMutation({
    mutationFn: ({ libKey, nextVal }: { libKey: string; nextVal: boolean }) => {
      const base: QualityUpgradeConfig = quConfig || {
        libraries: {},
        max_items_per_run: 30,
        cooldown_days: 7,
        use_remote_search: true,
      };
      return api<Task>("/api/v1/tasks/quality_upgrade/config", {
        method: "PATCH",
        body: JSON.stringify({
          ...base,
          libraries: {
            ...base.libraries,
            [libKey]: nextVal,
          },
        }),
      });
    },
    onSuccess: (updated: Task, vars) => {
      client.setQueryData<Task[]>(["tasks"], (current) =>
        current?.map((row) => (row.key === updated.key ? updated : row)),
      );
      const label = quLibsMeta.find((l) => l.key === vars.libKey)?.label || vars.libKey;
      toast.success(`已${vars.nextVal ? "开启" : "关闭"}「${label}」洗版`);
    },
    onError: (err: Error) => toast.error("保存媒体库开关失败", err.message),
    onSettled: () => client.invalidateQueries({ queryKey: ["tasks"] }),
  });

  const previewReady = Boolean(
    quarkCleanup &&
      cleanupResult?.dry_run &&
      cleanupResult.preview_token &&
      cleanupResult.candidates > 0 &&
      (!cleanupResult.preview_expires_at ||
        new Date(cleanupResult.preview_expires_at).getTime() > Date.now()),
  );

  const changeEnabled = () => {
    const nextEnabled = !enabled;
    if (quarkCleanup && nextEnabled) {
      setConfirmEnableCleanup(true);
      return;
    }
    setEnabled(nextEnabled);
    toggle.mutate(nextEnabled);
  };

  const visual = taskVisual(task.key);
  const VisualIcon = visual.icon;

  return (
    <article className="sw-card flex min-h-[17.5rem] flex-col overflow-hidden">
      <div className="flex shrink-0 items-start gap-3 px-4 pb-3 pt-4">
        <IconChip tone={visual.tone}>
          <VisualIcon className="size-[1.05rem]" />
        </IconChip>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold tracking-[-0.008em] text-ink">{task.label}</h3>
            <TaskBadge status={task.status} />
          </div>
          <p className="mt-1 line-clamp-2 text-xs leading-5 text-ink-faint">{task.description}</p>
        </div>
        <Switch
          checked={enabled}
          disabled={toggle.isPending}
          label={`${task.label}任务开关`}
          onChange={changeEnabled}
        />
      </div>

      <div className="flex min-h-0 flex-1 flex-col px-4">
        <div className="mb-2 flex items-center justify-between gap-3">
          <span className="truncate text-xs text-ink-soft">
            {task.status === "queued"
              ? "已排队，等待执行器领取"
              : task.phase || (enabled ? "等待下一次调度" : "自动调度已关闭")}
          </span>
          <span className="sw-num shrink-0 text-2xs text-ink-faint">
            {task.rate_per_hour ? `${task.rate_per_hour.toLocaleString()}/小时` : "—"}
          </span>
        </div>

        <Progress label="本次任务进度" completed={task.completed} total={task.total} tone="accent" active={active} />

        <div className="mt-2.5 flex flex-wrap gap-1.5">
          {!quarkCleanup ? (
            <>
              <MetricPill label="成功" value={task.success_count.toLocaleString()} tone="success" />
              <MetricPill
                label="失败"
                value={task.failure_count.toLocaleString()}
                tone={task.failure_count ? "danger" : "default"}
              />
              <MetricPill label="剩余" value={formatDuration(task.eta_seconds)} />
            </>
          ) : (
            <>
              <MetricPill label="扫描" value={(cleanupResult?.scanned || 0).toLocaleString()} />
              <MetricPill label="候选" value={(cleanupResult?.candidates || 0).toLocaleString()} tone="warning" />
              <MetricPill label="删除" value={(cleanupResult?.deleted || 0).toLocaleString()} tone="success" />
              {cleanupResult && (
                <MetricPill
                  label={cleanupResult.dry_run ? "预计释放" : "已释放"}
                  value={formatBytes(
                    cleanupResult.dry_run
                      ? cleanupResult.estimated_release_bytes
                      : cleanupResult.actual_release_bytes,
                  )}
                />
              )}
            </>
          )}
        </div>

        {quarkCleanup && (
          <>
            <QuarkStorageCard variant="compact" cleanupConfig={task.cache_cleanup?.config} />
            {cleanupResult?.failure_reasons?.storage_info_unavailable ? (
              <div className="mt-2 rounded-field border border-critical-line bg-critical-soft/60 px-3 py-1.5 text-2xs text-critical-ink">
                上次读取夸克实时容量失败，已安全中止清理（未删除任何文件）。
              </div>
            ) : cleanupResult?.triggered_reasons?.length ? (
              <div className="mt-2 flex flex-wrap items-center gap-1.5 text-2xs text-ink-soft">
                <span>触发原因：</span>
                {cleanupResult.triggered_reasons.map((reason) => (
                  <Badge key={reason} tone="warning">
                    {reason === "free_below_watermark"
                      ? "全盘剩余低于水位"
                      : reason === "cache_above_limit"
                        ? "缓存目录超上限"
                        : reason === "emergency_space_shortage"
                          ? "空间不足应急释放"
                          : reason}
                  </Badge>
                ))}
              </div>
            ) : null}
          </>
        )}

        {Boolean(task.stages?.length) && (
          <details className="mt-3 rounded-field border border-line px-3 py-2 text-xs">
            <summary className="sw-focus cursor-pointer py-1 text-ink-soft">查看各阶段详情</summary>
            <div className="mt-2 space-y-2.5">
              {task.stages?.map((stage) => (
                <div key={stage.key}>
                  <div className="flex items-center justify-between gap-2">
                    <span>{stage.label}</span>
                    <div className="flex items-center gap-2">
                      <TaskBadge status={stage.status} />
                      {!active && ["failed", "partial"].includes(stage.status) && (
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={command.isPending}
                          onClick={() => command.mutate(`stages/${stage.key}/retry`)}
                        >
                          重试
                        </Button>
                      )}
                    </div>
                  </div>
                  {stage.message && <p className="mt-1 break-words text-ink-faint">{stage.message}</p>}
                </div>
              ))}
            </div>
          </details>
        )}

        {qualityUpgrade && quConfig && (
          <div className="mt-3 rounded-field border border-line bg-fill/40 p-3">
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-ink">选择要洗版的媒体库</span>
              <Badge tone={quEnabledCount > 0 ? "info" : "warning"}>
                已选 {quEnabledCount} / {quLibsMeta.length}
              </Badge>
            </div>
            {(["精选榜单", "主媒体库"] as const).map((groupName) => {
              const items = quLibsMeta.filter((lib) => lib.group === groupName);
              if (!items.length) return null;
              return (
                <div key={groupName} className="mt-2 first:mt-0">
                  <div className="mb-1.5 text-[11px] font-medium text-ink-faint">{groupName}</div>
                  <div className="flex flex-wrap gap-1.5">
                    {items.map((lib) => {
                      const on = Boolean(quConfig.libraries?.[lib.key]);
                      return (
                        <button
                          key={lib.key}
                          type="button"
                          role="switch"
                          aria-checked={on}
                          disabled={toggleQualityLibrary.isPending || active}
                          title={lib.desc}
                          onClick={() =>
                            toggleQualityLibrary.mutate({ libKey: lib.key, nextVal: !on })
                          }
                          className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium transition-colors disabled:opacity-60 ${
                            on
                              ? "border-accent-line bg-accent-soft text-accent-ink"
                              : "border-line bg-surface text-ink-faint hover:border-line-strong hover:text-ink"
                          }`}
                        >
                          <span
                            className={`size-1.5 rounded-full ${
                              on ? "bg-accent" : "bg-ink-faint/40"
                            }`}
                          />
                          {lib.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
              );
            })}
            {quEnabledCount === 0 && (
              <p className="mt-2 text-2xs text-caution-ink">
                请至少开启一个媒体库开关后再点击运行。
              </p>
            )}
          </div>
        )}

        {qualityUpgrade && quResult && (
          <details className="mt-3 rounded-field border border-line px-3 py-2 text-xs">
            <summary className="sw-focus cursor-pointer py-1 text-ink-soft">
              上次洗版结果（扫描 {quResult.scanned} 部 · 升级 {quResult.upgraded_items} 部 / {quResult.upgraded_files} 个文件）
            </summary>
            <div className="mt-2 space-y-2">
              <div className="flex flex-wrap gap-1.5">
                <MetricPill label="扫描" value={quResult.scanned} />
                <MetricPill label="升级作品" value={quResult.upgraded_items} tone="success" />
                <MetricPill label="升级文件" value={quResult.upgraded_files} tone="success" />
                {quResult.mismatch_fixed > 0 && (
                  <MetricPill label="纠偏错绑" value={quResult.mismatch_fixed} tone="warning" />
                )}
              </div>
              {Boolean(quResult.recent_upgrades?.length) && (
                <ul className="max-h-40 space-y-1.5 overflow-auto border-t border-line pt-2">
                  {quResult.recent_upgrades?.map((row, idx) => (
                    <li key={`${row.title}-${idx}`} className="flex items-start justify-between gap-2 text-2xs">
                      <span className="min-w-0 truncate text-ink">
                        <span className="mr-1 text-ink-faint">[{row.library_label}]</span>
                        {row.title}
                      </span>
                      <span className="shrink-0 font-mono text-positive-ink">{row.to_spec}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </details>
        )}

        {task.douban_wish?.result && (
          <details className="mt-3 rounded-field border border-line px-3 py-2 text-xs">
            <summary className="sw-focus cursor-pointer py-1 text-ink-soft">
              上次豆瓣想看同步（想看 {task.douban_wish.result.active_total ?? 0} 部 · 已入合集{" "}
              {task.douban_wish.result.in_emby_collection ?? 0} 部）
            </summary>
            <div className="mt-2 space-y-2">
              <div className="flex flex-wrap gap-1.5">
                <MetricPill label="当前想看" value={task.douban_wish.result.active_total ?? 0} />
                <MetricPill
                  label="已入合集"
                  value={task.douban_wish.result.in_emby_collection ?? 0}
                  tone="success"
                />
                <MetricPill
                  label="追更中"
                  value={task.douban_wish.result.watching ?? 0}
                  tone="info"
                />
                {(task.douban_wish.result.unmatched ?? 0) > 0 && (
                  <MetricPill
                    label="待匹配"
                    value={task.douban_wish.result.unmatched ?? 0}
                    tone="warning"
                  />
                )}
                {(task.douban_wish.result.emby_removed ?? 0) > 0 && (
                  <MetricPill label="移出合集" value={task.douban_wish.result.emby_removed ?? 0} />
                )}
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 text-2xs text-ink-faint">
                <span>
                  合集「{task.douban_wish.result.collection_name || "豆瓣想看"}」
                  {task.douban_wish.result.emby_user_name
                    ? ` · 用户 ${task.douban_wish.result.emby_user_name}`
                    : ""}
                </span>
                <button
                  type="button"
                  onClick={() => navigate("/douban-wish")}
                  className="font-medium text-accent-ink underline underline-offset-2"
                >
                  打开想看清单
                </button>
              </div>
            </div>
          </details>
        )}

        {task.resource_check?.result && (
          <details className="mt-3 rounded-field border border-line px-3 py-2 text-xs">
            <summary className="sw-focus cursor-pointer py-1 text-ink-soft">全库巡检进度与统计</summary>
            <div className="mt-2 space-y-2">
              <Progress
                label="分享巡检周期"
                completed={Math.min(
                  task.resource_check.result.cycle_checked_shares,
                  task.resource_check.result.share_total,
                )}
                total={task.resource_check.result.share_total}
                tone="positive"
                active={active}
              />
              <div className="flex flex-wrap gap-1.5">
                <MetricPill label="失效源" value={task.resource_check.result.invalid_sources} tone="warning" />
                <MetricPill label="失效副本" value={task.resource_check.result.invalid_copies} tone="warning" />
                <MetricPill label="已补源" value={task.resource_check.result.repair_queued} tone="success" />
              </div>
            </div>
          </details>
        )}

        <div className="mt-3 flex flex-1 flex-col justify-end">
          <dl className="grid grid-cols-2 gap-3 border-t border-line pb-1 pt-3 text-2xs">
            <div className="min-w-0">
              <dt className="flex items-center gap-1 text-ink-faint">
                <ClockIcon className="size-3" />
                上次完成
              </dt>
              <dd className="sw-num mt-0.5 truncate text-ink-soft">{formatDateTime(task.last_finished_at)}</dd>
            </div>
            <div className="min-w-0">
              <dt className="flex items-center gap-1 text-ink-faint">
                <CalendarIcon className="size-3" />
                下次运行
              </dt>
              <dd className="sw-num mt-0.5 truncate text-ink-soft">
                {enabled ? formatDateTime(task.next_run_at) : "已关闭"}
              </dd>
            </div>
          </dl>
        </div>
      </div>

      <div className="flex shrink-0 items-center justify-between gap-2 border-t border-line bg-fill/50 px-4 py-3">
        <div className="flex items-center gap-1">
          <Button variant="secondary" size="sm" onClick={() => setEditing(true)}>
            <PencilIcon className="size-3.5" />
            配置
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => navigate(`/logs?task_key=${encodeURIComponent(task.key)}`)}
          >
            <ScrollTextIcon className="size-3.5" />
            日志
          </Button>
        </div>
        <div className="flex items-center gap-2">
          {previewReady && !active && (
            <Button
              variant="danger"
              size="sm"
              disabled={confirmCleanup.isPending}
              onClick={() => {
                confirmCleanup.reset();
                setConfirmingCleanup(true);
              }}
            >
              <TrashIcon className="size-3.5" />
              确认删除
            </Button>
          )}
          <Button
            variant={active ? "danger" : "primary"}
            size="sm"
            disabled={
              command.isPending ||
              stopping ||
              confirmCleanup.isPending ||
              (!active && qualityUpgrade && quEnabledCount === 0)
            }
            loading={command.isPending || stopping}
            onClick={() =>
              command.mutate(
                active
                  ? "stop"
                  : ["failed", "partial", "interrupted"].includes(task.status)
                    ? "retry"
                    : "run",
              )
            }
          >
            {!command.isPending &&
              !stopping &&
              (active ? (
                <StopIcon className="size-3.5" />
              ) : ["failed", "partial", "interrupted"].includes(task.status) ? (
                <RefreshIcon className="size-3.5" />
              ) : (
                <PlayIcon className="size-3.5" />
              ))}
            {active
              ? "停止"
              : ["failed", "partial", "interrupted"].includes(task.status)
                ? "重试"
                : quarkCleanup
                  ? "预览"
                  : "运行"}
          </Button>
        </div>
      </div>

      {editing && <TaskScheduleDialog task={task} onClose={() => setEditing(false)} />}
      {confirmEnableCleanup && (
        <ConfirmModal
          title="启用夸克缓存定时清理？"
          confirmLabel="确认启用"
          tone="danger"
          pending={toggle.isPending}
          onClose={() => setConfirmEnableCleanup(false)}
          onConfirm={() => {
            setEnabled(true);
            toggle.mutate(true);
          }}
        >
          启用后，计划任务会按当前容量水位、保留时间或播后宽限规则自动删除夸克缓存副本（STRM 与媒体库条目不受影响）。
        </ConfirmModal>
      )}
      {confirmingCleanup && cleanupResult?.preview_token && (
        <ConfirmModal
          title="确认删除本次缓存候选？"
          confirmLabel="确认删除"
          tone="danger"
          pending={confirmCleanup.isPending}
          error={(confirmCleanup.error as Error | null)?.message}
          onClose={() => setConfirmingCleanup(false)}
          onConfirm={() =>
            confirmCleanup.mutate(cleanupResult.preview_token!, {
              onSuccess: () => setConfirmingCleanup(false),
            })
          }
        >
          将删除预览中的 {cleanupResult.candidates.toLocaleString()} 个夸克个人缓存副本，预计释放{" "}
          {formatBytes(cleanupResult.estimated_release_bytes)}。STRM 与媒体条目不会受影响。
        </ConfirmModal>
      )}
    </article>
  );
}

function TaskScheduleDialog({ task, onClose }: { task: Task; onClose: () => void }) {
  const client = useQueryClient();
  const toast = useToast();
  const [scheduleType, setScheduleType] = useState<ScheduleType>(task.schedule_type);
  const [startAtParts, setStartAtParts] = useState(() => {
    const [date, time] = toShanghaiDateTimeInput(task.schedule_start_at).split("T");
    return { date, time };
  });
  const startAt = startAtParts.date && startAtParts.time ? `${startAtParts.date}T${startAtParts.time}` : "";
  const [cronExpression, setCronExpression] = useState(task.cron_expression || "");
  const [resourceConfig, setResourceConfig] = useState(
    task.resource_check?.config || {
      batch_size: 2000,
      concurrency: 3,
      auto_repair: true,
      check_saved_copies: true,
    },
  );
  const [autoCatalog, setAutoCatalog] = useState(task.catalog_update?.auto_catalog || false);
  const [cleanupMode, setCleanupMode] = useState<"time" | "after_playback" | "capacity">(
    task.cache_cleanup?.config.mode || "time",
  );
  const [retentionHours, setRetentionHours] = useState<24 | 72 | 168 | 720>(
    task.cache_cleanup?.config.retention_hours || 72,
  );
  const [graceHours, setGraceHours] = useState(
    task.cache_cleanup?.config.playback_grace_hours || 2,
  );
  const [minFreeGb, setMinFreeGb] = useState(
    task.cache_cleanup?.config.min_free_gb ?? 500,
  );
  const [targetFreeGb, setTargetFreeGb] = useState(
    task.cache_cleanup?.config.target_free_gb ?? 800,
  );
  const [maxCacheGb, setMaxCacheGb] = useState(
    task.cache_cleanup?.config.max_cache_gb ?? 2500,
  );
  const [targetCacheGb, setTargetCacheGb] = useState(
    task.cache_cleanup?.config.target_cache_gb ?? 2000,
  );
  const [protectRecentHours, setProtectRecentHours] = useState(
    task.cache_cleanup?.config.protect_recent_hours ?? 24,
  );
  const qualityLibsMeta = task.quality_upgrade?.libraries_meta || FALLBACK_QUALITY_LIBRARIES;
  const [qualityConfig, setQualityConfig] = useState<QualityUpgradeConfig>(
    task.quality_upgrade?.config || {
      libraries: Object.fromEntries(
        FALLBACK_QUALITY_LIBRARIES.map((lib) => [
          lib.key,
          ["douban_top250", "hot_movie", "hot_tv"].includes(lib.key),
        ]),
      ),
      max_items_per_run: 30,
      cooldown_days: 7,
      use_remote_search: true,
    },
  );
  const cronValid = scheduleType !== "cron" || cronExpression.trim().split(/\s+/).length === 5;
  const resourceValid =
    task.key !== "resource_availability" ||
    (Number.isInteger(resourceConfig.batch_size) &&
      resourceConfig.batch_size >= 10 &&
      resourceConfig.batch_size <= 5000 &&
      Number.isInteger(resourceConfig.concurrency) &&
      resourceConfig.concurrency >= 1 &&
      resourceConfig.concurrency <= 8);
  const qualityValid =
    task.key !== "quality_upgrade" ||
    (Number.isInteger(qualityConfig.max_items_per_run) &&
      qualityConfig.max_items_per_run >= 1 &&
      qualityConfig.max_items_per_run <= 500 &&
      Number.isInteger(qualityConfig.cooldown_days) &&
      qualityConfig.cooldown_days >= 0 &&
      qualityConfig.cooldown_days <= 90);
  const capacityValidationError = (() => {
    if (task.key !== "quark_cache_cleanup" || cleanupMode !== "capacity") return null;
    if (
      !Number.isInteger(minFreeGb) ||
      !Number.isInteger(targetFreeGb) ||
      !Number.isInteger(maxCacheGb) ||
      !Number.isInteger(targetCacheGb) ||
      !Number.isInteger(protectRecentHours)
    ) {
      return "所有容量和保护时长参数必须为整数";
    }
    if (minFreeGb < 0 || targetFreeGb < 0 || maxCacheGb < 0 || targetCacheGb < 0) {
      return "容量阈值不能小于 0";
    }
    if (minFreeGb === 0 && maxCacheGb === 0) {
      return "请至少设置全盘剩余下限或缓存目录上限之一（设为 0 表示不限制）";
    }
    if (minFreeGb > 0 && targetFreeGb < minFreeGb) {
      return "全盘清理目标剩余空间必须大于或等于触发下限";
    }
    if (maxCacheGb > 0 && targetCacheGb > maxCacheGb) {
      return "缓存清理目标占用必须小于或等于触发上限";
    }
    if (protectRecentHours < 0 || protectRecentHours > 168) {
      return "近期缓存保护时间必须在 0 到 168 小时之间";
    }
    return null;
  })();
  const formValid = Boolean(startAt) && cronValid && resourceValid && qualityValid && !capacityValidationError;

  const save = useMutation({
    mutationFn: async () => {
      if (task.key === "quark_cache_cleanup") {
        const previous = task.cache_cleanup?.config;
        const cleanupChanged =
          !previous ||
          previous.mode !== cleanupMode ||
          previous.retention_hours !== retentionHours ||
          previous.playback_grace_hours !== graceHours ||
          previous.min_free_gb !== minFreeGb ||
          previous.target_free_gb !== targetFreeGb ||
          previous.max_cache_gb !== maxCacheGb ||
          previous.target_cache_gb !== targetCacheGb ||
          previous.protect_recent_hours !== protectRecentHours;
        if (cleanupChanged) {
          await api("/api/v1/tasks/quark_cache_cleanup/cache-cleanup/config", {
            method: "PATCH",
            body: JSON.stringify({
              mode: cleanupMode,
              retention_hours: retentionHours,
              playback_grace_hours: graceHours,
              min_free_gb: minFreeGb,
              target_free_gb: targetFreeGb,
              max_cache_gb: maxCacheGb,
              target_cache_gb: targetCacheGb,
              protect_recent_hours: protectRecentHours,
            }),
          });
        }
      }
      return api(`/api/v1/tasks/${task.key}/schedule`, {
        method: "PATCH",
        body: JSON.stringify({
          schedule_type: scheduleType,
          schedule_start_at: `${startAt}:00+08:00`,
          cron_expression: scheduleType === "cron" ? cronExpression.trim().replace(/\s+/g, " ") : null,
          ...(task.key === "resource_availability" ? { resource_check: resourceConfig } : {}),
          ...(task.key === "quality_upgrade" ? { quality_upgrade: qualityConfig } : {}),
          ...(task.key === "tmdb_sync" ? { auto_catalog: autoCatalog } : {}),
        }),
      });
    },
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["tasks"] });
      toast.success(`「${task.label}」配置已保存`);
      onClose();
    },
  });

  const visual = taskVisual(task.key);
  const VisualIcon = visual.icon;

  return (
    <Modal
      eyebrow="计划任务"
      title={`配置「${task.label}」`}
      desc="设置执行时间、重复规则及任务策略参数"
      icon={<VisualIcon className="size-[1.05rem]" />}
      tone={visual.tone}
      onClose={onClose}
      footer={
        <div className="flex items-center justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            取消
          </Button>
          <Button disabled={!formValid || save.isPending} loading={save.isPending} onClick={() => save.mutate()}>
            保存配置
          </Button>
        </div>
      }
    >
      <div className="space-y-5">
        {task.key === "tmdb_sync" && (
          <fieldset className="space-y-3 rounded-card border border-line bg-fill/60 p-4">
            <legend className="px-1 text-sm font-semibold text-ink">入库设置</legend>
            <label className="flex items-center gap-3 text-sm text-ink">
              <input
                type="checkbox"
                checked={autoCatalog}
                onChange={(event) => setAutoCatalog(event.target.checked)}
                className="size-4 accent-accent"
              />
              自动搜索并入库热门榜单资源
            </label>
            <p className="text-xs leading-5 text-ink-soft">
              关闭后仍同步榜单，并继续处理用户追更与失效修复。
            </p>
          </fieldset>
        )}

        {task.key === "resource_availability" && (
          <fieldset className="space-y-4 rounded-card border border-line bg-fill/60 p-4">
            <legend className="px-1 text-sm font-semibold text-ink">巡检策略</legend>
            <label className="flex items-center gap-3 text-sm text-ink">
              <input
                type="checkbox"
                checked={resourceConfig.auto_repair}
                onChange={(event) => setResourceConfig({ ...resourceConfig, auto_repair: event.target.checked })}
                className="size-4 accent-accent"
              />
              确认失效后自动寻找替代来源
            </label>
            <label className="flex items-center gap-3 text-sm text-ink">
              <input
                type="checkbox"
                checked={resourceConfig.check_saved_copies}
                onChange={(event) =>
                  setResourceConfig({ ...resourceConfig, check_saved_copies: event.target.checked })
                }
                className="size-4 accent-accent"
              />
              同时检查已转存副本
            </label>
            <details className="rounded-field border border-line bg-surface px-3 py-2">
              <summary className="cursor-pointer text-xs font-medium text-ink-soft">高级性能参数</summary>
              <div className="mt-3 grid gap-3 sm:grid-cols-2">
                <Field label="每批处理量（10–5000）" htmlFor="rc-batch">
                  <input
                    id="rc-batch"
                    type="number"
                    min={10}
                    max={5000}
                    value={resourceConfig.batch_size}
                    onChange={(event) => setResourceConfig({ ...resourceConfig, batch_size: Number(event.target.value) })}
                    className={fieldClassLg}
                  />
                </Field>
                <Field label="并发检查数（1–8）" htmlFor="rc-conc">
                  <input
                    id="rc-conc"
                    type="number"
                    min={1}
                    max={8}
                    value={resourceConfig.concurrency}
                    onChange={(event) => setResourceConfig({ ...resourceConfig, concurrency: Number(event.target.value) })}
                    className={fieldClassLg}
                  />
                </Field>
              </div>
            </details>
          </fieldset>
        )}

        {task.key === "quality_upgrade" && (
          <fieldset className="space-y-4 rounded-card border border-line bg-fill/60 p-4">
            <legend className="px-1 text-sm font-semibold text-ink">洗版范围与策略</legend>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-ink-soft">
                开启哪些媒体库就只洗哪些（按 4K 原盘/REMUX → 4K → 1080p REMUX 只升不降）
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  onClick={() =>
                    setQualityConfig((prev) => ({
                      ...prev,
                      libraries: Object.fromEntries(
                        qualityLibsMeta.map((lib) => [lib.key, lib.group === "精选榜单"]),
                      ),
                    }))
                  }
                >
                  仅选榜单
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  onClick={() =>
                    setQualityConfig((prev) => ({
                      ...prev,
                      libraries: Object.fromEntries(qualityLibsMeta.map((lib) => [lib.key, true])),
                    }))
                  }
                >
                  全选
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onClick={() =>
                    setQualityConfig((prev) => ({
                      ...prev,
                      libraries: Object.fromEntries(qualityLibsMeta.map((lib) => [lib.key, false])),
                    }))
                  }
                >
                  清空
                </Button>
              </div>
            </div>

            {(["精选榜单", "主媒体库"] as const).map((groupName) => {
              const items = qualityLibsMeta.filter((lib) => lib.group === groupName);
              if (!items.length) return null;
              return (
                <div key={groupName} className="space-y-2">
                  <div className="text-xs font-semibold text-ink-faint">{groupName}</div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    {items.map((lib) => {
                      const on = Boolean(qualityConfig.libraries?.[lib.key]);
                      return (
                        <div
                          key={lib.key}
                          className={`flex items-center justify-between gap-3 rounded-field border px-3 py-2.5 transition-colors ${
                            on ? "border-accent-line bg-surface" : "border-line bg-surface/60"
                          }`}
                        >
                          <div className="min-w-0">
                            <div className="text-xs font-semibold text-ink">{lib.label}</div>
                            <div className="mt-0.5 truncate text-[11px] text-ink-faint" title={lib.desc}>
                              {lib.desc}
                            </div>
                          </div>
                          <Switch
                            checked={on}
                            label={`${lib.label}洗版开关`}
                            onChange={() =>
                              setQualityConfig((prev) => ({
                                ...prev,
                                libraries: {
                                  ...prev.libraries,
                                  [lib.key]: !on,
                                },
                              }))
                            }
                          />
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })}

            <div className="grid gap-3 border-t border-line pt-3 sm:grid-cols-2">
              <Field label="单次最多处理作品数（1–500）" htmlFor="qu-max-items">
                <input
                  id="qu-max-items"
                  type="number"
                  min={1}
                  max={500}
                  value={qualityConfig.max_items_per_run}
                  onChange={(event) =>
                    setQualityConfig((prev) => ({
                      ...prev,
                      max_items_per_run: Number(event.target.value),
                    }))
                  }
                  className={`${fieldClassLg} sw-num`}
                />
              </Field>
              <Field
                label="同作品复查冷却天数（0–90）"
                htmlFor="qu-cooldown"
                hint="0 表示每次都重新搜索；默认 7 天防重复请求"
              >
                <input
                  id="qu-cooldown"
                  type="number"
                  min={0}
                  max={90}
                  value={qualityConfig.cooldown_days}
                  onChange={(event) =>
                    setQualityConfig((prev) => ({
                      ...prev,
                      cooldown_days: Number(event.target.value),
                    }))
                  }
                  className={`${fieldClassLg} sw-num`}
                />
              </Field>
            </div>

            <label className="flex items-center gap-3 text-sm text-ink">
              <input
                type="checkbox"
                checked={qualityConfig.use_remote_search}
                onChange={(event) =>
                  setQualityConfig((prev) => ({
                    ...prev,
                    use_remote_search: event.target.checked,
                  }))
                }
                className="size-4 accent-accent"
              />
              本地索引未命中 4K 原盘时，自动深搜已启用的远端频道
            </label>
          </fieldset>
        )}

        {task.key === "quark_cache_cleanup" && (
          <div className="rounded-card border border-line bg-fill/60 p-4">
            <div className="text-xs font-semibold uppercase tracking-eyebrow text-ink-faint">清理规则</div>
            <div className="mt-3 grid grid-cols-3 gap-2">
              {(
                [
                  ["capacity", "按容量水位 (LRU)"],
                  ["time", "按时间清理"],
                  ["after_playback", "播放后清理"],
                ] as Array<["capacity" | "time" | "after_playback", string]>
              ).map(([value, label]) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={cleanupMode === value}
                  onClick={() => setCleanupMode(value)}
                  className={`sw-choice min-h-11 px-2.5 py-2 text-center text-xs font-medium sm:text-sm ${
                    cleanupMode === value ? "is-active text-accent-ink" : "text-ink-soft"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            {cleanupMode === "capacity" ? (
              <div className="mt-3 space-y-3">
                <p className="text-xs leading-5 text-ink-soft">
                  空间充足时不删除缓存；当全盘剩余跌破下限或缓存目录超出上限时，按最久未播放（LRU）自动淘汰直至达到安全目标水位。转存遇空间不足也会自动应急释放并重试。
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <Field label="全盘剩余下限（GB，0 表示不限）" htmlFor={`cleanup-min-free-${task.key}`}>
                    <input
                      id={`cleanup-min-free-${task.key}`}
                      type="number"
                      min={0}
                      max={102400}
                      value={minFreeGb}
                      onChange={(event) => setMinFreeGb(Math.max(0, Number(event.target.value) || 0))}
                      className={`${fieldClassLg} sw-num`}
                    />
                  </Field>
                  <Field label="清理后目标剩余（GB，滞回缓冲）" htmlFor={`cleanup-target-free-${task.key}`}>
                    <input
                      id={`cleanup-target-free-${task.key}`}
                      type="number"
                      min={0}
                      max={102400}
                      value={targetFreeGb}
                      onChange={(event) => setTargetFreeGb(Math.max(0, Number(event.target.value) || 0))}
                      className={`${fieldClassLg} sw-num`}
                    />
                  </Field>
                  <Field label="缓存目录上限（GB，0 表示不限）" htmlFor={`cleanup-max-cache-${task.key}`}>
                    <input
                      id={`cleanup-max-cache-${task.key}`}
                      type="number"
                      min={0}
                      max={102400}
                      value={maxCacheGb}
                      onChange={(event) => setMaxCacheGb(Math.max(0, Number(event.target.value) || 0))}
                      className={`${fieldClassLg} sw-num`}
                    />
                  </Field>
                  <Field label="清理后缓存目标占用（GB）" htmlFor={`cleanup-target-cache-${task.key}`}>
                    <input
                      id={`cleanup-target-cache-${task.key}`}
                      type="number"
                      min={0}
                      max={102400}
                      value={targetCacheGb}
                      onChange={(event) => setTargetCacheGb(Math.max(0, Number(event.target.value) || 0))}
                      className={`${fieldClassLg} sw-num`}
                    />
                  </Field>
                </div>
                <Field
                  label="新缓存保护期（小时，0–168）"
                  htmlFor={`cleanup-protect-${task.key}`}
                  hint="常规水位清理优先跳过此时间内刚转存或刚播过的副本"
                >
                  <input
                    id={`cleanup-protect-${task.key}`}
                    type="number"
                    min={0}
                    max={168}
                    value={protectRecentHours}
                    onChange={(event) =>
                      setProtectRecentHours(Math.max(0, Math.min(168, Number(event.target.value) || 0)))
                    }
                    className={`${fieldClassLg} sw-num`}
                  />
                </Field>
                {capacityValidationError && <Alert tone="warning">{capacityValidationError}</Alert>}
              </div>
            ) : cleanupMode === "time" ? (
              <Field label="保留时间" htmlFor={`cleanup-ret-${task.key}`} className="mt-3">
                <select
                  id={`cleanup-ret-${task.key}`}
                  value={retentionHours}
                  onChange={(event) => setRetentionHours(Number(event.target.value) as 24 | 72 | 168 | 720)}
                  className={fieldClassLg}
                >
                  <option value={24}>24 小时</option>
                  <option value={72}>72 小时</option>
                  <option value={168}>7 天</option>
                  <option value={720}>30 天</option>
                </select>
              </Field>
            ) : (
              <Field label="最后播放后宽限时间（小时）" htmlFor={`cleanup-grace-${task.key}`} className="mt-3">
                <input
                  id={`cleanup-grace-${task.key}`}
                  type="number"
                  min={1}
                  max={168}
                  value={graceHours}
                  onChange={(event) => setGraceHours(Math.max(1, Math.min(168, Number(event.target.value) || 1)))}
                  className={`${fieldClassLg} sw-num`}
                />
              </Field>
            )}
          </div>
        )}

        <div>
          <div className="text-xs font-semibold uppercase tracking-eyebrow text-ink-faint">调度周期</div>
          <div className="mt-2.5 grid grid-cols-2 gap-2">
            {(
              [
                ["daily", "每日重复"],
                ["weekly", "每周重复"],
                ["monthly", "每月重复"],
                ["cron", "自定义 Cron"],
              ] as Array<[ScheduleType, string]>
            ).map(([value, label]) => (
              <button
                key={value}
                type="button"
                onClick={() => setScheduleType(value)}
                className={`sw-choice p-3 text-sm font-medium ${
                  scheduleType === value ? "is-active text-accent-ink" : "text-ink"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Field label="起始日期" htmlFor={`task-date-${task.key}`}>
            <input
              id={`task-date-${task.key}`}
              type="date"
              value={startAtParts.date}
              onChange={(e) => setStartAtParts((prev) => ({ ...prev, date: e.target.value }))}
              className={`${fieldClassLg} sw-num`}
            />
          </Field>
          <Field label="执行时间（北京时间）" htmlFor={`task-time-${task.key}`}>
            <input
              id={`task-time-${task.key}`}
              type="time"
              step={60}
              value={startAtParts.time}
              onChange={(e) => setStartAtParts((prev) => ({ ...prev, time: e.target.value }))}
              className={`${fieldClassLg} sw-num`}
            />
          </Field>
        </div>

        {scheduleType === "cron" && (
          <Field label="Cron 表达式（5 段）" htmlFor={`task-cron-${task.key}`}>
            <input
              id={`task-cron-${task.key}`}
              value={cronExpression}
              onChange={(event) => setCronExpression(event.target.value)}
              placeholder="0 */6 * * *"
              className={`${fieldClassLg} sw-field-mono`}
            />
          </Field>
        )}

        {save.error && <Alert tone="danger">{(save.error as Error).message}</Alert>}
      </div>
    </Modal>
  );
}

function TaskBadge({ status }: { status: string }) {
  const config: Record<string, [string, Tone]> = {
    queued: ["等待中", "info"],
    running: ["运行中", "info"],
    success: ["已完成", "success"],
    partial: ["部分完成", "warning"],
    skipped: ["已跳过", "default"],
    interrupted: ["已中断", "warning"],
    failed: ["失败", "danger"],
    paused: ["已暂停", "warning"],
    idle: ["待命", "default"],
  };
  const [label, tone] = config[status] || [status, "default"];
  return (
    <Badge tone={tone} dot>
      {label}
    </Badge>
  );
}

function toShanghaiDateTimeInput(value?: string | null) {
  const date = value ? new Date(value) : new Date(Date.now() + 60 * 60 * 1000);
  const parts = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(date);
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find((item) => item.type === type)?.value || "";
  return `${part("year")}-${part("month")}-${part("day")}T${part("hour")}:${part("minute")}`;
}
