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

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1.55fr)_minmax(320px,0.75fr)]">
        <Card title="计划任务" action={<span className="text-2xs text-slate-400">每 5 秒更新</span>}>
          {tasks.error ? <Alert tone="danger">{(tasks.error as Error).message}</Alert> : (
            <div className="divide-y divide-border">{(tasks.data || []).map((task) => <TaskRow key={task.key} task={task} />)}</div>
          )}
        </Card>
        <Card title="服务状态">
          <div className="space-y-4">
            <ServiceRow label="OpenList" ok={data.openlist.ok} detail={data.openlist.message} />
            <ServiceRow label="Jellyfin" ok={data.emby.ok} detail={[data.emby.server_name, data.emby.version].filter(Boolean).join(" · ") || data.emby.message} />
            <ServiceRow label="媒体库目录" ok={data.media_library.exists} detail={data.media_library.path} />
            <ServiceRow label="WebDAV 挂载" ok={data.webdav_mount.has_content} detail={data.webdav_mount.path} />
          </div>
        </Card>
      </div>
    </div>
  );
}

function TaskRow({ task }: { task: Task }) {
  const client = useQueryClient();
  const command = useMutation({
    mutationFn: (action: string) => api(`/api/v1/tasks/${task.key}/${action}`, { method: "POST" }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["tasks"] }),
  });
  const running = task.status === "running";
  const cleanup = task.key === "catalog_cleanup";
  return (
    <div className="py-4 first:pt-0 last:pb-0">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium text-slate-900">{task.label}</span>
            <TaskBadge status={task.status} />
          </div>
          <div className="mt-1 text-xs text-slate-500">{task.phase || "等待调度"}</div>
          <div className="mt-3 space-y-2.5">
            {task.catalog && (
              <ProgressLine
                label="全量处理进度"
                completed={task.catalog.processed}
                total={task.catalog.total}
                color="bg-emerald-500"
              />
            )}
            {!task.catalog && (
              <ProgressLine
                label="本次任务进度"
                completed={task.completed}
                total={task.total}
                color="bg-blue-600"
              />
            )}
          </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-2xs text-slate-500">
            {!cleanup && <span className="text-emerald-600">成功 {task.success_count.toLocaleString()}</span>}
            {!cleanup && <span className="text-red-500">失败 {task.failure_count.toLocaleString()}</span>}
            {!cleanup && task.catalog && <span className="text-amber-600">未找到 {task.catalog.not_found.toLocaleString()}</span>}
            {!cleanup && <span>速度 {task.rate_per_hour ? `${task.rate_per_hour.toLocaleString()}/小时` : "—"}</span>}
            {!cleanup && <span>剩余 {formatDuration(task.eta_seconds)}</span>}
            {cleanup && <span>已清理 {task.success_count.toLocaleString()}</span>}
          </div>
          {task.catalog && (
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 rounded-md bg-slate-50 px-2.5 py-2 text-2xs text-slate-600">
              <span>匹配 {task.catalog.matched.toLocaleString()}</span>
              <span>未找到 {task.catalog.not_found.toLocaleString()}</span>
              <span>待处理 {task.catalog.pending.toLocaleString()}</span>
              <span>退避等待 {task.catalog.waiting_retry.toLocaleString()}</span>
              <span>待展开分享 {task.catalog.unresolved_shares.toLocaleString()}</span>
            </div>
          )}
          <div className="mt-1 text-2xs text-slate-400">上次完成 {formatTime(task.last_finished_at)} · 下次运行 {formatTime(task.next_run_at)}</div>
          {task.last_error && <div className="mt-2 text-xs text-red-600">{task.last_error}</div>}
        </div>
        <div className="flex shrink-0 gap-2">
          {task.status === "paused" ? (
            <Button variant="secondary" disabled={command.isPending} onClick={() => command.mutate("resume")}>继续</Button>
          ) : (
            <Button variant="secondary" disabled={command.isPending} onClick={() => command.mutate("pause")}>暂停</Button>
          )}
          <Button disabled={command.isPending || running} onClick={() => command.mutate(task.status === "failed" ? "retry" : "run")}>{task.status === "failed" ? "重试" : "立即运行"}</Button>
        </div>
      </div>
    </div>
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
function formatTime(value?: string) { return value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—"; }
function formatDuration(value?: number) { if (!value) return "—"; const h = Math.floor(value / 3600); const m = Math.ceil((value % 3600) / 60); return h ? `${h} 小时 ${m} 分` : `${m} 分钟`; }
