import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, PageHeader, Stat } from "../components/ui";

type Dash = {
  category_count: number;
  categories: Array<{ key: string; label: string; count: number }>;
  strm_count: number;
  openlist: { ok: boolean; message: string };
  emby: { ok: boolean; message: string; server_name?: string; version?: string };
  webdav_mount: { path: string; exists: boolean; has_content: boolean };
  media_library: { path: string; exists: boolean; strm_count: number };
};

type Task = {
  key: string; label: string; status: string; stop_requested: boolean; phase?: string; completed: number; total: number;
  success_count: number; failure_count: number; rate_per_hour?: number; eta_seconds?: number;
  last_error?: string; last_started_at?: string; last_finished_at?: string; next_run_at?: string;
  description: string; enabled: boolean; schedule_type: ScheduleType;
  schedule_start_at?: string | null; cron_expression?: string | null; timezone: string;
  catalog?: { total: number; matched: number; pending: number; not_found: number; processed: number; ready: number; unresolved_shares: number; waiting_retry: number };
  cache_cleanup?: {
    config: { mode: "time" | "after_playback"; retention_hours: 24 | 72 | 168 | 720; playback_grace_hours: number };
    result?: {
      dry_run: boolean; scanned: number; candidates: number; deleted: number; skipped: number; failed: number;
      skip_reasons: Record<string, number>; failure_reasons?: Record<string, number>;
      estimated_release_bytes: number; actual_release_bytes: number; cache_root: string; generated_at: string;
      preview_token?: string; preview_expires_at?: string;
    } | null;
  } | null;
};

type ScheduleType = "daily" | "weekly" | "monthly" | "cron";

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

type ResourceMatchFinding = {
  id: string;
  title: string;
  year?: number | null;
  media_type: string;
  indexed_title: string;
  reason: string;
};

export default function DashboardPage() {
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: () => api<Dash>("/api/v1/dashboard"), refetchInterval: 15000 });
  const tasks = useQuery({ queryKey: ["tasks"], queryFn: () => api<Task[]>("/api/v1/tasks"), refetchInterval: 5000 });
  const audit = useQuery({
    queryKey: ["resource-match-audit"],
    queryFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit"),
    refetchInterval: 5000,
  });

  if (dashboard.isLoading) return <div className="text-sm text-slate-500">正在读取资源库…</div>;
  if (dashboard.error || !dashboard.data) return <Alert tone="danger">{(dashboard.error as Error)?.message || "加载失败"}</Alert>;
  const data = dashboard.data;
  const visible = data.categories.filter((category) => category.count > 0);

  return (
    <div>
      <PageHeader
        title="仪表盘"
        action={<HealthIndicator data={data} />}
        desc="资源库概览与后台任务进度"
      />
      <div className="mb-4 grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-4">
        <Stat label="资源分类" value={`${data.category_count} 类`} />
        <Stat label="STRM 文件" value={data.strm_count.toLocaleString()} />
        {visible.map((category) => <Stat key={category.key} label={category.label} value={`${category.count.toLocaleString()} 部`} />)}
      </div>

      <section aria-labelledby="scheduled-tasks-title">
        <div className="mb-3 flex items-end justify-between gap-4">
          <div>
            <h2 id="scheduled-tasks-title" className="text-sm font-semibold text-slate-900">计划任务</h2>
            <p className="mt-0.5 text-xs text-slate-500">每项任务独立设置任务开关与执行时间</p>
          </div>
          <span className="shrink-0 text-2xs text-slate-400">每 5 秒更新</span>
        </div>
        {tasks.error ? <Alert tone="danger">{(tasks.error as Error).message}</Alert> : (
          <div className="grid grid-cols-1 items-start gap-3 md:grid-cols-2 xl:grid-cols-3">
            {(tasks.data || []).map((task) => <TaskCard key={task.key} task={task} />)}
          </div>
        )}
      </section>
      <ResourceMatchAudit audit={audit.data} error={audit.error as Error | null} />
    </div>
  );
}

