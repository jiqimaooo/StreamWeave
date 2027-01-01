import { FormEvent, useEffect, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatDateTime } from "../lib/format";
import {
  formatLogEventType,
  formatLogLevel,
  formatLogModule,
  formatLogTask,
  localizeLogMessage,
} from "../lib/logFormat";
import { navigate, useLocationSearch } from "../lib/router";
import {
  Alert,
  Badge,
  Button,
  Drawer,
  EmptyState,
  Field,
  fieldClass,
  IconChip,
  PageHeader,
  StatusDot,
  Switch,
  type Tone,
} from "../components/ui";
import {
  AlertCircleIcon,
  AlertTriangleIcon,
  ArrowDownIcon,
  FilterIcon,
  InfoIcon,
  RefreshIcon,
  ScrollTextIcon,
  SearchIcon,
} from "../components/icons";
import { useToast } from "../components/Toast";

type EventRow = {
  id: string;
  level: string;
  module: string;
  event_type: string;
  task_key?: string;
  message: string;
  detail?: string;
  created_at: string;
};
type EventPage = { items: EventRow[]; next_cursor?: { cursor_time: string; cursor_id: string } };
type FacetsResponse = {
  modules: string[];
  tasks: Array<{ key: string; label: string }>;
};
type Filters = {
  level: string;
  module: string;
  task_key: string;
  keyword: string;
  date_from: string;
  date_to: string;
};
const emptyFilters: Filters = {
  level: "",
  module: "",
  task_key: "",
  keyword: "",
  date_from: "",
  date_to: "",
};

function readFiltersFromSearch(search: string): Filters {
  const params = new URLSearchParams(search);
  return {
    level: params.get("level") || "",
    module: params.get("module") || "",
    task_key: params.get("task_key") || "",
    keyword: params.get("keyword") || "",
    date_from: params.get("date_from") || "",
    date_to: params.get("date_to") || "",
  };
}

