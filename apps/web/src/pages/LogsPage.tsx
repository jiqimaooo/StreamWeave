import { useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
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

type EventRow = { id: string; level: string; module: string; event_type: string; task_key?: string; message: string; detail?: string; created_at: string };
type EventPage = { items: EventRow[]; next_cursor?: { cursor_time: string; cursor_id: string } };
type Filters = { level: string; module: string; task_key: string; keyword: string; date_from: string; date_to: string };
const emptyFilters: Filters = { level: "", module: "", task_key: "", keyword: "", date_from: "", date_to: "" };

export default function LogsPage() {
  const [draft, setDraft] = useState<Filters>(emptyFilters);
  const [filters, setFilters] = useState<Filters>(emptyFilters);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [selected, setSelected] = useState<EventRow | null>(null);
  const query = useInfiniteQuery({
    queryKey: ["system-events", filters],
    initialPageParam: undefined as EventPage["next_cursor"],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ limit: "100" });
      Object.entries(filters).forEach(([key, value]) => value && params.set(key, key.startsWith("date_") ? toBeijingIso(value) : value));
      if (pageParam) { params.set("cursor_time", pageParam.cursor_time); params.set("cursor_id", pageParam.cursor_id); }
      return api<EventPage>(`/api/v1/system/events?${params}`);
    },
    getNextPageParam: (last) => last.next_cursor,
    refetchInterval: autoRefresh ? 8000 : false,
  });
  const rows = query.data?.pages.flatMap((page) => page.items) || [];

  const apply = () => { setFilters(draft); setAutoRefresh(true); };
  const reset = () => { setDraft(emptyFilters); setFilters(emptyFilters); setAutoRefresh(true); };
  const activeFilterCount = Object.values(filters).filter(Boolean).length;

  return (
    <div>
      <PageHeader
        title="系统日志"
        desc="任务、配置、播放异常和服务事件"
        action={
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
        }
      />

      <section className="sw-card overflow-hidden">
        <div className="border-b border-line px-4 py-3.5 sm:px-5">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <IconChip size="sm">
                <FilterIcon className="size-4" />
              </IconChip>
              <div>
                <h2 className="text-sm font-semibold text-ink">筛选条件</h2>
                <p className="text-2xs text-ink-faint">
                  {activeFilterCount ? `已应用 ${activeFilterCount} 项筛选` : "未设置筛选，展示最新事件"}
                </p>
              </div>
            </div>
            <div className="flex gap-2">
              <Button size="sm" onClick={apply}>
                <FilterIcon className="size-3.5" />
                筛选
              </Button>
              <Button variant="secondary" size="sm" onClick={reset}>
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
                {["info", "warning", "error"].map((option) => (
                  <option key={option} value={option}>{option}</option>
                ))}
              </select>
            </Field>
            <Field label="模块" htmlFor="log-module">
              <input
                id="log-module"
                value={draft.module}
                onChange={(event) => setDraft({ ...draft, module: event.target.value })}
                placeholder="例如 worker"
                className={fieldClass}
              />
            </Field>
            <Field label="任务标识" htmlFor="log-task">
              <input
                id="log-task"
                value={draft.task_key}
                onChange={(event) => setDraft({ ...draft, task_key: event.target.value })}
                placeholder="例如 catalog_supplement"
                className={fieldClass}
              />
            </Field>
            <Field label="关键词" htmlFor="log-keyword">
              <div className="relative">
                <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
                <input
                  id="log-keyword"
                  value={draft.keyword}
                  onChange={(event) => setDraft({ ...draft, keyword: event.target.value })}
                  placeholder="搜索消息"
                  className={`${fieldClass} pl-9`}
                />
              </div>
            </Field>
            <Field label="开始时间（北京时间）" htmlFor="log-from">
              <input
                id="log-from"
                type="datetime-local"
                value={draft.date_from}
                onChange={(event) => setDraft({ ...draft, date_from: event.target.value })}
                className={`${fieldClass} sw-num`}
              />
            </Field>
            <Field label="结束时间（北京时间）" htmlFor="log-to">
              <input
                id="log-to"
                type="datetime-local"
                value={draft.date_to}
                onChange={(event) => setDraft({ ...draft, date_to: event.target.value })}
                className={`${fieldClass} sw-num`}
              />
            </Field>
          </div>
        </div>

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
              {rows.map((row) => (
                <tr
                  key={row.id}
                  onClick={() => setSelected(row)}
                  className="cursor-pointer hover:bg-fill/70"
                >
                  <td className="sw-num whitespace-nowrap pl-4 text-xs text-ink-faint">
                    {new Date(row.created_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })}
                  </td>
                  <td><Level level={row.level} /></td>
                  <td className="whitespace-nowrap text-xs">{row.module}</td>
                  <td className="whitespace-nowrap font-mono text-2xs text-ink-faint">{row.event_type}</td>
                  <td className="max-w-lg truncate pr-4 text-ink">{row.message}</td>
                </tr>
              ))}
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
              onClick={() => { setAutoRefresh(false); query.fetchNextPage(); }}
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
  return (
    <Drawer title="日志详情" desc={event.event_type} onClose={onClose}>
      <div className="mb-5 flex flex-wrap items-center gap-2">
        <Level level={event.level} />
        <Badge tone="outline">{event.module}</Badge>
        {event.task_key && <Badge tone="accent">{event.task_key}</Badge>}
        <span className="sw-num text-2xs text-ink-faint">
          {new Date(event.created_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })}
        </span>
      </div>

      <div className="rounded-card border border-line bg-fill/60 p-3.5">
        <div className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">消息</div>
        <p className="mt-1.5 whitespace-pre-wrap break-all text-sm leading-6 text-ink">{event.message}</p>
      </div>

      <dl className="mt-4 space-y-3.5">
        <DetailRow label="时间" value={new Date(event.created_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })} mono />
        <DetailRow label="级别" value={event.level} />
        <DetailRow label="模块" value={event.module} />
        <DetailRow label="事件" value={event.event_type} mono />
        <DetailRow label="任务" value={event.task_key || "—"} mono />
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
    level === "error" ? <AlertCircleIcon className="size-3" />
      : level === "warning" ? <AlertTriangleIcon className="size-3" />
        : <InfoIcon className="size-3" />;
  return (
    <Badge tone={tone}>
      {icon}
      {level}
    </Badge>
  );
}

/**
 * datetime-local 的值不带时区；日志展示统一使用北京时间，
 * 因此筛选输入也按东八区解释，避免浏览器时区不同导致窗口偏移。
 */
function toBeijingIso(value: string) {
  return new Date(`${value}${value.length === 16 ? ":00" : ""}+08:00`).toISOString();
}