function ResourceMatchAudit({ audit, error }: { audit?: ResourceMatchAudit; error: Error | null }) {
  const client = useQueryClient();
  const [showReport, setShowReport] = useState(false);
  const active = audit?.status === "queued" || audit?.status === "running";
  const findings = audit?.findings || [];
  const scan = useMutation({
    mutationFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit/scan", { method: "POST" }),
    onSuccess: (updated) => client.setQueryData(["resource-match-audit"], updated),
    onSettled: () => client.invalidateQueries({ queryKey: ["resource-match-audit"] }),
  });
  const repair = useMutation({
    mutationFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit/repair", {
      method: "POST",
      body: JSON.stringify({ confirm: true }),
    }),
    onSuccess: (updated) => client.setQueryData(["resource-match-audit"], updated),
    onSettled: () => client.invalidateQueries({ queryKey: ["resource-match-audit"] }),
  });
  const stop = useMutation({
    mutationFn: () => api<ResourceMatchAudit>("/api/v1/maintenance/resource-match-audit/stop", { method: "POST" }),
    onSuccess: (updated) => client.setQueryData(["resource-match-audit"], updated),
    onSettled: () => client.invalidateQueries({ queryKey: ["resource-match-audit"] }),
  });
  const interactionError = scan.error || repair.error || stop.error;
  const report = audit?.report;
  const canRepair = !active && findings.length > 0 && !audit?.repair;
  const confirmRepair = () => {
    if (!window.confirm(
      `将 ${findings.length.toLocaleString()} 条疑似错误来源标记失效并重新放入资源补库队列。不会删除缓存文件，是否继续？`,
    )) return;
    repair.mutate();
  };

  return (
    <section className="mt-7" aria-labelledby="maintenance-title">
      <div className="mb-3 flex items-end justify-between gap-4">
        <div>
          <h2 id="maintenance-title" className="text-sm font-semibold text-slate-900">数据维护</h2>
          <p className="mt-0.5 text-xs text-slate-500">需要人工确认的全库校验，不会进入日常调度</p>
        </div>
        <span className="shrink-0 text-2xs text-slate-400">手动任务</span>
      </div>
      {error ? <Alert tone="danger">{error.message}</Alert> : (
        <article className="rounded-xl border border-slate-200 bg-white p-4 shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
          <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div className="flex min-w-0 gap-3">
              <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-amber-50 text-amber-700">
                <WrenchIcon />
              </span>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="font-semibold tracking-tight text-slate-950">历史资源匹配审计</h3>
                  <TaskBadge status={active ? "running" : audit?.status || "idle"} />
                </div>
                <p className="mt-1 max-w-3xl text-xs leading-5 text-slate-500">
                  检查已匹配来源的标题区域是否与媒体标题、TMDB 原名一致。先扫描报告，再决定是否重新入队。
                </p>
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-2 text-2xs text-slate-500">
              <span>检查 {report?.checked?.toLocaleString() || 0}</span>
              <span className="text-amber-700">疑似 {report?.suspects?.toLocaleString() || 0}</span>
              <span>无法判断 {report?.unknown?.toLocaleString() || 0}</span>
            </div>
          </div>

          <div className="mt-4 rounded-lg bg-slate-50 px-3 py-2.5 text-xs text-slate-600">
            {audit?.phase || "扫描只读取数据库和本地搜索索引，不会下载、删除或修改资源。"}
          </div>

          {findings.length > 0 && (
            <div className="mt-3 rounded-lg border border-amber-100 bg-amber-50/60 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="text-xs font-medium text-amber-900">发现 {findings.length.toLocaleString()} 条待确认记录</div>
                <button
                  type="button"
                  className="text-2xs font-medium text-amber-800 underline underline-offset-2 hover:text-amber-950"
                  onClick={() => setShowReport((value) => !value)}
                >
                  {showReport ? "收起报告" : "查看报告"}
                </button>
              </div>
              {showReport && (
                <ol className="mt-2 max-h-56 space-y-2 overflow-auto border-t border-amber-200/70 pt-2">
                  {findings.slice(0, 50).map((finding) => (
                    <li key={finding.id} className="rounded-md bg-white/70 px-2.5 py-2 text-2xs text-slate-600">
                      <div className="font-medium text-slate-800">
                        {finding.title}{finding.year ? ` (${finding.year})` : ""}
                      </div>
                      <div className="mt-0.5 break-words text-slate-500">来源标题：{finding.indexed_title}</div>
                    </li>
                  ))}
                  {findings.length > 50 && <li className="text-2xs text-amber-800">仅展示前 50 条，修复会处理完整报告。</li>}
                  {report?.truncated && <li className="text-2xs text-amber-800">报告超过单次展示上限，请分批审计后再修复。</li>}
                </ol>
              )}
            </div>
          )}

          {audit?.repair && (
            <div className="mt-3 rounded-lg border border-emerald-100 bg-emerald-50 px-3 py-2.5 text-xs text-emerald-800">
              已将 {audit.repair.repaired.toLocaleString()} 条来源标记失效并重新放入资源补库队列；请让“资源补库”继续处理。
              {audit.repair.skipped > 0 && ` 已跳过 ${audit.repair.skipped.toLocaleString()} 条已变化记录。`}
            </div>
          )}

          {(audit?.last_error || interactionError) && (
            <div className="mt-3 rounded-lg border border-red-100 bg-red-50 px-2.5 py-2 text-xs text-red-700">
              {(interactionError as Error | null)?.message || audit?.last_error}
            </div>
          )}

          <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-3">
            <span className="text-2xs text-slate-400">
              {audit?.last_finished_at ? `上次完成：${formatTime(audit.last_finished_at)}` : "尚未运行"}
            </span>
            <div className="flex items-center gap-2">
              {canRepair && (
                <Button variant="danger" disabled={repair.isPending} onClick={confirmRepair}>
                  {repair.isPending ? "提交中…" : "执行修复"}
                </Button>
              )}
              {active ? (
                <Button variant="danger" disabled={stop.isPending} onClick={() => stop.mutate()}>
                  {stop.isPending ? "正在停止…" : "停止扫描"}
                </Button>
              ) : (
                <Button variant="primary" disabled={scan.isPending || repair.isPending} onClick={() => scan.mutate()}>
                  {scan.isPending ? "提交中…" : "开始扫描"}
                </Button>
              )}
            </div>
          </div>
        </article>
      )}
    </section>
  );
}

