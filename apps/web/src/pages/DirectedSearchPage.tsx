import { FormEvent, useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Badge, Button, Card, PageHeader } from "../components/ui";
import { api } from "../lib/api";

type MediaType = "movie" | "tv" | "anime";
type Specs = { resolution?: string; hdr?: string; codec?: string; source?: string; confidence?: string; audio?: string[]; subtitles?: string[] };
type Result = { id: string; candidate_title: string; source_channel: string | null; share_label: string; filename: string; relative_path: string | null; file_size: number | null; parsed_specs: Specs; probe_status: string; probe_data: { message?: string }; semantic_score: number; episode_map: Record<string, string>; coverage_status: string; status: string; last_error: string | null };
type Job = { id: string; title: string; media_type: MediaType; year: number | null; mode: "new" | "upgrade"; tmdb_id: string | null; status: string; phase: string; completed: number; total: number; error: string | null; metadata_candidates: Array<Record<string, unknown>>; results: Result[] };
type CatalogItem = { id: string; title: string; year: number | null; media_type: MediaType; current_file: { filename: string; file_size: number | null; resolution: string | null; hdr: string | null; codec: string | null; source_count: number } | null };
type Preview = { confirmation_token: string; current: Record<string, unknown> | null; selected: { filename: string; file_size: number | null; specs: Specs }; old_source_retained: boolean; personal_copy_invalidated: boolean; emby_refresh: string; coverage_status: string };

const formatSize = (value: number | null) => value ? `${(value / 1024 ** 3).toFixed(value >= 10 * 1024 ** 3 ? 1 : 2)} GB` : "未知";
const labels: Record<MediaType, string> = { movie: "电影", tv: "电视剧", anime: "动漫" };

