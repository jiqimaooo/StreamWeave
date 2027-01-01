import { FormEvent, useEffect, useState } from "react";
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
  Switch,
} from "../components/ui";
import {
  BookmarkIcon,
  ExternalLinkIcon,
  FilmIcon,
  PencilIcon,
  RefreshIcon,
  SearchIcon,
  SlidersIcon,
  TrashIcon,
} from "../components/icons";
import { useToast } from "../components/Toast";
import { DoubanQrLoginModal } from "../components/DoubanQrLoginModal";
import { api } from "../lib/api";
import { formatShortTime, mediaTypeLabels, tmdbPosterUrl } from "../lib/format";
import { useDebouncedValue } from "../lib/hooks";
import { navigate } from "../lib/router";

type WishState = "synced" | "pending_emby" | "watching" | "unmatched" | "removed";

type WishCounts = {
  total: number;
  active: number;
  synced: number;
  pending_emby: number;
  watching: number;
  unmatched: number;
  removed: number;
};

type DoubanWishItem = {
  id: string;
  emby_user_id: string;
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

type DoubanWishBinding = {
  emby_user_id: string;
  emby_user_name: string;
  is_admin: boolean;
  bound: boolean;
  douban_user_id: string;
  douban_nickname: string | null;
  cookie_configured: boolean;
  emby_collection_id: string | null;
  emby_collection_name: string;
  display_collection_name: string;
  auto_subscribe: boolean;
  sync_removals: boolean;
  max_items: number;
  last_synced_at: string | null;
  last_sync_status: string | null;
  last_sync_error: string | null;
  last_sync_summary: {
    channel?: string;
    warnings?: string[];
  } | null;
  counts: WishCounts;
};

type DoubanWishBindingsResponse = {
  emby_enabled: boolean;
  collection_name: string;
  bindings: DoubanWishBinding[];
  total_users: number;
  bound_users: number;
};

type DoubanWishSummary = {
  configured: boolean;
  multi_user_mode?: boolean;
  bindings_count?: number;
  bound_count?: number;
  douban_user_id: string;
  douban_nickname?: string | null;
  cookie_configured: boolean;
  collection_name: string;
  emby_user_id: string;
  emby_user_name?: string;
  emby_collection_id?: string | null;
  emby_collection_name?: string;
  auto_subscribe: boolean;
  sync_removals: boolean;
  max_items?: number;
  last_synced_at?: string | null;
  last_sync_status?: string | null;
  last_sync_error?: string | null;
  counts: WishCounts;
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
  const [selectedUserId, setSelectedUserId] = useState<string>("");
  const [status, setStatus] = useState<"all" | WishState>("all");
  const [searchInput, setSearchInput] = useState("");
  const search = useDebouncedValue(searchInput);
  const [offset, setOffset] = useState(0);

  // TMDB 绑定弹窗
  const [binding, setBinding] = useState<DoubanWishItem | null>(null);
  const [bindMode, setBindMode] = useState<"search" | "id">("search");
  const [bindType, setBindType] = useState<"movie" | "tv" | "anime">("movie");
  const [tmdbQuery, setTmdbQuery] = useState("");
  const debouncedTmdbQuery = useDebouncedValue(tmdbQuery.trim(), 350);
  const [manualTmdbId, setManualTmdbId] = useState("");

  // 扫码绑定弹窗（可绑定指定 Emby 用户，也可在无 Emby 模式下走旧流程）
  const [qrTarget, setQrTarget] = useState<{ embyUserId?: string; embyUserName?: string } | null>(null);

  // 手动编辑某位 Emby 用户的豆瓣绑定配置弹窗
  const [editingUser, setEditingUser] = useState<DoubanWishBinding | null>(null);
  const [editDoubanId, setEditDoubanId] = useState("");
  const [editCookie, setEditCookie] = useState("");
  const [editClearCookie, setEditClearCookie] = useState(false);
  const [editAutoSubscribe, setEditAutoSubscribe] = useState(true);
  const [editSyncRemovals, setEditSyncRemovals] = useState(true);
  const [editMaxItems, setEditMaxItems] = useState("500");
  const [validateResult, setValidateResult] = useState<{ ok: boolean; message: string } | null>(null);

  // 解绑二次确认弹窗
  const [unbindingUser, setUnbindingUser] = useState<DoubanWishBinding | null>(null);

  const bindingsQuery = useQuery({
    queryKey: ["douban-wish-bindings"],
    queryFn: () => api<DoubanWishBindingsResponse>("/api/v1/douban-wish/bindings"),
    refetchInterval: 30_000,
  });

  const bindingsList = bindingsQuery.data?.bindings ?? [];
  const multiUserMode = bindingsList.length > 0;

  useEffect(() => {
    if (!bindingsList.length) {
      if (selectedUserId) setSelectedUserId("");
      return;
    }
    if (!selectedUserId || !bindingsList.some((b) => b.emby_user_id === selectedUserId)) {
      const preferred = bindingsList.find((b) => b.bound) || bindingsList[0];
      setSelectedUserId(preferred.emby_user_id);
      setOffset(0);
    }
  }, [bindingsList, selectedUserId]);

  const selectedBinding =
    bindingsList.find((b) => b.emby_user_id === selectedUserId) || bindingsList[0] || null;

  const summary = useQuery({
    queryKey: ["douban-wish-summary", selectedBinding?.emby_user_id || "__global__"],
    enabled: !bindingsQuery.isLoading,
    queryFn: () => {
      const qs = selectedBinding?.emby_user_id
        ? `?emby_user_id=${encodeURIComponent(selectedBinding.emby_user_id)}`
        : "";
      return api<DoubanWishSummary>(`/api/v1/douban-wish/summary${qs}`);
    },
    refetchInterval: (query) => {
      const taskStatus = query.state.data?.task?.status;
      return taskStatus === "queued" || taskStatus === "running" ? 3000 : 30_000;
    },
  });

  const shouldLoadItems = multiUserMode
    ? Boolean(selectedBinding?.bound)
    : Boolean(summary.data?.configured);

  const entries = useQuery({
    queryKey: [
      "douban-wish-items",
      selectedBinding?.emby_user_id || "__global__",
      status,
      search,
      offset,
    ],
    enabled: shouldLoadItems,
    queryFn: () => {
      const params = new URLSearchParams({
        status,
        offset: String(offset),
        limit: "30",
      });
      if (selectedBinding?.emby_user_id) {
        params.set("emby_user_id", selectedBinding.emby_user_id);
      }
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
    client.invalidateQueries({ queryKey: ["douban-wish-bindings"] });
    client.invalidateQueries({ queryKey: ["douban-wish-summary"] });
    client.invalidateQueries({ queryKey: ["douban-wish-items"] });
    client.invalidateQueries({ queryKey: ["tasks"] });
    client.invalidateQueries({ queryKey: ["watchlist"] });
    client.invalidateQueries({ queryKey: ["global-summary"] });
  };

  const syncFull = useMutation({
    mutationFn: (embyUserId?: string) =>
      api<{ ok: boolean; message: string }>("/api/v1/douban-wish/sync", {
        method: "POST",
        body: JSON.stringify({
          emby_only: false,
          ...(embyUserId ? { emby_user_id: embyUserId } : {}),
        }),
      }),
    onSuccess: (res) => {
      toast.success("已提交豆瓣想看同步", res.message);
      refresh();
    },
    onError: (err: Error) => toast.error("触发同步失败", err.message),
  });

  const syncEmbyOnly = useMutation({
    mutationFn: (embyUserId?: string) =>
      api<{ ok: boolean; message: string }>("/api/v1/douban-wish/sync", {
        method: "POST",
        body: JSON.stringify({
          emby_only: true,
          ...(embyUserId ? { emby_user_id: embyUserId } : {}),
        }),
      }),
    onSuccess: (res) => {
      toast.success("Emby 合集已对账", res.message);
      refresh();
    },
    onError: (err: Error) => toast.error("同步合集失败", err.message),
  });

  const saveBinding = useMutation({
    mutationFn: (payload: {
      emby_user_id: string;
      douban_user_id?: string;
      douban_cookie?: string;
      clear_cookie?: boolean;
      auto_subscribe: boolean;
      sync_removals: boolean;
      max_items: number;
      trigger_sync: boolean;
    }) =>
      api<{ binding: DoubanWishBinding; queued_sync: boolean }>(
        `/api/v1/douban-wish/bindings/${encodeURIComponent(payload.emby_user_id)}`,
        {
          method: "PUT",
          body: JSON.stringify({
            ...(payload.douban_user_id !== undefined ? { douban_user_id: payload.douban_user_id } : {}),
            ...(payload.douban_cookie ? { douban_cookie: payload.douban_cookie } : {}),
            clear_cookie: Boolean(payload.clear_cookie),
            auto_subscribe: payload.auto_subscribe,
            sync_removals: payload.sync_removals,
            max_items: payload.max_items,
            trigger_sync: payload.trigger_sync,
          }),
        },
      ),
    onSuccess: (res) => {
      setEditingUser(null);
      setValidateResult(null);
      toast.success(
        `已保存「${res.binding.emby_user_name}」的豆瓣配置`,
        res.queued_sync ? "已自动排队同步该成员的豆瓣想看与个人合集。" : undefined,
      );
      refresh();
    },
    onError: (err: Error) => toast.error("保存绑定失败", err.message),
  });

  const validateBinding = useMutation({
    mutationFn: (payload: {
      emby_user_id: string;
      douban_user_id: string;
      douban_cookie: string;
      clear_cookie: boolean;
    }) =>
      api<{ ok: boolean; message: string }>(
        `/api/v1/douban-wish/bindings/${encodeURIComponent(payload.emby_user_id)}/validate`,
        {
          method: "POST",
          body: JSON.stringify({
            douban_user_id: payload.douban_user_id,
            douban_cookie: payload.douban_cookie,
            clear_cookie: payload.clear_cookie,
          }),
        },
      ),
    onSuccess: setValidateResult,
    onError: (err: Error) => setValidateResult({ ok: false, message: err.message }),
  });

  const unbindAccount = useMutation({
    mutationFn: (embyUserId: string) =>
      api<{ ok: boolean; message: string }>(
        `/api/v1/douban-wish/bindings/${encodeURIComponent(embyUserId)}`,
        { method: "DELETE" },
      ),
    onSuccess: (res) => {
      setUnbindingUser(null);
      toast.success("已解绑豆瓣账号", res.message);
      refresh();
    },
    onError: (err: Error) => toast.error("解绑失败", err.message),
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

  const openEditModal = (user: DoubanWishBinding) => {
    saveBinding.reset();
    validateBinding.reset();
    setValidateResult(null);
    setEditingUser(user);
    setEditDoubanId(user.douban_user_id || "");
    setEditCookie("");
    setEditClearCookie(false);
    setEditAutoSubscribe(user.auto_subscribe);
    setEditSyncRemovals(user.sync_removals);
    setEditMaxItems(String(user.max_items || 500));
  };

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

  const submitEditBinding = (triggerSync: boolean, event?: FormEvent) => {
    event?.preventDefault();
    if (!editingUser) return;
    const maxItemsNum = Math.min(2000, Math.max(10, Number(editMaxItems) || 500));
    const trimmedId = editDoubanId.trim();
    if (!trimmedId && !editingUser.bound) {
      toast.warning("请填写豆瓣用户 ID", "支持数字 ID、个性域名或豆瓣个人主页链接。");
      return;
    }
    saveBinding.mutate({
      emby_user_id: editingUser.emby_user_id,
      ...(trimmedId ? { douban_user_id: trimmedId } : {}),
      ...(editCookie.trim() ? { douban_cookie: editCookie.trim() } : {}),
      clear_cookie: editClearCookie,
      auto_subscribe: editAutoSubscribe,
      sync_removals: editSyncRemovals,
      max_items: maxItemsNum,
      trigger_sync: triggerSync,
    });
  };

  const data = summary.data;
  const collectionName = bindingsQuery.data?.collection_name || data?.collection_name || "豆瓣想看";
  const taskRunning = data?.task?.status === "queued" || data?.task?.status === "running";
  const isInitialLoading = bindingsQuery.isLoading || (summary.isLoading && !multiUserMode);

  const renderItemsPanel = () => (
    <>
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
        title={
          selectedBinding
            ? `${selectedBinding.emby_user_name} 的豆瓣想看清单`
            : "豆瓣想看清单"
        }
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
                ? "点击「立即同步豆瓣」开始同步，或在「任务与源」开启定时自动同步。"
                : "尝试切换状态筛选或清空搜索关键词。"
            }
            action={
              status === "all" && !search ? (
                <Button
                  onClick={() => syncFull.mutate(selectedBinding?.emby_user_id)}
                  loading={syncFull.isPending}
                >
                  立即同步豆瓣
                </Button>
              ) : undefined
            }
          />
        )}
      </Card>
    </>
  );

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="豆瓣想看"
          desc="按 Emby 成员账号独立绑定与隔离个人「豆瓣想看」合集：每位用户仅看到自己的想看内容，未绑定用户展示带默认封面的空合集，公共合集全员可见。"
        />
      )}

      {isInitialLoading ? (
        <LoadingState label="正在读取 Emby 成员与豆瓣想看状态…" />
      ) : bindingsQuery.error ? (
        <Alert tone="danger">{(bindingsQuery.error as Error).message}</Alert>
      ) : multiUserMode && selectedBinding ? (
        <div className="space-y-4">
          {/* Emby 成员切换与全局操作区 */}
          <Card
            title="Emby 成员账号"
            desc={`共 ${bindingsList.length} 位活跃成员，已绑定 ${bindingsQuery.data?.bound_users ?? 0} 位 · 客户端统一展示为「${collectionName}」并置顶最左首位`}
            action={
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => void bindingsQuery.refetch()}
                  loading={bindingsQuery.isFetching}
                >
                  刷新成员
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={syncEmbyOnly.isPending}
                  loading={syncEmbyOnly.isPending && !syncEmbyOnly.variables}
                  onClick={() => syncEmbyOnly.mutate(undefined)}
                >
                  同步全部合集
                </Button>
                {(bindingsQuery.data?.bound_users ?? 0) > 0 && (
                  <Button
                    size="sm"
                    disabled={syncFull.isPending || taskRunning}
                    loading={(syncFull.isPending && !syncFull.variables) || taskRunning}
                    onClick={() => syncFull.mutate(undefined)}
                  >
                    <RefreshIcon className="size-3.5" />
                    {taskRunning ? "同步中…" : "同步全部成员"}
                  </Button>
                )}
              </div>
            }
          >
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {bindingsList.map((member) => {
                const active = member.emby_user_id === selectedBinding.emby_user_id;
                const initial = (member.emby_user_name || member.emby_user_id).slice(0, 1).toUpperCase();
                return (
                  <button
                    key={member.emby_user_id}
                    type="button"
                    onClick={() => {
                      setSelectedUserId(member.emby_user_id);
                      setOffset(0);
                      setStatus("all");
                    }}
                    className={`sw-focus flex flex-col gap-2.5 rounded-xl border p-3.5 text-left transition ${
                      active
                        ? "border-accent bg-accent-soft/25 shadow-card ring-1 ring-inset ring-accent-line"
                        : "border-line bg-surface hover:border-line-strong hover:bg-fill/50"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2.5">
                        <span
                          className={`grid size-8 shrink-0 place-items-center rounded-full text-xs font-semibold ${
                            member.bound
                              ? "bg-positive-soft text-positive-ink ring-1 ring-inset ring-positive-line"
                              : "bg-fill text-ink-soft ring-1 ring-inset ring-line"
                          }`}
                        >
                          {initial}
                        </span>
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate text-sm font-semibold text-ink">
                              {member.emby_user_name}
                            </span>
                            {member.is_admin && <Badge tone="outline">管理员</Badge>}
                          </div>
                          <p className="truncate text-2xs text-ink-faint">
                            {member.bound
                              ? `豆瓣：${member.douban_nickname || member.douban_user_id}`
                              : "未绑定豆瓣 · 展示默认空封面"}
                          </p>
                        </div>
                      </div>
                      <Badge tone={member.bound ? "success" : "default"} dot>
                        {member.bound ? "已绑定" : "未绑定"}
                      </Badge>
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5">
                      {member.bound ? (
                        <>
                          <span className="rounded bg-fill px-1.5 py-0.5 text-2xs text-ink-soft">
                            想看 <strong className="sw-num text-ink">{member.counts.active}</strong>
                          </span>
                          <span className="rounded bg-positive-soft/70 px-1.5 py-0.5 text-2xs text-positive-ink">
                            已入合集 <strong className="sw-num">{member.counts.synced}</strong>
                          </span>
                          {member.counts.watching > 0 && (
                            <span className="rounded bg-accent-soft/70 px-1.5 py-0.5 text-2xs text-accent-ink">
                              追更 <strong className="sw-num">{member.counts.watching}</strong>
                            </span>
                          )}
                          {member.auto_subscribe && (
                            <span className="ml-auto text-2xs text-ink-faint">自动追更</span>
                          )}
                        </>
                      ) : (
                        <span className="text-2xs text-ink-faint">
                          点击管理：扫码一键绑定，默认开启自动追更
                        </span>
                      )}
                    </div>
                  </button>
                );
              })}
            </div>
          </Card>

          {/* 当前选中成员的操作详情卡片 */}
          {!selectedBinding.bound ? (
            <Card>
              <EmptyState
                icon={<BookmarkIcon className="size-5" />}
                title={`「${selectedBinding.emby_user_name}」尚未绑定豆瓣账号`}
                desc={`该成员登录 Emby / SenPlayer 后，外层合集最左首位仍会看到专属「${collectionName}」合集（0 部影片，自动展示翡翠默认封面），不会看到其他成员的想看内容。绑定豆瓣后将默认开启自动追更，并在影片入库后自动切换为海报拼图。`}
                action={
                  <div className="flex flex-wrap items-center justify-center gap-2">
                    <Button
                      onClick={() =>
                        setQrTarget({
                          embyUserId: selectedBinding.emby_user_id,
                          embyUserName: selectedBinding.emby_user_name,
                        })
                      }
                    >
                      豆瓣 App 扫码绑定
                    </Button>
                    <Button variant="secondary" onClick={() => openEditModal(selectedBinding)}>
                      <PencilIcon className="size-3.5" />
                      手动填写豆瓣 ID / Cookie
                    </Button>
                    <Button
                      variant="ghost"
                      disabled={syncEmbyOnly.isPending}
                      loading={
                        syncEmbyOnly.isPending &&
                        syncEmbyOnly.variables === selectedBinding.emby_user_id
                      }
                      onClick={() => syncEmbyOnly.mutate(selectedBinding.emby_user_id)}
                    >
                      刷新空合集与默认封面
                    </Button>
                  </div>
                }
              />
            </Card>
          ) : (
            <>
              <div className="sw-card flex flex-col gap-4 p-4 sm:flex-row sm:items-start sm:justify-between sm:p-5">
                <div className="min-w-0 space-y-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-ink">
                      「{selectedBinding.emby_user_name}」的「{collectionName}」合集
                    </span>
                    <Badge tone={selectedBinding.auto_subscribe ? "success" : "default"} dot>
                      {selectedBinding.auto_subscribe ? "自动追更已开" : "自动追更已关"}
                    </Badge>
                    <Badge tone={selectedBinding.cookie_configured ? "success" : "warning"} dot>
                      {selectedBinding.cookie_configured ? "Cookie 已保存" : "仅公开模式"}
                    </Badge>
                    {taskRunning && <Badge tone="info">同步中…</Badge>}
                    {selectedBinding.last_sync_summary?.channel && (
                      <Badge tone="outline">
                        {channelLabels[selectedBinding.last_sync_summary.channel] ||
                          selectedBinding.last_sync_summary.channel}
                      </Badge>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-1.5">
                    <MetricPill label="当前想看" value={selectedBinding.counts.active} />
                    <MetricPill
                      label="已入合集"
                      value={selectedBinding.counts.synced}
                      tone="success"
                    />
                    {selectedBinding.counts.pending_emby > 0 && (
                      <MetricPill
                        label="待入合集"
                        value={selectedBinding.counts.pending_emby}
                        tone="info"
                      />
                    )}
                    <MetricPill
                      label="追更找源中"
                      value={selectedBinding.counts.watching}
                      tone="info"
                    />
                    {selectedBinding.counts.unmatched > 0 && (
                      <MetricPill
                        label="待匹配"
                        value={selectedBinding.counts.unmatched}
                        tone="warning"
                      />
                    )}
                  </div>

                  <p className="text-xs text-ink-faint">
                    豆瓣账号：
                    {selectedBinding.douban_nickname
                      ? `${selectedBinding.douban_nickname}（${selectedBinding.douban_user_id}）`
                      : selectedBinding.douban_user_id}
                    {" · "}
                    底层合集：{selectedBinding.emby_collection_name}
                    {selectedBinding.last_synced_at
                      ? ` · 上次同步：${formatShortTime(selectedBinding.last_synced_at)}`
                      : " · 尚未完成首次同步"}
                  </p>
                  {selectedBinding.last_sync_error && (
                    <p className="text-xs text-critical-ink">
                      最近同步异常：{selectedBinding.last_sync_error}
                    </p>
                  )}
                  {Boolean(selectedBinding.last_sync_summary?.warnings?.length) && (
                    <p className="text-xs text-caution-ink">
                      {selectedBinding.last_sync_summary?.warnings?.[0]}
                    </p>
                  )}
                </div>

                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  <Button
                    size="sm"
                    disabled={syncFull.isPending || taskRunning}
                    loading={
                      (syncFull.isPending && syncFull.variables === selectedBinding.emby_user_id) ||
                      taskRunning
                    }
                    onClick={() => syncFull.mutate(selectedBinding.emby_user_id)}
                  >
                    <RefreshIcon className="size-3.5" />
                    {taskRunning ? "同步中…" : "立即同步"}
                  </Button>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={syncEmbyOnly.isPending}
                    loading={
                      syncEmbyOnly.isPending &&
                      syncEmbyOnly.variables === selectedBinding.emby_user_id
                    }
                    onClick={() => syncEmbyOnly.mutate(selectedBinding.emby_user_id)}
                  >
                    仅同步合集
                  </Button>
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() =>
                      setQrTarget({
                        embyUserId: selectedBinding.emby_user_id,
                        embyUserName: selectedBinding.emby_user_name,
                      })
                    }
                  >
                    扫码换绑
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => openEditModal(selectedBinding)}
                  >
                    <SlidersIcon className="size-3.5" />
                    编辑配置
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="text-critical-ink hover:bg-critical-soft/60 hover:text-critical-ink"
                    onClick={() => setUnbindingUser(selectedBinding)}
                  >
                    <TrashIcon className="size-3.5" />
                    解绑
                  </Button>
                </div>
              </div>

              {renderItemsPanel()}
            </>
          )}
        </div>
      ) : summary.error ? (
        <Alert tone="danger">{(summary.error as Error).message}</Alert>
      ) : !data?.configured ? (
        <Card>
          <EmptyState
            icon={<BookmarkIcon className="size-5" />}
            title="尚未配置 Emby 或豆瓣账号"
            desc="请先在「系统设置 → Emby 服务」完成 Emby 接入，即可在此为每位 Emby 成员独立扫码绑定豆瓣账号；也可以先通过下方按钮配置默认豆瓣账号。"
            action={
              <div className="flex flex-wrap items-center justify-center gap-2">
                <Button onClick={() => setQrTarget({})}>豆瓣 App 扫码一键接入</Button>
                <Button variant="secondary" onClick={() => navigate("/settings?section=emby")}>
                  <SlidersIcon className="size-3.5" />
                  前往配置 Emby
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
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <MetricPill label="当前想看" value={data.counts.active} />
                <MetricPill label="已入合集" value={data.counts.synced} tone="success" />
                <MetricPill label="追更找源中" value={data.counts.watching} tone="info" />
              </div>
              <p className="text-xs text-ink-faint">
                账号 ID：{data.douban_user_id}
                {data.task?.last_finished_at
                  ? ` · 上次同步：${formatShortTime(data.task.last_finished_at)}`
                  : " · 尚未完成首次同步"}
              </p>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              <Button
                size="sm"
                disabled={syncFull.isPending || taskRunning}
                loading={syncFull.isPending || taskRunning}
                onClick={() => syncFull.mutate(undefined)}
              >
                <RefreshIcon className="size-3.5" />
                {taskRunning ? "同步中…" : "立即同步豆瓣"}
              </Button>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => navigate("/settings?section=douban_wish")}
              >
                配置
              </Button>
            </div>
          </div>
          {renderItemsPanel()}
        </div>
      )}

      {/* 手动编辑某位 Emby 用户的豆瓣想看配置弹窗 */}
      {editingUser && (
        <Modal
          size="md"
          eyebrow={`Emby 成员 · ${editingUser.emby_user_name}`}
          title={editingUser.bound ? "编辑豆瓣想看配置" : `为 ${editingUser.emby_user_name} 手动绑定豆瓣`}
          desc="可单独为该成员设置豆瓣账号、Cookie、自动追更与同步移除策略，入库通知会自动标注该成员名称。"
          onClose={() => {
            if (!saveBinding.isPending) setEditingUser(null);
          }}
        >
          <form onSubmit={(e) => submitEditBinding(false, e)} className="space-y-4">
            <Field
              label="豆瓣用户 ID（或个人主页链接）"
              htmlFor="wish-binding-duid"
              hint="支持纯数字 ID、个性域名，或直接粘贴 https://www.douban.com/people/你的ID/"
            >
              <input
                id="wish-binding-duid"
                className="sw-field"
                value={editDoubanId}
                onChange={(e) => {
                  setEditDoubanId(e.target.value);
                  setValidateResult(null);
                }}
                placeholder="例如 160258445 或豆瓣主页链接"
                required={!editingUser.bound}
              />
            </Field>

            <Field
              label="豆瓣 Cookie（可选，强烈推荐防风控）"
              htmlFor="wish-binding-cookie"
              hint={
                editingUser.cookie_configured && !editClearCookie
                  ? "已加密保存 Cookie；留空保留原值，输入新值将覆盖"
                  : "公开主页可留空；若主页私密或想看较多建议扫码或填入 Cookie"
              }
              aside={
                editingUser.cookie_configured ? (
                  <span className="inline-flex items-center gap-1.5">
                    <Badge tone={editClearCookie ? "danger" : "success"} dot>
                      {editClearCookie ? "保存后清空" : "已保存"}
                    </Badge>
                    <button
                      type="button"
                      onClick={() => {
                        setEditClearCookie((prev) => !prev);
                        setEditCookie("");
                        setValidateResult(null);
                      }}
                      className="sw-focus rounded px-1 text-2xs text-ink-faint underline underline-offset-2 hover:text-critical-ink"
                    >
                      {editClearCookie ? "撤销清空" : "清空"}
                    </button>
                  </span>
                ) : undefined
              }
            >
              <input
                id="wish-binding-cookie"
                type="password"
                className="sw-field"
                value={editCookie}
                disabled={editClearCookie}
                onChange={(e) => {
                  setEditCookie(e.target.value);
                  setValidateResult(null);
                }}
                placeholder={
                  editingUser.cookie_configured
                    ? "已加密保存，留空不修改"
                    : "可选：粘贴 douban.com Cookie"
                }
              />
            </Field>

            <div className="space-y-3 rounded-xl border border-line bg-fill/40 p-3.5">
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-xs font-medium text-ink">未入库影片自动追更并搜源</div>
                  <p className="mt-0.5 text-2xs text-ink-faint">
                    默认开启。片库暂无片源时自动加入追更并唤醒补库，入库通知会注明触发成员「{editingUser.emby_user_name}」。
                  </p>
                </div>
                <Switch
                  checked={editAutoSubscribe}
                  onChange={() => setEditAutoSubscribe((v) => !v)}
                  label="未入库影片自动追更并搜源"
                />
              </div>
              <div className="flex items-center justify-between gap-3 border-t border-line pt-3">
                <div className="min-w-0">
                  <div className="text-xs font-medium text-ink">取消想看 / 标为看过后移出合集</div>
                  <p className="mt-0.5 text-2xs text-ink-faint">
                    仅移出该成员个人合集并取消无人共享的待搜追更，绝不删除主库已入库影片。
                  </p>
                </div>
                <Switch
                  checked={editSyncRemovals}
                  onChange={() => setEditSyncRemovals((v) => !v)}
                  label="取消想看后移出合集"
                />
              </div>
            </div>

            <Field
              label="单次全量同步上限"
              htmlFor="wish-binding-max-items"
              hint="按标记想看时间倒序拉取，范围 10–2000"
            >
              <input
                id="wish-binding-max-items"
                type="number"
                min={10}
                max={2000}
                className="sw-field sw-num w-36"
                value={editMaxItems}
                onChange={(e) => setEditMaxItems(e.target.value)}
              />
            </Field>

            {validateResult && (
              <Alert tone={validateResult.ok ? "success" : "danger"}>
                {validateResult.message}
              </Alert>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-4">
              <Button
                type="button"
                variant="outline"
                size="sm"
                loading={validateBinding.isPending}
                disabled={validateBinding.isPending}
                onClick={() =>
                  validateBinding.mutate({
                    emby_user_id: editingUser.emby_user_id,
                    douban_user_id: editDoubanId.trim(),
                    douban_cookie: editCookie.trim(),
                    clear_cookie: editClearCookie,
                  })
                }
              >
                测试连通性
              </Button>
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => setEditingUser(null)}
                  disabled={saveBinding.isPending}
                >
                  取消
                </Button>
                <Button
                  type="submit"
                  variant="secondary"
                  size="sm"
                  loading={saveBinding.isPending}
                  disabled={saveBinding.isPending}
                >
                  仅保存
                </Button>
                <Button
                  type="button"
                  size="sm"
                  loading={saveBinding.isPending}
                  disabled={saveBinding.isPending}
                  onClick={() => submitEditBinding(true)}
                >
                  保存并立即同步
                </Button>
              </div>
            </div>
          </form>
        </Modal>
      )}

      {/* 解绑账号二次确认弹窗 */}
      {unbindingUser && (
        <Modal
          size="sm"
          eyebrow="解绑豆瓣账号"
          title={`确认解绑「${unbindingUser.emby_user_name}」？`}
          desc="解绑后会清空该成员的豆瓣凭据与个人「豆瓣想看」合集，并将封面自动恢复为默认翡翠封面；主库已入库的影片与他人的追更均会安全保留，绝不删除。"
          onClose={() => {
            if (!unbindAccount.isPending) setUnbindingUser(null);
          }}
          footer={
            <div className="flex justify-end gap-2">
              <Button
                variant="secondary"
                size="sm"
                disabled={unbindAccount.isPending}
                onClick={() => setUnbindingUser(null)}
              >
                取消
              </Button>
              <Button
                variant="danger"
                size="sm"
                loading={unbindAccount.isPending}
                disabled={unbindAccount.isPending}
                onClick={() => unbindAccount.mutate(unbindingUser.emby_user_id)}
              >
                确认解绑
              </Button>
            </div>
          }
        >
          <Alert tone="warning">
            即将解除 <strong>{unbindingUser.emby_user_name}</strong> 与豆瓣账号{" "}
            <strong>
              {unbindingUser.douban_nickname
                ? `${unbindingUser.douban_nickname}（${unbindingUser.douban_user_id}）`
                : unbindingUser.douban_user_id}
            </strong>{" "}
            的绑定关系，之后随时可重新扫码绑定。
          </Alert>
        </Modal>
      )}

      {/* 手动绑定 TMDB 弹窗 */}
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

      {/* 豆瓣 App 扫码绑定弹窗 */}
      {qrTarget && (
        <DoubanQrLoginModal
          embyUserId={qrTarget.embyUserId}
          embyUserName={qrTarget.embyUserName}
          onClose={() => setQrTarget(null)}
          onSuccess={(msg) => {
            toast.success("豆瓣账号已绑定", msg);
            refresh();
          }}
        />
      )}
    </div>
  );
}
