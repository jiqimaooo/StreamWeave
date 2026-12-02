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
} from "../components/ui";
import { ChevronDownIcon, DatabaseIcon, FilmIcon, RefreshIcon, SearchIcon } from "../components/icons";
import PlaybackDiagnosis from "../components/PlaybackDiagnosis";
import { useToast } from "../components/Toast";
import { api } from "../lib/api";
import {
  formatBytes,
  itemStatusLabels,
  mediaTypeLabels,
  tmdbPosterUrl,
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

type Conflict = {
  media_item_id: string;
  title: string;
  path: string;
  reason: string;
  existing_owner_id: string | null;
  suggested_path: string;
};

type MediaDetail = Media & {
  overview: string | null;
  files: MediaFile[];
  publication: {
    path: string | null;
    conflict: Omit<Conflict, "title" | "path" | "media_item_id"> | null;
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

export default function MediaPage() {
  const client = useQueryClient();
  const toast = useToast();
  const locationSearch = useLocationSearch();

  const initialParams = new URLSearchParams(window.location.search);
  const [query, setQuery] = useState(() => initialParams.get("query") || "");
  const search = useDebouncedValue(query);
  const [status, setStatus] = useState(() => initialParams.get("status") || "all");
  const [mediaType, setMediaType] = useState(() => initialParams.get("media_type") || "all");
  const [healthFilter, setHealthFilter] = useState(() => initialParams.get("health") || "all");
  const [offset, setOffset] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(() => initialParams.get("item"));
  const [selectedSources, setSelectedSources] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [directoryIdentityConfirmed, setDirectoryIdentityConfirmed] = useState(false);
  const [diagnosis, setDiagnosis] = useState<MediaFile | null>(null);

  useEffect(() => {
    const params = new URLSearchParams(locationSearch);
    const nextItem = params.get("item");
    const nextType = params.get("media_type");
    const nextHealth = params.get("health");
    setSelectedId(nextItem);
    if (nextType && ["all", "movie", "tv", "anime", "documentary"].includes(nextType)) {
      setMediaType(nextType);
    }
    if (nextHealth && ["all", "warning", "no_source", "pending_pub"].includes(nextHealth)) {
      setHealthFilter(nextHealth);
    }
    setSelectedSources([]);
    setReason("");
  }, [locationSearch]);

  const items = useQuery({
    queryKey: ["media-items", search, status, mediaType, healthFilter, offset],
    queryFn: () => {
      const params = new URLSearchParams({
        query: search,
        status,
        media_type: mediaType,
        health: healthFilter,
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

      {conflicts.error && (
        <div className="mb-4">
          <Alert tone="danger">目录冲突读取失败：{conflicts.error.message}</Alert>
        </div>
      )}

      {!!conflicts.data?.items.length && (
        <Card
          title={`目录冲突 · ${conflicts.data.items.length}`}
          desc="先核对影片身份和文件内容，确认后处理目录冲突。"
          className="mb-5"
        >
          <div className="divide-y divide-line">
            {conflicts.data.items.map((row) => (
              <div
                key={row.media_item_id}
                className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
              >
                <div className="min-w-0 flex-1">
                  <button
                    type="button"
                    className="sw-focus rounded text-sm font-medium text-ink hover:text-accent-ink"
                    onClick={() => open(row.media_item_id)}
                  >
                    {row.title}
                  </button>
                  <p className="mt-1 break-all text-xs text-ink-faint">{row.path}</p>
                  <p className="mt-1 text-xs text-caution-ink">{row.reason}</p>
                </div>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={directory.isPending}
                  onClick={() => directory.mutate(row.media_item_id)}
                >
                  预览解决方案
                </Button>
              </div>
            ))}
          </div>
        </Card>
      )}

      <Card bodyClassName="p-0">
        <div className="grid gap-3 border-b border-line p-4 sm:grid-cols-2 lg:grid-cols-[1fr_130px_130px_150px]">
          <Field label="搜索媒体" htmlFor="media-search">
            <div className="relative">
              <SearchIcon className="pointer-events-none absolute left-3 top-3 size-4 text-ink-faint" />
              <input
                id="media-search"
                className="sw-field pl-9"
                value={query}
                placeholder="影片名、原名或 TMDB ID"
                onChange={(event) => {
                  setQuery(event.target.value);
                  setOffset(0);
                }}
              />
            </div>
          </Field>
          <Field label="媒体类型" htmlFor="media-type">
            <select
              id="media-type"
              className="sw-field"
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
          </Field>
          <Field label="条目状态" htmlFor="media-status">
            <select
              id="media-status"
              className="sw-field"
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
          </Field>
          <Field label="健康与问题筛选" htmlFor="media-health">
            <select
              id="media-health"
              className="sw-field"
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
          </Field>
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
                    const poster = tmdbPosterUrl(item.poster_path, "w92");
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
        ) : (
          <EmptyState
            icon={<FilmIcon className="size-5" />}
            title="没有符合条件的媒体"
            desc="调整关键词、类型或健康筛选，也可以通过定向搜索添加资源。"
            action={
              <Button variant="secondary" onClick={() => navigate("/directed-search")}>
                前往定向搜索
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