export default function DirectedSearchPage() {
  const client = useQueryClient();
  const [jobId, setJobId] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [year, setYear] = useState("");
  const [mediaType, setMediaType] = useState<MediaType>("movie");
  const [mode, setMode] = useState<"new" | "upgrade">("new");
  const [mediaItemId, setMediaItemId] = useState("");
  const [catalogSearch, setCatalogSearch] = useState("");
  const [selectedItem, setSelectedItem] = useState<CatalogItem | null>(null);
  const [preview, setPreview] = useState<{ data: Preview; resultId: string } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const catalog = useQuery({
    queryKey: ["directed-search-catalog", catalogSearch],
    enabled: mode === "upgrade" && catalogSearch.trim().length > 0,
    queryFn: () => api<CatalogItem[]>(`/api/v1/catalog/items?query=${encodeURIComponent(catalogSearch.trim())}&limit=50`),
  });
  const job = useQuery({ queryKey: ["directed-search-job", jobId], enabled: Boolean(jobId), queryFn: () => api<Job>(`/api/v1/directed-search/jobs/${jobId}`), refetchInterval: (q) => ["queued", "running"].includes((q.state.data as Job | undefined)?.status || "") ? 1500 : false });

  useEffect(() => {
    if (mode === "upgrade" && mediaItemId) {
      const item = selectedItem || catalog.data?.find((row) => row.id === mediaItemId);
      if (item) { setTitle(item.title); setYear(item.year ? String(item.year) : ""); setMediaType(item.media_type); }
    }
  }, [mode, mediaItemId, selectedItem, catalog.data]);

  const create = useMutation({
    mutationFn: () => api<Job>("/api/v1/directed-search/jobs", { method: "POST", body: JSON.stringify({ title, media_type: mediaType, year: year ? Number(year) : null, media_item_id: mode === "upgrade" ? mediaItemId : null, mode }) }),
    onSuccess: (data) => { setJobId(data.id); setNotice(null); },
    onError: (error) => setNotice((error as Error).message),
  });
  const selectMedia = useMutation({ mutationFn: (tmdbId: string) => api(`/api/v1/directed-search/jobs/${jobId}/select-media`, { method: "POST", body: JSON.stringify({ tmdb_id: tmdbId }) }), onSuccess: () => client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }) });
  const probe = useMutation({ mutationFn: (resultId: string) => api(`/api/v1/directed-search/jobs/${jobId}/results/${resultId}/probe`, { method: "POST" }), onSuccess: () => client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }) });
  const loadPreview = useMutation({ mutationFn: (resultId: string) => api<Preview>(`/api/v1/directed-search/jobs/${jobId}/apply-preview`, { method: "POST", body: JSON.stringify({ result_id: resultId }) }).then((data) => ({ data, resultId })), onSuccess: setPreview, onError: (error) => setNotice((error as Error).message) });
  const apply = useMutation({ mutationFn: () => api(`/api/v1/directed-search/jobs/${jobId}/apply`, { method: "POST", body: JSON.stringify({ result_id: preview?.resultId, confirmation_token: preview?.data.confirmation_token }) }), onSuccess: () => { setPreview(null); setNotice("资源已应用，旧来源仍保留为备用，Emby 已收到增量刷新通知。"); client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }); }, onError: (error) => setNotice((error as Error).message) });

  const submit = (event: FormEvent) => { event.preventDefault(); if (!title.trim()) return; create.mutate(); };
  const current = mode === "upgrade" ? selectedItem?.current_file : null;

  return <div>
    <PageHeader title="定向搜索" desc="手动查找缺失影片或更高清的替代资源。搜索和精确探测不会转存文件，也不会直接修改媒体库。" />
    {notice && <div className="mb-4"><Alert tone={notice.includes("已应用") ? "info" : "danger"}>{notice}</Alert></div>}
    <Card title="搜索条件">
      <form onSubmit={submit} className="grid gap-4 md:grid-cols-2 xl:grid-cols-5">
        <label className="text-sm text-slate-600">搜索模式<select className="mt-1 h-10 w-full rounded-lg border border-border bg-white px-3 text-slate-900" value={mode} onChange={(e) => { setMode(e.target.value as typeof mode); setMediaItemId(""); setSelectedItem(null); setCatalogSearch(""); }}><option value="new">新增资源</option><option value="upgrade">升级现有资源</option></select></label>
        {mode === "upgrade" && <div className="relative xl:col-span-2"><label className="text-sm text-slate-600">搜索媒体库条目<input className="mt-1 h-10 w-full rounded-lg border border-border bg-white px-3" placeholder="输入片名后选择要升级的条目" value={catalogSearch} onChange={(e) => { setCatalogSearch(e.target.value); if (mediaItemId) { setMediaItemId(""); setSelectedItem(null); } }} required={!mediaItemId} /> </label>{catalog.isFetching && <div className="mt-1 text-xs text-slate-400">正在读取匹配条目…</div>}{catalog.data && !mediaItemId && <div className="absolute z-10 mt-1 max-h-64 w-full overflow-y-auto rounded-lg border border-border bg-white p-1 shadow-lg">{catalog.data.length ? catalog.data.map((item) => <button type="button" key={item.id} className="block w-full rounded-md px-3 py-2 text-left text-sm hover:bg-blue-50" onClick={() => { setMediaItemId(item.id); setSelectedItem(item); setCatalogSearch(`${item.title}${item.year ? ` (${item.year})` : ""}`); }}><span className="font-medium text-slate-800">{item.title}</span><span className="ml-2 text-xs text-slate-400">{item.year || "年份未知"} · {labels[item.media_type]}</span></button>) : <div className="px-3 py-2 text-sm text-slate-400">没有匹配的媒体条目</div>}</div>}{mediaItemId && selectedItem && <div className="mt-1 flex items-center justify-between text-xs text-emerald-700">已选择：{selectedItem.title}<button type="button" className="text-slate-400 hover:text-slate-700" onClick={() => { setMediaItemId(""); setSelectedItem(null); setCatalogSearch(""); }}>清除</button></div>}</div>}
        <label className="text-sm text-slate-600">标题<input className="mt-1 h-10 w-full rounded-lg border border-border px-3" value={title} onChange={(e) => setTitle(e.target.value)} readOnly={mode === "upgrade"} required /></label>
        <label className="text-sm text-slate-600">类型<select className="mt-1 h-10 w-full rounded-lg border border-border bg-white px-3" value={mediaType} onChange={(e) => setMediaType(e.target.value as MediaType)} disabled={mode === "upgrade"}><option value="movie">电影</option><option value="tv">电视剧</option><option value="anime">动漫</option></select></label>
        <label className="text-sm text-slate-600">年份（可选）<input type="number" min="1888" max="2200" className="mt-1 h-10 w-full rounded-lg border border-border px-3" value={year} onChange={(e) => setYear(e.target.value)} readOnly={mode === "upgrade"} /></label>
        <div className="flex items-end"><Button type="submit" disabled={create.isPending || (mode === "upgrade" && !mediaItemId)} className="w-full">{create.isPending ? "正在创建…" : "开始搜索"}</Button></div>
      </form>
      {current && <div className="mt-4 rounded-lg bg-slate-50 p-3 text-sm text-slate-600">当前主资源：{current.filename} · {current.resolution || "分辨率未知"} · {current.hdr || "HDR 未知"} · {current.codec || "编码未知"} · {formatSize(current.file_size)} · {current.source_count} 个来源</div>}
    </Card>

    {job.data && <section className="mt-5 space-y-4">
      <div className="rounded-xl border border-border bg-white p-4 shadow-card"><div className="flex flex-wrap items-center justify-between gap-2"><div><span className="font-medium text-slate-900">{job.data.title}</span><span className="ml-2 text-sm text-slate-500">{job.data.phase}</span></div><Badge tone={job.data.status === "failed" ? "danger" : job.data.status === "success" ? "success" : "info"}>{job.data.status === "running" ? "搜索中" : job.data.status === "queued" ? "等待中" : job.data.status === "success" ? "已完成" : job.data.status}</Badge></div>{job.data.total > 0 && <div className="mt-3"><div className="h-2 overflow-hidden rounded-full bg-slate-100"><div className="h-full bg-blue-500" style={{ width: `${Math.min(100, job.data.completed / job.data.total * 100)}%` }} /></div><div className="mt-1 text-xs text-slate-400">{job.data.completed} / {job.data.total}</div></div>}{job.data.error && <div className="mt-3"><Alert tone="danger">{job.data.error}</Alert></div>}</div>
      {job.data.metadata_candidates.length > 0 && !job.data.tmdb_id && <Card title="确认媒体条目"><div className="grid gap-3 md:grid-cols-2">{job.data.metadata_candidates.map((row) => <button key={String(row.id)} className="rounded-lg border border-border p-3 text-left hover:border-blue-300 hover:bg-blue-50" onClick={() => selectMedia.mutate(String(row.id))}><div className="font-medium text-slate-900">{String(row.title || row.name || "未命名")}</div><div className="mt-1 text-xs text-slate-500">{String(row.release_date || row.first_air_date || "年份未知")} · TMDB {String(row.id)}</div></button>)}</div></Card>}
      {job.data.results.length > 0 && <div className="grid gap-4 lg:grid-cols-2">{job.data.results.map((row) => <article key={row.id} className="rounded-xl border border-border bg-white p-4 shadow-card"><div className="flex items-start justify-between gap-3"><div className="min-w-0"><div className="truncate font-medium text-slate-900">{row.filename}</div><div className="mt-1 truncate text-xs text-slate-400">{row.source_channel || "本地索引"} · 分享 {row.share_label} · {row.relative_path || "根目录"}</div></div><Badge tone={row.coverage_status === "complete" ? "success" : "warning"}>{row.coverage_status === "complete" ? "完整" : "缺集"}</Badge></div><div className="mt-3 flex flex-wrap gap-1.5">{[row.parsed_specs.resolution, row.parsed_specs.hdr, row.parsed_specs.codec, row.parsed_specs.source].filter(Boolean).map((tag) => <Badge key={tag}>{tag}</Badge>)}<Badge tone="info">{formatSize(row.file_size)}</Badge><Badge>{row.parsed_specs.confidence || "未确认"}</Badge></div><div className="mt-3 text-xs text-slate-500">语义匹配 {Math.round(row.semantic_score)} 分{Object.keys(row.episode_map).length ? ` · 已识别 ${Object.keys(row.episode_map).length} 集` : ""}</div>{row.probe_data.message && <p className="mt-2 text-xs text-amber-700">{row.probe_data.message}</p>}<div className="mt-4 flex justify-end gap-2"><Button variant="secondary" onClick={() => probe.mutate(row.id)} disabled={probe.isPending}>精确探测</Button><Button onClick={() => loadPreview.mutate(row.id)} disabled={row.status !== "verified" || row.coverage_status !== "complete"}>查看变更</Button></div></article>)}</div>}
      {job.data.status === "success" && job.data.tmdb_id && job.data.results.length === 0 && <Alert tone="warning">没有找到通过语义和可用性验证的资源。系统不会用书评、解说、预告或不完整剧集凑数。</Alert>}
    </section>}

    {preview && <div className="fixed inset-0 z-50 grid place-items-center bg-slate-950/40 p-4" role="dialog" aria-modal="true"><div className="w-full max-w-lg rounded-2xl bg-white p-5 shadow-2xl"><h2 className="text-lg font-semibold text-slate-950">确认应用资源</h2><div className="mt-4 space-y-3 text-sm"><div className="rounded-lg bg-slate-50 p-3"><div className="text-xs text-slate-400">当前主资源</div><div className="mt-1 text-slate-700">{preview.data.current ? String(preview.data.current.filename || "已有资源") : "媒体库中暂无此影片"}</div></div><div className="rounded-lg border border-blue-100 bg-blue-50 p-3"><div className="text-xs text-blue-500">新主资源</div><div className="mt-1 font-medium text-blue-950">{preview.data.selected.filename}</div><div className="mt-1 text-blue-700">{preview.data.selected.specs.resolution || "未知"} · {preview.data.selected.specs.hdr || "未知"} · {preview.data.selected.specs.codec || "未知"} · {formatSize(preview.data.selected.file_size)}</div></div><ul className="space-y-1 text-slate-600"><li>旧资源与旧来源会保留，可在新来源失败时回退。</li><li>下一次播放会按新主源重新建立个人副本。</li><li>仅更新受影响的 STRM、NFO 和 Emby 条目。</li></ul></div><div className="mt-5 flex justify-end gap-2"><Button variant="secondary" onClick={() => setPreview(null)}>取消</Button><Button onClick={() => apply.mutate()} disabled={apply.isPending}>{apply.isPending ? "正在应用…" : "确认应用"}</Button></div></div></div>}
  </div>;
}