export default function LogsPage({ embedded = false }: { embedded?: boolean } = {}) {
  const toast = useToast();
  const locationSearch = useLocationSearch();
  const [draft, setDraft] = useState<Filters>(() => readFiltersFromSearch(window.location.search));
  const [filters, setFilters] = useState<Filters>(() => readFiltersFromSearch(window.location.search));
  const [autoRefresh, setAutoRefresh] = useState(() => !readFiltersFromSearch(window.location.search).keyword);
  const [selected, setSelected] = useState<EventRow | null>(null);

  useEffect(() => {
    const parsed = readFiltersFromSearch(locationSearch);
    setDraft(parsed);
    setFilters(parsed);
    if (parsed.keyword || parsed.date_from || parsed.date_to) {
      setAutoRefresh(false);
    }
  }, [locationSearch]);

  const facets = useQuery({
    queryKey: ["system-event-facets"],
    queryFn: () => api<FacetsResponse>("/api/v1/system/events/facets"),
    staleTime: 60_000,
  });

  const query = useInfiniteQuery({
    queryKey: ["system-events", filters],
    initialPageParam: undefined as EventPage["next_cursor"],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ limit: "100" });
      Object.entries(filters).forEach(([key, value]) => {
        if (!value) return;
        const formatted = key.startsWith("date_") ? toLocalIso(value) : value;
        if (formatted) params.set(key, formatted);
      });
      if (pageParam) {
        params.set("cursor_time", pageParam.cursor_time);
        params.set("cursor_id", pageParam.cursor_id);
      }
      return api<EventPage>(`/api/v1/system/events?${params}`);
    },
    getNextPageParam: (last) => last.next_cursor,
    refetchInterval: autoRefresh ? 8000 : false,
  });
  const rows = query.data?.pages.flatMap((page) => page.items) || [];

  const syncFiltersToUrl = (next: Filters) => {
    const params = new URLSearchParams();
    Object.entries(next).forEach(([k, v]) => {
      if (v) params.set(k, v);
    });
    const qs = params.toString();
    navigate(qs ? `/logs?${qs}` : "/logs", true);
  };

  const apply = (event?: FormEvent) => {
    event?.preventDefault();
    setFilters(draft);
    syncFiltersToUrl(draft);
    /* 当用户输入关键词或历史时间区间时，自动暂停 8 秒高频轮询，减轻数据库全表扫描压力 */
    setAutoRefresh(!(draft.keyword || draft.date_from || draft.date_to));
  };

  const reset = () => {
    setDraft(emptyFilters);
    setFilters(emptyFilters);
    syncFiltersToUrl(emptyFilters);
    setAutoRefresh(true);
  };

  const exportLogs = () => {
    if (!rows.length) return;
    const text = rows
      .map(
        (r) =>
          `[${formatDateTime(r.created_at, { withSeconds: true })}] [${r.level.toUpperCase()}] [${r.module}${
            r.task_key ? `/${r.task_key}` : ""
          }] ${r.event_type}: ${r.message}${r.detail ? `\n  detail: ${r.detail}` : ""}`,
      )
      .join("\n");
    const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `streamweave-logs-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.log`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast.success(`已导出当前 ${rows.length} 条日志`);
  };

  const activeFilterCount = Object.values(filters).filter(Boolean).length;
  const moduleOptions = facets.data?.modules || [];
  const taskOptions = facets.data?.tasks || [];

  return (
    <div>
      {!embedded ? (
        <PageHeader
          title="系统日志"
          desc="任务、配置、播放异常和服务事件；支持 URL 书签筛选与日志导出"
          action={
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="secondary" size="sm" disabled={!rows.length} onClick={exportLogs}>
                <ArrowDownIcon className="size-3.5" />
                导出日志
              </Button>
              <span className="inline-flex items-center gap-2.5 rounded-full border border-line bg-surface px-3 py-1.5 shadow-card">
                <span className="inline-flex items-center gap-1.5 text-xs text-ink-soft">
                  <StatusDot tone={autoRefresh ? "success" : "default"} pulse={autoRefresh} />
                  自动刷新
                </span>
                <Switch
                  checked={autoRefresh}
                  label="自动刷新日志"
                  onChange={() => setAutoRefresh((value) => !value)}
                />
              </span>
            </div>
          }
        />
      ) : (
        <div className="mb-4 flex flex-wrap items-center justify-end gap-2">
          <Button variant="secondary" size="sm" disabled={!rows.length} onClick={exportLogs}>
            <ArrowDownIcon className="size-3.5" />
            导出日志
          </Button>
          <span className="inline-flex items-center gap-2.5 rounded-full border border-line bg-surface px-3 py-1 shadow-card">
            <span className="inline-flex items-center gap-1.5 text-xs text-ink-soft">
              <StatusDot tone={autoRefresh ? "success" : "default"} pulse={autoRefresh} />
              自动刷新
            </span>
            <Switch
              checked={autoRefresh}
              label="自动刷新日志"
              onChange={() => setAutoRefresh((value) => !value)}
            />
          </span>
        </div>
      )}

      <section className="sw-card overflow-hidden">
        <form onSubmit={apply} className="border-b border-line px-4 py-3.5 sm:px-5">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <IconChip size="sm">
                <FilterIcon className="size-4" />
              </IconChip>
              <div>
                <h2 className="text-sm font-semibold text-ink">筛选条件</h2>
                <p className="text-2xs text-ink-faint">
                  {activeFilterCount
                    ? `已应用 ${activeFilterCount} 项筛选（按回车或点击筛选生效）`
                    : "未设置筛选，展示最新事件"}
                </p>
              </div>
            </div>
            <div className="flex gap-2">
              <Button type="submit" size="sm">
                <FilterIcon className="size-3.5" />
                筛选
              </Button>
              <Button type="button" variant="secondary" size="sm" onClick={reset}>
                <RefreshIcon className="size-3.5" />
                重置
              </Button>
            </div>
          </div>

          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
            <Field label="级别" htmlFor="log-level">
              <select
                id="log-level"
                value={draft.level}
                onChange={(event) => setDraft({ ...draft, level: event.target.value })}
                className={fieldClass}
              >
                <option value="">全部级别</option>
                <option value="info">info（信息）</option>
                <option value="warning">warning（警告）</option>
                <option value="error">error（错误）</option>
              </select>
            </Field>
            <Field label="模块" htmlFor="log-module">
              <select
                id="log-module"
                value={draft.module}
                onChange={(event) => setDraft({ ...draft, module: event.target.value })}
                className={fieldClass}
              >
                <option value="">全部模块</option>
                {draft.module && !moduleOptions.includes(draft.module) && (
                  <option value={draft.module}>{draft.module}</option>
                )}
                {moduleOptions.map((mod) => {
                  const label = formatLogModule(mod);
                  return (
                    <option key={mod} value={mod}>
                      {label !== mod ? `${label} (${mod})` : mod}
                    </option>
                  );
                })}
              </select>
            </Field>
            <Field label="任务标识" htmlFor="log-task">
              <select
                id="log-task"
                value={draft.task_key}
                onChange={(event) => setDraft({ ...draft, task_key: event.target.value })}
                className={fieldClass}
              >
                <option value="">全部任务</option>
                {draft.task_key && !taskOptions.some((t) => t.key === draft.task_key) && (
                  <option value={draft.task_key}>{draft.task_key}</option>
                )}
                {taskOptions.map((t) => (
                  <option key={t.key} value={t.key}>
                    {t.label} ({t.key})
                  </option>
                ))}
              </select>
            </Field>
            <Field label="关键词" htmlFor="log-keyword">
              <div className="relative">
                <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
                <input
                  id="log-keyword"
                  value={draft.keyword}
                  onChange={(event) => setDraft({ ...draft, keyword: event.target.value })}
                  placeholder="搜索消息或详情"
                  className={`${fieldClass} pl-9`}
                />
              </div>
            </Field>
            <Field label="开始时间" htmlFor="log-from">
              <input
                id="log-from"
                type="datetime-local"
                value={draft.date_from}
                onChange={(event) => setDraft({ ...draft, date_from: event.target.value })}
                className={`${fieldClass} sw-num`}
              />
            </Field>
            <Field label="结束时间" htmlFor="log-to">
              <input
                id="log-to"
                type="datetime-local"
                value={draft.date_to}
                onChange={(event) => setDraft({ ...draft, date_to: event.target.value })}
                className={`${fieldClass} sw-num`}
              />
            </Field>
          </div>
        </form>

        <div className="overflow-auto" style={{ height: "min(64vh, 680px)", minHeight: 360 }}>
          <table className="sw-table min-w-[56rem]">
            <thead className="sticky top-0 z-10">
              <tr>
                <th className="!bg-surface pl-4">时间</th>
                <th className="!bg-surface">级别</th>
                <th className="!bg-surface">模块</th>
                <th className="!bg-surface">事件</th>
                <th className="!bg-surface pr-4">消息</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const localized = localizeLogMessage(row);
                const moduleLabel = formatLogModule(row.module);
                const eventLabel = formatLogEventType(row.event_type);
                return (
                  <tr
                    key={row.id}
                    onClick={() => setSelected(row)}
                    className="cursor-pointer hover:bg-fill/70"
                  >
                    <td className="sw-num whitespace-nowrap pl-4 text-xs text-ink-faint">
                      {formatDateTime(row.created_at, { withSeconds: true })}
                    </td>
                    <td>
                      <Level level={row.level} />
                    </td>
                    <td className="whitespace-nowrap text-xs" title={row.module}>
                      {moduleLabel}
                    </td>
                    <td className="whitespace-nowrap text-xs text-ink-faint" title={row.event_type}>
                      {eventLabel}
                    </td>
                    <td className="max-w-lg truncate pr-4 text-ink" title={row.message}>
                      {localized.title}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {!rows.length && !query.isLoading && (
            <EmptyState
              icon={<ScrollTextIcon className="size-5" />}
              title="暂无符合条件的日志"
              desc="调整筛选条件或时间范围后再试。"
            />
          )}
          {query.isLoading && (
            <div className="space-y-2 px-4 py-4">
              {Array.from({ length: 6 }).map((_, index) => (
                <div key={index} className="flex items-center gap-3">
                  <span className="h-3 w-32 animate-pulse rounded bg-fill-strong" />
                  <span className="h-3 w-12 animate-pulse rounded bg-fill-strong" />
                  <span className="h-3 flex-1 animate-pulse rounded bg-fill-strong" />
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line bg-fill/50 px-4 py-3 sm:px-5">
          <span className="text-2xs text-ink-faint">
            已加载 <span className="sw-num font-semibold text-ink-soft">{rows.length}</span> 条 · 普通日志保留 30 天，警告和错误保留 90 天
          </span>
          {query.hasNextPage && (
            <Button
              variant="secondary"
              size="sm"
              disabled={query.isFetchingNextPage}
              loading={query.isFetchingNextPage}
              onClick={() => {
                setAutoRefresh(false);
                query.fetchNextPage();
              }}
            >
              {!query.isFetchingNextPage && <ArrowDownIcon className="size-3.5" />}
              {query.isFetchingNextPage ? "加载中…" : "加载更早日志"}
            </Button>
          )}
        </div>
      </section>

      {query.error && (
        <div className="mt-4">
          <Alert tone="danger">{(query.error as Error).message}</Alert>
        </div>
      )}

      {selected && <Detail event={selected} onClose={() => setSelected(null)} />}
    </div>
  );
}

function Detail({ event, onClose }: { event: EventRow; onClose: () => void }) {
  const toast = useToast();
  const localized = localizeLogMessage(event);
  const moduleLabel = formatLogModule(event.module);
  const taskLabel = formatLogTask(event.task_key);
  const eventLabel = formatLogEventType(event.event_type);

  const copyDetail = async () => {
    const content = JSON.stringify(event, null, 2);
    try {
      await navigator.clipboard.writeText(content);
      toast.success("已复制日志 JSON");
    } catch {
      toast.error("复制失败", "当前浏览器上下文不允许访问剪贴板。");
    }
  };

  return (
    <Drawer
      title="日志详情"
      desc={eventLabel !== event.event_type ? `${eventLabel} · ${event.event_type}` : event.event_type}
      onClose={onClose}
      footer={
        <div className="flex justify-end gap-2">
          <Button variant="secondary" size="sm" onClick={() => void copyDetail()}>
            复制 JSON
          </Button>
          <Button size="sm" onClick={onClose}>
            关闭
          </Button>
        </div>
      }
    >
      <div className="mb-5 flex flex-wrap items-center gap-2">
        <Level level={event.level} />
        <Badge tone="outline">{moduleLabel}</Badge>
        {taskLabel && <Badge tone="accent">{taskLabel}</Badge>}
        <span className="sw-num text-2xs text-ink-faint">
          {formatDateTime(event.created_at, { withSeconds: true })}
        </span>
      </div>

      <div className="rounded-card border border-line bg-fill/60 p-3.5">
        <div className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">中文摘要</div>
        <p className="mt-1.5 whitespace-pre-wrap break-words text-sm font-medium leading-6 text-ink">
          {localized.title}
        </p>
        {localized.hint && (
          <p className="mt-2 text-xs leading-5 text-ink-soft">{localized.hint}</p>
        )}
      </div>

      <dl className="mt-4 space-y-3.5">
        <DetailRow label="原始消息" value={event.message} mono />
        <DetailRow label="时间" value={formatDateTime(event.created_at, { withSeconds: true })} mono />
        <DetailRow label="级别" value={`${formatLogLevel(event.level)} (${event.level})`} />
        <DetailRow label="模块" value={moduleLabel !== event.module ? `${moduleLabel} (${event.module})` : event.module} />
        <DetailRow label="事件" value={eventLabel !== event.event_type ? `${eventLabel} (${event.event_type})` : event.event_type} mono />
        <DetailRow label="任务" value={taskLabel ? `${taskLabel} (${event.task_key})` : "—"} mono />
        <DetailRow label="详情" value={event.detail || "—"} mono />
      </dl>
    </Drawer>
  );
}

function DetailRow({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div>
      <dt className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">{label}</dt>
      <dd
        className={`mt-1 whitespace-pre-wrap break-all rounded-field bg-fill px-3 py-2.5 text-xs leading-5 text-ink-soft ${
          mono ? "font-mono" : ""
        }`}
      >
        {value}
      </dd>
    </div>
  );
}

function Level({ level }: { level: string }) {
  const tone: Tone = level === "error" ? "danger" : level === "warning" ? "warning" : "info";
  const icon =
    level === "error" ? (
      <AlertCircleIcon className="size-3" />
    ) : level === "warning" ? (
      <AlertTriangleIcon className="size-3" />
    ) : (
      <InfoIcon className="size-3" />
    );
  return (
    <Badge tone={tone}>
      {icon}
      {formatLogLevel(level)}
    </Badge>
  );
}

function toLocalIso(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toISOString();
}
