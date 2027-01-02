import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  Card,
  Drawer,
  EmptyState,
  Field,
  LoadingState,
  Modal,
  PageHeader,
  Segmented,
} from "../components/ui";
import { ChevronDownIcon, DatabaseIcon, FilmIcon, RefreshIcon, SearchIcon } from "../components/icons";
import { EmptyLibraryNotice, resolveEmptyLibraryStage } from "../components/EmptyLibraryBanner";
import type { GlobalSummary } from "../components/Layout";
import PlaybackDiagnosis from "../components/PlaybackDiagnosis";
import { PosterCard } from "../components/PosterCard";
import { useToast } from "../components/Toast";
import { api } from "../lib/api";
import {
  formatBytes,
  itemStatusLabels,
  mediaTypeLabels,
  resolvePosterUrl,
} from "../lib/format";
import { useDebouncedValue } from "../lib/hooks";
import { navigate, useLocationSearch } from "../lib/router";

type Media = {
  id: string;
  title: string;
  original_title: string | null;
  year: number | null;
  media_type: string;
  tmdb_id: string | null;
  status: string;
  poster_path?: string | null;
  poster_url?: string | null;
  file_count: number;
  available_source_count: number;
  warning_file_count?: number;
  resolution?: string | null;
  publication_pending: boolean;
};

type Source = {
  id: string;
  provider: string;
  share_url: string;
  status: string;
  priority: number;
  source_channel: string | null;
};

type MediaFile = {
  id: string;
  filename: string;
  file_size: number | null;
  resolution: string | null;
  codec: string | null;
  hdr_type: string | null;
  status: string;
  logical_path: string | null;
  health_status: string;
  health_detail: { summary?: string };
  health_checked_at: string | null;
  episode: { id: string; season_number: number; episode_number: number; title: string | null } | null;
  sources: Source[];
  copies: { id: string; status: string }[];
};

type ConflictAction =
  | "delete_conflict"
  | "replace_owner"
  | "delete_both"
  | "keep_both"
  | "skip";

const conflictActionLabels: Record<ConflictAction, string> = {
  delete_conflict: "删除冲突项（保留原目录）",
  replace_owner: "删除原占用者，新条目接管",
  delete_both: "同时删除双方（双删垃圾/错配）",
  keep_both: "保留两者（分配独立目录）",
  skip: "暂不处理（跳过）",
};

const conflictActionShort: Record<ConflictAction, string> = {
  delete_conflict: "建议删冲突项",
  replace_owner: "建议替换原项",
  delete_both: "建议双删",
  keep_both: "建议都保留",
  skip: "跳过",
};

type ConflictParty = {
  id: string;
  title: string;
  original_title: string | null;
  year: number | null;
  media_type: string;
  tmdb_id: string | null;
  status: string;
  file_count: number;
  available_source_count: number;
  filenames: string[];
};

type Conflict = {
  media_item_id: string;
  title: string;
  path: string;
  reason: string;
  existing_owner_id: string | null;
  suggested_path: string;
  conflict_item?: ConflictParty | null;
  existing_owner?: ConflictParty | null;
  recommended_action?: ConflictAction;
  recommended_reason?: string;
};

type MediaDetail = Media & {
  overview: string | null;
  files: MediaFile[];
  publication: {
    path: string | null;
    conflict: Pick<Conflict, "reason" | "existing_owner_id" | "suggested_path"> | null;
    pending: boolean;
    last_error: string | null;
  };
  rejections: { share_url: string; reason: string; created_at: string }[];
};

type Preview = {
  token: string;
  action: "reject_sources" | "separate_directory";
  media_item_id: string;
  title: string;
  source_ids?: string[];
  affected_files?: { id: string; filename: string; will_be_unavailable: boolean }[];
  paths?: string[];
  path?: string;
  suggested_path?: string;
  existing_owner_id?: string | null;
  identity_warning?: string;
  tmdb_id?: string;
  filenames?: string[];
};

type PublicationResult = {
  status: "success" | "partial";
  repaired?: number;
  publication?: { errors?: string[] };
  emby_refresh?: unknown;
};

