import type React from "react";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatBytes, formatDateTime, formatDuration } from "../lib/format";
import { navigate } from "../lib/router";
import {
  Alert,
  Badge,
  Button,
  ConfirmModal,
  Field,
  fieldClassLg,
  HoverPanel,
  IconChip,
  LoadingState,
  MetricPill,
  Modal,
  PageHeader,
  Progress,
  SectionHeader,
  Stat,
  StatusDot,
  Switch,
  type Tone,
} from "../components/ui";
import {
  AlertTriangleIcon,
  BoltIcon,
  CalendarIcon,
  ClockIcon,
  FilmIcon,
  FlameIcon,
  HardDriveIcon,
  InfoIcon,
  LayersIcon,
  PencilIcon,
  PlayIcon,
  RadarIcon,
  RefreshIcon,
  ScrollTextIcon,
  ServerIcon,
  SparkleIcon,
  StopIcon,
  TrashIcon,
  WrenchIcon,
} from "../components/icons";
import type { GlobalSummary } from "../components/Layout";
import { OnboardingWizard, reopenOnboardingWizard } from "../components/OnboardingWizard";
import { useToast } from "../components/Toast";

type Dash = {
  worker?: { ok: boolean; message: string; age_seconds: number | null };
  category_count: number;
  categories: Array<{ key: string; label: string; count: number }>;
  strm_count: number;
  openlist: { ok: boolean; message: string; optional?: boolean };
  emby: { ok: boolean; message: string; server_name?: string; version?: string };
  webdav_mount: { path: string; exists: boolean; has_content: boolean };
  media_library: { path: string; exists: boolean; strm_count: number };
};

type ScheduleType = "daily" | "weekly" | "monthly" | "cron";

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
    config: { mode: "time" | "after_playback"; retention_hours: 24 | 72 | 168 | 720; playback_grace_hours: number };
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
      preview_token?: string;
      preview_expires_at?: string;
    } | null;
  } | null;
};

