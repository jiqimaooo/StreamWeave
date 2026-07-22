import { useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Badge, Button, Card, PageHeader } from "../components/ui";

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
      Object.entries(filters).forEach(([key, value]) => value && params.set(key, key.startsWith("date_") ? new Date(value).toISOString() : value));
      if (pageParam) { params.set("cursor_time", pageParam.cursor_time); params.set("cursor_id", pageParam.cursor_id); }
      return api<EventPage>(`/api/v1/system/events?${params}`);
    },
    getNextPageParam: (last) => last.next_cursor,
    refetchInterval: autoRefresh ? 8000 : false,
  });
  const rows = query.data?.pages.flatMap((page) => page.items) || [];

  const apply = () => { setFilters(draft); setAutoRefresh(true); };
  const reset = () => { setDraft(emptyFilters); setFilters(emptyFilters); setAutoRefresh(true); };
  return (
    <div>
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <PageHeader title="系统日志" desc="任务、配置、播放异常和服务事件" />
        <label className="flex min-h-9 cursor-pointer items-center gap-2 text-xs text-slate-600"><input type="checkbox" checked={autoRefresh} onChange={(event) => setAutoRefresh(event.target.checked)} className="h-4 w-4 rounded border-slate-300" />自动刷新</label>
      </div>
      <Card>
        <div className="grid gap-2 border-b border-border pb-4 sm:grid-cols-2 lg:grid-cols-6">
          <Select value={draft.level} onChange={(value) => setDraft({ ...draft, level: value })} options={["info", "warning", "error"]} placeholder="全部级别" />
          <Input value={draft.module} onChange={(value) => setDraft({ ...draft, module: value })} placeholder="模块" />
          <Input value={draft.task_key} onChange={(value) => setDraft({ ...draft, task_key: value })} placeholder="任务标识" />
          <Input value={draft.keyword} onChange={(value) => setDraft({ ...draft, keyword: value })} placeholder="搜索消息" />
          <input type="datetime-local" value={draft.date_from} onChange={(event) => setDraft({ ...draft, date_from: event.target.value })} className={inputClass} aria-label="开始时间" />
          <input type="datetime-local" value={draft.date_to} onChange={(event) => setDraft({ ...draft, date_to: event.target.value })} className={inputClass} aria-label="结束时间" />
          <div className="flex gap-2 lg:col-span-6"><Button onClick={apply}>筛选</Button><Button variant="secondary" onClick={reset}>重置</Button></div>
        </div>
        <div className="mt-4 overflow-auto rounded-lg border border-border" style={{ height: "min(64vh, 680px)", minHeight: 360 }}>
          <table className="w-full min-w-[840px] text-sm">
            <thead className="sticky top-0 z-10 bg-slate-50/95 backdrop-blur">
              <tr className="border-b border-border text-left text-2xs uppercase tracking-wide text-slate-500">
                {['时间', '级别', '模块', '事件', '消息'].map((header) => <th key={header} className="px-3 py-2.5 font-semibold">{header}</th>)}
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => <tr key={row.id} onClick={() => setSelected(row)} className="cursor-pointer border-b border-border/70 transition hover:bg-blue-50/40 last:border-0">
                <td className="whitespace-nowrap px-3 py-3 text-xs text-slate-500">{new Date(row.created_at).toLocaleString("zh-CN", { hour12: false })}</td>
                <td className="px-3 py-3"><Level level={row.level} /></td>
                <td className="px-3 py-3 text-slate-600">{row.module}</td>
                <td className="px-3 py-3 font-mono text-2xs text-slate-500">{row.event_type}</td>
                <td className="max-w-lg truncate px-3 py-3 text-slate-800">{row.message}</td>
              </tr>)}
            </tbody>
          </table>
          {!rows.length && !query.isLoading && <div className="grid h-52 place-items-center text-sm text-slate-400">暂无符合条件的日志</div>}
        </div>
        <div className="mt-3 flex items-center justify-between text-xs text-slate-400">
          <span>已加载 {rows.length} 条 · 普通日志保留 30 天，警告和错误保留 90 天</span>
          {query.hasNextPage && <Button variant="secondary" disabled={query.isFetchingNextPage} onClick={() => { setAutoRefresh(false); query.fetchNextPage(); }}>{query.isFetchingNextPage ? "加载中…" : "加载更早日志"}</Button>}
        </div>
      </Card>
      {selected && <Detail event={selected} onClose={() => setSelected(null)} />}
    </div>
  );
}

function Detail({ event, onClose }: { event: EventRow; onClose: () => void }) {
  return <div className="fixed inset-0 z-40 flex justify-end bg-slate-950/20" onClick={onClose}><aside className="h-full w-full max-w-lg overflow-y-auto bg-white p-6 shadow-2xl" onClick={(e) => e.stopPropagation()}><div className="flex items-center justify-between"><h2 className="text-lg font-semibold text-slate-950">日志详情</h2><Button variant="secondary" onClick={onClose}>关闭</Button></div><dl className="mt-6 space-y-4 text-sm"><DetailRow label="时间" value={new Date(event.created_at).toLocaleString("zh-CN", { hour12: false })}/><DetailRow label="级别" value={event.level}/><DetailRow label="模块" value={event.module}/><DetailRow label="事件" value={event.event_type}/><DetailRow label="任务" value={event.task_key || "—"}/><DetailRow label="消息" value={event.message}/><DetailRow label="详情" value={event.detail || "—"}/></dl></aside></div>;
}
function DetailRow({ label, value }: { label: string; value: string }) { return <div><dt className="text-xs font-medium text-slate-500">{label}</dt><dd className="mt-1 whitespace-pre-wrap break-all rounded-lg bg-slate-50 p-3 text-slate-800">{value}</dd></div>; }
function Level({ level }: { level: string }) { const tone = level === "error" ? "danger" : level === "warning" ? "warning" : "info"; return <Badge tone={tone}>{level}</Badge>; }
function Input({ value, onChange, placeholder }: { value: string; onChange: (value: string) => void; placeholder: string }) { return <input value={value} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} className={inputClass}/>; }
function Select({ value, onChange, options, placeholder }: { value: string; onChange: (value: string) => void; options: string[]; placeholder: string }) { return <select value={value} onChange={(event) => onChange(event.target.value)} className={inputClass}><option value="">{placeholder}</option>{options.map((option) => <option key={option}>{option}</option>)}</select>; }
const inputClass = "min-h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm text-slate-800 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100";
