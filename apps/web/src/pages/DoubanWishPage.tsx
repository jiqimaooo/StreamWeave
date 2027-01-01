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
  MetricPill,
  Modal,
  PageHeader,
  Segmented,
} from "../components/ui";
import {
  BookmarkIcon,
  ExternalLinkIcon,
  FilmIcon,
  RefreshIcon,
  SearchIcon,
  SlidersIcon,
} from "../components/icons";
import { useToast } from "../components/Toast";
import { DoubanQrLoginModal } from "../components/DoubanQrLoginModal";
import { api } from "../lib/api";
import { formatShortTime, mediaTypeLabels, tmdbPosterUrl } from "../lib/format";
import { useDebouncedValue } from "../lib/hooks";
import { navigate } from "../lib/router";

type WishState = "synced" | "pending_emby" | "watching" | "unmatched" | "removed";

type DoubanWishItem = {
  id: string;
  douban_user_id: string;
  douban_id: string;
  title: string;
  original_title: string | null;
  year: number | null;
  douban_type: string;
  douban_url: string;
  poster_url: string | null;
  wish_at: string | null;
  status: "active" | "removed";
  state: WishState;
  tmdb_id: string | null;
  media_type: string | null;
  match_status: string;
  match_error: string | null;
  media_item_id: string | null;
  media_title: string | null;
  media_poster_path: string | null;
  watchlist_entry_id: string | null;
  managed_watchlist: boolean;
  watchlist_paused: boolean;
  search_attempts: number;
  in_emby_collection: boolean;
  emby_item_id: string | null;
  emby_synced_at: string | null;
  last_seen_at: string | null;
  removed_at: string | null;
};

