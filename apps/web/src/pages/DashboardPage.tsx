import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatShortTime, isSafeInternalPath } from "../lib/format";
import { navigate } from "../lib/router";
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  HoverPanel,
  LoadingState,
  Progress,
  SectionHeader,
  StatusDot,
  type Tone,
} from "../components/ui";
import {
  CheckCircleIcon,
  ChevronRightIcon,
  ClockIcon,
  CrosshairIcon,
  FilmIcon,
  InboxIcon,
  LayersIcon,
  PlayIcon,
  ServerIcon,
  StopIcon,
} from "../components/icons";
import type { GlobalSummary } from "../components/Layout";
import { EmptyLibraryNotice, resolveEmptyLibraryStage } from "../components/EmptyLibraryBanner";
import { OnboardingWizard } from "../components/OnboardingWizard";
import { PosterCard, type PosterMediaItem } from "../components/PosterCard";
import { QuarkStorageCard } from "../components/QuarkStorageCard";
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

type TaskOverview = {
  key: string;
  label: string;
  status: string;
  stop_requested: boolean;
  phase?: string;
  completed: number;
  total: number;
  enabled: boolean;
  last_finished_at?: string;
};

type IncidentRow = {
  id: string;
  kind: string;
  severity: string;
  title: string;
  message: string;
  action_path: string | null;
  last_seen_at: string;
  occurrences: number;
};

const categoryToMediaType: Record<string, string> = {
  movie: "movie",
  series: "tv",
  variety: "tv",
  short_drama: "tv",
  anime: "anime",
  documentary: "documentary",
};