type ResourceMatchFinding = {
  id: string;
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

/** 仪表盘分类 key 到媒体管理筛选 media_type 的映射。 */
const categoryToMediaType: Record<string, string> = {
  movie: "movie",
  series: "tv",
  variety: "tv",
  short_drama: "tv",
  anime: "anime",
  documentary: "documentary",
};

const taskVisuals: Record<string, { icon: React.ComponentType<{ className?: string }>; tone: Tone }> = {
  tmdb_sync: { icon: FlameIcon, tone: "info" },
  resource_availability: { icon: WrenchIcon, tone: "info" },
  quark_cache_cleanup: { icon: HardDriveIcon, tone: "warning" },
};

function taskVisual(key: string) {
  return taskVisuals[key] || { icon: BoltIcon, tone: "default" as Tone };
}

export default function DashboardPage() {
  const client = useQueryClient();
  const toast = useToast();
  const [confirmRegenerate, setConfirmRegenerate] = useState(false);

  const summary = useQuery<GlobalSummary>({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    staleTime: 4000,
  });

  const dashboard = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => api<Dash>("/api/v1/dashboard"),
    refetchInterval: 30_000,
  });

  const tasks = useQuery({
    queryKey: ["tasks"],
    queryFn: () => api<Task[]>("/api/v1/tasks"),
    /* 仅在有任务活跃时高频刷新，空闲自动降频至 30 秒减少后端无效请求 */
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

  const refreshEmby = useMutation({
    mutationFn: () => api<{ ok?: boolean; message?: string }>("/api/v1/system/emby/refresh", { method: "POST" }),
    onSuccess: (res) => {
      if (res.ok === false) {
        toast.warning("Emby 刷新未完全成功", res.message || "请检查 Emby 连接设置或日志。");
      } else {
        toast.success("已触发 Emby 媒体库刷新");
      }
    },
    onError: (err: Error) => toast.error("刷新 Emby 失败", err.message),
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
          `共生成 ${res.strm_files} 个 STRM、${res.nfo_files} 个 NFO，存在 ${res.errors.length} 条告警。`,
        );
      } else {
        toast.success(
          "媒体库目录重建完成",
          `共生成 ${res.strm_files} 个 STRM、${res.nfo_files} 个 NFO，并已通知 Emby 刷新。`,
        );
      }
    },
    onError: (err: Error) => toast.error("重建目录失败", err.message),
  });

  const data = dashboard.data;
  const visible = data ? data.categories.filter((category) => category.count > 0) : [];
  const hasActiveTasks = Boolean(
    tasks.data?.some((row) => row.status === "queued" || row.status === "running"),
  );

  return (
    <div>
      <PageHeader
        title="仪表盘"
        action={
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              loading={refreshEmby.isPending}
              disabled={refreshEmby.isPending}
              onClick={() => refreshEmby.mutate()}
            >
              <ServerIcon className="size-3.5" />
              刷新 Emby
            </Button>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setConfirmRegenerate(true)}
            >
              <RefreshIcon className="size-3.5" />
              重建目录
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={reopenOnboardingWizard}
              title="重新显示首次开箱配置引导"
            >
              <SparkleIcon className="size-3.5" />
              开箱引导
            </Button>
            {data && <HealthIndicator data={data} />}
          </div>
        }
        desc="资源库概览、服务健康态势与后台计划任务进度"
      />

      <OnboardingWizard forceHighlightQuark={Boolean(summary.data?.quark_cookie_expired)} />

      {dashboard.isLoading ? (
        <div className="mb-8">
          <LoadingState label="正在读取资源库…" />
        </div>
      ) : dashboard.error || !data ? (
        <div className="mb-8">
          <Alert tone="danger">
            资源库概览读取失败：{(dashboard.error as Error)?.message || "加载失败"}
          </Alert>
          <Button variant="secondary" size="sm" className="mt-3" onClick={() => dashboard.refetch()}>
            重新加载概览
          </Button>
        </div>
      ) : (
        <section aria-label="资源库概览" className="mb-8 grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-4">
          <Stat
            label="资源分类"
            value={`${data.category_count} 类`}
            icon={<LayersIcon className="size-4" />}
            hint="已建立目录的分类数量"
          />
          <button
            type="button"
            onClick={() => navigate("/media")}
            className="sw-focus rounded-card text-left transition hover:-translate-y-px"
          >
            <Stat
              label="STRM 文件"
              value={data.strm_count.toLocaleString()}
              icon={<FilmIcon className="size-4" />}
              hint={`${data.media_library.path} · 点击管理媒体`}
              tone="info"
            />
          </button>
          {visible.map((category) => {
            const targetType = categoryToMediaType[category.key];
            const path = targetType ? `/media?media_type=${encodeURIComponent(targetType)}` : "/media";
            return (
              <button
                key={category.key}
                type="button"
                onClick={() => navigate(path)}
                className="sw-focus rounded-card text-left transition hover:-translate-y-px"
              >
                <Stat
                  label={category.label}
                  value={`${category.count.toLocaleString()} 部`}
                  hint="点击查看该分类媒体"
                />
              </button>
            );
          })}
        </section>
      )}

      <section aria-labelledby="scheduled-tasks-title">
        <SectionHeader
          id="scheduled-tasks-title"
          title="计划任务"
          desc="每项任务独立设置任务开关与执行时间"
          action={
            <span className="inline-flex items-center gap-1.5 rounded-full bg-fill px-2.5 py-1 text-2xs text-ink-faint">
              <StatusDot tone={hasActiveTasks ? "info" : "success"} pulse={hasActiveTasks} />
              {hasActiveTasks ? "高频刷新（2.5s）" : "空闲节能（30s）"}
            </span>
          }
        />
        {tasks.error ? (
          <Alert tone="danger">{(tasks.error as Error).message}</Alert>
        ) : (
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
            {(tasks.data || []).map((task) => (
              <TaskCard key={task.key} task={task} />
            ))}
          </div>
        )}
      </section>

      <ResourceMatchAuditSection audit={audit.data} error={audit.error as Error | null} />

      {confirmRegenerate && (
        <ConfirmModal
          title="确认全量重建媒体库目录？"
          desc="重新扫描数据库并生成 STRM / NFO / 海报结构"
          confirmLabel="开始重建"
          tone="warning"
          pending={regenerate.isPending}
          error={(regenerate.error as Error | null)?.message}
          onClose={() => setConfirmRegenerate(false)}
          onConfirm={() => regenerate.mutate()}
        >
          该操作会重新校准媒体库目录中的 STRM 与 NFO 文件，并在完成后触发 Emby 刷新；不会删除网盘上的原始视频文件。大型媒体库可能需要数十秒。
        </ConfirmModal>
      )}
    </div>
  );
}

