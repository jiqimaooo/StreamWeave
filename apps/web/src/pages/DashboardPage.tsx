import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, Card, PageHeader, Stat } from "../components/ui";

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
  key: string; label: string; status: string; phase?: string; completed: number; total: number;
  success_count: number; failure_count: number; rate_per_hour?: number; eta_seconds?: number;
  last_error?: string; last_started_at?: string; last_finished_at?: string; next_run_at?: string;
  description: string; enabled: boolean; schedule_type: "daily" | "interval";
  schedule_time?: string | null; interval_minutes?: number | null; timezone: string;
  catalog?: { total: number; matched: number; pending: number; not_found: number; processed: number; ready: number; unresolved_shares: number; waiting_retry: number };
};

export default function DashboardPage() {
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: () => api<Dash>("/api/v1/dashboard"), refetchInterval: 15000 });
  const tasks = useQuery({ queryKey: ["tasks"], queryFn: () => api<Task[]>("/api/v1/tasks"), refetchInterval: 5000 });

  if (dashboard.isLoading) return <div className="text-sm text-slate-500">正在读取资源库…</div>;
  if (dashboard.error || !dashboard.data) return <Alert tone="danger">{(dashboard.error as Error)?.message || "加载失败"}</Alert>;
  const data = dashboard.data;
  const visible = data.categories.filter((category) => category.count > 0);

  return (
    <div>
      <PageHeader title="仪表盘" desc="资源库概览、服务健康状态与后台任务进度" />
      <div className="mb-4 grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-4">
        <Stat label="资源分类" value={`${data.category_count} 类`} />
        <Stat label="STRM 文件" value={data.strm_count.toLocaleString()} />
        {visible.map((category) => <Stat key={category.key} label={category.label} value={`${category.count.toLocaleString()} 部`} />)}
      </div>

      <section aria-labelledby="scheduled-tasks-title">
        <div className="mb-3 flex items-end justify-between gap-4">
          <div>
            <h2 id="scheduled-tasks-title" className="text-sm font-semibold text-slate-900">计划任务</h2>
            <p className="mt-0.5 text-xs text-slate-500">每项任务独立控制自动调度与执行时间</p>
          </div>
          <span className="shrink-0 text-2xs text-slate-400">每 5 秒更新</span>
        </div>
        {tasks.error ? <Alert tone="danger">{(tasks.error as Error).message}</Alert> : (
          <div className="grid auto-rows-fr grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {(tasks.data || []).map((task) => <TaskCard key={task.key} task={task} />)}
          </div>
        )}
      </section>

      <div className="mt-4">
        <Card title="服务状态">
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <ServiceRow label="OpenList" ok={data.openlist.ok} detail={data.openlist.message} />
            <ServiceRow label="Emby" ok={data.emby.ok} detail={[data.emby.server_name, data.emby.version].filter(Boolean).join(" · ") || data.emby.message} />
            <ServiceRow label="媒体库目录" ok={data.media_library.exists} detail={data.media_library.path} />
            <ServiceRow label="WebDAV 挂载" ok={data.webdav_mount.has_content} detail={data.webdav_mount.path} />
          </div>
        </Card>
      </div>
    </div>
  );
}

