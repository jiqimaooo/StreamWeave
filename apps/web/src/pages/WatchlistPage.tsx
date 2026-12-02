import { FormEvent, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Badge, Button, Card, EmptyState, Field, LoadingState, Modal, PageHeader } from "../components/ui";
import { ClockIcon, RefreshIcon } from "../components/icons";
import { api } from "../lib/api";
import { navigate } from "../lib/router";

type Entry = { id: string; tmdb_id: string; media_type: string; title: string; year: number | null; paused: boolean; status: "paused" | "found" | "waiting" | "stopped"; search_attempts: number; last_searched_at: string | null; next_search_at: string | null; matched_media_item_id: string | null };
const dateLabel = (value: string | null) => value ? new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "尚未安排";
const mediaLabels: Record<string, string> = { movie: "电影", tv: "电视剧", anime: "动漫", documentary: "纪录片" };
const subscribeMediaLabels: Record<string, string> = { movie: "电影", tv: "电视剧", anime: "动漫" };

export default function WatchlistPage() {
  const client = useQueryClient();
  const [offset, setOffset] = useState(0);
  const [adding, setAdding] = useState(false);
  const [tmdbId, setTmdbId] = useState("");
  const [mediaType, setMediaType] = useState("movie");
  const [removing, setRemoving] = useState<Entry | null>(null);
  const [notice, setNotice] = useState<{ message: string; danger?: boolean } | null>(null);
  const entries = useQuery({ queryKey: ["watchlist", offset], queryFn: () => api<{ items: Entry[]; total: number; supplement_paused: boolean }>(`/api/v1/watchlist?offset=${offset}&limit=30`), refetchInterval: 30000 });
  const refresh = () => client.invalidateQueries({ queryKey: ["watchlist"] });
  const onError = (error: Error) => setNotice({ message: error.message, danger: true });
  const add = useMutation({ mutationFn: () => api<Entry>("/api/v1/watchlist", { method: "POST", body: JSON.stringify({ tmdb_id: tmdbId.trim(), media_type: mediaType }) }), onSuccess: (entry) => { setAdding(false); setTmdbId(""); setOffset(0); setNotice({ message: `《${entry.title}》已加入持续找资源清单。` }); refresh(); }, onError });
  const action = useMutation({ mutationFn: ({ entry, action }: { entry: Entry; action: "pause" | "resume" | "search-now" }) => api<Entry>(`/api/v1/watchlist/${entry.id}/${action}`, { method: "POST" }), onSuccess: (_, variables) => { setNotice({ message: variables.action === "search-now" ? "已提交补搜请求，可在仪表盘查看资源补库任务进度。" : variables.action === "pause" ? "已暂停关注该影片。" : "已恢复持续搜索。" }); refresh(); }, onError });
  const remove = useMutation({ mutationFn: () => api(`/api/v1/watchlist/${removing!.id}`, { method: "DELETE" }), onSuccess: () => { setRemoving(null); setNotice({ message: "已移出清单，媒体库中的资源会保留。" }); if (entries.data?.items.length === 1 && offset) setOffset(Math.max(0, offset - 30)); refresh(); }, onError });
  const submit = (event: FormEvent) => { event.preventDefault(); add.mutate(); };
  return <div>
    <PageHeader title="持续找资源" desc="暂时找不到的影片可以留在清单中，后台按补搜计划持续查找，找到后可从这里进入媒体详情。" action={<><Button variant="secondary" onClick={() => refresh()}><RefreshIcon className="size-3.5" />刷新</Button><Button onClick={() => { add.reset(); setAdding(true); }}>添加关注</Button></>} />
    {notice && <div className="mb-4"><Alert tone={notice.danger ? "danger" : "success"}>{notice.message}</Alert></div>}
    {entries.data?.supplement_paused && <div className="mb-4"><Alert tone="info">自动入库计划当前已关闭，清单中未暂停的关注仍会按各自计划继续搜索。<button className="sw-focus ml-2 rounded underline underline-offset-2" onClick={() => navigate("/")}>查看计划任务</button></Alert></div>}
    <Card bodyClassName="p-0" title="关注清单" desc={entries.data ? `${entries.data.total} 部影片` : undefined}>
      {entries.isLoading ? <div className="px-5"><LoadingState /></div> : entries.error ? <div className="p-4"><Alert tone="danger">{entries.error.message}</Alert><Button variant="secondary" className="mt-3" onClick={() => entries.refetch()}>重新加载</Button></div> : entries.data?.items.length ? <>
        <div className="divide-y divide-line">{entries.data.items.map((entry) => <article key={entry.id} className="grid gap-4 p-4 sm:p-5 lg:grid-cols-[1fr_auto] lg:items-center">
          <div className="min-w-0"><div className="flex flex-wrap items-center gap-2"><h2 className="text-sm font-semibold text-ink">{entry.title}</h2><Badge tone={entry.status === "found" ? "success" : entry.status === "paused" ? "default" : entry.status === "stopped" ? "warning" : "info"}>{entry.status === "found" ? "已找到资源" : entry.status === "paused" ? "已暂停" : entry.status === "stopped" ? "失败后已停止" : "持续查找中"}</Badge></div><p className="mt-1 text-xs text-ink-faint">{mediaLabels[entry.media_type] || entry.media_type} · {entry.year || "年份未知"} · TMDB {entry.tmdb_id}</p><div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-xs text-ink-soft"><span>已搜索 <strong className="sw-num font-medium text-ink">{entry.search_attempts}</strong> 次</span><span>最近：{entry.last_searched_at ? dateLabel(entry.last_searched_at) : "尚未搜索"}</span>{entry.status === "waiting" && <span>下次：{dateLabel(entry.next_search_at)}</span>}</div></div>
          <div className="flex flex-wrap gap-2">{entry.matched_media_item_id && entry.status === "found" && <Button size="sm" onClick={() => navigate(`/media?item=${encodeURIComponent(entry.matched_media_item_id!)}`)}>查看资源</Button>}{entry.status !== "found" && <><Button size="sm" variant="secondary" disabled={action.isPending} onClick={() => action.mutate({ entry, action: "search-now" })}>{action.isPending && action.variables.entry.id === entry.id && action.variables.action === "search-now" ? "提交中…" : "立即搜索"}</Button><Button size="sm" variant="secondary" disabled={action.isPending} onClick={() => action.mutate({ entry, action: entry.paused ? "resume" : "pause" })}>{entry.paused ? "恢复" : "暂停"}</Button></>}<Button size="sm" variant="ghost" onClick={() => { remove.reset(); setRemoving(entry); }}>移出</Button></div>
        </article>)}</div>
        <div className="flex items-center justify-between gap-3 border-t border-line px-4 py-3"><span className="text-xs text-ink-faint">第 {Math.floor(offset / 30) + 1} 页</span><div className="flex gap-2"><Button size="sm" variant="secondary" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 30))}>上一页</Button><Button size="sm" variant="secondary" disabled={offset + 30 >= entries.data.total} onClick={() => setOffset(offset + 30)}>下一页</Button></div></div>
      </> : <EmptyState icon={<ClockIcon className="size-5" />} title="把想看的影片留在这里" desc="在定向搜索确认影片身份后，即使没有找到资源，也可以一键加入持续搜索清单。" action={<Button onClick={() => navigate("/directed-search")}>先搜索一部影片</Button>} />}
    </Card>
    {adding && <Modal title="添加持续搜索" desc="使用 TMDB 身份确认你要找的影片，名称和年份会自动读取。" onClose={() => { if (!add.isPending) setAdding(false); }}>
      <form onSubmit={submit} className="space-y-4"><div className="grid grid-cols-[1fr_130px] gap-3"><Field label="TMDB 编号" htmlFor="watch-tmdb" hint="也可前往定向搜索，按片名查找后加入"><input id="watch-tmdb" className="sw-field sw-num" inputMode="numeric" pattern="[1-9][0-9]{0,15}" value={tmdbId} onChange={(event) => setTmdbId(event.target.value)} placeholder="例如 1367555" required /></Field><Field label="媒体类型" htmlFor="watch-type"><select id="watch-type" className="sw-field" value={mediaType} onChange={(event) => setMediaType(event.target.value)}>{Object.entries(subscribeMediaLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></Field></div>{add.error && <Alert tone="danger">{add.error.message}</Alert>}<div className="flex justify-end gap-2 border-t border-line pt-4"><Button variant="secondary" onClick={() => navigate("/directed-search")}>按片名搜索</Button><Button type="submit" disabled={add.isPending} loading={add.isPending}>加入清单</Button></div></form>
    </Modal>}
    {removing && <Modal size="sm" title="移出持续搜索清单" desc={removing.title} onClose={() => { if (!remove.isPending) setRemoving(null); }} footer={<div className="flex justify-end gap-2"><Button variant="secondary" disabled={remove.isPending} onClick={() => setRemoving(null)}>取消</Button><Button variant="danger" disabled={remove.isPending} loading={remove.isPending} onClick={() => remove.mutate()}>确认移出</Button></div>}><p className="text-sm leading-6 text-ink-soft">停止关注这部影片，已有媒体文件和资源记录会保留。</p>{remove.error && <div className="mt-3"><Alert tone="danger">{remove.error.message}</Alert></div>}</Modal>}
  </div>;
}