export default function DashboardPage() {
  const client = useQueryClient();
  const toast = useToast();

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

  const recentMedia = useQuery({
    queryKey: ["dashboard-recent-media"],
    queryFn: () =>
      api<{ items: PosterMediaItem[]; total: number }>(
        "/api/v1/media/items?status=active&sort=updated_desc&limit=12",
      ),
    staleTime: 30_000,
  });

  const tasks = useQuery({
    queryKey: ["tasks"],
    queryFn: () => api<TaskOverview[]>("/api/v1/tasks"),
    refetchInterval: (q) =>
      q.state.data?.some((t) => t.status === "queued" || t.status === "running") ? 3000 : 30_000,
  });

  const openIncidents = useQuery({
    queryKey: ["dashboard-open-incidents"],
    queryFn: () =>
      api<{ items: IncidentRow[]; total: number; open_count: number }>(
        "/api/v1/incidents?status=open&limit=4",
      ),
    staleTime: 20_000,
  });

  const refreshEmby = useMutation({
    mutationFn: () =>
      api<{ ok?: boolean; message?: string }>("/api/v1/system/emby/refresh", { method: "POST" }),
    onSuccess: (res) => {
      if (res.ok === false) toast.warning("Emby 刷新告警", res.message || "请检查 Emby 连接设置");
      else toast.success("已触发 Emby 媒体库刷新");
    },
    onError: (err: Error) => toast.error("刷新 Emby 失败", err.message),
  });

  const taskCmd = useMutation({
    mutationFn: ({ key, action }: { key: string; action: "run" | "stop" }) =>
      api(`/api/v1/tasks/${key}/${action}`, { method: "POST" }),
    onSuccess: (_, vars) => {
      client.invalidateQueries({ queryKey: ["tasks"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
      toast.info(vars.action === "run" ? "已启动任务" : "已请求停止任务");
    },
    onError: (err: Error) => toast.error("任务操作失败", err.message),
  });

  const data = dashboard.data;
  const visibleCategories = data ? data.categories.filter((c) => c.count > 0) : [];
  const totalTitles = visibleCategories.reduce((sum, c) => sum + c.count, 0);

  return (
    <div className="space-y-8">
      {/* 顶部影音管家主横幅 */}
      <section className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-display font-semibold text-ink">我的影音库</h1>
          <p className="mt-1 text-sm text-ink-soft">
            浏览最新入库影片、掌握自动任务进度与服务健康态
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button onClick={() => navigate("/directed-search")}>
            <CrosshairIcon className="size-4" />
            找新片 / 换源
          </Button>
          <Button
            variant="secondary"
            loading={refreshEmby.isPending}
            disabled={refreshEmby.isPending}
            onClick={() => refreshEmby.mutate()}
          >
            <ServerIcon className="size-3.5" />
            刷新 Emby
          </Button>
          {data && <HealthIndicator data={data} />}
        </div>
      </section>

      <OnboardingWizard forceHighlightQuark={Boolean(summary.data?.quark_cookie_expired)} />

      {/* 4 格精炼核心指标 + 分类快捷跳转 */}
      {dashboard.isLoading ? (
        <LoadingState label="正在读取影音库概览…" />
      ) : dashboard.error || !data ? (
        <div>
          <Alert tone="danger">
            资源库概览读取失败：{(dashboard.error as Error)?.message || "加载失败"}
          </Alert>
          <Button variant="secondary" size="sm" className="mt-3" onClick={() => dashboard.refetch()}>
            重新加载
          </Button>
        </div>
      ) : (
        <section className="space-y-3" aria-label="核心数据概览">
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            <KpiTile
              label="库内影视"
              value={totalTitles.toLocaleString()}
              unit="部"
              hint={`覆盖 ${data.category_count} 个分区`}
              icon={<FilmIcon className="size-4" />}
              tone="info"
              onClick={() => navigate("/media")}
            />
            <KpiTile
              label="播放入口 (STRM)"
              value={data.strm_count.toLocaleString()}
              hint={data.emby.ok ? `Emby ${data.emby.server_name || "已连接"}` : "点击管理片库"}
              icon={<LayersIcon className="size-4" />}
              onClick={() => navigate("/media")}
            />
            <KpiTile
              label="持续追更中"
              value={(summary.data?.watchlist_waiting_count ?? 0).toLocaleString()}
              unit="部"
              hint="后台自动定时补搜"
              icon={<ClockIcon className="size-4" />}
              onClick={() => navigate("/watchlist")}
            />
            <KpiTile
              label="待处理异常"
              value={(summary.data?.open_incidents_count ?? 0).toLocaleString()}
              unit="项"
              hint={
                (summary.data?.open_incidents_count ?? 0) > 0
                  ? "点击进入消息中心跟进"
                  : "当前运行平稳无告警"
              }
              icon={<InboxIcon className="size-4" />}
              tone={(summary.data?.open_incidents_count ?? 0) > 0 ? "danger" : "success"}
              onClick={() => navigate("/incidents")}
            />
          </div>

          <QuarkStorageCard variant="card" />

          {visibleCategories.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-2xs font-medium text-ink-faint">按分类浏览：</span>
              {visibleCategories.map((cat) => {
                const targetType = categoryToMediaType[cat.key];
                return (
                  <button
                    key={cat.key}
                    type="button"
                    onClick={() =>
                      navigate(targetType ? `/media?media_type=${encodeURIComponent(targetType)}` : "/media")
                    }
                    className="sw-focus inline-flex items-center gap-1.5 rounded-full border border-line bg-surface px-3 py-1 text-xs text-ink-soft shadow-card transition hover:border-accent-line hover:bg-accent-soft/40 hover:text-ink"
                  >
                    <span>{cat.label}</span>
                    <span className="sw-num font-semibold text-ink">{cat.count.toLocaleString()}</span>
                  </button>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* 主角区：最近入库与更新海报墙 */}
      <section aria-labelledby="recent-posters-title">
        <SectionHeader
          id="recent-posters-title"
          title="最近入库与更新"
          desc="点击海报可快速查看片源、画质诊断或替换单集"
          action={
            <Button variant="ghost" size="sm" onClick={() => navigate("/media")}>
              全部片库
              <ChevronRightIcon className="size-3.5" />
            </Button>
          }
        />
        {recentMedia.isLoading ? (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6">
            {Array.from({ length: 6 }).map((_, i) => (
              <div key={i} className="sw-card overflow-hidden">
                <div className="aspect-[2/3] animate-pulse bg-fill-strong/70" />
                <div className="space-y-1.5 p-2.5">
                  <div className="h-3 w-3/4 animate-pulse rounded bg-fill-strong" />
                  <div className="h-2.5 w-1/2 animate-pulse rounded bg-fill" />
                </div>
              </div>
            ))}
          </div>
        ) : recentMedia.data?.items.length ? (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6">
            {recentMedia.data.items.map((item) => (
              <PosterCard
                key={item.id}
                item={item}
                onClick={() => navigate(`/media?item=${encodeURIComponent(item.id)}`)}
              />
            ))}
          </div>
        ) : resolveEmptyLibraryStage(summary.data) !== "none" ? (
          <EmptyLibraryNotice summary={summary.data} context="dashboard" />
        ) : (
          <Card>
            <EmptyState
              icon={<FilmIcon className="size-5" />}
              title="片库还没有影片"
              desc="完成上方开箱配置后触发一次榜单同步，或直接通过定向搜索添加你想看的影视。"
              action={<Button onClick={() => navigate("/directed-search")}>去搜索第一部影片</Button>}
            />
          </Card>
        )}
      </section>

      {/* 底部双栏：自动化任务速览 + 待处理消息速览 */}
      <section className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card
          title="后台自动任务"
          desc="日常定时运转的核心引擎，点击右侧可调整详细排期与规则"
          action={
            <Button variant="ghost" size="sm" onClick={() => navigate("/automation")}>
              管理全部
              <ChevronRightIcon className="size-3.5" />
            </Button>
          }
          bodyClassName="divide-y divide-line p-0"
        >
          {tasks.isLoading ? (
            <div className="px-5">
              <LoadingState label="读取任务状态…" />
            </div>
          ) : (
            (tasks.data || []).map((task) => {
              const active = task.status === "queued" || task.status === "running";
              const stopping = active && task.stop_requested;
              const tone: Tone = active
                ? "info"
                : task.status === "failed"
                  ? "danger"
                  : ["partial", "interrupted"].includes(task.status)
                    ? "warning"
                    : task.status === "success"
                      ? "success"
                      : "default";
              return (
                <div key={task.key} className="space-y-2 px-4 py-3.5 sm:px-5">
                  <div className="flex items-center justify-between gap-3">
                    <div className="flex min-w-0 items-center gap-2.5">
                      <StatusDot tone={tone} pulse={active} />
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-sm font-medium text-ink">{task.label}</span>
                          {!task.enabled && <Badge tone="outline">已关闭自动调度</Badge>}
                        </div>
                        <p className="mt-0.5 truncate text-xs text-ink-faint">
                          {active
                            ? task.phase || "正在运行中…"
                            : task.last_finished_at
                              ? `上次完成：${formatShortTime(task.last_finished_at)}`
                              : "尚未运行"}
                        </p>
                      </div>
                    </div>
                    <Button
                      size="sm"
                      variant={active ? "danger" : "secondary"}
                      disabled={taskCmd.isPending || stopping}
                      loading={taskCmd.isPending && taskCmd.variables?.key === task.key}
                      onClick={() =>
                        taskCmd.mutate({ key: task.key, action: active ? "stop" : "run" })
                      }
                    >
                      {active ? <StopIcon className="size-3" /> : <PlayIcon className="size-3" />}
                      {active ? "停止" : task.key === "quark_cache_cleanup" ? "预览" : "运行"}
                    </Button>
                  </div>
                  {active && task.total > 0 && (
                    <Progress
                      label={task.phase || "执行进度"}
                      completed={task.completed}
                      total={task.total}
                      active
                    />
                  )}
                </div>
              );
            })
          )}
        </Card>

        <Card
          title="待处理提醒"
          desc="需要人工留意的凭据过期、播放异常或目录冲突"
          action={
            <Button variant="ghost" size="sm" onClick={() => navigate("/incidents")}>
              消息中心
              <ChevronRightIcon className="size-3.5" />
            </Button>
          }
          bodyClassName="p-0"
        >
          {openIncidents.isLoading ? (
            <div className="px-5">
              <LoadingState label="读取待处理提醒…" />
            </div>
          ) : openIncidents.data?.items.length ? (
            <div className="divide-y divide-line">
              {openIncidents.data.items.map((inc) => (
                <div key={inc.id} className="flex items-start justify-between gap-3 px-4 py-3.5 sm:px-5">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <StatusDot
                        tone={
                          ["critical", "error"].includes(inc.severity)
                            ? "danger"
                            : inc.severity === "warning"
                              ? "warning"
                              : "info"
                        }
                      />
                      <span className="truncate text-sm font-medium text-ink">{inc.title}</span>
                    </div>
                    <p className="mt-1 line-clamp-1 text-xs text-ink-faint">{inc.message}</p>
                    <span className="mt-1 block text-3xs text-ink-faint">
                      最近 {formatShortTime(inc.last_seen_at)} · 累计 {inc.occurrences} 次
                    </span>
                  </div>
                  {isSafeInternalPath(inc.action_path) && (
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => navigate(inc.action_path!)}
                    >
                      去处理
                    </Button>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <div className="flex flex-col items-center justify-center px-6 py-12 text-center">
              <span className="grid size-11 place-items-center rounded-panel bg-positive-soft text-positive-ink">
                <CheckCircleIcon className="size-5" />
              </span>
              <p className="mt-3 text-sm font-medium text-ink">系统一切运行平稳</p>
              <p className="mt-1 text-xs text-ink-faint">
                当前没有任何待处理异常或凭据告警，尽情观影吧。
              </p>
            </div>
          )}
        </Card>
      </section>
    </div>
  );
}

function KpiTile({
  label,
  value,
  unit,
  hint,
  icon,
  tone = "default",
  onClick,
}: {
  label: string;
  value: string;
  unit?: string;
  hint: string;
  icon: React.ReactNode;
  tone?: Tone;
  onClick: () => void;
}) {
  const colors: Record<Tone, string> = {
    default: "text-ink",
    info: "text-accent-ink",
    success: "text-positive-ink",
    warning: "text-caution-ink",
    danger: "text-critical-ink",
  };
  return (
    <button
      type="button"
      onClick={onClick}
      className="sw-card sw-card-interactive sw-focus flex flex-col justify-between px-4 py-4 text-left"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">{label}</span>
        <span className="text-ink-faint">{icon}</span>
      </div>
      <div className={`sw-num mt-2.5 flex items-baseline gap-1 text-2xl font-semibold leading-none ${colors[tone]}`}>
        <span>{value}</span>
        {unit && <span className="text-xs font-normal text-ink-faint">{unit}</span>}
      </div>
      <div className="mt-2 truncate text-2xs text-ink-faint">{hint}</div>
    </button>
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
        ? `${data.worker.message}${data.worker.age_seconds !== null ? ` · ${data.worker.age_seconds} 秒前心跳` : ""}`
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
      detail: data.openlist.ok ? data.openlist.message : `${data.openlist.message}（仅用 Emby 直扫时可忽略）`,
    },
    {
      label: "WebDAV 挂载（可选）",
      ok: data.webdav_mount.has_content,
      fatal: false,
      optional: true,
      detail: data.webdav_mount.path,
    },
  ];
  const hasFatal = services.some((s) => s.fatal);

  return (
    <HoverPanel
      panelId="home-health-details"
      label={hasFatal ? "服务存在异常，查看详情" : "核心服务运行正常，查看详情"}
      align="right"
      width="w-80"
      trigger={
        <span className="inline-flex min-h-9 items-center gap-2 rounded-full border border-line bg-surface px-3 text-xs font-medium text-ink-soft shadow-card transition hover:border-line-strong">
          <StatusDot tone={hasFatal ? "danger" : "success"} pulse={!hasFatal} />
          {hasFatal ? "服务存在异常" : "服务运行正常"}
        </span>
      }
    >
      <span className="mb-2.5 block text-2xs font-semibold uppercase tracking-eyebrow text-ink-faint">
        运行状态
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
