import { FormEvent, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  Field,
  fieldClass,
  LoadingState,
  Modal,
  PageHeader,
  Segmented,
} from "../components/ui";
import { ClockIcon, FilmIcon, RefreshIcon, SearchIcon } from "../components/icons";
import { useToast } from "../components/Toast";
import { api } from "../lib/api";
import { formatShortTime, mediaTypeLabels, tmdbPosterUrl } from "../lib/format";
import { useDebouncedValue } from "../lib/hooks";
import { navigate } from "../lib/router";

type Entry = {
  id: string;
  tmdb_id: string;
  media_type: string;
  title: string;
  year: number | null;
  paused: boolean;
  status: "paused" | "found" | "waiting" | "stopped";
  search_attempts: number;
  last_searched_at: string | null;
  next_search_at: string | null;
  matched_media_item_id: string | null;
};

type TmdbCandidate = {
  tmdb_id: string;
  media_type: "movie" | "tv" | "anime";
  title: string;
  original_title: string | null;
  year: number | null;
  overview: string | null;
  poster_path: string | null;
};

const subscribeMediaLabels: Record<string, string> = {
  movie: "电影",
  tv: "电视剧",
  anime: "动漫",
};

export default function WatchlistPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const [status, setStatus] = useState<"all" | "waiting" | "found" | "paused" | "stopped">("all");
  const [searchInput, setSearchInput] = useState("");
  const search = useDebouncedValue(searchInput);
  const [offset, setOffset] = useState(0);
  const [adding, setAdding] = useState(false);
  const [addMode, setAddMode] = useState<"search" | "id">("search");
  const [tmdbQuery, setTmdbQuery] = useState("");
  const debouncedTmdbQuery = useDebouncedValue(tmdbQuery.trim(), 350);
  const [tmdbId, setTmdbId] = useState("");
  const [mediaType, setMediaType] = useState<"movie" | "tv" | "anime">("movie");
  const [removing, setRemoving] = useState<Entry | null>(null);

  const entries = useQuery({
    queryKey: ["watchlist", status, search, offset],
    queryFn: () => {
      const params = new URLSearchParams({
        status,
        offset: String(offset),
        limit: "30",
      });
      if (search.trim()) params.set("query", search.trim());
      return api<{ items: Entry[]; total: number }>(`/api/v1/watchlist?${params}`);
    },
    refetchInterval: 30_000,
  });

  const tmdbSearch = useQuery({
    queryKey: ["watchlist-tmdb-search", debouncedTmdbQuery, mediaType],
    enabled: adding && addMode === "search" && debouncedTmdbQuery.length >= 1,
    queryFn: () =>
      api<{ items: TmdbCandidate[] }>(
        `/api/v1/watchlist/search-tmdb?query=${encodeURIComponent(debouncedTmdbQuery)}&media_type=${mediaType}`,
      ),
  });

  const refresh = () => {
    client.invalidateQueries({ queryKey: ["watchlist"] });
    client.invalidateQueries({ queryKey: ["global-summary"] });
  };

  const onError = (error: Error) => toast.error("操作失败", error.message);

  const add = useMutation({
    mutationFn: (payload: { tmdb_id: string; media_type: string }) =>
      api<Entry>("/api/v1/watchlist", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    onSuccess: (entry) => {
      setAdding(false);
      setTmdbId("");
      setTmdbQuery("");
      setOffset(0);
      toast.success(`《${entry.title}》已加入持续找资源清单`);
      refresh();
    },
    onError,
  });

  const action = useMutation({
    mutationFn: ({ entry, action }: { entry: Entry; action: "pause" | "resume" | "search-now" }) =>
      api<Entry>(`/api/v1/watchlist/${entry.id}/${action}`, { method: "POST" }),
    onSuccess: (_, variables) => {
      toast.success(
        variables.action === "search-now"
          ? "已提交补搜请求"
          : variables.action === "pause"
            ? "已暂停关注该影片"
            : "已恢复持续搜索",
        variables.action === "search-now" ? "可在仪表盘查看后台补库进度。" : undefined,
      );
      refresh();
    },
    onError,
  });

  const remove = useMutation({
    mutationFn: () => api(`/api/v1/watchlist/${removing!.id}`, { method: "DELETE" }),
    onSuccess: () => {
      setRemoving(null);
      toast.success("已移出关注清单", "媒体库中已有的资源文件会保留。");
      if (entries.data?.items.length === 1 && offset) setOffset(Math.max(0, offset - 30));
      refresh();
    },
    onError,
  });

  const submitById = (event: FormEvent) => {
    event.preventDefault();
    add.mutate({ tmdb_id: tmdbId.trim(), media_type: mediaType });
  };

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="持续找资源"
          desc="暂时找不到的影片可以留在清单中，后台按补搜计划持续查找，找到后可从这里直达媒体详情。"
          action={
            <>
              <Button variant="secondary" onClick={refresh}>
                <RefreshIcon className="size-3.5" />
                刷新
              </Button>
              <Button
                onClick={() => {
                  add.reset();
                  setAdding(true);
                }}
              >
                添加关注
              </Button>
            </>
          }
        />
      )}

      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Segmented
          value={status}
          label="关注状态"
          onChange={(val) => {
            setStatus(val as typeof status);
            setOffset(0);
          }}
          options={[
            { value: "all", label: "全部" },
            { value: "waiting", label: "查找中" },
            { value: "found", label: "已找到" },
            { value: "paused", label: "已暂停" },
            { value: "stopped", label: "已停止" },
          ]}
        />
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative w-full sm:w-60">
            <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
            <input
              value={searchInput}
              onChange={(e) => {
                setSearchInput(e.target.value);
                setOffset(0);
              }}
              placeholder="筛选片名或 TMDB ID"
              aria-label="筛选片名或 TMDB ID"
              className={`${fieldClass} !min-h-9 pl-9 text-xs`}
            />
          </div>
          {embedded && (
            <Button
              size="sm"
              onClick={() => {
                add.reset();
                setAdding(true);
              }}
            >
              添加关注
            </Button>
          )}
        </div>
      </div>

      <Card bodyClassName="p-0" title="关注清单" desc={entries.data ? `${entries.data.total} 部影片` : undefined}>
        {entries.isLoading ? (
          <div className="px-5">
            <LoadingState />
          </div>
        ) : entries.error ? (
          <div className="p-4">
            <Alert tone="danger">{entries.error.message}</Alert>
            <Button variant="secondary" className="mt-3" onClick={() => entries.refetch()}>
              重新加载
            </Button>
          </div>
        ) : entries.data?.items.length ? (
          <>
            <div className="divide-y divide-line">
              {entries.data.items.map((entry) => (
                <article
                  key={entry.id}
                  className="grid gap-4 p-4 sm:p-5 lg:grid-cols-[1fr_auto] lg:items-center"
                >
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-sm font-semibold text-ink">{entry.title}</h2>
                      <Badge
                        tone={
                          entry.status === "found"
                            ? "success"
                            : entry.status === "paused"
                              ? "default"
                              : entry.status === "stopped"
                                ? "warning"
                                : "info"
                        }
                      >
                        {entry.status === "found"
                          ? "已找到资源"
                          : entry.status === "paused"
                            ? "已暂停"
                            : entry.status === "stopped"
                              ? "失败后已停止"
                              : "持续查找中"}
                      </Badge>
                    </div>
                    <p className="mt-1 text-xs text-ink-faint">
                      {mediaTypeLabels[entry.media_type] || entry.media_type} · {entry.year || "年份未知"} · TMDB{" "}
                      {entry.tmdb_id}
                    </p>
                    <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-xs text-ink-soft">
                      <span>
                        已搜索 <strong className="sw-num font-medium text-ink">{entry.search_attempts}</strong> 次
                      </span>
                      <span>
                        最近：{entry.last_searched_at ? formatShortTime(entry.last_searched_at) : "尚未搜索"}
                      </span>
                      {entry.status === "waiting" && (
                        <span>
                          下次：{formatShortTime(entry.next_search_at, { fallback: "尚未安排" })}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {entry.matched_media_item_id && entry.status === "found" && (
                      <Button
                        size="sm"
                        onClick={() =>
                          navigate(`/media?item=${encodeURIComponent(entry.matched_media_item_id!)}`)
                        }
                      >
                        查看资源
                      </Button>
                    )}
                    {entry.status !== "found" && (
                      <>
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={action.isPending}
                          onClick={() => action.mutate({ entry, action: "search-now" })}
                        >
                          {action.isPending &&
                          action.variables?.entry.id === entry.id &&
                          action.variables?.action === "search-now"
                            ? "提交中…"
                            : "立即搜索"}
                        </Button>
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={action.isPending}
                          onClick={() =>
                            action.mutate({ entry, action: entry.paused ? "resume" : "pause" })
                          }
                        >
                          {entry.paused ? "恢复" : "暂停"}
                        </Button>
                      </>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => {
                        remove.reset();
                        setRemoving(entry);
                      }}
                    >
                      移出
                    </Button>
                  </div>
                </article>
              ))}
            </div>
            <div className="flex items-center justify-between gap-3 border-t border-line px-4 py-3">
              <span className="text-xs text-ink-faint">第 {Math.floor(offset / 30) + 1} 页</span>
              <div className="flex gap-2">
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={!offset}
                  onClick={() => setOffset(Math.max(0, offset - 30))}
                >
                  上一页
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={offset + 30 >= entries.data.total}
                  onClick={() => setOffset(offset + 30)}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        ) : (
          <EmptyState
            icon={<ClockIcon className="size-5" />}
            title={status === "all" && !search ? "把想看的影片留在这里" : "当前筛选条件下没有关注项"}
            desc="可直接点右上角「添加关注」搜索片名加入，或在定向搜索未找到资源时一键加入。"
            action={
              <Button onClick={() => setAdding(true)}>按片名添加关注</Button>
            }
          />
        )}
      </Card>

      {adding && (
        <Modal
          size="md"
          title="添加持续搜索"
          desc="支持按片名搜索 TMDB 影片并一键加入，或直接填写 TMDB 编号。"
          onClose={() => {
            if (!add.isPending) setAdding(false);
          }}
        >
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Segmented
                value={addMode}
                size="sm"
                label="添加方式"
                onChange={(v) => setAddMode(v as "search" | "id")}
                options={[
                  { value: "search", label: "按片名搜索" },
                  { value: "id", label: "输入 TMDB 编号" },
                ]}
              />
              <select
                aria-label="选择媒体类型"
                className={`${fieldClass} !min-h-8 w-28 text-xs`}
                value={mediaType}
                onChange={(e) => setMediaType(e.target.value as "movie" | "tv" | "anime")}
              >
                {Object.entries(subscribeMediaLabels).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </div>

            {addMode === "search" ? (
              <div className="space-y-3">
                <Field label="影片名称" htmlFor="watch-tmdb-search">
                  <div className="relative">
                    <SearchIcon className="pointer-events-none absolute left-3 top-3 size-4 text-ink-faint" />
                    <input
                      id="watch-tmdb-search"
                      className="sw-field pl-9"
                      value={tmdbQuery}
                      onChange={(e) => setTmdbQuery(e.target.value)}
                      placeholder="输入中文名或原名，例如 沙丘 / 进击的巨人"
                      autoFocus
                    />
                  </div>
                </Field>
                {tmdbSearch.isLoading && <LoadingState label="正在检索 TMDB…" />}
                {tmdbSearch.error && <Alert tone="danger">{tmdbSearch.error.message}</Alert>}
                {tmdbSearch.data && tmdbSearch.data.items.length === 0 && debouncedTmdbQuery && (
                  <p className="py-6 text-center text-xs text-ink-faint">
                    没有找到匹配的 TMDB 条目，请更换关键词或切换媒体类型。
                  </p>
                )}
                {tmdbSearch.data && tmdbSearch.data.items.length > 0 && (
                  <div className="max-h-72 space-y-2 overflow-y-auto pr-1">
                    {tmdbSearch.data.items.map((cand) => {
                      const poster = tmdbPosterUrl(cand.poster_path, "w92");
                      return (
                        <div
                          key={cand.tmdb_id}
                          className="flex items-center justify-between gap-3 rounded-field border border-line bg-surface p-2.5"
                        >
                          <div className="flex min-w-0 items-center gap-3">
                            <div className="grid h-12 w-8 shrink-0 place-items-center overflow-hidden rounded bg-fill text-ink-faint">
                              {poster ? (
                                <img src={poster} alt="" className="size-full object-cover" />
                              ) : (
                                <FilmIcon className="size-4" />
                              )}
                            </div>
                            <div className="min-w-0">
                              <div className="truncate text-sm font-medium text-ink">
                                {cand.title}
                                {cand.year ? ` (${cand.year})` : ""}
                              </div>
                              <div className="mt-0.5 truncate text-2xs text-ink-faint">
                                {cand.original_title && cand.original_title !== cand.title
                                  ? `${cand.original_title} · `
                                  : ""}
                                TMDB {cand.tmdb_id}
                              </div>
                            </div>
                          </div>
                          <Button
                            size="sm"
                            loading={add.isPending && add.variables?.tmdb_id === cand.tmdb_id}
                            disabled={add.isPending}
                            onClick={() =>
                              add.mutate({ tmdb_id: cand.tmdb_id, media_type: cand.media_type })
                            }
                          >
                            加入
                          </Button>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            ) : (
              <form onSubmit={submitById} className="space-y-4">
                <Field label="TMDB 编号" htmlFor="watch-tmdb" hint="纯数字 ID，例如 1367555">
                  <input
                    id="watch-tmdb"
                    className="sw-field sw-num"
                    inputMode="numeric"
                    pattern="[1-9][0-9]{0,15}"
                    value={tmdbId}
                    onChange={(event) => setTmdbId(event.target.value)}
                    placeholder="例如 1367555"
                    required
                  />
                </Field>
                {add.error && <Alert tone="danger">{add.error.message}</Alert>}
                <div className="flex justify-end gap-2 border-t border-line pt-4">
                  <Button variant="secondary" onClick={() => setAdding(false)}>
                    取消
                  </Button>
                  <Button type="submit" disabled={add.isPending} loading={add.isPending}>
                    加入清单
                  </Button>
                </div>
              </form>
            )}
          </div>
        </Modal>
      )}

      {removing && (
        <Modal
          size="sm"
          title="移出持续搜索清单"
          desc={removing.title}
          onClose={() => {
            if (!remove.isPending) setRemoving(null);
          }}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" disabled={remove.isPending} onClick={() => setRemoving(null)}>
                取消
              </Button>
              <Button
                variant="danger"
                disabled={remove.isPending}
                loading={remove.isPending}
                onClick={() => remove.mutate()}
              >
                确认移出
              </Button>
            </div>
          }
        >
          <p className="text-sm leading-6 text-ink-soft">
            停止关注这部影片，已有媒体文件和资源记录会保留。
          </p>
          {remove.error && (
            <div className="mt-3">
              <Alert tone="danger">{remove.error.message}</Alert>
            </div>
          )}
        </Modal>
      )}
    </div>
  );
}