function TaskCard({ task }: { task: Task }) {
  const client = useQueryClient();
  const [enabled, setEnabled] = useState(task.enabled);
  const [editing, setEditing] = useState(false);

  useEffect(() => {
    setEnabled(task.enabled);
  }, [task.enabled]);

  const command = useMutation({
    mutationFn: (action: string) => api<Task>(`/api/v1/tasks/${task.key}/${action}`, { method: "POST" }),
    onSuccess: (updated: Task) => {
      client.setQueryData<Task[]>(["tasks"], (current) =>
        current?.map((row) => row.key === updated.key ? updated : row),
      );
      client.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
  const toggle = useMutation({
    mutationFn: (nextEnabled: boolean) => api(`/api/v1/tasks/${task.key}/schedule`, {
      method: "PATCH",
      body: JSON.stringify({
        enabled: nextEnabled,
        ...(task.key === "quark_cache_cleanup" && nextEnabled ? { confirm_destructive: true } : {}),
      }),
    }),
    onError: () => setEnabled(task.enabled),
    onSettled: () => client.invalidateQueries({ queryKey: ["tasks"] }),
  });
  const confirmCleanup = useMutation({
    mutationFn: (previewToken: string) => api<Task>("/api/v1/tasks/quark_cache_cleanup/cache-cleanup/confirm", {
      method: "POST",
      body: JSON.stringify({ preview_token: previewToken }),
    }),
    onSuccess: (updated: Task) => {
      client.setQueryData<Task[]>(["tasks"], (current) =>
        current?.map((row) => row.key === updated.key ? updated : row),
      );
      client.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
  const [confirmingCleanup, setConfirmingCleanup] = useState(false);

  const active = task.status === "queued" || task.status === "running";
  const stopping = active && task.stop_requested;
  const cleanup = task.key === "catalog_cleanup";
  const quarkCleanup = task.key === "quark_cache_cleanup";
  const cleanupResult = task.cache_cleanup?.result;
  const previewReady = Boolean(
    quarkCleanup
    && cleanupResult?.dry_run
    && cleanupResult.preview_token
    && cleanupResult.candidates > 0
    && (!cleanupResult.preview_expires_at || new Date(cleanupResult.preview_expires_at).getTime() > Date.now())
  );
  const interactionError = toggle.error || command.error || confirmCleanup.error;

  const changeEnabled = () => {
    const nextEnabled = !enabled;
    if (
      quarkCleanup
      && nextEnabled
      && !window.confirm("启用后，计划任务会按当前规则实际删除夸克缓存副本。确认启用吗？")
    ) return;
    setEnabled(nextEnabled);
    toggle.mutate(nextEnabled);
  };

  return (
    <article className="flex h-[293px] flex-col rounded-xl border border-slate-200 bg-white p-4 shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
      <div className="flex items-start gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-semibold tracking-tight text-slate-950">{task.label}</h3>
            <TaskBadge status={task.status} />
          </div>
          <p className="mt-1 line-clamp-2 text-xs leading-5 text-slate-500">{task.description}</p>
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1">
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            aria-label={`${task.label}任务开关`}
            disabled={toggle.isPending}
            onClick={changeEnabled}
            className={`source-toggle ${enabled ? "is-on" : ""}`}
          >
            <span aria-hidden="true" />
          </button>
          <div className="flex items-center gap-1">
            {task.key === "catalog_supplement" && (
              <span className="group relative inline-flex">
                <button
                  type="button"
                  aria-label="查看资源补库任务开关说明"
                  aria-describedby="catalog-supplement-switch-hint"
                  className="inline-flex size-5 cursor-help items-center justify-center rounded-full text-amber-600 outline-none transition hover:bg-amber-50 hover:text-amber-700 focus-visible:ring-2 focus-visible:ring-amber-400 focus-visible:ring-offset-1"
                >
                  <InfoIcon />
                </button>
                <span
                  id="catalog-supplement-switch-hint"
                  role="tooltip"
                  className="pointer-events-none absolute right-0 top-full z-30 mt-1.5 w-52 rounded-lg bg-slate-950 px-3 py-2 text-left text-2xs leading-4 text-white opacity-0 shadow-lg transition-opacity group-hover:opacity-100 group-focus-within:opacity-100"
                >
                  关闭后仍可被热门影视同步任务触发。
                </span>
              </span>
            )}
            <span className={`text-2xs ${enabled ? "text-slate-500" : "text-amber-700"}`}>
              任务开关
            </span>
          </div>
        </div>
      </div>

      <div className="mt-3">
        <div className="mb-2 flex items-center justify-between gap-3">
          <span className="truncate text-xs text-slate-500">
            {task.phase || (enabled ? "等待下一次调度" : "任务开关已关闭，可手动运行")}
          </span>
          <span className="shrink-0 text-2xs tabular-nums text-slate-400">
            {task.rate_per_hour ? `${task.rate_per_hour.toLocaleString()}/小时` : "—"}
          </span>
        </div>
        {task.catalog ? (
          <ProgressLine label="全量处理进度" completed={task.catalog.processed} total={task.catalog.total} color="bg-emerald-500" />
        ) : (
          <ProgressLine label="本次任务进度" completed={task.completed} total={task.total} color="bg-blue-600" />
        )}
        <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-2xs text-slate-500">
          {!cleanup && !quarkCleanup && <span className="text-emerald-700">成功 {task.success_count.toLocaleString()}</span>}
          {!cleanup && !quarkCleanup && <span className="text-red-600">失败 {task.failure_count.toLocaleString()}</span>}
          {!cleanup && !quarkCleanup && <span>剩余 {formatDuration(task.eta_seconds)}</span>}
          {cleanup && <span>已清理 {task.success_count.toLocaleString()}</span>}
          {cleanup && <span className="text-red-600">失败 {task.failure_count.toLocaleString()}</span>}
          {quarkCleanup && <span>扫描 {(cleanupResult?.scanned || 0).toLocaleString()}</span>}
          {quarkCleanup && <span className="text-amber-700">候选 {(cleanupResult?.candidates || 0).toLocaleString()}</span>}
          {quarkCleanup && <span className="text-emerald-700">删除 {(cleanupResult?.deleted || 0).toLocaleString()}</span>}
          {quarkCleanup && <span className="text-red-600">失败 {(cleanupResult?.failed || 0).toLocaleString()}</span>}
        </div>
        {quarkCleanup && cleanupResult && (
          <div className="mt-2 flex items-center justify-between rounded-lg bg-slate-50 px-3 py-2 text-2xs text-slate-600">
            <span>{cleanupResult.dry_run ? "预计释放" : "实际释放"}</span>
            <span className="font-medium tabular-nums text-slate-800">
              {formatBytes(cleanupResult.dry_run ? cleanupResult.estimated_release_bytes : cleanupResult.actual_release_bytes)}
            </span>
          </div>
        )}
        {task.catalog && (
          <div className="mt-2 grid grid-cols-4 gap-2 rounded-lg bg-slate-50 px-3 py-2 text-center text-2xs text-slate-600">
            <span>匹配 {task.catalog.matched.toLocaleString()}</span>
            <span>未找到 {task.catalog.not_found.toLocaleString()}</span>
            <span>待处理 {task.catalog.ready.toLocaleString()}</span>
            <span>等待重试 {task.catalog.waiting_retry.toLocaleString()}</span>
          </div>
        )}
        <dl className="mt-3 grid grid-cols-2 gap-3 border-t border-slate-100 pt-2.5 text-2xs">
          <div>
            <dt className="text-slate-400">上次完成</dt>
            <dd className="mt-0.5 text-slate-600">{formatTime(task.last_finished_at)}</dd>
          </div>
          <div>
            <dt className="text-slate-400">下次运行</dt>
            <dd className="mt-0.5 text-slate-600">{enabled ? formatTime(task.next_run_at) : "任务开关已关闭"}</dd>
          </div>
        </dl>
      </div>

      <div className="mt-auto pt-3">
        {(task.last_error || interactionError) && (
          <div className="mb-3 max-h-16 overflow-auto rounded-lg border border-red-100 bg-red-50 px-2.5 py-2 text-xs text-red-700">
            {(interactionError as Error | null)?.message || task.last_error}
          </div>
        )}
        <div className="flex items-center justify-between border-t border-slate-100 pt-3">
          <Button variant="secondary" onClick={() => setEditing(true)}>
            <EditIcon />
            编辑
          </Button>
          <div className="flex items-center gap-2">
            {previewReady && !active && (
              <Button variant="danger" disabled={confirmCleanup.isPending} onClick={() => setConfirmingCleanup(true)}>
                确认删除
              </Button>
            )}
            <Button
              variant={active ? "danger" : "primary"}
              disabled={command.isPending || stopping || confirmCleanup.isPending}
              onClick={() => command.mutate(active ? "stop" : task.status === "failed" ? "retry" : "run")}
            >
              {command.isPending
                ? active ? "正在停止…" : "提交中…"
                : stopping ? "正在停止…"
                : active ? "停止执行"
                : task.status === "failed" ? "重试" : quarkCleanup ? "立即预览" : "立即运行"}
            </Button>
          </div>
        </div>
      </div>
      {editing && <TaskScheduleDialog task={task} onClose={() => setEditing(false)} />}
      {confirmingCleanup && cleanupResult?.preview_token && (
        <CacheCleanupConfirmDialog
          candidates={cleanupResult.candidates}
          bytes={cleanupResult.estimated_release_bytes}
          pending={confirmCleanup.isPending}
          error={confirmCleanup.error as Error | null}
          onClose={() => setConfirmingCleanup(false)}
          onConfirm={() => confirmCleanup.mutate(cleanupResult.preview_token!, {
            onSuccess: () => setConfirmingCleanup(false),
          })}
        />
      )}
    </article>
  );
}

function TaskScheduleDialog({ task, onClose }: { task: Task; onClose: () => void }) {
  const client = useQueryClient();
  const [scheduleType, setScheduleType] = useState<ScheduleType>(task.schedule_type);
  const [startAtParts, setStartAtParts] = useState(() => {
    const [date, time] = toShanghaiDateTimeInput(task.schedule_start_at).split("T");
    return { date, time };
  });
  const startAt = startAtParts.date && startAtParts.time ? `${startAtParts.date}T${startAtParts.time}` : "";
  const [cronExpression, setCronExpression] = useState(task.cron_expression || "");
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
  const formValid = Boolean(startAt) && cronValid;

  useEffect(() => {
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [onClose]);

  const save = useMutation({
    mutationFn: async () => {
      if (task.key === "quark_cache_cleanup") {
        await api("/api/v1/tasks/quark_cache_cleanup/cache-cleanup/config", {
          method: "PATCH",
          body: JSON.stringify({
            mode: cleanupMode,
            retention_hours: retentionHours,
            playback_grace_hours: graceHours,
          }),
        });
      }
      return api(`/api/v1/tasks/${task.key}/schedule`, {
        method: "PATCH",
        body: JSON.stringify({
          schedule_type: scheduleType,
          schedule_start_at: toShanghaiIso(startAt),
          cron_expression: scheduleType === "cron" ? cronExpression.trim().replace(/\s+/g, " ") : null,
        }),
      });
    },
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["tasks"] });
      onClose();
    },
  });

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/35 p-0 backdrop-blur-[2px] sm:items-center sm:p-6"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        role="dialog"
        aria-modal="true"
        aria-labelledby={`task-dialog-title-${task.key}`}
        className="max-h-[92vh] w-full overflow-y-auto rounded-t-2xl border border-white/70 bg-white shadow-2xl sm:max-w-lg sm:rounded-2xl"
      >
        <div className="flex items-start justify-between border-b border-slate-100 px-5 py-4">
          <div>
            <div className="text-2xs font-medium uppercase tracking-[0.16em] text-blue-600">计划任务</div>
            <h3 id={`task-dialog-title-${task.key}`} className="mt-1 text-lg font-semibold tracking-tight text-slate-950">
              编辑「{task.label}」
            </h3>
            <p className="mt-1 text-xs text-slate-500">设置首次生效时间与后续重复规则</p>
          </div>
          <button
            type="button"
            aria-label="关闭编辑窗口"
            onClick={onClose}
            className="grid h-9 w-9 shrink-0 cursor-pointer place-items-center rounded-full text-slate-400 transition hover:bg-slate-100 hover:text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-200"
          >
            <CloseIcon />
          </button>
        </div>

        <div className="space-y-5 px-5 py-5">
          {task.key === "quark_cache_cleanup" && (
            <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4">
              <div className="text-sm font-medium text-slate-800">清理规则</div>
              <div className="mt-3 grid grid-cols-2 gap-2">
                {([[
                  "time", "按时间清理",
                ], [
                  "after_playback", "播放后清理",
                ]] as Array<["time" | "after_playback", string]>).map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    aria-pressed={cleanupMode === value}
                    onClick={() => setCleanupMode(value)}
                    className={`min-h-11 cursor-pointer rounded-xl border px-3 text-sm font-medium transition ${
                      cleanupMode === value
                        ? "border-blue-500 bg-blue-50 text-blue-700"
                        : "border-slate-200 bg-white text-slate-700 hover:border-slate-300"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {cleanupMode === "time" ? (
                <label className="mt-3 block text-xs text-slate-500">
                  保留时间
                  <select
                    value={retentionHours}
                    onChange={(event) => setRetentionHours(Number(event.target.value) as 24 | 72 | 168 | 720)}
                    className="mt-1.5 min-h-11 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm text-slate-900 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
                  >
                    <option value={24}>24 小时</option>
                    <option value={72}>72 小时</option>
                    <option value={168}>7 天</option>
                    <option value={720}>30 天</option>
                  </select>
                </label>
              ) : (
                <label className="mt-3 block text-xs text-slate-500">
                  最后播放后的宽限时间（小时）
                  <input
                    type="number"
                    min={1}
                    max={168}
                    value={graceHours}
                    onChange={(event) => setGraceHours(Math.max(1, Math.min(168, Number(event.target.value) || 1)))}
                    className="mt-1.5 min-h-11 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm text-slate-900 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
                  />
                </label>
              )}
              <p className="mt-2 text-2xs leading-4 text-slate-500">
                只处理当前缓存根目录内、且没有正在转存的个人缓存副本。
              </p>
            </div>
          )}
          <div>
            <div className="text-sm font-medium text-slate-800">起始日期与时间</div>
            <div className="mt-2 grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_10rem]">
              <label htmlFor={`task-start-date-${task.key}`} className="block">
                <span className="mb-1.5 block text-xs text-slate-500">日期</span>
                <input
                  id={`task-start-date-${task.key}`}
                  type="date"
                  value={startAtParts.date}
                  onChange={(event) => setStartAtParts((current) => ({ ...current, date: event.target.value }))}
                  className="min-h-11 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm tabular-nums text-slate-900 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
                />
              </label>
              <label htmlFor={`task-start-time-${task.key}`} className="block">
                <span className="mb-1.5 block text-xs text-slate-500">时间</span>
                <input
                  id={`task-start-time-${task.key}`}
                  type="time"
                  step={60}
                  value={startAtParts.time}
                  onChange={(event) => setStartAtParts((current) => ({ ...current, time: event.target.value }))}
                  className="min-h-11 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm tabular-nums text-slate-900 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
                />
              </label>
            </div>
            <p className="mt-1.5 text-2xs text-slate-400">
              北京时间；如果起始时间已过去，将从下一次符合规则的时间执行。
            </p>
          </div>

          <fieldset>
            <legend className="text-sm font-medium text-slate-800">重复方式</legend>
            <div role="radiogroup" className="mt-2 grid grid-cols-2 gap-2">
              {([
                ["daily", "每日重复", "每天同一时间"],
                ["weekly", "每周重复", "按所选星期"],
                ["monthly", "每月重复", "按所选日期"],
                ["cron", "自定义", "使用 Cron 表达式"],
              ] as Array<[ScheduleType, string, string]>).map(([value, label, detail]) => (
                <button
                  key={value}
                  type="button"
                  role="radio"
                  aria-checked={scheduleType === value}
                  onClick={() => setScheduleType(value)}
                  className={`cursor-pointer rounded-xl border p-3 text-left transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-200 ${
                    scheduleType === value
                      ? "border-blue-500 bg-blue-50/70 shadow-[0_0_0_1px_rgba(37,99,235,0.08)]"
                      : "border-slate-200 bg-white hover:border-slate-300 hover:bg-slate-50"
                  }`}
                >
                  <span className={`block text-sm font-medium ${scheduleType === value ? "text-blue-700" : "text-slate-800"}`}>{label}</span>
                  <span className="mt-0.5 block text-2xs text-slate-400">{detail}</span>
                </button>
              ))}
            </div>
          </fieldset>

          {scheduleType === "cron" && (
            <div>
              <label htmlFor={`task-cron-${task.key}`} className="text-sm font-medium text-slate-800">
                Cron 表达式
              </label>
              <input
                id={`task-cron-${task.key}`}
                value={cronExpression}
                onChange={(event) => setCronExpression(event.target.value)}
                placeholder="0 */6 * * *"
                spellCheck={false}
                className="mt-2 min-h-11 w-full rounded-xl border border-slate-200 bg-slate-950 px-3 font-mono text-sm text-slate-50 outline-none transition placeholder:text-slate-500 focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
              />
              <div className={`mt-1.5 text-2xs ${cronValid ? "text-slate-400" : "text-red-600"}`}>
                {cronValid ? "格式：分钟 小时 日期 月份 星期，例如 0 */6 * * *" : "请输入标准的 5 段 Cron 表达式"}
              </div>
            </div>
          )}

          <div className="rounded-xl border border-slate-200 bg-slate-50 px-3.5 py-3">
            <div className="text-2xs font-medium uppercase tracking-wide text-slate-400">当前规则预览</div>
            <div className="mt-1 text-sm font-medium text-slate-800">{schedulePreview(scheduleType, startAt, cronExpression)}</div>
          </div>

          {save.error && <Alert tone="danger">{(save.error as Error).message}</Alert>}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-4">
          <Button variant="secondary" onClick={onClose}>取消</Button>
          <Button disabled={!formValid || save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? "保存中…" : "保存计划"}
          </Button>
        </div>
      </section>
    </div>,
    document.body,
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
  return createPortal(
    <div className="fixed inset-0 z-[60] flex items-end justify-center bg-slate-950/40 p-0 backdrop-blur-[2px] sm:items-center sm:p-6" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
      <section role="alertdialog" aria-modal="true" aria-labelledby="cache-cleanup-confirm-title" className="w-full rounded-t-2xl bg-white shadow-2xl sm:max-w-md sm:rounded-2xl">
        <div className="px-5 py-5">
          <div className="grid size-10 place-items-center rounded-full bg-red-50 text-red-600">
            <span aria-hidden="true" className="text-xl font-semibold">!</span>
          </div>
          <h3 id="cache-cleanup-confirm-title" className="mt-4 text-lg font-semibold tracking-tight text-slate-950">确认删除本次缓存候选？</h3>
          <p className="mt-2 text-sm leading-6 text-slate-600">
            将重新校验并删除 dry-run 中的 {candidates.toLocaleString()} 个夸克个人缓存副本，预计释放 {formatBytes(bytes)}。STRM、NFO、图片和媒体条目不会被删除。
          </p>
          {error && <div className="mt-3"><Alert tone="danger">{error.message}</Alert></div>}
        </div>
        <div className="flex justify-end gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-4">
          <Button variant="secondary" disabled={pending} onClick={onClose}>取消</Button>
          <Button variant="danger" disabled={pending} onClick={onConfirm}>{pending ? "正在提交…" : "确认删除"}</Button>
        </div>
      </section>
    </div>,
    document.body,
  );
}

function EditIcon() {
  return <svg aria-hidden="true" viewBox="0 0 20 20" fill="none" className="mr-1.5 h-4 w-4"><path d="M13.7 3.3a1.4 1.4 0 0 1 2 2L7.2 13.8l-3 .8.8-3 8.7-8.3Z" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" /><path d="m12.5 4.7 2.8 2.8" stroke="currentColor" strokeWidth="1.5" /></svg>;
}

function InfoIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 20 20" className="size-3.5" fill="none">
      <circle cx="10" cy="10" r="7.5" stroke="currentColor" strokeWidth="1.5" />
      <path d="M10 6.2v4.7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
      <circle cx="10" cy="13.8" r=".9" fill="currentColor" />
    </svg>
  );
}

function CloseIcon() {
  return <svg aria-hidden="true" viewBox="0 0 20 20" fill="none" className="h-5 w-5"><path d="m5 5 10 10M15 5 5 15" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>;
}

function ProgressLine({ label, completed, total, color }: { label: string; completed: number; total: number; color: string }) {
  const progress = total > 0 ? Math.min(100, Math.round(completed * 100 / total)) : 0;
  return (
    <div>
      <div className="mb-1 flex items-center justify-between gap-3 text-2xs text-slate-500">
        <span>{label}</span>
        <span className="tabular-nums text-slate-600">{completed.toLocaleString()} / {total.toLocaleString()} · {progress}%</span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-slate-100" aria-label={`${label} ${progress}%`}>
        <div className={`h-full rounded-full transition-[width] ${color}`} style={{ width: `${progress}%` }} />
      </div>
    </div>
  );
}

function TaskBadge({ status }: { status: string }) {
  const config: Record<string, [string, "default" | "success" | "warning" | "danger" | "info"]> = {
    queued: ["等待执行", "info"], running: ["运行中", "info"], success: ["已完成", "success"], failed: ["失败", "danger"], paused: ["已暂停", "warning"], idle: ["等待中", "default"],
  };
  const [label, tone] = config[status] || [status, "default"];
  return <Badge tone={tone}>{label}</Badge>;
}

function HealthIndicator({ data }: { data: Dash }) {
  const services = [
    { label: "OpenList", ok: data.openlist.ok, fatal: !data.openlist.ok, detail: data.openlist.message },
    {
      label: "Emby",
      ok: data.emby.ok,
      fatal: !data.emby.ok,
      detail: [data.emby.server_name, data.emby.version].filter(Boolean).join(" · ") || data.emby.message,
    },
    { label: "媒体库目录", ok: data.media_library.exists, fatal: !data.media_library.exists, detail: data.media_library.path },
    { label: "WebDAV 挂载", ok: data.webdav_mount.has_content, fatal: false, detail: data.webdav_mount.path },
  ];
  const hasFatal = services.some((service) => service.fatal);

  return (
    <span className="group relative inline-flex align-middle">
      <button
        type="button"
        aria-label={hasFatal ? "服务存在致命异常，查看详情" : "服务运行正常，查看详情"}
        aria-describedby="dashboard-health-details"
        className="relative grid size-8 cursor-help place-items-center rounded-full outline-none transition hover:bg-slate-100 focus-visible:ring-2 focus-visible:ring-blue-300"
      >
        <span className={`size-2.5 rounded-full ${hasFatal ? "bg-red-500" : "bg-emerald-500"}`} />
        {!hasFatal && <span className="absolute size-2.5 animate-ping rounded-full bg-emerald-400 opacity-30 motion-reduce:animate-none" />}
      </button>
      <span
        id="dashboard-health-details"
        role="tooltip"
        className="pointer-events-none absolute left-0 top-full z-40 mt-2 w-80 max-w-[calc(100vw-2rem)] translate-y-1 rounded-xl border border-slate-200 bg-white p-3 text-left opacity-0 shadow-xl transition group-hover:translate-y-0 group-hover:opacity-100 group-focus-within:translate-y-0 group-focus-within:opacity-100"
      >
        <span className="mb-2 block text-xs font-semibold text-slate-900">服务状态</span>
        <span className="grid gap-2.5">
          {services.map((service) => (
            <span key={service.label} className="flex items-start justify-between gap-3">
              <span className="min-w-0">
                <span className="block text-xs font-medium text-slate-700">{service.label}</span>
                <span className="mt-0.5 block break-all text-2xs font-normal leading-4 text-slate-400">{service.detail}</span>
              </span>
              <Badge tone={service.fatal ? "danger" : service.ok ? "success" : "warning"}>
                {service.fatal ? "异常" : service.ok ? "正常" : "待检查"}
              </Badge>
            </span>
          ))}
        </span>
      </span>
    </span>
  );
}
function WrenchIcon() {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-4 w-4" aria-hidden="true">
    <path d="M14.7 6.3a4.6 4.6 0 0 0-5.9 5.9L3.6 17.4a1.7 1.7 0 0 0 2.4 2.4l5.2-5.2a4.6 4.6 0 0 0 5.9-5.9l-2.8 2.8-2-2 2.4-3.2Z" />
  </svg>;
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
function toShanghaiIso(value: string) { return `${value}:00+08:00`; }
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
function formatTime(value?: string) { return value ? new Date(value).toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }) : "—"; }
function formatDuration(value?: number) { if (!value) return "—"; const h = Math.floor(value / 3600); const m = Math.ceil((value % 3600) / 60); return h ? `${h} 小时 ${m} 分` : `${m} 分钟`; }
function formatBytes(value?: number) {
  const bytes = Math.max(0, value || 0);
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let amount = bytes / 1024;
  let unit = units[0];
  for (let index = 1; index < units.length && amount >= 1024; index += 1) {
    amount /= 1024;
    unit = units[index];
  }
  return `${amount >= 10 ? amount.toFixed(1) : amount.toFixed(2)} ${unit}`;
}