function TaskCard({ task }: { task: Task }) {
  const client = useQueryClient();
  const [enabled, setEnabled] = useState(task.enabled);
  const serverScheduleValue = task.schedule_type === "daily"
    ? (task.schedule_time || "")
    : String(task.interval_minutes ?? "");
  const [scheduleValue, setScheduleValue] = useState(serverScheduleValue);
  const [scheduleDirty, setScheduleDirty] = useState(false);

  useEffect(() => {
    setEnabled(task.enabled);
  }, [task.enabled]);

  useEffect(() => {
    setScheduleValue(serverScheduleValue);
    setScheduleDirty(false);
  }, [serverScheduleValue]);

  const command = useMutation({
    mutationFn: (action: string) => api(`/api/v1/tasks/${task.key}/${action}`, { method: "POST" }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["tasks"] }),
  });
  const toggle = useMutation({
    mutationFn: (nextEnabled: boolean) => api(`/api/v1/tasks/${task.key}/schedule`, {
      method: "PATCH",
      body: JSON.stringify({ enabled: nextEnabled }),
    }),
    onError: () => setEnabled(task.enabled),
    onSettled: () => client.invalidateQueries({ queryKey: ["tasks"] }),
  });
  const schedule = useMutation({
    mutationFn: () => api(`/api/v1/tasks/${task.key}/schedule`, {
      method: "PATCH",
      body: JSON.stringify(task.schedule_type === "daily"
        ? { schedule_time: scheduleValue }
        : { interval_minutes: Number(scheduleValue) }),
    }),
    onSuccess: () => {
      setScheduleDirty(false);
      client.invalidateQueries({ queryKey: ["tasks"] });
    },
  });

  const running = task.status === "running";
  const cleanup = task.key === "catalog_cleanup";
  const intervalValue = Number(scheduleValue);
  const scheduleValid = task.schedule_type === "daily"
    ? /^([01]\d|2[0-3]):[0-5]\d$/.test(scheduleValue)
    : Number.isInteger(intervalValue) && intervalValue >= 5 && intervalValue <= 1440;
  const interactionError = toggle.error || schedule.error || command.error;

  const changeSchedule = (value: string) => {
    schedule.reset();
    setScheduleValue(value);
    setScheduleDirty(value !== serverScheduleValue);
  };
  const changeEnabled = () => {
    const nextEnabled = !enabled;
    setEnabled(nextEnabled);
    toggle.mutate(nextEnabled);
  };

  return (
    <article className="flex h-full min-h-[26rem] flex-col rounded-2xl border border-slate-200 bg-white p-4 shadow-[0_1px_2px_rgba(15,23,42,0.04),0_8px_24px_rgba(15,23,42,0.035)] sm:p-5">
      <div className="flex items-start gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-semibold tracking-tight text-slate-950">{task.label}</h3>
            <TaskBadge status={task.status} />
          </div>
          <p className="mt-1.5 line-clamp-2 min-h-9 text-xs leading-5 text-slate-500">{task.description}</p>
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1">
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            aria-label={`${task.label}自动调度`}
            disabled={toggle.isPending}
            onClick={changeEnabled}
            className={`source-toggle ${enabled ? "is-on" : ""}`}
          >
            <span aria-hidden="true" />
          </button>
          <span className={`text-2xs ${enabled ? "text-slate-500" : "text-amber-700"}`}>
            {enabled ? "自动调度" : "已关闭"}
          </span>
        </div>
      </div>

      <div className="mt-4">
        <div className="mb-3 flex items-center justify-between gap-3">
          <span className="truncate text-xs text-slate-500">
            {task.phase || (enabled ? "等待下一次调度" : "自动调度已关闭，可手动运行")}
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
          {!cleanup && <span className="text-emerald-700">成功 {task.success_count.toLocaleString()}</span>}
          {!cleanup && <span className="text-red-600">失败 {task.failure_count.toLocaleString()}</span>}
          {!cleanup && <span>剩余 {formatDuration(task.eta_seconds)}</span>}
          {cleanup && <span>已清理 {task.success_count.toLocaleString()}</span>}
          {cleanup && <span className="text-red-600">失败 {task.failure_count.toLocaleString()}</span>}
        </div>
        {task.catalog && (
          <div className="mt-3 grid grid-cols-2 gap-x-3 gap-y-1.5 rounded-xl bg-slate-50 px-3 py-2.5 text-2xs text-slate-600">
            <span>匹配 {task.catalog.matched.toLocaleString()}</span>
            <span>未找到 {task.catalog.not_found.toLocaleString()}</span>
            <span>待处理 {task.catalog.pending.toLocaleString()}</span>
            <span>退避等待 {task.catalog.waiting_retry.toLocaleString()}</span>
            <span className="col-span-2">待展开分享 {task.catalog.unresolved_shares.toLocaleString()}</span>
          </div>
        )}
        <dl className="mt-3 grid grid-cols-2 gap-3 border-t border-slate-100 pt-3 text-2xs">
          <div>
            <dt className="text-slate-400">上次完成</dt>
            <dd className="mt-0.5 text-slate-600">{formatTime(task.last_finished_at)}</dd>
          </div>
          <div>
            <dt className="text-slate-400">下次运行</dt>
            <dd className="mt-0.5 text-slate-600">{enabled ? formatTime(task.next_run_at) : "自动调度已关闭"}</dd>
          </div>
        </dl>
      </div>

      <div className="mt-auto pt-4">
        {(task.last_error || interactionError) && (
          <div className="mb-3 rounded-lg border border-red-100 bg-red-50 px-2.5 py-2 text-xs text-red-700">
            {(interactionError as Error | null)?.message || task.last_error}
          </div>
        )}
        <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-3">
          <div className="mb-2 flex items-center justify-between gap-3">
            <label htmlFor={`task-schedule-${task.key}`} className="text-xs font-medium text-slate-700">
              {task.schedule_type === "daily"
                ? "每日执行时刻"
                : task.key === "catalog_supplement"
                  ? "空闲检查间隔"
                  : "执行间隔"}
            </label>
            {scheduleDirty && <span className="text-2xs font-medium text-amber-700">未保存</span>}
          </div>
          <div className="flex items-center gap-2">
            {task.schedule_type === "daily" ? (
              <input
                id={`task-schedule-${task.key}`}
                type="time"
                value={scheduleValue}
                onChange={(event) => changeSchedule(event.target.value)}
                className="min-h-9 min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-2.5 text-sm tabular-nums text-slate-900 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
              />
            ) : (
              <div className="flex min-w-0 flex-1 items-center rounded-lg border border-slate-200 bg-white focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-100">
                <input
                  id={`task-schedule-${task.key}`}
                  type="number"
                  min={5}
                  max={1440}
                  step={1}
                  value={scheduleValue}
                  onChange={(event) => changeSchedule(event.target.value)}
                  className="min-h-9 min-w-0 flex-1 rounded-lg bg-transparent px-2.5 text-sm tabular-nums text-slate-900 outline-none"
                />
                <span className="pr-2.5 text-xs text-slate-400">分钟</span>
              </div>
            )}
            <Button
              variant="secondary"
              disabled={!scheduleDirty || !scheduleValid || schedule.isPending}
              onClick={() => schedule.mutate()}
              className="shrink-0"
            >
              {schedule.isPending ? "保存中…" : "保存时间"}
            </Button>
          </div>
          <div className={`mt-1.5 text-2xs ${scheduleDirty && !scheduleValid ? "text-red-600" : "text-slate-400"}`}>
            {scheduleDirty && !scheduleValid
              ? (task.schedule_type === "daily" ? "请输入合法的 HH:mm 时刻" : "间隔须为 5–1440 分钟")
              : `时区：${task.timezone || "Asia/Shanghai"}`}
          </div>
        </div>
        <div className="mt-3 flex justify-end">
          <Button
            disabled={command.isPending || running}
            onClick={() => command.mutate(task.status === "failed" ? "retry" : "run")}
          >
            {command.isPending ? "提交中…" : task.status === "failed" ? "重试" : "立即运行"}
          </Button>
        </div>
      </div>
    </article>
  );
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
    running: ["运行中", "info"], success: ["已完成", "success"], failed: ["失败", "danger"], paused: ["已暂停", "warning"], idle: ["等待中", "default"],
  };
  const [label, tone] = config[status] || [status, "default"];
  return <Badge tone={tone}>{label}</Badge>;
}

function ServiceRow({ label, ok, detail }: { label: string; ok: boolean; detail: string }) {
  return <div className="flex items-start justify-between gap-4"><div className="min-w-0"><div className="font-medium text-slate-900">{label}</div><div className="mt-0.5 break-all text-2xs text-slate-400">{detail}</div></div><Badge tone={ok ? "success" : "warning"}>{ok ? "正常" : "待检查"}</Badge></div>;
}
function formatTime(value?: string) { return value ? new Date(value).toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }) : "—"; }
function formatDuration(value?: number) { if (!value) return "—"; const h = Math.floor(value / 3600); const m = Math.ceil((value % 3600) / 60); return h ? `${h} 小时 ${m} 分` : `${m} 分钟`; }