type DoubanWishSummary = {
  configured: boolean;
  douban_user_id: string;
  cookie_configured: boolean;
  collection_name: string;
  emby_user_id: string;
  auto_subscribe: boolean;
  sync_removals: boolean;
  counts: {
    total: number;
    active: number;
    synced: number;
    pending_emby: number;
    watching: number;
    unmatched: number;
    removed: number;
  };
  task: {
    enabled: boolean;
    status: string;
    phase: string | null;
    last_error: string | null;
    last_finished_at: string | null;
    next_run_at: string | null;
    result?: {
      channel?: string;
      emby_user_name?: string | null;
      collections_view_visible?: boolean | null;
      warnings?: string[];
    } | null;
  } | null;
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

const stateBadgeMeta: Record<WishState, { label: string; tone: "success" | "info" | "warning" | "default" }> = {
  synced: { label: "已同步合集", tone: "success" },
  pending_emby: { label: "已入库待同步", tone: "info" },
  watching: { label: "追更找源中", tone: "info" },
  unmatched: { label: "待匹配 TMDB", tone: "warning" },
  removed: { label: "已移出", tone: "default" },
};

const channelLabels: Record<string, string> = {
  rexxar_cookie: "Rexxar（带 Cookie）",
  rexxar_public: "Rexxar（公开）",
  web_html: "网页端",
  rss: "公开 RSS",
};

const bindTypeLabels: Record<string, string> = {
  movie: "电影",
  tv: "电视剧",
  anime: "动漫",
};

export default function DoubanWishPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const [status, setStatus] = useState<"all" | WishState>("all");
  const [searchInput, setSearchInput] = useState("");
  const search = useDebouncedValue(searchInput);
  const [offset, setOffset] = useState(0);
  const [binding, setBinding] = useState<DoubanWishItem | null>(null);
  const [bindMode, setBindMode] = useState<"search" | "id">("search");
  const [bindType, setBindType] = useState<"movie" | "tv" | "anime">("movie");
  const [tmdbQuery, setTmdbQuery] = useState("");
  const debouncedTmdbQuery = useDebouncedValue(tmdbQuery.trim(), 350);
  const [manualTmdbId, setManualTmdbId] = useState("");
  const [qrOpen, setQrOpen] = useState(false);

  const summary = useQuery({
    queryKey: ["douban-wish-summary"],
    queryFn: () => api<DoubanWishSummary>("/api/v1/douban-wish/summary"),
    refetchInterval: (query) => {
      const taskStatus = query.state.data?.task?.status;
      return taskStatus === "queued" || taskStatus === "running" ? 3000 : 30_000;
    },
  });

  const entries = useQuery({
    queryKey: ["douban-wish-items", status, search, offset],
    enabled: Boolean(summary.data?.configured),
    queryFn: () => {
      const params = new URLSearchParams({
        status,
        offset: String(offset),
        limit: "30",
      });
      if (search.trim()) params.set("query", search.trim());
      return api<{ items: DoubanWishItem[]; total: number }>(`/api/v1/douban-wish/items?${params}`);
    },
    refetchInterval: 30_000,
  });

  const tmdbSearch = useQuery({
    queryKey: ["douban-wish-tmdb-search", debouncedTmdbQuery, bindType],
    enabled: Boolean(binding) && bindMode === "search" && debouncedTmdbQuery.length >= 1,
    queryFn: () =>
      api<{ items: TmdbCandidate[] }>(
        `/api/v1/watchlist/search-tmdb?query=${encodeURIComponent(debouncedTmdbQuery)}&media_type=${bindType}`,
      ),
  });

  const refresh = () => {
    client.invalidateQueries({ queryKey: ["douban-wish-summary"] });
    client.invalidateQueries({ queryKey: ["douban-wish-items"] });
    client.invalidateQueries({ queryKey: ["tasks"] });
    client.invalidateQueries({ queryKey: ["watchlist"] });
    client.invalidateQueries({ queryKey: ["global-summary"] });
  };

  const syncFull = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; message: string }>("/api/v1/douban-wish/sync", {
        method: "POST",
        body: JSON.stringify({ emby_only: false }),
      }),
    onSuccess: (res) => {
      toast.success("已提交豆瓣想看同步", res.message);
      refresh();
    },
    onError: (err: Error) => toast.error("触发同步失败", err.message),
  });

  const syncEmbyOnly = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; message: string }>("/api/v1/douban-wish/sync", {
        method: "POST",
        body: JSON.stringify({ emby_only: true }),
      }),
    onSuccess: (res) => {
      toast.success("Emby 合集已对账", res.message);
      refresh();
    },
    onError: (err: Error) => toast.error("同步合集失败", err.message),
  });

  const retryMatch = useMutation({
    mutationFn: (itemId: string) =>
      api<{ matched: boolean; item: DoubanWishItem }>(
        `/api/v1/douban-wish/items/${encodeURIComponent(itemId)}/retry-match`,
        { method: "POST" },
      ),
    onSuccess: (res) => {
      if (res.matched) {
        toast.success(`《${res.item.title}》已匹配 TMDB ${res.item.tmdb_id}`);
      } else {
        toast.warning(`《${res.item.title}》仍未自动匹配`, res.item.match_error || "请尝试手动绑定 TMDB");
      }
      refresh();
    },
    onError: (err: Error) => toast.error("重试匹配失败", err.message),
  });

  const bindTmdb = useMutation({
    mutationFn: (payload: { itemId: string; tmdb_id: string; media_type: string }) =>
      api<{ item: DoubanWishItem }>(
        `/api/v1/douban-wish/items/${encodeURIComponent(payload.itemId)}/bind-tmdb`,
        {
          method: "POST",
          body: JSON.stringify({ tmdb_id: payload.tmdb_id, media_type: payload.media_type }),
        },
      ),
    onSuccess: (res) => {
      setBinding(null);
      setManualTmdbId("");
      setTmdbQuery("");
      toast.success(`已绑定《${res.item.title}》`, `TMDB ${res.item.tmdb_id}，已自动联动片库与合集。`);
      refresh();
    },
    onError: (err: Error) => toast.error("绑定失败", err.message),
  });

  const openBindModal = (item: DoubanWishItem) => {
    bindTmdb.reset();
    setBinding(item);
    setBindMode("search");
    setBindType(item.douban_type === "tv" ? "tv" : "movie");
    setTmdbQuery(item.title);
    setManualTmdbId(item.tmdb_id || "");
  };

  const submitManualBind = (event: FormEvent) => {
    event.preventDefault();
    if (!binding) return;
    bindTmdb.mutate({
      itemId: binding.id,
      tmdb_id: manualTmdbId.trim(),
      media_type: bindType,
    });
  };

  const data = summary.data;
  const taskRunning = data?.task?.status === "queued" || data?.task?.status === "running";

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="豆瓣想看"
          desc="自动拉取个人豆瓣「想看」清单，未入库影片自动追更补库，已入库影片同步至 Emby 原生合集。"
        />
      )}

      {summary.isLoading ? (
        <LoadingState label="正在读取豆瓣想看同步状态…" />
      ) : summary.error ? (
        <Alert tone="danger">{(summary.error as Error).message}</Alert>
      ) : !data?.configured ? (
        <Card>
          <EmptyState
            icon={<BookmarkIcon className="size-5" />}
            title="尚未接入豆瓣账号"
            desc="在系统设置填写你的豆瓣用户 ID（及可选 Cookie）与目标 Emby 合集名称后，即可自动把豆瓣「想看」同步到 Emby / SenPlayer 合集，并自动为未入库影片找源。"
            action={
              <div className="flex flex-wrap items-center justify-center gap-2">
                <Button onClick={() => setQrOpen(true)}>豆瓣 App 扫码一键接入</Button>
                <Button variant="secondary" onClick={() => navigate("/settings?section=douban_wish")}>
                  <SlidersIcon className="size-3.5" />
                  手动配置
                </Button>
              </div>
            }
          />
        </Card>
      ) : (
        <div className="space-y-4">
          <div className="sw-card flex flex-col gap-4 p-4 sm:flex-row sm:items-center sm:justify-between sm:p-5">
            <div className="min-w-0 space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-sm font-semibold text-ink">
                  Emby 合集：「{data.collection_name}」
                </span>
                <Badge tone={data.task?.enabled ? "success" : "default"} dot>
                  {data.task?.enabled ? "定时同步已开启" : "定时同步已关闭"}
                </Badge>
                {taskRunning && <Badge tone="info">同步中…</Badge>}
                {data.task?.result?.channel && (
                  <Badge tone="outline">
                    {channelLabels[data.task.result.channel] || data.task.result.channel}
                  </Badge>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <MetricPill label="当前想看" value={data.counts.active} />
                <MetricPill label="已入合集" value={data.counts.synced} tone="success" />
                {data.counts.pending_emby > 0 && (
                  <MetricPill label="待入合集" value={data.counts.pending_emby} tone="info" />
                )}
                <MetricPill label="追更找源中" value={data.counts.watching} tone="info" />
                {data.counts.unmatched > 0 && (
                  <MetricPill label="待匹配" value={data.counts.unmatched} tone="warning" />
                )}
              </div>
              <p className="text-xs text-ink-faint">
                账号 ID：{data.douban_user_id}
                {data.task?.result?.emby_user_name ? ` · Emby 用户：${data.task.result.emby_user_name}` : ""}
                {data.task?.last_finished_at
                  ? ` · 上次同步：${formatShortTime(data.task.last_finished_at)}`
                  : " · 尚未完成首次同步"}
              </p>
              {data.task?.result?.collections_view_visible === false && (
                <p className="text-xs text-caution-ink">
                  提示：当前 Emby 用户视图中未检测到「合集」库，请在 Emby 后台启用合集显示，以便在 SenPlayer 中查看。
                </p>
              )}
              {Boolean(data.task?.result?.warnings?.length) && (
                <p className="text-xs text-caution-ink">{data.task?.result?.warnings?.[0]}</p>
              )}
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={syncEmbyOnly.isPending}
                loading={syncEmbyOnly.isPending}
                onClick={() => syncEmbyOnly.mutate()}
              >
                仅同步合集
              </Button>
              <Button
                size="sm"
                disabled={syncFull.isPending || taskRunning}
                loading={syncFull.isPending || taskRunning}
                onClick={() => syncFull.mutate()}
              >
                <RefreshIcon className="size-3.5" />
                {taskRunning ? "同步中…" : "立即同步豆瓣"}
              </Button>
              <Button size="sm" variant="ghost" onClick={() => navigate("/settings?section=douban_wish")}>
                配置
              </Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <Segmented
              value={status}
              label="想看状态筛选"
              onChange={(val) => {
                setStatus(val as typeof status);
                setOffset(0);
              }}
              options={[
                { value: "all", label: "全部" },
                { value: "synced", label: "已入合集" },
                { value: "pending_emby", label: "待入合集" },
                { value: "watching", label: "追更中" },
                { value: "unmatched", label: "待匹配" },
                { value: "removed", label: "已移出" },
              ]}
            />
            <div className="relative w-full sm:w-64">
              <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
              <input
                value={searchInput}
                onChange={(e) => {
                  setSearchInput(e.target.value);
                  setOffset(0);
                }}
                placeholder="筛选片名、豆瓣 ID 或 TMDB ID"
                aria-label="筛选片名、豆瓣 ID 或 TMDB ID"
                className={`${fieldClass} !min-h-9 pl-9 text-xs`}
              />
            </div>
          </div>

          <Card
            bodyClassName="p-0"
            title="豆瓣想看清单"
            desc={entries.data ? `${entries.data.total} 条记录` : undefined}
          >
            {entries.isLoading ? (
              <div className="px-5">
                <LoadingState />
              </div>
            ) : entries.error ? (
              <div className="p-4">
                <Alert tone="danger">{(entries.error as Error).message}</Alert>
              </div>
            ) : entries.data?.items.length ? (
              <>
                <div className="divide-y divide-line">
                  {entries.data.items.map((item) => {
                    const badge = stateBadgeMeta[item.state];
                    const poster = tmdbPosterUrl(item.media_poster_path, "w92");
                    return (
                      <article
                        key={item.id}
                        className="grid gap-4 p-4 sm:p-5 lg:grid-cols-[1fr_auto] lg:items-center"
                      >
                        <div className="flex min-w-0 items-start gap-3.5">
                          <div className="grid h-14 w-10 shrink-0 place-items-center overflow-hidden rounded bg-fill text-ink-faint">
                            {poster ? (
                              <img src={poster} alt="" className="size-full object-cover" />
                            ) : (
                              <FilmIcon className="size-4" />
                            )}
                          </div>
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <h3 className="truncate text-sm font-semibold text-ink">{item.title}</h3>
                              <Badge tone={badge.tone}>{badge.label}</Badge>
                              {item.media_type && (
                                <Badge tone="outline">
                                  {mediaTypeLabels[item.media_type] || item.media_type}
                                </Badge>
                              )}
                            </div>
                            <p className="mt-1 text-xs text-ink-faint">
                              {item.original_title && item.original_title !== item.title
                                ? `${item.original_title} · `
                                : ""}
                              {item.year || "年份未知"} · 豆瓣 {item.douban_id}
                              {item.tmdb_id ? ` · TMDB ${item.tmdb_id}` : ""}
                            </p>
                            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-ink-soft">
                              {item.wish_at && <span>标记想看：{formatShortTime(item.wish_at)}</span>}
                              {item.state === "synced" && item.emby_synced_at && (
                                <span>合集同步：{formatShortTime(item.emby_synced_at)}</span>
                              )}
                              {item.state === "watching" && (
                                <span>
                                  自动追更已搜 <strong className="sw-num text-ink">{item.search_attempts}</strong> 次
                                </span>
                              )}
                              {item.state === "removed" && item.removed_at && (
                                <span>移出时间：{formatShortTime(item.removed_at)}（主库影片已保留）</span>
                              )}
                              {item.state === "unmatched" && item.match_error && (
                                <span className="text-caution-ink">{item.match_error}</span>
                              )}
                            </div>
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          {item.media_item_id && (
                            <Button
                              size="sm"
                              onClick={() =>
                                navigate(`/media?item=${encodeURIComponent(item.media_item_id!)}`)
                              }
                            >
                              查看影片
                            </Button>
                          )}
                          {item.state === "watching" && (
                            <Button size="sm" variant="secondary" onClick={() => navigate("/watchlist")}>
                              查看追更
                            </Button>
                          )}
                          {item.state === "unmatched" && (
                            <>
                              <Button
                                size="sm"
                                variant="secondary"
                                disabled={retryMatch.isPending}
                                loading={retryMatch.isPending && retryMatch.variables === item.id}
                                onClick={() => retryMatch.mutate(item.id)}
                              >
                                重试匹配
                              </Button>
                              <Button size="sm" onClick={() => openBindModal(item)}>
                                绑定 TMDB
                              </Button>
                            </>
                          )}
                          {item.status === "active" && item.state !== "unmatched" && (
                            <Button size="sm" variant="ghost" onClick={() => openBindModal(item)}>
                              修改绑定
                            </Button>
                          )}
                          <a
                            href={item.douban_url}
                            target="_blank"
                            rel="noreferrer"
                            className="sw-focus inline-flex items-center gap-1 rounded-field px-2 py-1.5 text-xs text-ink-faint transition hover:bg-fill hover:text-ink"
                          >
                            豆瓣
                            <ExternalLinkIcon className="size-3" />
                          </a>
                        </div>
                      </article>
                    );
                  })}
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
                icon={<BookmarkIcon className="size-5" />}
                title={status === "all" && !search ? "尚未拉取到豆瓣想看记录" : "当前筛选条件下没有记录"}
                desc={
                  status === "all" && !search
                    ? "点击右上角「立即同步豆瓣」开始同步，或在「任务与源」开启定时自动同步。"
                    : "尝试切换状态筛选或清空搜索关键词。"
                }
                action={
                  status === "all" && !search ? (
                    <Button onClick={() => syncFull.mutate()} loading={syncFull.isPending}>
                      立即同步豆瓣
                    </Button>
                  ) : undefined
                }
              />
            )}
          </Card>
        </div>
      )}

      {binding && (
        <Modal
          size="md"
          title={`绑定 TMDB 影片 · ${binding.title}`}
          desc="选择准确的 TMDB 条目后，会自动关联片库、加入追更或同步进 Emby 合集。"
          onClose={() => {
            if (!bindTmdb.isPending) setBinding(null);
          }}
        >
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Segmented
                value={bindMode}
                size="sm"
                label="绑定方式"
                onChange={(v) => setBindMode(v as "search" | "id")}
                options={[
                  { value: "search", label: "按片名搜索" },
                  { value: "id", label: "输入 TMDB 编号" },
                ]}
              />
              <select
                aria-label="选择媒体类型"
                className={`${fieldClass} !min-h-8 w-28 text-xs`}
                value={bindType}
                onChange={(e) => setBindType(e.target.value as "movie" | "tv" | "anime")}
              >
                {Object.entries(bindTypeLabels).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </div>

            {bindMode === "search" ? (
              <div className="space-y-3">
                <Field label="检索 TMDB 片名" htmlFor="douban-bind-search">
                  <div className="relative">
                    <SearchIcon className="pointer-events-none absolute left-3 top-3 size-4 text-ink-faint" />
                    <input
                      id="douban-bind-search"
                      className="sw-field pl-9"
                      value={tmdbQuery}
                      onChange={(e) => setTmdbQuery(e.target.value)}
                      placeholder="输入中文名或原名"
                      autoFocus
                    />
                  </div>
                </Field>
                {tmdbSearch.isLoading && <LoadingState label="正在检索 TMDB…" />}
                {tmdbSearch.error && <Alert tone="danger">{(tmdbSearch.error as Error).message}</Alert>}
                {tmdbSearch.data && tmdbSearch.data.items.length === 0 && debouncedTmdbQuery && (
                  <p className="py-6 text-center text-xs text-ink-faint">
                    没有找到匹配的 TMDB 条目，请更换片名或切换「电影 / 电视剧 / 动漫」。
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
                            loading={bindTmdb.isPending && bindTmdb.variables?.tmdb_id === cand.tmdb_id}
                            disabled={bindTmdb.isPending}
                            onClick={() =>
                              bindTmdb.mutate({
                                itemId: binding.id,
                                tmdb_id: cand.tmdb_id,
                                media_type: cand.media_type,
                              })
                            }
                          >
                            绑定
                          </Button>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            ) : (
              <form onSubmit={submitManualBind} className="space-y-4">
                <Field label="TMDB 编号" htmlFor="douban-bind-id" hint="纯数字 ID，例如 278">
                  <input
                    id="douban-bind-id"
                    className="sw-field sw-num"
                    inputMode="numeric"
                    pattern="[1-9][0-9]{0,15}"
                    value={manualTmdbId}
                    onChange={(event) => setManualTmdbId(event.target.value)}
                    placeholder="例如 278"
                    required
                  />
                </Field>
                {bindTmdb.error && <Alert tone="danger">{(bindTmdb.error as Error).message}</Alert>}
                <div className="flex justify-end gap-2 border-t border-line pt-4">
                  <Button variant="secondary" onClick={() => setBinding(null)}>
                    取消
                  </Button>
                  <Button type="submit" disabled={bindTmdb.isPending} loading={bindTmdb.isPending}>
                    确认绑定
                  </Button>
                </div>
              </form>
            )}
          </div>
        </Modal>
      )}

      {qrOpen && (
        <DoubanQrLoginModal
          onClose={() => setQrOpen(false)}
          onSuccess={(msg) => {
            toast.success("豆瓣账号已接入", msg);
            refresh();
          }}
        />
      )}
    </div>
  );
}
