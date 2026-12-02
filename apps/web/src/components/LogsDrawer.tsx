/**
 * 顶栏实时日志面板：从任意页面右上角打开，跟随系统事件流自动刷新。
 * 与日志页共用同一事件接口，仅为展示层；完整筛选能力仍在 /logs 页面。
 */
import { useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatShortTime } from "../lib/format";
import {
  formatLogEventType,
  formatLogModule,
  formatLogTask,
  localizeLogMessage,
} from "../lib/logFormat";
import { navigate } from "../lib/router";
import {
  Alert,
  Badge,
  Button,
  Drawer,
  EmptyState,
  LoadingState,
  Segmented,
  StatusDot,
  type Tone,
} from "./ui";
import {
  ArrowDownIcon,
  ChevronRightIcon,
  ExternalLinkIcon,
  ScrollTextIcon,
} from "./icons";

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
type LevelFilter = "all" | "info" | "warning" | "error";

const levelOptions: Array<{ value: LevelFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "info", label: "信息" },
  { value: "warning", label: "警告" },
  { value: "error", label: "错误" },
];

export default function LogsDrawer({ onClose }: { onClose: () => void }) {
  const [level, setLevel] = useState<LevelFilter>("all");
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const query = useInfiniteQuery({
    queryKey: ["system-events", "drawer", level],
    initialPageParam: undefined as EventPage["next_cursor"],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ limit: "50" });
      if (level !== "all") params.set("level", level);
      if (pageParam) {
        params.set("cursor_time", pageParam.cursor_time);
        params.set("cursor_id", pageParam.cursor_id);
      }
      return api<EventPage>(`/api/v1/system/events?${params}`);
    },
    getNextPageParam: (last) => last.next_cursor,
    refetchInterval: (q) => ((q.state.data?.pages.length ?? 0) > 1 ? false : 8000),
  });
  const rows = query.data?.pages.flatMap((page) => page.items) || [];
  const browsingHistory = (query.data?.pages.length ?? 0) > 1;

  const openFullPage = () => {
    navigate("/logs");
    onClose();
  };

  return (
    <Drawer
      title="实时日志"
      desc={browsingHistory ? "正在浏览历史日志，已暂停自动刷新" : "最新系统事件，每 8 秒自动刷新"}
      onClose={onClose}
      headerExtra={
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Segmented value={level} options={levelOptions} onChange={setLevel} label="按级别筛选" size="sm" />
          <span className="inline-flex items-center gap-1.5 text-2xs text-ink-faint">
            <StatusDot tone={browsingHistory ? "default" : "success"} pulse={!browsingHistory} />
            {browsingHistory ? "历史模式" : "实时跟随"}
          </span>
        </div>
      }
      footer={
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-2xs text-ink-faint">
            已加载 <span className="sw-num font-semibold text-ink-soft">{rows.length}</span> 条最新事件
          </span>
          <Button variant="secondary" size="sm" onClick={openFullPage}>
            <ExternalLinkIcon className="size-3.5" />
            完整日志与筛选
          </Button>
        </div>
      }
    >
      {query.isLoading && <LoadingState label="正在读取事件…" />}
      {query.error && <Alert tone="danger">{(query.error as Error).message}</Alert>}

      {!query.isLoading && !query.error && (
        <>
          {rows.length === 0 ? (
            <EmptyState
              icon={<ScrollTextIcon className="size-5" />}
              title="暂无事件"
              desc={level === "all" ? "系统还没有产生日志。" : "当前级别下没有日志，换个级别看看。"}
            />
          ) : (
            <ol className="-mx-2 space-y-0.5">
              {rows.map((row) => {
                const expanded = expandedId === row.id;
                const localized = localizeLogMessage(row);
                const moduleLabel = formatLogModule(row.module);
                const taskLabel = formatLogTask(row.task_key);
                const eventLabel = formatLogEventType(row.event_type);
                return (
                  <li key={row.id}>
                    <button
                      type="button"
                      aria-expanded={expanded}
                      onClick={() => setExpandedId(expanded ? null : row.id)}
                      className="sw-focus flex w-full items-start gap-2.5 rounded-field px-2 py-2 text-left transition-colors hover:bg-fill"
                    >
                      <ChevronRightIcon
                        className={`mt-1 size-3 shrink-0 text-ink-faint transition-transform ${expanded ? "rotate-90" : ""}`}
                      />
                      <LevelDot level={row.level} />
                      <span className="min-w-0 flex-1">
                        <span className={`block text-xs leading-5 text-ink ${expanded ? "break-words font-medium" : "truncate"}`}>
                          {localized.title}
                        </span>
                        <span className="sw-num mt-0.5 block text-2xs text-ink-faint">
                          {formatShortTime(row.created_at, { withSeconds: true })} · {moduleLabel}
                          {taskLabel ? ` · ${taskLabel}` : ""}
                        </span>
                      </span>
                    </button>
                    {expanded && (
                      <div className="mb-1.5 ml-[2.35rem] mr-2 space-y-2 rounded-field bg-fill px-3 py-2.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <LevelBadge level={row.level} />
                          <Badge tone="outline">{moduleLabel}</Badge>
                          {taskLabel && <Badge tone="accent">{taskLabel}</Badge>}
                          <span className="text-3xs text-ink-faint" title={row.event_type}>
                            {eventLabel}
                            {eventLabel !== row.event_type && (
                              <span className="ml-1 font-mono opacity-75">({row.event_type})</span>
                            )}
                          </span>
                        </div>
                        {localized.hint && (
                          <p className="rounded-md bg-surface/80 px-2.5 py-1.5 text-2xs leading-5 text-ink-soft">
                            说明：{localized.hint}
                          </p>
                        )}
                        <div>
                          <div className="text-3xs font-medium text-ink-faint">原始消息</div>
                          <p className="mt-0.5 whitespace-pre-wrap break-all font-mono text-2xs leading-5 text-ink-soft">
                            {row.message}
                          </p>
                        </div>
                        {row.detail && (
                          <div>
                            <div className="text-3xs font-medium text-ink-faint">详细信息</div>
                            <pre className="mt-0.5 max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-md bg-surface px-2.5 py-2 font-mono text-3xs leading-4 text-ink-faint">
                              {row.detail}
                            </pre>
                          </div>
                        )}
                      </div>
                    )}
                  </li>
                );
              })}
            </ol>
          )}

          {query.hasNextPage && (
            <div className="mt-3 flex justify-center">
              <Button
                variant="ghost"
                size="sm"
                disabled={query.isFetchingNextPage}
                loading={query.isFetchingNextPage}
                onClick={() => query.fetchNextPage()}
              >
                {!query.isFetchingNextPage && <ArrowDownIcon className="size-3.5" />}
                {query.isFetchingNextPage ? "加载中…" : "加载更早"}
              </Button>
            </div>
          )}
        </>
      )}
    </Drawer>
  );
}

function LevelDot({ level }: { level: string }) {
  const tone: Tone = level === "error" ? "danger" : level === "warning" ? "warning" : "info";
  return <StatusDot tone={tone} className="mt-[0.4rem]" />;
}

function LevelBadge({ level }: { level: string }) {
  const tone: Tone = level === "error" ? "danger" : level === "warning" ? "warning" : "info";
  return <Badge tone={tone}>{level}</Badge>;
}