function ResourceMatchAuditSection({
  audit,
  error,
}: {
  audit?: ResourceMatchAudit;
  error: Error | null;
}) {
  const client = useQueryClient();
  const toast = useToast();
  const [showReport, setShowReport] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [confirmOpen, setConfirmOpen] = useState(false);

  const active = audit?.status === "queued" || audit?.status === "running";
  const findings = audit?.findings || [];
  const findingsKey = findings.map((f) => f.id).join(",");

  useEffect(() => {
    setSelectedIds(findings.map((f) => f.id));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [findingsKey]);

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
      toast.success("已提交审计修复任务", `将重新入队补搜 ${selectedIds.length} 条已选记录。`);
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
  const report = audit?.report;
  const canRepair = !active && findings.length > 0 && !audit?.repair;

  const toggleFinding = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  };

  return (
    <section className="mt-9" aria-labelledby="maintenance-title">
      <SectionHeader
        id="maintenance-title"
        title="数据维护"
        desc="需要人工确认的全库校验，不会进入日常调度"
        action={<Badge tone="outline">手动任务</Badge>}
      />
      {error ? (
        <Alert tone="danger">{error.message}</Alert>
      ) : (
        <article className="sw-card p-4 sm:p-5">
          <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div className="flex min-w-0 gap-3">
              <IconChip tone="warning">
                <WrenchIcon className="size-[1.05rem]" />
              </IconChip>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="text-sm font-semibold tracking-[-0.008em] text-ink">历史资源匹配审计</h3>
                  <TaskBadge status={active ? "running" : audit?.status || "idle"} />
                </div>
                <p className="mt-1 max-w-3xl text-xs leading-5 text-ink-faint">
                  检查已匹配来源的标题区域是否与媒体标题、TMDB 原名一致。扫描后可勾选剔除误报，再精准修复选中条目。
                </p>
              </div>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
              <MetricPill label="检查" value={report?.checked?.toLocaleString() || 0} />
              <MetricPill label="疑似" value={report?.suspects?.toLocaleString() || 0} tone="warning" />
              <MetricPill label="无法判断" value={report?.unknown?.toLocaleString() || 0} />
            </div>
          </div>

          <div className="mt-4 flex items-start gap-2 rounded-field bg-fill px-3 py-2.5 text-xs leading-5 text-ink-soft">
            <InfoIcon className="mt-0.5 size-3.5 shrink-0 text-ink-faint" />
            <span className="min-w-0">
              {audit?.phase || "扫描只读取数据库和本地搜索索引，不会下载、删除或修改资源。"}
            </span>
          </div>

          {findings.length > 0 && (
            <div className="mt-3 rounded-field border border-caution-line bg-caution-soft/50 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-medium text-caution-ink">
                  <AlertTriangleIcon className="size-3.5" />
                  发现 {findings.length.toLocaleString()} 条疑似错配（已选 {selectedIds.length} 条）
                </div>
                <div className="flex items-center gap-3">
                  {showReport && (
                    <button
                      type="button"
                      className="sw-focus rounded px-1 text-2xs font-medium text-caution-ink underline underline-offset-2"
                      onClick={() =>
                        setSelectedIds(selectedIds.length === findings.length ? [] : findings.map((f) => f.id))
                      }
                    >
                      {selectedIds.length === findings.length ? "取消全选" : "全选"}
                    </button>
                  )}
                  <button
                    type="button"
                    className="sw-focus rounded px-1 text-2xs font-medium text-caution-ink underline underline-offset-2 transition hover:opacity-75"
                    onClick={() => setShowReport((value) => !value)}
                  >
                    {showReport ? "收起明细" : "展开并勾选条目"}
                  </button>
                </div>
              </div>
              {showReport && (
                <ol className="mt-2.5 max-h-64 space-y-1.5 overflow-auto border-t border-caution-line pt-2.5">
                  {findings.slice(0, 100).map((finding) => {
                    const checked = selectedIds.includes(finding.id);
                    return (
                      <li key={finding.id} className="rounded-md bg-surface/90 px-2.5 py-2 text-2xs">
                        <label className="flex cursor-pointer items-start gap-2">
                          <input
                            type="checkbox"
                            className="mt-0.5 accent-accent"
                            checked={checked}
                            onChange={() => toggleFinding(finding.id)}
                          />
                          <span className="min-w-0 flex-1">
                            <span className="block font-medium text-ink">
                              {finding.title}
                              {finding.year ? ` (${finding.year})` : ""}
                            </span>
                            <span className="mt-0.5 block break-words text-ink-faint">
                              来源标题：{finding.indexed_title}
                            </span>
                          </span>
                        </label>
                      </li>
                    );
                  })}
                  {findings.length > 100 && (
                    <li className="text-2xs text-caution-ink">
                      仅展示前 100 条明细，其余已默认纳入已选集合。
                    </li>
                  )}
                  {report?.truncated && (
                    <li className="text-2xs text-caution-ink">报告超过单次展示上限，请分批审计后再修复。</li>
                  )}
                </ol>
              )}
            </div>
          )}

          {audit?.repair && (
            <div className="mt-3">
              <Alert tone="success">
                已将 {audit.repair.repaired.toLocaleString()} 条来源标记失效并重新放入资源补库队列。
                {audit.repair.skipped > 0 && ` 已跳过 ${audit.repair.skipped.toLocaleString()} 条已变化记录。`}
              </Alert>
            </div>
          )}

          {(audit?.last_error || interactionError) && (
            <div className="mt-3">
              <Alert tone="danger">
                {(interactionError as Error | null)?.message || audit?.last_error}
              </Alert>
            </div>
          )}

          <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3.5">
            <span className="inline-flex items-center gap-1.5 text-2xs text-ink-faint">
              <ClockIcon className="size-3.5" />
              {audit?.last_finished_at ? `上次完成：${formatDateTime(audit.last_finished_at)}` : "尚未运行"}
            </span>
            <div className="flex items-center gap-2">
              {canRepair && (
                <Button
                  variant="danger"
                  disabled={repair.isPending || selectedIds.length === 0}
                  loading={repair.isPending}
                  onClick={() => {
                    repair.reset();
                    setConfirmOpen(true);
                  }}
                >
                  <WrenchIcon className="size-3.5" />
                  修复已选（{selectedIds.length}）
                </Button>
              )}
              {active ? (
                <Button variant="danger" disabled={stop.isPending} loading={stop.isPending} onClick={() => stop.mutate()}>
                  <StopIcon className="size-3.5" />
                  {stop.isPending ? "正在停止…" : "停止扫描"}
                </Button>
              ) : (
                <Button
                  variant="primary"
                  disabled={scan.isPending || repair.isPending}
                  loading={scan.isPending}
                  onClick={() => scan.mutate()}
                >
                  <RadarIcon className="size-3.5" />
                  {scan.isPending ? "提交中…" : "开始扫描"}
                </Button>
              )}
            </div>
          </div>
        </article>
      )}

      {confirmOpen && (
        <ConfirmModal
          title="确认修复已选的疑似错误来源？"
          confirmLabel={`确认修复（${selectedIds.length} 条）`}
          tone="danger"
          pending={repair.isPending}
          error={(repair.error as Error | null)?.message}
          onClose={() => setConfirmOpen(false)}
          onConfirm={() => repair.mutate(selectedIds)}
        >
          将把已勾选的 {selectedIds.length.toLocaleString()} 条疑似错误来源标记为失效，并重新加入资源补库队列。不会删除网盘缓存文件。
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
      toast.success("已提交夸克缓存删除任务");
    },
  });

  const active = task.status === "queued" || task.status === "running";
  const stopping = active && task.stop_requested;
  const quarkCleanup = task.key === "quark_cache_cleanup";
  const cleanupResult = task.cache_cleanup?.result;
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
    <article className="sw-card flex min-h-[18.5rem] flex-col overflow-hidden">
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
        <div className="flex shrink-0 flex-col items-end gap-1.5">
          <Switch
            checked={enabled}
            disabled={toggle.isPending}
            label={`${task.label}任务开关`}
            onChange={changeEnabled}
          />
          <span className={`text-3xs uppercase tracking-eyebrow ${enabled ? "text-ink-faint" : "text-caution-ink"}`}>
            任务开关
          </span>
        </div>
      </div>

      <div className="flex min-h-0 flex-1 flex-col px-4">
        <div className="mb-2.5 flex items-center justify-between gap-3">
          <span className="truncate text-xs text-ink-soft">
            {task.status === "queued"
              ? "已排队，等待执行器领取"
              : task.phase || (enabled ? "等待下一次调度" : "任务开关已关闭，可手动运行")}
          </span>
          <span className="sw-num shrink-0 text-2xs text-ink-faint">
            {task.rate_per_hour ? `${task.rate_per_hour.toLocaleString()}/小时` : "—"}
          </span>
        </div>
        <Progress label="本次任务进度" completed={task.completed} total={task.total} tone="accent" active={active} />
        <div className="mt-2.5 flex flex-wrap gap-1.5">
          {!quarkCleanup && (
            <>
              <MetricPill label="成功" value={task.success_count.toLocaleString()} tone="success" />
              <MetricPill
                label="失败"
                value={task.failure_count.toLocaleString()}
                tone={task.failure_count ? "danger" : "default"}
              />
              <MetricPill label="剩余" value={formatDuration(task.eta_seconds)} />
            </>
          )}
          {quarkCleanup && (
            <>
              <MetricPill label="扫描" value={(cleanupResult?.scanned || 0).toLocaleString()} />
              <MetricPill label="候选" value={(cleanupResult?.candidates || 0).toLocaleString()} tone="warning" />
              <MetricPill label="删除" value={(cleanupResult?.deleted || 0).toLocaleString()} tone="success" />
              <MetricPill
                label="失败"
                value={(cleanupResult?.failed || 0).toLocaleString()}
                tone={cleanupResult?.failed ? "danger" : "default"}
              />
            </>
          )}
        </div>

        {task.resource_check && (
          <div className="mt-3 space-y-2 rounded-field bg-fill px-3 py-2.5">
            <p className="text-2xs leading-5 text-ink-soft">
              每次运行维护全库，中断后可续跑；补源后统一校准目录并清理孤儿入口。
              {task.resource_check.config.auto_repair ? "失效后自动补源" : "仅检查，不自动补源"}。
            </p>
            {task.resource_check.result && (
              <>
                <Progress
                  label="全库分享巡检"
                  completed={Math.min(
                    task.resource_check.result.cycle_checked_shares,
                    task.resource_check.result.share_total,
                  )}
                  total={task.resource_check.result.share_total}
                  tone="positive"
                  active={active}
                />
                <div className="flex flex-wrap gap-1.5">
                  <MetricPill
                    label="失效来源"
                    value={task.resource_check.result.invalid_sources.toLocaleString()}
                    tone="warning"
                  />
                  <MetricPill
                    label="失效副本"
                    value={task.resource_check.result.invalid_copies.toLocaleString()}
                    tone="warning"
                  />
                  <MetricPill
                    label="已安排补源"
                    value={task.resource_check.result.repair_queued.toLocaleString()}
                    tone="success"
                  />
                  <MetricPill label="待验证" value={task.resource_check.result.unknown.toLocaleString()} />
                </div>
              </>
            )}
          </div>
        )}

        {Boolean(task.stages?.length) && (
          <details className="mt-3 rounded-field border border-line px-3 py-2 text-xs">
            <summary className="sw-focus cursor-pointer py-1.5 text-ink-soft">查看各阶段结果</summary>
            <div className="mt-2 space-y-3">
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
                          重试此阶段
                        </Button>
                      )}
                    </div>
                  </div>
                  {stage.message && <p className="mt-1 break-words text-ink-faint">{stage.message}</p>}
                  {stage.summary?.pending !== undefined && (
                    <p className="mt-1 text-ink-faint">
                      待补源 {stage.summary.pending} 部 · 已保护 {stage.summary.protected || 0} 部 · 已清理{" "}
                      {stage.summary.removed || 0} 项
                    </p>
                  )}
                </div>
              ))}
            </div>
          </details>
        )}

        {task.catalog_update && (
          <p className="mt-3 text-2xs leading-5 text-ink-soft">
            {task.catalog_update.auto_catalog
              ? "自动新增入库已开启，按最高画质优先搜索。"
              : "自动新增入库已关闭；用户订阅和失效修复仍按需运行。"}
          </p>
        )}

        {quarkCleanup && cleanupResult && (
          <div className="mt-2.5 flex items-center justify-between rounded-field bg-fill px-3 py-2 text-2xs text-ink-soft">
            <span>{cleanupResult.dry_run ? "预计释放" : "实际释放"}</span>
            <span className="sw-num font-semibold text-ink">
              {formatBytes(
                cleanupResult.dry_run
                  ? cleanupResult.estimated_release_bytes
                  : cleanupResult.actual_release_bytes,
              )}
            </span>
          </div>
        )}

        <div className="mt-3 flex flex-1 flex-col justify-end">
          <dl className="grid grid-cols-2 gap-3 border-t border-line pb-1 pt-3 text-2xs">
            <div className="min-w-0">
              <dt className="flex items-center gap-1 text-ink-faint">
                <ClockIcon className="size-3" />
                上次完成
              </dt>
              <dd className="sw-num mt-0.5 truncate text-ink-soft">
                {formatDateTime(task.last_finished_at)}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="flex items-center gap-1 text-ink-faint">
                <CalendarIcon className="size-3" />
                下次运行
              </dt>
              <dd className="sw-num mt-0.5 truncate text-ink-soft">
                {enabled ? formatDateTime(task.next_run_at) : "任务开关已关闭"}
              </dd>
            </div>
          </dl>
        </div>
      </div>

      <div className="flex shrink-0 items-center justify-between gap-2 border-t border-line bg-fill/50 px-4 py-3">
        <div className="flex items-center gap-1.5">
          <Button variant="secondary" size="sm" onClick={() => setEditing(true)}>
            <PencilIcon className="size-3.5" />
            编辑
          </Button>
          <Button
            variant="ghost"
            size="sm"
            title={`查看「${task.label}」历史日志`}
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
            disabled={command.isPending || stopping || confirmCleanup.isPending}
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
            {command.isPending
              ? active
                ? "正在停止…"
                : "提交中…"
              : stopping
                ? "正在停止…"
                : active
                  ? "停止执行"
                  : ["failed", "partial", "interrupted"].includes(task.status)
                    ? "重试"
                    : quarkCleanup
                      ? "立即预览"
                      : "立即运行"}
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
          启用后，计划任务会按当前保留时间或宽限期规则自动删除夸克缓存副本（STRM 与媒体库条目不受影响）。
        </ConfirmModal>
      )}
      {confirmingCleanup && cleanupResult?.preview_token && (
        <CacheCleanupConfirmDialog
          candidates={cleanupResult.candidates}
          bytes={cleanupResult.estimated_release_bytes}
          pending={confirmCleanup.isPending}
          error={confirmCleanup.error as Error | null}
          onClose={() => {
            if (!confirmCleanup.isPending) setConfirmingCleanup(false);
          }}
          onConfirm={() =>
            confirmCleanup.mutate(cleanupResult.preview_token!, {
              onSuccess: () => setConfirmingCleanup(false),
            })
          }
        />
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
  const [cleanupMode, setCleanupMode] = useState<"time" | "after_playback">(
    task.cache_cleanup?.config.mode || "time",
  );
  const [retentionHours, setRetentionHours] = useState<24 | 72 | 168 | 720>(
    task.cache_cleanup?.config.retention_hours || 72,
  );
  const [graceHours, setGraceHours] = useState(
    task.cache_cleanup?.config.playback_grace_hours || 2,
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
  const formValid = Boolean(startAt) && cronValid && resourceValid;

  const save = useMutation({
    mutationFn: async () => {
      if (task.key === "quark_cache_cleanup") {
        const previous = task.cache_cleanup?.config;
        const cleanupChanged =
          !previous ||
          previous.mode !== cleanupMode ||
          previous.retention_hours !== retentionHours ||
          previous.playback_grace_hours !== graceHours;
        if (cleanupChanged) {
          await api("/api/v1/tasks/quark_cache_cleanup/cache-cleanup/config", {
            method: "PATCH",
            body: JSON.stringify({
              mode: cleanupMode,
              retention_hours: retentionHours,
              playback_grace_hours: graceHours,
            }),
          });
        }
      }
      return api(`/api/v1/tasks/${task.key}/schedule`, {
        method: "PATCH",
        body: JSON.stringify({
          schedule_type: scheduleType,
          schedule_start_at: toShanghaiIso(startAt),
          cron_expression: scheduleType === "cron" ? cronExpression.trim().replace(/\s+/g, " ") : null,
          ...(task.key === "resource_availability" ? { resource_check: resourceConfig } : {}),
          ...(task.key === "tmdb_sync" ? { auto_catalog: autoCatalog } : {}),
        }),
      });
    },
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["tasks"] });
      toast.success(`「${task.label}」计划已保存`);
      onClose();
    },
  });

  const visual = taskVisual(task.key);
  const VisualIcon = visual.icon;

  return (
    <Modal
      eyebrow="计划任务"
      title={`编辑「${task.label}」`}
      desc="设置首次生效时间与后续重复规则"
      icon={<VisualIcon className="size-[1.05rem]" />}
      tone={visual.tone}
      onClose={onClose}
      footer={
        <div className="flex items-center justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            取消
          </Button>
          <Button disabled={!formValid || save.isPending} loading={save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? "保存中…" : "保存计划"}
          </Button>
        </div>
      }
    >
      <div className="space-y-5">
        {task.key === "resource_availability" && (
          <fieldset className="space-y-4 rounded-card border border-line bg-fill/60 p-4">
            <legend className="px-1 text-sm font-semibold text-ink">巡检规则</legend>
            <p className="text-xs leading-5 text-ink-soft">
              每次运行检查全部分享，以及启用检查的已转存副本。分享链接去重，副本只读取少量文件头；中断后可从断点继续。补源保留原播放入口。
            </p>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="内部每批数量" htmlFor="resource-check-batch" hint="10–5000 个，默认 2000；每次仍扫描全库">
                <input
                  id="resource-check-batch"
                  type="number"
                  min={10}
                  max={5000}
                  step={1}
                  value={resourceConfig.batch_size}
                  onChange={(event) => setResourceConfig({ ...resourceConfig, batch_size: Number(event.target.value) })}
                  className={fieldClassLg}
                />
              </Field>
              <Field label="同时检查数量" htmlFor="resource-check-concurrency" hint="1–8 个，默认 3">
                <input
                  id="resource-check-concurrency"
                  type="number"
                  min={1}
                  max={8}
                  step={1}
                  value={resourceConfig.concurrency}
                  onChange={(event) => setResourceConfig({ ...resourceConfig, concurrency: Number(event.target.value) })}
                  className={fieldClassLg}
                />
              </Field>
            </div>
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
            {!resourceValid && <Alert tone="danger">请填写范围内的整数。</Alert>}
          </fieldset>
        )}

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
              关闭后仍同步榜单，并处理用户订阅与失效修复。入库继续按 4K 原盘优先，搜索后按画质逐档降级。
            </p>
          </fieldset>
        )}

        {task.key === "quark_cache_cleanup" && (
          <div className="rounded-card border border-line bg-fill/60 p-4">
            <div className="text-xs font-semibold uppercase tracking-eyebrow text-ink-faint">清理规则</div>
            <div className="mt-3 grid grid-cols-2 gap-2">
              {(
                [
                  ["time", "按时间清理"],
                  ["after_playback", "播放后清理"],
                ] as Array<["time" | "after_playback", string]>
              ).map(([value, label]) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={cleanupMode === value}
                  onClick={() => setCleanupMode(value)}
                  className={`sw-choice min-h-11 px-3 py-2 text-center text-sm font-medium ${
                    cleanupMode === value ? "is-active text-accent-ink" : "text-ink-soft"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            {cleanupMode === "time" ? (
              <Field label="保留时间" htmlFor={`cleanup-retention-${task.key}`} className="mt-3">
                <select
                  id={`cleanup-retention-${task.key}`}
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
              <Field label="最后播放后的宽限时间（小时）" htmlFor={`cleanup-grace-${task.key}`} className="mt-3">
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
            <p className="mt-2.5 text-2xs leading-4 text-ink-faint">
              只处理当前缓存根目录内、且没有正在转存的个人缓存副本。
            </p>
          </div>
        )}

        <div>
          <div className="text-xs font-semibold uppercase tracking-eyebrow text-ink-faint">起始日期与时间</div>
          <div className="mt-2.5 grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_10rem]">
            <Field label="日期" htmlFor={`task-start-date-${task.key}`}>
              <input
                id={`task-start-date-${task.key}`}
                type="date"
                value={startAtParts.date}
                onChange={(event) => setStartAtParts((current) => ({ ...current, date: event.target.value }))}
                className={`${fieldClassLg} sw-num`}
              />
            </Field>
            <Field label="时间" htmlFor={`task-start-time-${task.key}`}>
              <input
                id={`task-start-time-${task.key}`}
                type="time"
                step={60}
                value={startAtParts.time}
                onChange={(event) => setStartAtParts((current) => ({ ...current, time: event.target.value }))}
                className={`${fieldClassLg} sw-num`}
              />
            </Field>
          </div>
          <p className="mt-1.5 text-2xs text-ink-faint">
            服务端调度时区（Asia/Shanghai）；若起始时间已过，将从下一次符合规则的时间执行。
          </p>
        </div>

        <fieldset>
          <legend className="text-xs font-semibold uppercase tracking-eyebrow text-ink-faint">重复方式</legend>
          <div role="radiogroup" className="mt-2.5 grid grid-cols-2 gap-2">
            {(
              [
                ["daily", "每日重复", "每天同一时间"],
                ["weekly", "每周重复", "按所选星期"],
                ["monthly", "每月重复", "按所选日期"],
                ["cron", "自定义", "使用 Cron 表达式"],
              ] as Array<[ScheduleType, string, string]>
            ).map(([value, label, detail]) => (
              <button
                key={value}
                type="button"
                role="radio"
                aria-checked={scheduleType === value}
                onClick={() => setScheduleType(value)}
                className={`sw-choice p-3 ${scheduleType === value ? "is-active" : ""}`}
              >
                <span className={`block text-sm font-medium ${scheduleType === value ? "text-accent-ink" : "text-ink"}`}>
                  {label}
                </span>
                <span className="mt-0.5 block text-2xs text-ink-faint">{detail}</span>
                {scheduleType === value && (
                  <span className="absolute right-2.5 top-2.5 size-1.5 rounded-full bg-accent" aria-hidden="true" />
                )}
              </button>
            ))}
          </div>
        </fieldset>

        {scheduleType === "cron" && (
          <Field
            label="Cron 表达式"
            htmlFor={`task-cron-${task.key}`}
            hint={
              <span className={cronValid ? "" : "text-critical-ink"}>
                {cronValid ? "格式：分钟 小时 日期 月份 星期，例如 0 */6 * * *" : "请输入标准的 5 段 Cron 表达式"}
              </span>
            }
          >
            {task.key === "resource_availability" && (
              <div className="mb-2 flex flex-wrap gap-2">
                {[
                  ["每小时", "0 * * * *"],
                  ["每 3 小时", "0 */3 * * *"],
                  ["每 6 小时", "0 */6 * * *"],
                ].map(([label, value]) => (
                  <Button key={value} variant="secondary" size="sm" onClick={() => setCronExpression(value)}>
                    {label}
                  </Button>
                ))}
              </div>
            )}
            <input
              id={`task-cron-${task.key}`}
              value={cronExpression}
              onChange={(event) => setCronExpression(event.target.value)}
              placeholder="0 */6 * * *"
              spellCheck={false}
              className={`${fieldClassLg} sw-field-mono ${cronValid ? "" : "border-critical-line"}`}
            />
          </Field>
        )}

        <div className="rounded-card border border-accent-line bg-accent-soft/50 px-3.5 py-3">
          <div className="text-2xs font-medium uppercase tracking-eyebrow text-accent-ink">当前规则预览</div>
          <div className="mt-1 flex items-start gap-2 text-sm font-medium text-ink">
            <CalendarIcon className="mt-0.5 size-4 shrink-0 text-accent" />
            <span>{schedulePreview(scheduleType, startAt, cronExpression)}</span>
          </div>
        </div>

        {save.error && <Alert tone="danger">{(save.error as Error).message}</Alert>}
      </div>
    </Modal>
  );
}

function CacheCleanupConfirmDialog({
  candidates,
  bytes,
  pending,
  error,
  onClose,
  onConfirm,
}: {
  candidates: number;
  bytes: number;
  pending: boolean;
  error: Error | null;
  onClose: () => void;
  onConfirm: () => void;
}) {
  return (
    <Modal
      role="alertdialog"
      size="sm"
      tone="danger"
      icon={<AlertTriangleIcon className="size-[1.05rem]" />}
      title="确认删除本次缓存候选？"
      onClose={onClose}
      footer={
        <div className="flex justify-end gap-2">
          <Button variant="secondary" disabled={pending} onClick={onClose}>
            取消
          </Button>
          <Button variant="danger" disabled={pending} loading={pending} onClick={onConfirm}>
            {pending ? "正在提交…" : "确认删除"}
          </Button>
        </div>
      }
    >
      <p className="text-sm leading-6 text-ink-soft">
        将重新校验并删除 dry-run 中的 {candidates.toLocaleString()} 个夸克个人缓存副本，预计释放 {formatBytes(bytes)}。STRM、NFO、图片和媒体条目不会被删除。
      </p>
      <div className="mt-4 grid grid-cols-2 gap-2">
        <div className="rounded-field bg-fill px-3 py-2.5">
          <div className="text-2xs text-ink-faint">候选副本</div>
          <div className="sw-num mt-0.5 text-base font-semibold text-ink">{candidates.toLocaleString()}</div>
        </div>
        <div className="rounded-field bg-fill px-3 py-2.5">
          <div className="text-2xs text-ink-faint">预计释放</div>
          <div className="sw-num mt-0.5 text-base font-semibold text-ink">{formatBytes(bytes)}</div>
        </div>
      </div>
      {error && (
        <div className="mt-4">
          <Alert tone="danger">{error.message}</Alert>
        </div>
      )}
    </Modal>
  );
}

function TaskBadge({ status }: { status: string }) {
  const config: Record<string, [string, Tone]> = {
    queued: ["等待执行", "info"],
    running: ["运行中", "info"],
    success: ["已完成", "success"],
    partial: ["部分完成", "warning"],
    skipped: ["已跳过", "default"],
    interrupted: ["已中断", "warning"],
    failed: ["失败", "danger"],
    paused: ["已暂停", "warning"],
    idle: ["等待中", "default"],
  };
  const [label, tone] = config[status] || [status, "default"];
  return (
    <Badge tone={tone} dot>
      {label}
    </Badge>
  );
}

function HealthIndicator({ data }: { data: Dash }) {
  const openlistOptional = data.openlist.optional !== false;
  const services = [
    {
      label: "后台任务 Worker",
      ok: Boolean(data.worker?.ok),
      fatal: !data.worker?.ok,
      optional: false,
      detail: data.worker
        ? `${data.worker.message}${data.worker.age_seconds !== null ? ` · ${data.worker.age_seconds} 秒前收到心跳` : ""}`
        : "尚未读取到 Worker 状态",
    },
    {
      label: "Emby",
      ok: data.emby.ok,
      fatal: !data.emby.ok,
      optional: false,
      detail: [data.emby.server_name, data.emby.version].filter(Boolean).join(" · ") || data.emby.message,
    },
    {
      label: "媒体库目录",
      ok: data.media_library.exists,
      fatal: !data.media_library.exists,
      optional: false,
      detail: data.media_library.path,
    },
    {
      label: "OpenList（可选）",
      ok: data.openlist.ok,
      fatal: !openlistOptional && !data.openlist.ok,
      optional: openlistOptional,
      detail: data.openlist.ok ? data.openlist.message : `${data.openlist.message}（若仅使用 Emby 直扫 STRM 可忽略）`,
    },
    {
      label: "WebDAV 挂载（可选）",
      ok: data.webdav_mount.has_content,
      fatal: false,
      optional: true,
      detail: data.webdav_mount.path,
    },
  ];
  const hasFatal = services.some((service) => service.fatal);

  return (
    <HoverPanel
      panelId="dashboard-health-details"
      label={hasFatal ? "核心服务存在异常，查看详情" : "核心服务运行正常，查看详情"}
      align="right"
      width="w-80"
      trigger={
        <span className="inline-flex min-h-8 items-center gap-2 rounded-full border border-line bg-surface px-3 text-xs font-medium text-ink-soft shadow-card transition hover:border-line-strong">
          <StatusDot tone={hasFatal ? "danger" : "success"} pulse={!hasFatal} />
          {hasFatal ? "服务存在异常" : "服务运行正常"}
        </span>
      }
    >
      <span className="mb-2.5 block text-2xs font-semibold uppercase tracking-eyebrow text-ink-faint">
        服务状态（20s 缓存探测）
      </span>
      <span className="grid gap-2.5">
        {services.map((service) => (
          <span key={service.label} className="flex items-start justify-between gap-3">
            <span className="min-w-0">
              <span className="block text-xs font-medium text-ink">{service.label}</span>
              <span className="mt-0.5 block break-all text-2xs font-normal leading-4 text-ink-faint">
                {service.detail}
              </span>
            </span>
            <Badge
              tone={service.fatal ? "danger" : service.ok ? "success" : service.optional ? "default" : "warning"}
              dot
            >
              {service.fatal ? "异常" : service.ok ? "正常" : service.optional ? "未启用" : "待检查"}
            </Badge>
          </span>
        ))}
      </span>
    </HoverPanel>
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
function toShanghaiIso(value: string) {
  return `${value}:00+08:00`;
}
function schedulePreview(type: ScheduleType, startAt: string, cronExpression: string) {
  if (!startAt) return "请选择起始日期与时间";
  const [datePart, timePart] = startAt.split("T");
  const date = new Date(`${startAt}:00+08:00`);
  if (type === "daily") return `从 ${datePart} 开始，每天 ${timePart} 执行`;
  if (type === "weekly") {
    const weekday = new Intl.DateTimeFormat("zh-CN", { weekday: "long", timeZone: "Asia/Shanghai" }).format(date);
    return `从 ${datePart} 开始，每${weekday} ${timePart} 执行`;
  }
  if (type === "monthly") return `从 ${datePart} 开始，每月 ${Number(datePart.slice(-2))} 日 ${timePart} 执行`;
  return cronExpression.trim() ? `从 ${datePart} 开始，按 ${cronExpression.trim()} 执行` : "请输入 Cron 表达式";
}