export default function MediaPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const locationSearch = useLocationSearch();

  const globalSummary = useQuery<GlobalSummary>({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    staleTime: 4000,
  });

  const initialParams = new URLSearchParams(window.location.search);
  const [query, setQuery] = useState(() => initialParams.get("query") || "");
  const search = useDebouncedValue(query);
  const [status, setStatus] = useState(() => initialParams.get("status") || "all");
  const [mediaType, setMediaType] = useState(() => initialParams.get("media_type") || "all");
  const [healthFilter, setHealthFilter] = useState(() => initialParams.get("health") || "all");
  const [sort, setSort] = useState<"updated_desc" | "created_desc" | "year_desc" | "title_asc">("updated_desc");
  const [viewMode, setViewMode] = useState<"grid" | "table">(() => {
    try {
      return localStorage.getItem("sw_media_view") === "table" ? "table" : "grid";
    } catch {
      return "grid";
    }
  });
  const [offset, setOffset] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(() => initialParams.get("item"));
  const [selectedSources, setSelectedSources] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [directoryIdentityConfirmed, setDirectoryIdentityConfirmed] = useState(false);
  const [diagnosis, setDiagnosis] = useState<MediaFile | null>(null);
  const [activeConflict, setActiveConflict] = useState<Conflict | null>(null);
  const [singleConflictAction, setSingleConflictAction] = useState<Exclude<ConflictAction, "skip">>("delete_conflict");
  const [batchModalOpen, setBatchModalOpen] = useState(false);
  const [batchDecisions, setBatchDecisions] = useState<Record<string, ConflictAction>>({});

  const changeViewMode = (next: "grid" | "table") => {
    setViewMode(next);
    try {
      localStorage.setItem("sw_media_view", next);
    } catch {
      /* ignore */
    }
  };

  useEffect(() => {
    const params = new URLSearchParams(locationSearch);
    const nextItem = params.get("item");
    const nextType = params.get("media_type");
    const nextHealth = params.get("health");
    const nextStatus = params.get("status");
    const nextQuery = params.get("query");
    setSelectedId(nextItem);
    setMediaType(
      nextType && ["all", "movie", "tv", "anime", "documentary"].includes(nextType)
        ? nextType
        : "all",
    );
    setHealthFilter(
      nextHealth && ["all", "warning", "no_source", "pending_pub"].includes(nextHealth)
        ? nextHealth
        : "all",
    );
    if (!locationSearch) {
      setStatus("all");
      setQuery("");
    } else {
      if (nextStatus !== null) setStatus(nextStatus || "all");
      if (nextQuery !== null) setQuery(nextQuery);
    }
    setSelectedSources([]);
    setReason("");
  }, [locationSearch]);

  const items = useQuery({
    queryKey: ["media-items", search, status, mediaType, healthFilter, sort, offset],
    queryFn: () => {
      const params = new URLSearchParams({
        query: search,
        status,
        media_type: mediaType,
        health: healthFilter,
        sort,
        offset: String(offset),
        limit: "30",
      });
      return api<{ items: Media[]; total: number }>(`/api/v1/media/items?${params}`);
    },
  });

  const conflicts = useQuery({
    queryKey: ["media-conflicts"],
    queryFn: () => api<{ items: Conflict[] }>("/api/v1/media/conflicts"),
  });

  const detail = useQuery({
    queryKey: ["media-detail", selectedId],
    enabled: Boolean(selectedId),
    queryFn: () => api<MediaDetail>(`/api/v1/media/items/${selectedId}`),
  });

  const invalidate = () => {
    client.invalidateQueries({ queryKey: ["media-items"] });
    client.invalidateQueries({ queryKey: ["media-detail"] });
    client.invalidateQueries({ queryKey: ["media-conflicts"] });
    client.invalidateQueries({ queryKey: ["global-summary"] });
  };

  const showError = (error: Error) => toast.error("操作失败", error.message);

  const resultNotice = (result: PublicationResult) => {
    if (result.status === "partial") {
      toast.warning(
        "变更已保存，发布尚未完成",
        result.publication?.errors?.join("；") || "请查看详情中的发布原因，再重试发布。",
      );
    } else {
      toast.success("变更已完成", "媒体目录和资源状态已更新。");
    }
    invalidate();
  };

  const correction = useMutation({
    mutationFn: () =>
      api<Preview>(`/api/v1/media/items/${selectedId}/correction/preview`, {
        method: "POST",
        body: JSON.stringify({ source_ids: selectedSources, reason: reason.trim() }),
      }),
    onSuccess: (data) => {
      confirm.reset();
      setPreview(data);
    },
    onError: showError,
  });

  const directory = useMutation({
    mutationFn: (id: string) =>
      api<Preview>(`/api/v1/media/items/${id}/directory/preview`, { method: "POST" }),
    onSuccess: (data) => {
      confirm.reset();
      setDirectoryIdentityConfirmed(false);
      setPreview(data);
    },
    onError: showError,
  });

  const confirm = useMutation({
    mutationFn: () =>
      api<PublicationResult>(
        `/api/v1/media/items/${preview!.media_item_id}/${
          preview!.action === "reject_sources" ? "correction" : "directory"
        }/confirm`,
        {
          method: "POST",
          body: JSON.stringify({ token: preview!.token, confirm: true }),
        },
      ),
    onSuccess: (result) => {
      setPreview(null);
      setSelectedSources([]);
      setReason("");
      resultNotice(result);
    },
    onError: showError,
  });

  const republish = useMutation({
    mutationFn: () =>
      api<PublicationResult>(`/api/v1/media/items/${selectedId}/republish`, { method: "POST" }),
    onSuccess: resultNotice,
    onError: showError,
  });

  const refreshMetadata = useMutation({
    mutationFn: () =>
      api<{ nfo_files: number; generation_errors: string[]; episode_errors: string[] }>(
        `/api/v1/catalog/items/${selectedId}/refresh-metadata`,
        { method: "POST", timeoutMs: 120_000 },
      ),
    onSuccess: (res) => {
      invalidate();
      const errs = [...(res.generation_errors || []), ...(res.episode_errors || [])];
      if (errs.length) {
        toast.warning("元数据已刷新（含告警）", errs.slice(0, 2).join("；"));
      } else {
        toast.success("TMDB 元数据已刷新", `已更新 ${res.nfo_files} 个 NFO 并触发 Emby 增量刷新。`);
      }
    },
    onError: showError,
  });

  const health = useMutation({
    mutationFn: ({ id, deep }: { id: string; deep: boolean }) =>
      api(`/api/v1/catalog/files/${id}/health-check?deep=${deep}`, {
        method: "POST",
        timeoutMs: deep ? 300_000 : 30_000,
      }),
    onSuccess: () => {
      toast.success("健康检查已完成");
      invalidate();
    },
    onError: showError,
  });

  const resolveConflict = useMutation({
    mutationFn: ({ itemId, action }: { itemId: string; action: Exclude<ConflictAction, "skip"> }) =>
      api<{ status: string; errors?: string[] }>(`/api/v1/media/items/${itemId}/directory/resolve`, {
        method: "POST",
        timeoutMs: 120_000,
        body: JSON.stringify({ action }),
      }),
    onSuccess: (res, vars) => {
      setActiveConflict(null);
      invalidate();
      if (res.status === "success") {
        toast.success("目录冲突已处理", conflictActionLabels[vars.action]);
      } else {
        toast.warning("处理已完成（含告警）", (res.errors || []).join("；") || "请检查发布状态");
      }
    },
    onError: showError,
  });

  const resolveBatch = useMutation({
    mutationFn: (decisions: { media_item_id: string; action: ConflictAction }[]) =>
      api<{ processed: number; succeeded: number; skipped: number; failed: number }>(
        "/api/v1/media/conflicts/resolve-batch",
        {
          method: "POST",
          timeoutMs: 300_000,
          body: JSON.stringify({ decisions }),
        },
      ),
    onSuccess: (res) => {
      setBatchModalOpen(false);
      invalidate();
      if (res.failed > 0) {
        toast.warning(
          "一键处理已结束（部分失败）",
          `成功 ${res.succeeded} 项，跳过 ${res.skipped} 项，失败 ${res.failed} 项。`,
        );
      } else {
        toast.success(
          "一键处理已完成",
          `成功处理 ${res.succeeded} 项${res.skipped ? `，跳过 ${res.skipped} 项` : ""}，并已触发媒体库刷新。`,
        );
      }
    },
    onError: showError,
  });

  const openSingleConflict = (row: Conflict) => {
    const rec = row.recommended_action && row.recommended_action !== "skip"
      ? row.recommended_action
      : "delete_conflict";
    setSingleConflictAction(rec);
    setActiveConflict(row);
  };

  const openBatchConflictModal = (preset?: "recommended" | Exclude<ConflictAction, "skip">) => {
    const list = conflicts.data?.items || [];
    const next: Record<string, ConflictAction> = {};
    for (const row of list) {
      if (!preset || preset === "recommended") {
        next[row.media_item_id] = row.recommended_action || "delete_conflict";
      } else if ((preset === "replace_owner" || preset === "delete_both") && !row.existing_owner_id) {
        next[row.media_item_id] = "delete_conflict";
      } else {
        next[row.media_item_id] = preset;
      }
    }
    setBatchDecisions(next);
    setBatchModalOpen(true);
  };

  const applyBatchPreset = (preset: "recommended" | Exclude<ConflictAction, "skip">) => {
    const list = conflicts.data?.items || [];
    const next: Record<string, ConflictAction> = {};
    for (const row of list) {
      if (preset === "recommended") {
        next[row.media_item_id] = row.recommended_action || "delete_conflict";
      } else if ((preset === "replace_owner" || preset === "delete_both") && !row.existing_owner_id) {
        next[row.media_item_id] = "delete_conflict";
      } else {
        next[row.media_item_id] = preset;
      }
    }
    setBatchDecisions(next);
  };

  const batchSummary = useMemo(() => {
    const counts: Record<ConflictAction, number> = {
      delete_conflict: 0,
      replace_owner: 0,
      delete_both: 0,
      keep_both: 0,
      skip: 0,
    };
    for (const row of conflicts.data?.items || []) {
      const act = batchDecisions[row.media_item_id] || "skip";
      counts[act] += 1;
    }
    return counts;
  }, [batchDecisions, conflicts.data?.items]);

  const syncUrl = (nextItem: string | null, nextType = mediaType, nextHealth = healthFilter) => {
    const params = new URLSearchParams();
    if (nextItem) params.set("item", nextItem);
    if (nextType !== "all") params.set("media_type", nextType);
    if (nextHealth !== "all") params.set("health", nextHealth);
    const qs = params.toString();
    navigate(qs ? `/media?${qs}` : "/media", true);
  };

  const open = (id: string) => {
    setSelectedId(id);
    setSelectedSources([]);
    setReason("");
    syncUrl(id);
  };

  const close = () => {
    setSelectedId(null);
    setSelectedSources([]);
    syncUrl(null);
  };

  const searchResource = (item: Media, episodeId?: string) => {
    const params = new URLSearchParams({ title: item.title, item: item.id });
    if (item.year) params.set("year", String(item.year));
    if (episodeId) params.set("episode", episodeId);
    navigate(`/directed-search?${params}`);
  };

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="媒体资源"
          desc="追溯影片的实际文件和来源，按分类与健康态快速定位异常，支持刷新元数据、目录纠错与单集替换。"
          action={
            <Button variant="secondary" onClick={invalidate}>
              <RefreshIcon className="size-3.5" />
              刷新
            </Button>
          }
        />
      )}

      {conflicts.error && (
        <div className="mb-4">
          <Alert tone="danger">目录冲突读取失败：{conflicts.error.message}</Alert>
        </div>
      )}

      {!!conflicts.data?.items.length && (
        <Card
          title={`目录冲突 · ${conflicts.data.items.length}`}
          desc="已自动比对冲突双方的真实文件名；可选择删除错配/垃圾条目、替换原占用者或保留独立目录。"
          className="mb-5"
          action={
            <Button
              size="sm"
              disabled={resolveBatch.isPending || resolveConflict.isPending}
              onClick={() => openBatchConflictModal("recommended")}
            >
              一键处理
            </Button>
          }
        >
          <div className="divide-y divide-line">
            {conflicts.data.items.map((row) => {
              const rec = row.recommended_action || "delete_conflict";
              const recTone =
                rec === "keep_both" ? "info" : rec === "delete_both" ? "danger" : "warning";
              return (
                <div
                  key={row.media_item_id}
                  className="space-y-2.5 py-3.5 first:pt-0 last:pb-0"
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          className="sw-focus rounded text-sm font-semibold text-ink hover:text-accent-ink"
                          onClick={() => open(row.media_item_id)}
                        >
                          {row.title}
                        </button>
                        <Badge tone={recTone}>{conflictActionShort[rec]}</Badge>
                      </div>
                      <p className="mt-1 break-all text-xs text-ink-faint">{row.path}</p>
                      {row.recommended_reason ? (
                        <p className="mt-1 text-xs text-caution-ink">{row.recommended_reason}</p>
                      ) : (
                        <p className="mt-1 text-xs text-caution-ink">{row.reason}</p>
                      )}
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={resolveConflict.isPending || resolveBatch.isPending}
                        onClick={() => openSingleConflict(row)}
                      >
                        处理方案
                      </Button>
                    </div>
                  </div>

                  {/* 冲突双方文件名直观对比，一眼辨别真片还是垃圾/错配 */}
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <div className="rounded-field border border-line bg-fill/40 px-3 py-2">
                      <div className="flex items-center justify-between gap-2 text-2xs text-ink-faint">
                        <span className="font-medium text-ink-soft">待发布冲突项</span>
                        <span className="sw-num">
                          TMDB {row.conflict_item?.tmdb_id || "未关联"}
                          {row.conflict_item?.year ? ` · ${row.conflict_item.year}` : ""}
                        </span>
                      </div>
                      <div className="mt-1 flex items-center justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => open(row.media_item_id)}
                          className="sw-focus truncate text-left text-xs font-medium text-ink hover:text-accent-ink"
                        >
                          {row.conflict_item?.title || row.title}
                          {row.conflict_item?.original_title &&
                          row.conflict_item.original_title !== (row.conflict_item?.title || row.title)
                            ? `（${row.conflict_item.original_title}）`
                            : ""}
                        </button>
                      </div>
                      <p className="mt-1 break-all text-2xs text-ink-soft">
                        文件：
                        {row.conflict_item?.filenames?.length
                          ? row.conflict_item.filenames.slice(0, 2).join(" / ")
                          : "无关联文件"}
                      </p>
                    </div>

                    <div className="rounded-field border border-line bg-fill/40 px-3 py-2">
                      <div className="flex items-center justify-between gap-2 text-2xs text-ink-faint">
                        <span className="font-medium text-ink-soft">当前目录占用者</span>
                        <span className="sw-num">
                          {row.existing_owner
                            ? `TMDB ${row.existing_owner.tmdb_id || "未关联"}${
                                row.existing_owner.year ? ` · ${row.existing_owner.year}` : ""
                              }`
                            : "外部或历史残留"}
                        </span>
                      </div>
                      {row.existing_owner ? (
                        <>
                          <div className="mt-1 flex items-center justify-between gap-2">
                            <button
                              type="button"
                              onClick={() => open(row.existing_owner!.id)}
                              className="sw-focus truncate text-left text-xs font-medium text-ink hover:text-accent-ink"
                            >
                              {row.existing_owner.title}
                              {row.existing_owner.original_title &&
                              row.existing_owner.original_title !== row.existing_owner.title
                                ? `（${row.existing_owner.original_title}）`
                                : ""}
                            </button>
                          </div>
                          <p className="mt-1 break-all text-2xs text-ink-soft">
                            文件：
                            {row.existing_owner.filenames?.length
                              ? row.existing_owner.filenames.slice(0, 2).join(" / ")
                              : "无关联文件"}
                          </p>
                        </>
                      ) : (
                        <p className="mt-1 text-2xs text-ink-faint">
                          目录内未匹配到库内条目，可能是历史手动文件或旧 NFO。
                        </p>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        </Card>
      )}

      <Card bodyClassName="p-0">
        <div className="space-y-3 border-b border-line p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="relative min-w-[14rem] flex-1">
              <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
              <input
                id="media-search"
                aria-label="搜索媒体"
                className="sw-field pl-9"
                value={query}
                placeholder="搜索影片名、原名或 TMDB ID…"
                onChange={(event) => {
                  setQuery(event.target.value);
                  setOffset(0);
                }}
              />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Segmented
                value={viewMode}
                size="sm"
                label="展示视图"
                onChange={changeViewMode}
                options={[
                  { value: "grid", label: "海报墙" },
                  { value: "table", label: "列表" },
                ]}
              />
              <Button variant="secondary" size="sm" onClick={invalidate}>
                <RefreshIcon className="size-3.5" />
                刷新
              </Button>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
            <select
              id="media-type"
              aria-label="媒体类型"
              className="sw-field !min-h-9 text-xs"
              value={mediaType}
              onChange={(event) => {
                const next = event.target.value;
                setMediaType(next);
                setOffset(0);
                syncUrl(selectedId, next, healthFilter);
              }}
            >
              <option value="all">全部类型</option>
              <option value="movie">电影</option>
              <option value="tv">电视剧 / 综艺</option>
              <option value="anime">动漫</option>
              <option value="documentary">纪录片</option>
            </select>
            <select
              id="media-status"
              aria-label="条目状态"
              className="sw-field !min-h-9 text-xs"
              value={status}
              onChange={(event) => {
                setStatus(event.target.value);
                setOffset(0);
              }}
            >
              <option value="all">全部状态</option>
              <option value="active">已启用</option>
              <option value="invalid">已停用</option>
              <option value="unmatched">未匹配</option>
            </select>
            <select
              id="media-health"
              aria-label="健康与问题筛选"
              className="sw-field !min-h-9 text-xs"
              value={healthFilter}
              onChange={(event) => {
                const next = event.target.value;
                setHealthFilter(next);
                setOffset(0);
                syncUrl(selectedId, mediaType, next);
              }}
            >
              <option value="all">全部健康态</option>
              <option value="warning">存在播放健康异常</option>
              <option value="no_source">无可用来源</option>
              <option value="pending_pub">待发布目录</option>
            </select>
            <select
              id="media-sort"
              aria-label="排序方式"
              className="sw-field !min-h-9 text-xs"
              value={sort}
              onChange={(event) => {
                setSort(event.target.value as typeof sort);
                setOffset(0);
              }}
            >
              <option value="updated_desc">最近更新</option>
              <option value="created_desc">最新入库</option>
              <option value="year_desc">上映年份</option>
              <option value="title_asc">片名排序</option>
            </select>
          </div>
        </div>

        {items.isLoading ? (
          <div className="px-5">
            <LoadingState />
          </div>
        ) : items.error ? (
          <div className="p-4">
            <Alert tone="danger">{items.error.message}</Alert>
            <Button className="mt-3" variant="secondary" onClick={() => items.refetch()}>
              重新加载
            </Button>
          </div>
        ) : items.data?.items.length ? (
          <>
            {viewMode === "grid" ? (
              <div className="grid grid-cols-2 gap-3 p-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
                {items.data.items.map((item) => (
                  <PosterCard key={item.id} item={item} onClick={() => open(item.id)} />
                ))}
              </div>
            ) : (
            <div className="overflow-x-auto">
              <table className="sw-table">
                <thead>
                  <tr>
                    <th className="pl-4">媒体条目</th>
                    <th>类型 / 年份</th>
                    <th>画质 / 文件 / 可用源</th>
                    <th>状态</th>
                    <th className="w-20 pr-4">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {items.data.items.map((item) => {
                    const poster = resolvePosterUrl(item, "thumb");
                    return (
                      <tr key={item.id} className="hover:bg-fill/50">
                        <td className="pl-4">
                          <div className="flex items-center gap-3">
                            <div className="grid h-12 w-8 shrink-0 place-items-center overflow-hidden rounded bg-fill text-ink-faint">
                              {poster ? (
                                <img
                                  src={poster}
                                  alt=""
                                  loading="lazy"
                                  onError={(e) => {
                                    e.currentTarget.style.display = "none";
                                  }}
                                  className="size-full object-cover"
                                />
                              ) : (
                                <FilmIcon className="size-4" />
                              )}
                            </div>
                            <div className="min-w-0">
                              <button
                                type="button"
                                onClick={() => open(item.id)}
                                className="sw-focus max-w-sm rounded text-left font-medium text-ink hover:text-accent-ink"
                              >
                                {item.title}
                              </button>
                              {item.original_title && item.original_title !== item.title && (
                                <p className="mt-0.5 max-w-sm truncate text-2xs text-ink-faint">
                                  {item.original_title}
                                </p>
                              )}
                              <p className="mt-0.5 text-2xs text-ink-faint">
                                TMDB {item.tmdb_id || "未关联"}
                              </p>
                            </div>
                          </div>
                        </td>
                        <td className="whitespace-nowrap">
                          {mediaTypeLabels[item.media_type] || item.media_type}
                          <br />
                          <span className="sw-num text-xs text-ink-faint">
                            {item.year || "年份未知"}
                          </span>
                        </td>
                        <td className="whitespace-nowrap">
                          <div className="flex items-center gap-1.5">
                            <span className="sw-num text-xs text-ink">
                              {item.file_count} 文件 / {item.available_source_count} 源
                            </span>
                            {item.resolution && (
                              <Badge tone="accent">{item.resolution}</Badge>
                            )}
                          </div>
                        </td>
                        <td>
                          <div className="flex flex-wrap items-center gap-1">
                            <Badge
                              tone={
                                item.status === "invalid" || !item.available_source_count
                                  ? "warning"
                                  : "default"
                              }
                            >
                              {item.status === "active" && !item.available_source_count
                                ? "无可用来源"
                                : itemStatusLabels[item.status] || item.status}
                            </Badge>
                            {(item.warning_file_count || 0) > 0 && (
                              <Badge tone="danger" dot>
                                {item.warning_file_count} 异常
                              </Badge>
                            )}
                            {item.publication_pending && (
                              <Badge tone="warning">待发布</Badge>
                            )}
                          </div>
                        </td>
                        <td className="pr-4">
                          <Button variant="secondary" size="sm" onClick={() => open(item.id)}>
                            查看
                          </Button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            )}
            <div className="flex items-center justify-between gap-3 border-t border-line px-4 py-3">
              <span className="text-xs text-ink-faint">
                共 {items.data.total} 项 · 第 {Math.floor(offset / 30) + 1} 页
              </span>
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
                  disabled={offset + 30 >= items.data.total}
                  onClick={() => setOffset(offset + 30)}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        ) : !search.trim() &&
          status === "all" &&
          mediaType === "all" &&
          healthFilter === "all" &&
          resolveEmptyLibraryStage(globalSummary.data) !== "none" ? (
          <EmptyLibraryNotice summary={globalSummary.data} context="media" />
        ) : (
          <EmptyState
            icon={<FilmIcon className="size-5" />}
            title={search.trim() ? `片库中暂无「${search.trim()}」` : "没有符合条件的媒体"}
            desc="调整筛选条件，或直接去搜片与换源查找并一键入库。"
            action={
              <Button
                onClick={() =>
                  navigate(
                    search.trim()
                      ? `/directed-search?title=${encodeURIComponent(search.trim())}`
                      : "/directed-search",
                  )
                }
              >
                {search.trim() ? `定向搜索「${search.trim()}」` : "去搜片与换源"}
              </Button>
            }
          />
        )}
      </Card>

      {selectedId && (
        <Drawer
          title={detail.data?.title || "媒体详情"}
          desc={
            detail.data
              ? `${mediaTypeLabels[detail.data.media_type] || detail.data.media_type} · ${
                  detail.data.year || "年份未知"
                } · TMDB ${detail.data.tmdb_id || "未关联"}`
              : undefined
          }
          onClose={close}
        >
          {detail.isLoading ? (
            <LoadingState />
          ) : detail.error ? (
            <Alert tone="danger">{detail.error.message}</Alert>
          ) : (
            detail.data && (
              <div className="space-y-5">
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => searchResource(detail.data!)}
                  >
                    查找替代资源
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    loading={republish.isPending}
                    disabled={republish.isPending}
                    onClick={() => republish.mutate()}
                  >
                    重新发布目录
                  </Button>
                  {detail.data.tmdb_id && (
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={refreshMetadata.isPending}
                      disabled={refreshMetadata.isPending}
                      onClick={() => refreshMetadata.mutate()}
                    >
                      <DatabaseIcon className="size-3.5" />
                      刷新 TMDB 元数据
                    </Button>
                  )}
                </div>

                {detail.data.original_title && (
                  <p className="text-sm text-ink-soft">原名：{detail.data.original_title}</p>
                )}

                <div className="rounded-card border border-line bg-fill/50 p-3.5">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="text-xs font-medium text-ink">媒体目录</span>
                    <Badge tone={detail.data.publication.pending ? "warning" : "default"}>
                      {detail.data.publication.pending ? "待发布" : "已同步"}
                    </Badge>
                  </div>
                  <p className="break-all font-mono text-2xs leading-5 text-ink-soft">
                    {detail.data.publication.path || "尚未生成目录"}
                  </p>
                  {detail.data.publication.last_error && (
                    <p className="mt-2 text-xs text-critical-ink">
                      {detail.data.publication.last_error}
                    </p>
                  )}
                  {detail.data.publication.conflict && (
                    <div className="mt-3">
                      <Alert tone="warning">{detail.data.publication.conflict.reason}</Alert>
                      <Button
                        className="mt-2"
                        size="sm"
                        variant="secondary"
                        disabled={directory.isPending}
                        onClick={() => directory.mutate(selectedId)}
                      >
                        预览独立目录
                      </Button>
                    </div>
                  )}
                </div>

                <FilesSection
                  detail={detail.data}
                  selectedSources={selectedSources}
                  setSelectedSources={setSelectedSources}
                  healthPending={health.isPending}
                  healthVars={health.variables}
                  onHealthCheck={(id, deep) => health.mutate({ id, deep })}
                  onDiagnose={(file) => setDiagnosis(file)}
                  onReplaceEpisode={(episodeId) => searchResource(detail.data!, episodeId)}
                />

                {selectedSources.length > 0 && (
                  <div className="space-y-3 rounded-card border border-caution-line bg-caution-soft/40 p-4">
                    <h3 className="text-sm font-medium text-ink">
                      纠正已选的 {selectedSources.length} 个来源
                    </h3>
                    <p className="text-xs leading-5 text-ink-soft">
                      解除当前影片与错误来源的关联，并重新加入补搜。确认前可以查看受影响的文件。
                    </p>
                    <Field label="错误原因" htmlFor="correction-reason">
                      <textarea
                        id="correction-reason"
                        className="sw-field py-2"
                        maxLength={500}
                        rows={2}
                        value={reason}
                        onChange={(event) => setReason(event.target.value)}
                        placeholder="例如：实际是另一部剧，文件与影片身份不符"
                      />
                    </Field>
                    <Button
                      size="sm"
                      loading={correction.isPending}
                      disabled={correction.isPending || !reason.trim()}
                      onClick={() => correction.mutate()}
                    >
                      预览纠错变更
                    </Button>
                  </div>
                )}

                {!!detail.data.rejections.length && (
                  <details className="rounded-card border border-line p-3.5">
                    <summary className="sw-focus cursor-pointer text-xs font-medium text-ink">
                      已排除的错误来源 · {detail.data.rejections.length}
                    </summary>
                    <div className="mt-3 space-y-3">
                      {detail.data.rejections.map((row, index) => (
                        <div key={`${row.share_url}-${index}`}>
                          <p className="text-xs text-ink-soft">{row.reason}</p>
                          <p className="mt-1 break-all text-2xs text-ink-faint">{row.share_url}</p>
                        </div>
                      ))}
                    </div>
                  </details>
                )}
              </div>
            )
          )}
        </Drawer>
      )}

      {preview && (
        <Modal
          title={preview.action === "reject_sources" ? "确认资源纠错" : "确认分离目录"}
          desc={preview.title}
          onClose={() => {
            if (!confirm.isPending) setPreview(null);
          }}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" disabled={confirm.isPending} onClick={() => setPreview(null)}>
                取消
              </Button>
              <Button
                loading={confirm.isPending}
                disabled={
                  confirm.isPending ||
                  (preview.action === "separate_directory" && !directoryIdentityConfirmed)
                }
                onClick={() => confirm.mutate()}
              >
                确认执行
              </Button>
            </div>
          }
        >
          {confirm.error && (
            <div className="mb-3">
              <Alert tone="danger">{confirm.error.message}</Alert>
            </div>
          )}
          {preview.action === "reject_sources" ? (
            <div className="space-y-3">
              <p className="text-sm text-ink-soft">
                将解除 {preview.source_ids?.length} 个错误来源关联，影响 {preview.affected_files?.length} 个文件，并安排重新补搜。同一分享在本片内的其他绑定也会一并处理，云盘文件会保留。
              </p>
              {preview.affected_files?.map((file) => (
                <div key={file.id} className="rounded-field border border-line p-3">
                  <p className="break-all text-sm text-ink">{file.filename}</p>
                  <p className="mt-1 text-xs text-ink-faint">
                    {file.will_be_unavailable
                      ? "没有其他可用来源，此文件将停止提供播放。"
                      : "其他可用来源仍可提供播放。"}
                  </p>
                </div>
              ))}
              {!!preview.paths?.length && (
                <p className="break-all text-xs leading-5 text-ink-faint">
                  受影响路径：{preview.paths.join("、")}
                </p>
              )}
            </div>
          ) : (
            <div className="space-y-3">
              <Alert tone="warning">
                {preview.identity_warning ||
                  "先核对 TMDB 身份与文件名称。仅同名不同作品适合建立独立目录；资源绑定错误应先纠错或重新搜索。"}
              </Alert>
              <p className="text-xs text-ink-soft">
                当前 TMDB：{preview.tmdb_id || detail.data?.tmdb_id || "请在详情核对"}
              </p>
              {!!preview.filenames?.length && (
                <div className="rounded-field border border-line p-3">
                  <p className="text-2xs font-medium text-ink-faint">实际文件</p>
                  {preview.filenames.map((filename, index) => (
                    <p key={index} className="mt-1 break-all text-xs text-ink-soft">
                      {filename}
                    </p>
                  ))}
                </div>
              )}
              <p className="text-sm leading-6 text-ink-soft">
                保留原条目的目录，为当前影片创建带 TMDB 编号的独立目录，然后刷新媒体库。
              </p>
              <div className="rounded-field bg-fill p-3">
                <p className="text-2xs text-ink-faint">原目录</p>
                <p className="mt-1 break-all text-xs text-ink-soft">{preview.path}</p>
              </div>
              <div className="rounded-field border border-accent-line bg-accent-soft/50 p-3">
                <p className="text-2xs text-accent-ink">新目录</p>
                <p className="mt-1 break-all text-xs text-ink">{preview.suggested_path}</p>
              </div>
              <label className="flex items-start gap-2.5 text-xs leading-5 text-ink-soft">
                <input
                  type="checkbox"
                  className="mt-1 accent-accent"
                  checked={directoryIdentityConfirmed}
                  onChange={(event) => setDirectoryIdentityConfirmed(event.target.checked)}
                />
                我已核对 TMDB 身份与实际文件，确认这是同名的不同作品。
              </label>
            </div>
          )}
        </Modal>
      )}

      {activeConflict && (
        <Modal
          title={`处理目录冲突：${activeConflict.title}`}
          onClose={() => setActiveConflict(null)}
          footer={
            <>
              <Button variant="secondary" onClick={() => setActiveConflict(null)}>
                取消
              </Button>
              <Button
                variant={
                  singleConflictAction === "delete_both" || singleConflictAction === "delete_conflict"
                    ? "danger"
                    : "primary"
                }
                loading={resolveConflict.isPending}
                disabled={resolveConflict.isPending}
                onClick={() =>
                  resolveConflict.mutate({
                    itemId: activeConflict.media_item_id,
                    action: singleConflictAction,
                  })
                }
              >
                确认执行
              </Button>
            </>
          }
        >
          <div className="space-y-3">
            <Alert tone="info">
              删除操作仅停用条目、拉黑错误分享源并撤回 STRM，不会删除夸克个人网盘里的任何文件。
            </Alert>
            <div className="rounded-field border border-line bg-fill/40 p-3 text-xs">
              <p className="font-medium text-ink">冲突目录：{activeConflict.path}</p>
              <p className="mt-1 text-ink-soft">
                待发布项文件：
                {activeConflict.conflict_item?.filenames?.join(" / ") || "无关联文件"}
              </p>
              <p className="mt-1 text-ink-soft">
                原占用者文件：
                {activeConflict.existing_owner
                  ? activeConflict.existing_owner.filenames?.join(" / ") || "无关联文件"
                  : "未匹配到库内条目"}
              </p>
            </div>
            <div className="space-y-2">
              {(
                [
                  {
                    value: "delete_conflict" as const,
                    title: "删除待发布冲突项（保留原目录）",
                    desc: "停用新条目并拉黑其来源，保持原占用目录不变。",
                    disabled: false,
                  },
                  {
                    value: "replace_owner" as const,
                    title: "删除原占用者，由新条目接管",
                    desc: "撤回并停用旧占用目录（拉黑其来源），将新条目发布到标准目录。",
                    disabled: !activeConflict.existing_owner_id,
                  },
                  {
                    value: "delete_both" as const,
                    title: "同时删除双方（双删错配/垃圾）",
                    desc: "同时停用冲突双方、拉黑两边来源并清理残留目录。",
                    disabled: !activeConflict.existing_owner_id,
                  },
                  {
                    value: "keep_both" as const,
                    title: "保留两者（分配独立目录）",
                    desc: `仅同名不同真片适用：新条目将发布至 ${activeConflict.suggested_path}`,
                    disabled: false,
                  },
                ]
              ).map((opt) => (
                <label
                  key={opt.value}
                  className={`flex cursor-pointer items-start gap-2.5 rounded-field border p-3 transition ${
                    opt.disabled
                      ? "cursor-not-allowed border-line/60 bg-fill/30 opacity-50"
                      : singleConflictAction === opt.value
                        ? "border-accent-line bg-accent-soft/40"
                        : "border-line hover:bg-fill/40"
                  }`}
                >
                  <input
                    type="radio"
                    name="single-conflict-action"
                    className="mt-0.5 accent-accent"
                    disabled={opt.disabled}
                    checked={singleConflictAction === opt.value}
                    onChange={() => setSingleConflictAction(opt.value)}
                  />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-center gap-2 text-xs font-medium text-ink">
                      {opt.title}
                      {activeConflict.recommended_action === opt.value && (
                        <Badge tone="accent">推荐</Badge>
                      )}
                    </span>
                    <span className="mt-0.5 block break-all text-2xs text-ink-faint">{opt.desc}</span>
                  </span>
                </label>
              ))}
            </div>
          </div>
        </Modal>
      )}

      {batchModalOpen && !!conflicts.data?.items.length && (
        <Modal
          title={`一键批量处理目录冲突（共 ${conflicts.data.items.length} 条）`}
          onClose={() => setBatchModalOpen(false)}
          footer={
            <>
              <Button variant="secondary" onClick={() => setBatchModalOpen(false)}>
                取消
              </Button>
              <Button
                loading={resolveBatch.isPending}
                disabled={
                  resolveBatch.isPending ||
                  batchSummary.delete_conflict +
                    batchSummary.replace_owner +
                    batchSummary.delete_both +
                    batchSummary.keep_both ===
                    0
                }
                onClick={() =>
                  resolveBatch.mutate(
                    conflicts.data!.items.map((row) => ({
                      media_item_id: row.media_item_id,
                      action: batchDecisions[row.media_item_id] || "skip",
                    })),
                  )
                }
              >
                确认一键处理（
                {batchSummary.delete_conflict +
                  batchSummary.replace_owner +
                  batchSummary.delete_both +
                  batchSummary.keep_both}{" "}
                项）
              </Button>
            </>
          }
        >
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-2xs font-medium text-ink-faint">统一预设：</span>
              <Button size="sm" variant="secondary" onClick={() => applyBatchPreset("recommended")}>
                按智能推荐
              </Button>
              <Button size="sm" variant="secondary" onClick={() => applyBatchPreset("delete_conflict")}>
                全部删冲突项
              </Button>
              <Button size="sm" variant="secondary" onClick={() => applyBatchPreset("delete_both")}>
                全部双删
              </Button>
              <Button size="sm" variant="secondary" onClick={() => applyBatchPreset("keep_both")}>
                全部保留独立目录
              </Button>
            </div>

            <div className="max-h-[48vh] space-y-2 overflow-y-auto pr-1">
              {conflicts.data.items.map((row) => {
                const chosen = batchDecisions[row.media_item_id] || "skip";
                return (
                  <div
                    key={row.media_item_id}
                    className="rounded-field border border-line bg-surface p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-xs font-semibold text-ink">{row.title}</p>
                        <p className="truncate text-2xs text-ink-faint">{row.path}</p>
                      </div>
                      <select
                        aria-label={`${row.title} 处理动作`}
                        className="sw-field !min-h-8 w-auto text-xs"
                        value={chosen}
                        onChange={(e) =>
                          setBatchDecisions((cur) => ({
                            ...cur,
                            [row.media_item_id]: e.target.value as ConflictAction,
                          }))
                        }
                      >
                        <option value="delete_conflict">{conflictActionLabels.delete_conflict}</option>
                        {row.existing_owner_id && (
                          <option value="replace_owner">{conflictActionLabels.replace_owner}</option>
                        )}
                        {row.existing_owner_id && (
                          <option value="delete_both">{conflictActionLabels.delete_both}</option>
                        )}
                        <option value="keep_both">{conflictActionLabels.keep_both}</option>
                        <option value="skip">{conflictActionLabels.skip}</option>
                      </select>
                    </div>
                    <div className="mt-1.5 grid grid-cols-1 gap-1 text-2xs text-ink-soft sm:grid-cols-2">
                      <p className="truncate" title={row.conflict_item?.filenames?.join(" / ")}>
                        新：{row.conflict_item?.filenames?.[0] || "无文件"}
                      </p>
                      <p className="truncate" title={row.existing_owner?.filenames?.join(" / ")}>
                        原：{row.existing_owner?.filenames?.[0] || "无库内条目"}
                      </p>
                    </div>
                  </div>
                );
              })}
            </div>

            <div className="rounded-field bg-fill/60 px-3 py-2 text-2xs text-ink-soft">
              本次执行计划：删冲突项 <strong className="text-ink">{batchSummary.delete_conflict}</strong> ·
              替换原项 <strong className="text-ink">{batchSummary.replace_owner}</strong> ·
              双删 <strong className="text-critical-ink">{batchSummary.delete_both}</strong> ·
              保留独立目录 <strong className="text-ink">{batchSummary.keep_both}</strong> ·
              跳过 <strong className="text-ink">{batchSummary.skip}</strong>。
              仅停用条目并撤回 STRM，不会删夸克网盘原文件。
            </div>
          </div>
        </Modal>
      )}

      {diagnosis && (
        <PlaybackDiagnosis
          fileId={diagnosis.id}
          filename={diagnosis.filename}
          onClose={() => setDiagnosis(null)}
          onComplete={invalidate}
        />
      )}
    </div>
  );
}

/** 文件与来源分组展示：剧集超过 8 集或跨多季时自动按季折叠，避免百集长剧撑爆抽屉。 */
function FilesSection({
  detail,
  selectedSources,
  setSelectedSources,
  healthPending,
  healthVars,
  onHealthCheck,
  onDiagnose,
  onReplaceEpisode,
}: {
  detail: MediaDetail;
  selectedSources: string[];
  setSelectedSources: React.Dispatch<React.SetStateAction<string[]>>;
  healthPending: boolean;
  healthVars?: { id: string; deep: boolean };
  onHealthCheck: (id: string, deep: boolean) => void;
  onDiagnose: (file: MediaFile) => void;
  onReplaceEpisode: (episodeId: string) => void;
}) {
  const seasonGroups = useMemo(() => {
    const map = new Map<number, MediaFile[]>();
    for (const file of detail.files) {
      const season = file.episode ? file.episode.season_number : -1;
      const list = map.get(season) || [];
      list.push(file);
      map.set(season, list);
    }
    return [...map.entries()].sort((a, b) => a[0] - b[0]);
  }, [detail.files]);

  const useSeasonAccordion =
    seasonGroups.some(([s]) => s >= 0) && (seasonGroups.length > 1 || detail.files.length > 8);

  const renderFileCard = (file: MediaFile) => {
    const hasReadyCopy = file.copies.some((copy) => copy.status === "ready");
    return (
      <article key={file.id} className="rounded-card border border-line p-3.5">
        {file.episode && (
          <p className="mb-1 sw-num text-xs font-medium text-accent-ink">
            S{String(file.episode.season_number).padStart(2, "0")}E
            {String(file.episode.episode_number).padStart(2, "0")} {file.episode.title}
          </p>
        )}
        <p className="break-all text-sm font-medium text-ink">{file.filename}</p>
        <div className="mt-2 flex flex-wrap gap-1.5">
          <Badge tone={file.status === "invalid" ? "warning" : "default"}>
            {itemStatusLabels[file.status] || file.status}
          </Badge>
          {[
            file.resolution,
            file.codec,
            file.hdr_type,
            formatBytes(file.file_size, "大小未知"),
          ]
            .filter(Boolean)
            .map((value) => (
              <Badge key={value as string}>{value}</Badge>
            ))}
          <Badge
            tone={
              file.health_status === "warning"
                ? "warning"
                : file.health_status === "healthy"
                  ? "success"
                  : "default"
            }
          >
            {file.health_status === "healthy"
              ? "检测未见异常"
              : file.health_status === "warning"
                ? "健康异常"
                : "健康待确认"}
          </Badge>
        </div>
        {file.logical_path && (
          <p className="mt-2 break-all font-mono text-2xs leading-5 text-ink-faint">
            {file.logical_path}
          </p>
        )}
        {file.health_detail?.summary && (
          <p className="mt-2 text-xs leading-5 text-ink-soft">{file.health_detail.summary}</p>
        )}
        <div className="mt-3 flex flex-wrap gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={healthPending}
            onClick={() => onHealthCheck(file.id, false)}
          >
            {healthPending && healthVars?.id === file.id && !healthVars.deep ? "检查中…" : "快速检查"}
          </Button>
          <Button
            size="sm"
            variant="secondary"
            disabled={healthPending || !hasReadyCopy}
            onClick={() => onHealthCheck(file.id, true)}
          >
            {healthPending && healthVars?.id === file.id && healthVars.deep ? "探测中…" : "深入检查"}
          </Button>
          <Button
            size="sm"
            variant="secondary"
            disabled={!hasReadyCopy}
            onClick={() => onDiagnose(file)}
          >
            指定时间段
          </Button>
          {file.episode && (
            <Button size="sm" variant="secondary" onClick={() => onReplaceEpisode(file.episode!.id)}>
              替换这一集
            </Button>
          )}
        </div>
        {!hasReadyCopy && (
          <p className="mt-2 text-2xs text-ink-faint">深入和区间诊断需先完成播放转存或预热。</p>
        )}
        <div className="mt-3 space-y-2 border-t border-line pt-3">
          {file.sources.length ? (
            file.sources.map((source) => (
              <label key={source.id} className="flex items-start gap-2.5 rounded-field bg-fill/60 p-2.5">
                <input
                  type="checkbox"
                  className="mt-1 accent-accent"
                  aria-label={`标记 ${file.filename} 的 ${source.source_channel || source.provider} 来源有误`}
                  disabled={source.status !== "available"}
                  checked={selectedSources.includes(source.id)}
                  onChange={(event) =>
                    setSelectedSources((current) =>
                      event.target.checked
                        ? [...current, source.id]
                        : current.filter((id) => id !== source.id),
                    )
                  }
                />
                <span className="min-w-0 flex-1">
                  <span className="flex items-center justify-between gap-2 text-xs">
                    <span className="font-medium text-ink">
                      {source.source_channel || source.provider}
                    </span>
                    <Badge tone={source.status === "available" ? "success" : "warning"}>
                      {itemStatusLabels[source.status] || source.status}
                    </Badge>
                  </span>
                  <span className="mt-1 block break-all text-2xs leading-5 text-ink-faint">
                    {source.share_url}
                  </span>
                </span>
              </label>
            ))
          ) : (
            <p className="text-xs text-ink-faint">没有来源记录</p>
          )}
        </div>
      </article>
    );
  };

  return (
    <div>
      <h3 className="mb-3 text-sm font-semibold text-ink">
        文件与实际来源 <span className="ml-1 sw-num text-ink-faint">{detail.files.length}</span>
      </h3>
      {!detail.files.length ? (
        <EmptyState title="暂无文件" desc="可通过定向搜索补充资源。" />
      ) : useSeasonAccordion ? (
        <div className="space-y-3">
          {seasonGroups.map(([season, files], index) => {
            const warnCount = files.filter((f) => f.health_status === "warning").length;
            return (
              <details
                key={season}
                open={index === 0 || warnCount > 0}
                className="group rounded-card border border-line bg-surface"
              >
                <summary className="sw-focus flex cursor-pointer list-none items-center justify-between gap-2 px-3.5 py-2.5 text-xs font-semibold text-ink [&::-webkit-details-marker]:hidden">
                  <span className="flex items-center gap-2">
                    <ChevronDownIcon className="size-3.5 text-ink-faint transition-transform group-open:rotate-180" />
                    {season >= 0 ? `第 ${season} 季` : "未分组文件"}
                    <span className="sw-num font-normal text-ink-faint">（{files.length} 集）</span>
                  </span>
                  {warnCount > 0 && (
                    <Badge tone="warning" dot>
                      {warnCount} 集异常
                    </Badge>
                  )}
                </summary>
                <div className="space-y-3 border-t border-line p-3">
                  {files.map(renderFileCard)}
                </div>
              </details>
            );
          })}
        </div>
      ) : (
        <div className="space-y-3">{detail.files.map(renderFileCard)}</div>
      )}
    </div>
  );
}
