import { FormEvent, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  Field,
  fieldClass,
  Modal,
  PageHeader,
  Progress,
  Segmented,
  StatusDot,
  type Tone,
} from "../components/ui";
import {
  ArrowDownIcon,
  CheckCircleIcon,
  CheckIcon,
  ClockIcon,
  CrosshairIcon,
  InfoIcon,
  SearchIcon,
  SparkleIcon,
  StopIcon,
  TrashIcon,
} from "../components/icons";
import { api } from "../lib/api";
import { formatDateTime } from "../lib/format";
import { useDebouncedValue } from "../lib/hooks";
import { navigate, useLocationSearch } from "../lib/router";
import PlaybackDiagnosis from "../components/PlaybackDiagnosis";
import { useToast } from "../components/Toast";

type MediaType = "movie" | "tv" | "anime";
type Specs = { resolution?: string; hdr?: string; codec?: string; source?: string; confidence?: string; audio?: string[]; subtitles?: string[] };
type CoverageDetail = { basis?: string; metadata_source?: string; target_episode?: string; expected_total?: number; found_total?: number; recognized_total?: number; missing_total?: number; coverage_percent?: number; expected_by_season?: Record<string, number>; found_by_season?: Record<string, number>; missing_ranges?: string[]; extra_ranges?: string[]; duplicate_ranges?: string[]; unrecognized_count?: number; unrecognized_files?: string[] };
type Result = { id: string; candidate_title: string; source_channel: string | null; share_label: string; filename: string; relative_path: string | null; file_size: number | null; total_file_size: number | null; parsed_specs: Specs; probe_status: string; probe_data: { message?: string; width?: number | null; height?: number | null; codec?: string | null; duration?: number | null }; semantic_score: number; episode_map: Record<string, Record<string, unknown>>; coverage_status: string; coverage_detail: CoverageDetail; status: string; last_error: string | null };
type Combination = { result_ids: string[]; source_count: number; coverage_status: string; coverage_detail: CoverageDetail; sources: Array<{ id: string; candidate_title: string; source_channel: string | null; share_label: string; contributed_episodes: number }> };
type Application = { id: string; job_id: string; status: "queued" | "running" | "partial" | "failed" | "success" | "cancelled"; can_retry: boolean; can_cancel: boolean; phase: string; phase_label: string; error: string | null; next_retry_at: string | null; result: Record<string, unknown> };
type Job = { application: Application | null; id: string; title: string; media_type: MediaType | null; year: number | null; mode: "new" | "upgrade"; scope: "item" | "episode"; target_episode_id: string | null; tmdb_id: string | null; status: string; phase: string; completed: number; total: number; error: string | null; metadata_candidates: Array<Record<string, unknown>>; results: Result[]; recommended_combination: Combination | null; created_at: string; updated_at: string; expires_at: string };
type HistoryJob = Pick<Job, "id" | "title" | "media_type" | "year" | "scope" | "status" | "phase" | "created_at" | "updated_at" | "expires_at" | "application">;
type Preview = { confirmation_token: string; current: Record<string, unknown> | null; selected: { filename: string; file_size: number | null; specs: Specs }; source_count: number; sources: Array<{ id: string; candidate_title: string; source_channel: string | null; contributed_episodes: number }>; old_resources_replaced: boolean; personal_copy_removed: boolean; emby_refresh: string; coverage_status: string; allow_partial?: boolean; coverage_detail: CoverageDetail; scope: "item" | "episode"; target_episode_id: string | null };
type CatalogItem = { id: string; title: string; year: number | null; media_type: MediaType };
type HealthDetail = { status?: string; summary?: string; reasons?: string[] };
type EpisodeFile = { id: string; filename: string; file_size: number | null; resolution: string | null; codec: string | null; hdr: string | null; health_status: string; health_detail: HealthDetail; health_checked_at: string | null; has_ready_copy: boolean };
type Episode = { id: string; season_number: number; episode_number: number; title: string | null; current_file: EpisodeFile | null };
type EpisodeResponse = { media_item_id: string; title: string; media_type: MediaType; episodes: Episode[] };

const formatSize = (value: number | null) => value ? `${(value / 1024 ** 3).toFixed(value >= 10 * 1024 ** 3 ? 1 : 2)} GB` : "未知";
const labels: Record<MediaType, string> = { movie: "电影", tv: "电视剧", anime: "动漫" };
const isMediaType = (value: unknown): value is MediaType => value === "movie" || value === "tv" || value === "anime";
const terminalStatuses = new Set(["success", "partial", "interrupted", "failed", "cancelled", "expired"]);
const statusLabels: Record<string, string> = { queued: "等待中", running: "搜索中", success: "已完成", partial: "部分完成", interrupted: "已中断", failed: "失败", cancelled: "已取消", expired: "已过期" };
const applicationStatusLabels: Record<string, string> = { queued: "已排队", running: "执行中", partial: "部分完成，等待继续", failed: "应用失败", success: "应用完成", cancelled: "已放弃" };
const healthLabels: Record<string, { label: string; tone: Tone }> = { healthy: { label: "未发现异常", tone: "success" }, warning: { label: "可能异常", tone: "warning" }, unknown: { label: "尚未检测", tone: "default" } };

/* 探测结果的展示映射；probe_status 为 not_requested 时不渲染徽标 */
const probeBadges: Record<string, { label: string; tone: Tone }> = {
  verified: { label: "已实测", tone: "success" },
  unconfirmed: { label: "未能确认", tone: "warning" },
  failed: { label: "探测失败", tone: "danger" },
};

/* 夸克接口的时长单位没有约定；影视文件不会超过 8 小时，超过 30000 的值按毫秒处理 */
function normalizeDurationSeconds(value?: number | null) {
  if (!value || value <= 0) return 0;
  return value > 30000 ? Math.round(value / 1000) : value;
}

function probeSummary(data: Result["probe_data"]) {
  const parts: string[] = [];
  if (data.width && data.height) parts.push(`${data.width}×${data.height}`);
  else if (data.height) parts.push(`${data.height}p`);
  if (data.codec) parts.push(data.codec.toUpperCase());
  const seconds = normalizeDurationSeconds(data.duration);
  if (seconds) {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.round((seconds % 3600) / 60);
    parts.push(hours ? `时长 ${hours} 小时 ${minutes} 分` : `时长 ${minutes} 分钟`);
  }
  return parts.join(" · ");
}

function coverageLabel(coverage: CoverageDetail) {
  if (!coverage.expected_total) return "集数待确认";
  return `${coverage.found_total || 0}/${coverage.expected_total} 集`;
}

export default function DirectedSearchPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const locationSearch = useLocationSearch();
  const [jobId, setJobId] = useState<string | null>(() => new URLSearchParams(window.location.search).get("job"));
  const [title, setTitle] = useState(() => new URLSearchParams(window.location.search).get("title") || "");
  const [year, setYear] = useState(() => new URLSearchParams(window.location.search).get("year") || "");
  const [scope, setScope] = useState<"item" | "episode">(() => new URLSearchParams(window.location.search).has("episode") ? "episode" : "item");
  const [selectedItemId, setSelectedItemId] = useState(() => new URLSearchParams(window.location.search).get("item") || "");
  const [selectedEpisodeId, setSelectedEpisodeId] = useState(() => new URLSearchParams(window.location.search).get("episode") || "");
  const [diagnosisFile, setDiagnosisFile] = useState<EpisodeFile | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [confirmClearHistory, setConfirmClearHistory] = useState(false);
  const [preview, setPreview] = useState<{ jobId: string; data: Preview; resultIds: string[]; allowPartial: boolean } | null>(null);
  const historyContainerRef = useRef<HTMLDivElement>(null);
  const [submittedApplicationId, setSubmittedApplicationId] = useState<string | null>(null);
  const debouncedTitle = useDebouncedValue(title.trim());

  /* 监听 URL 参数变化，支持浏览器前进/后退或站内二次带参跳转 */
  useEffect(() => {
    const params = new URLSearchParams(locationSearch);
    const nextJob = params.get("job");
    const nextTitle = params.get("title");
    const nextYear = params.get("year");
    const nextItem = params.get("item");
    const nextEpisode = params.get("episode");
    if (nextJob !== null) setJobId(nextJob);
    if (nextTitle !== null) setTitle(nextTitle);
    if (nextYear !== null) setYear(nextYear);
    if (nextEpisode !== null) {
      setScope("episode");
      setSelectedEpisodeId(nextEpisode);
      if (nextItem !== null) setSelectedItemId(nextItem);
    } else if (nextItem !== null) {
      setSelectedItemId(nextItem);
    }
  }, [locationSearch]);

  const job = useQuery({ queryKey: ["directed-search-job", jobId], enabled: Boolean(jobId), queryFn: () => api<Job>(`/api/v1/directed-search/jobs/${jobId}`), refetchInterval: (q) => {
    const current = q.state.data as Job | undefined;
    if (["queued", "running"].includes(current?.status || "")) return 1500;
    if (["queued", "running"].includes(current?.application?.status || "")) return 1500;
    return current?.application?.status === "partial" ? 5000 : false;
  } });
  const history = useQuery({ queryKey: ["directed-search-history"], enabled: historyOpen, queryFn: () => api<{ items: HistoryJob[] }>("/api/v1/directed-search/jobs?limit=30") });
  const catalogItems = useQuery({ queryKey: ["directed-search-catalog", debouncedTitle], enabled: scope === "episode" && Boolean(debouncedTitle), queryFn: () => api<CatalogItem[]>(`/api/v1/catalog/items?query=${encodeURIComponent(debouncedTitle)}&limit=50`) });
  const episodes = useQuery({ queryKey: ["directed-search-episodes", selectedItemId], enabled: scope === "episode" && Boolean(selectedItemId), queryFn: () => api<EpisodeResponse>(`/api/v1/catalog/items/${selectedItemId}/episodes`) });
  const selectedEpisode = episodes.data?.episodes.find((row) => row.id === selectedEpisodeId) || null;

  const create = useMutation({
    /* 类型与新增/升级都不再由表单指定：类型在确认候选时定型，
       媒体库已有同一 TMDB 条目时后端自动按升级处理 */
    mutationFn: () =>
      api<Job>("/api/v1/directed-search/jobs", {
        method: "POST",
        body: JSON.stringify(
          scope === "episode"
            ? { title, scope: "episode", target_episode_id: selectedEpisodeId }
            : {
                title,
                media_type: null,
                year: year ? Number(year) : null,
                scope: "item",
                ...(selectedItemId ? { media_item_id: selectedItemId } : {}),
              },
        ),
      }),
    onSuccess: (data) => { setPreview(null); setSubmittedApplicationId(null); setJobId(data.id); client.invalidateQueries({ queryKey: ["directed-search-history"] }); },
    onError: (error) => toast.error("创建搜索失败", (error as Error).message),
  });
  const cancelJob = useMutation({
    mutationFn: () => api(`/api/v1/directed-search/jobs/${jobId}/cancel`, { method: "POST" }),
    onSuccess: () => {
      toast.info("已取消当前定向搜索任务");
      client.invalidateQueries({ queryKey: ["directed-search-job", jobId] });
      client.invalidateQueries({ queryKey: ["directed-search-history"] });
    },
    onError: (error) => toast.error("取消任务失败", (error as Error).message),
  });
  const selectMedia = useMutation({
    mutationFn: (candidate: Record<string, unknown>) => api(`/api/v1/directed-search/jobs/${jobId}/select-media`, { method: "POST", body: JSON.stringify({ tmdb_id: String(candidate.id), media_type: isMediaType(candidate.media_type) ? candidate.media_type : null }) }),
    onSuccess: () => { client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }); },
    onError: (error) => toast.error("选择条目失败", (error as Error).message),
  });
  const probe = useMutation({ mutationFn: (resultId: string) => api(`/api/v1/directed-search/jobs/${jobId}/results/${resultId}/probe`, { method: "POST" }), onSuccess: () => client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }), onError: (error) => toast.error("精确探测失败", (error as Error).message) });
  const loadPreview = useMutation({
    mutationFn: ({ resultIds, allowPartial = false }: { resultIds: string[]; allowPartial?: boolean }) => {
      const targetJobId = jobId!;
      return api<Preview>(`/api/v1/directed-search/jobs/${targetJobId}/apply-preview`, {
        method: "POST",
        body: JSON.stringify({ result_ids: resultIds, allow_partial: allowPartial }),
      }).then((data) => ({ jobId: targetJobId, data, resultIds, allowPartial: Boolean(allowPartial || data.allow_partial) }));
    },
    onSuccess: (next) => { if (next.jobId === jobId) setPreview(next); },
    onError: (error) => toast.error("读取变更预览失败", (error as Error).message),
  });
  const apply = useMutation({
    mutationFn: () =>
      api<Application>(`/api/v1/directed-search/jobs/${preview!.jobId}/apply`, {
        method: "POST",
        body: JSON.stringify({
          result_ids: preview?.resultIds,
          confirmation_token: preview?.data.confirmation_token,
          allow_partial: Boolean(preview?.allowPartial),
        }),
      }),
    onMutate: () => toast.show({ id: "ds-apply", tone: "loading", title: "正在提交应用任务", detail: "正在保存已确认的资源选择。" }),
    onSuccess: (data) => {
      setPreview(null);
      setSubmittedApplicationId(data.id);
      toast.show({ id: "ds-apply", tone: "loading", title: applicationStatusLabels[data.status], detail: data.phase_label });
      client.invalidateQueries({ queryKey: ["directed-search-job", jobId] });
      client.invalidateQueries({ queryKey: ["directed-search-history"] });
    },
    onError: (error) => {
      toast.show({ id: "ds-apply", tone: "danger", title: "应用任务未提交", detail: (error as Error).message });
    },
  });
  const retryApply = useMutation({
    mutationFn: () => api<Application>(`/api/v1/directed-search/applications/${job.data?.application?.id}/retry`, { method: "POST" }),
    onSuccess: (data) => {
      setSubmittedApplicationId(data.id);
      toast.info("已重新提交应用任务");
      client.invalidateQueries({ queryKey: ["directed-search-job", jobId] });
    },
    onError: (error) => toast.error("重试失败", (error as Error).message),
  });
  const cancelApply = useMutation({
    mutationFn: () => api<Application>(`/api/v1/directed-search/applications/${job.data?.application?.id}/cancel`, { method: "POST" }),
    onSuccess: () => {
      setSubmittedApplicationId(null);
      toast.dismiss("ds-apply");
      client.invalidateQueries({ queryKey: ["directed-search-job", jobId] });
      client.invalidateQueries({ queryKey: ["directed-search-history"] });
      toast.success("已放弃未发布的应用", "可以重新选择其他资源；已转存缓存会在安全清理时处理。");
    },
    onError: (error) => toast.error("放弃应用失败", (error as Error).message),
  });
  const applicationPending = Boolean(job.data?.application && !["success", "cancelled"].includes(job.data.application.status));
  const clearHistory = useMutation({ mutationFn: () => api<{ deleted: number; active_retained: number }>("/api/v1/directed-search/jobs/history", { method: "DELETE" }), onSuccess: (data) => { setConfirmClearHistory(false); setHistoryOpen(false); if (job.data && terminalStatuses.has(job.data.status) && !applicationPending) setJobId(null); toast.success(`已清除 ${data.deleted} 条搜索记录`, data.active_retained ? `保留 ${data.active_retained} 个执行中任务。` : undefined); client.invalidateQueries({ queryKey: ["directed-search-history"] }); }, onError: (error) => toast.error("清除记录失败", (error as Error).message) });
  const healthCheck = useMutation({ mutationFn: (deep: boolean) => api<HealthDetail>(`/api/v1/catalog/files/${selectedEpisode?.current_file?.id}/health-check?deep=${deep}`, { method: "POST", timeoutMs: deep ? 300_000 : 30_000 }), onSuccess: () => { toast.success("检查已完成"); client.invalidateQueries({ queryKey: ["directed-search-episodes", selectedItemId] }); }, onError: (error) => toast.error("检查失败", (error as Error).message) });
  const addWatch = useMutation({ mutationFn: () => api("/api/v1/watchlist", { method: "POST", body: JSON.stringify({ tmdb_id: job.data!.tmdb_id, media_type: job.data!.media_type }) }), onSuccess: () => { toast.success("已加入持续找资源清单", "后台会按计划继续补搜。"); client.invalidateQueries({ queryKey: ["watchlist"] }); client.invalidateQueries({ queryKey: ["global-summary"] }); }, onError: (error) => toast.error("加入关注失败", (error as Error).message) });

  useEffect(() => {
    addWatch.reset();
    setPreview(null);
    setSubmittedApplicationId(null);
    toast.dismiss("ds-apply");
  }, [jobId, toast]);

  useEffect(() => {
    return () => {
      toast.dismiss("ds-apply");
    };
  }, [toast]);

  useEffect(() => {
    const current = job.data?.application;
    if (!current || current.id !== submittedApplicationId) return;
    const done = current.status === "success" || current.status === "cancelled";
    const failed = current.status === "failed";
    const partial = current.status === "partial";
    toast.show({
      id: "ds-apply",
      tone: done ? "success" : failed ? "danger" : "loading",
      title: applicationStatusLabels[current.status],
      detail: current.error || current.phase_label,
    });
    if (done || failed) {
      setSubmittedApplicationId(null);
      client.invalidateQueries({ queryKey: ["directed-search-episodes", selectedItemId] });
      client.invalidateQueries({ queryKey: ["directed-search-history"] });
    } else if (partial) {
      client.invalidateQueries({ queryKey: ["directed-search-history"] });
    }
  }, [job.data?.application, submittedApplicationId, selectedItemId, client, toast]);

  useEffect(() => {
    if (!historyOpen) return;
    const closeOnOutsideClick = (event: PointerEvent) => {
      if (!historyContainerRef.current?.contains(event.target as Node)) {
        setHistoryOpen(false);
      }
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setHistoryOpen(false);
    };
    document.addEventListener("pointerdown", closeOnOutsideClick);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOnOutsideClick);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [historyOpen]);

  const submit = (event: FormEvent) => { event.preventDefault(); if (!title.trim() || (scope === "episode" && !selectedEpisodeId)) return; create.mutate(); };

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="定向搜索"
          desc="手动查找缺失影片或更高清的替代资源。搜索和精确探测不会转存文件，也不会直接修改媒体库。"
        />
      )}

      <Card
        className="!overflow-visible"
        title="搜索条件"
        icon={<CrosshairIcon className="size-[1.05rem]" />}
        desc={scope === "episode" ? "从媒体库选择具体一集，只验证并替换这一集" : "影片类型自动识别；库中已有条目自动升级，没有的新增入库"}
        action={<Segmented value={scope} onChange={(value) => { setScope(value); setSelectedItemId(""); setSelectedEpisodeId(""); }} label="搜索范围" options={[{ value: "item", label: "整部资源" }, { value: "episode", label: "指定单集" }]} />}
      >
        <form onSubmit={submit} className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
          <Field label={scope === "episode" ? "搜索媒体库剧名" : "标题"} htmlFor="ds-title" className={scope === "episode" ? "" : "xl:col-span-2"}>
            <div ref={historyContainerRef} className="relative">
              <div className="relative">
                <input
                  id="ds-title"
                  className={`${fieldClass} pr-10`}
                  value={title}
                  onChange={(e) => { setTitle(e.target.value); if (scope === "episode") { setSelectedItemId(""); setSelectedEpisodeId(""); } }}
                  onFocus={() => setHistoryOpen(true)}
                  onClick={() => setHistoryOpen(true)}
                  placeholder={scope === "episode" ? "先输入媒体库中的剧名" : "影片或剧集名称"}
                  aria-expanded={historyOpen}
                  aria-controls="directed-search-history"
                  aria-haspopup="listbox"
                  autoComplete="off"
                  required
                />
                <ClockIcon className={`pointer-events-none absolute right-3 top-1/2 size-4 -translate-y-1/2 transition-colors ${historyOpen ? "text-accent" : "text-ink-faint"}`} />
              </div>

              {historyOpen && (
                <div id="directed-search-history" role="listbox" aria-label="搜索历史" className="absolute inset-x-0 top-full z-30 mt-2 overflow-hidden rounded-card border border-line bg-surface shadow-pop">
                  <div className="flex items-center justify-between gap-3 border-b border-line px-3.5 py-3">
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5 text-xs font-semibold text-ink">
                        <ClockIcon className="size-3.5 text-ink-faint" />
                        最近搜索
                      </div>
                      <div className="mt-0.5 truncate text-2xs text-ink-faint">选择记录可查看之前的搜索结果</div>
                    </div>
                    {(history.data?.items.length || 0) > 0 && (
                      <button
                        type="button"
                        className="sw-focus inline-flex shrink-0 items-center gap-1 rounded-field px-2 py-1 text-2xs text-critical-ink hover:bg-critical-soft"
                        onClick={() => { setHistoryOpen(false); setConfirmClearHistory(true); }}
                      >
                        <TrashIcon className="size-3.5" />清除记录
                      </button>
                    )}
                  </div>
                  <div className="max-h-72 overflow-y-auto p-1.5">
                    {history.isLoading ? (
                      <p className="px-3 py-6 text-center text-xs text-ink-faint">正在读取搜索记录…</p>
                    ) : history.isError ? (
                      <p className="px-3 py-6 text-center text-xs text-critical-ink">搜索记录读取失败，请稍后重试</p>
                    ) : history.data?.items.length ? history.data.items.map((row) => (
                      <button
                        key={row.id}
                        type="button"
                        role="option"
                        aria-selected={jobId === row.id}
                        className={`sw-focus flex w-full items-start gap-3 rounded-field px-3 py-2.5 text-left transition-colors ${jobId === row.id ? "bg-accent-soft" : "hover:bg-fill"}`}
                        onClick={() => {
                          setTitle(row.title);
                          setYear(row.year ? String(row.year) : "");
                          setScope(row.scope);
                          setSelectedItemId("");
                          setSelectedEpisodeId("");
                          setJobId(row.id);
                          setHistoryOpen(false);
                        }}
                      >
                        <StatusDot tone={row.status === "failed" ? "danger" : row.status === "success" ? "success" : row.status === "expired" || row.status === "cancelled" ? "default" : ["partial", "interrupted"].includes(row.status) ? "warning" : "info"} pulse={["queued", "running"].includes(row.status)} className="mt-1" />
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center gap-2">
                            <span className="truncate text-xs font-medium text-ink">{row.title}</span>
                            {row.scope === "episode" && <Badge tone="warning">单集</Badge>}
                          </span>
                          <span className="mt-1 block text-2xs text-ink-faint">{row.application ? applicationStatusLabels[row.application.status] : statusLabels[row.status] || row.status} · {formatDateTime(row.created_at)}</span>
                        </span>
                      </button>
                    )) : (
                      <p className="px-3 py-8 text-center text-xs text-ink-faint">还没有搜索记录</p>
                    )}
                  </div>
                </div>
              )}
            </div>
          </Field>

          {scope === "item" ? <Field label="年份（可选）" htmlFor="ds-year">
            <input
              id="ds-year"
              type="number"
              min="1888"
              max="2200"
              className={`${fieldClass} sw-num`}
              value={year}
              onChange={(e) => setYear(e.target.value)}
            />
          </Field> : (
            <>
              <Field label="媒体库条目" htmlFor="ds-library-item">
                <select id="ds-library-item" className={fieldClass} value={selectedItemId} onChange={(e) => { setSelectedItemId(e.target.value); setSelectedEpisodeId(""); }} disabled={!title.trim() || catalogItems.isLoading} required>
                  <option value="">{catalogItems.isLoading ? "正在查找…" : "请选择正确的剧集"}</option>
                  {(catalogItems.data || []).filter((row) => row.media_type === "tv" || row.media_type === "anime").map((row) => <option key={row.id} value={row.id}>{row.title}{row.year ? ` (${row.year})` : ""} · {labels[row.media_type]}</option>)}
                </select>
              </Field>
              <Field label="目标单集" htmlFor="ds-episode">
                <select id="ds-episode" className={fieldClass} value={selectedEpisodeId} onChange={(e) => setSelectedEpisodeId(e.target.value)} disabled={!selectedItemId || episodes.isLoading} required>
                  <option value="">{episodes.isLoading ? "正在读取剧集…" : "请选择季和集"}</option>
                  {(episodes.data?.episodes || []).map((row) => <option key={row.id} value={row.id}>S{String(row.season_number).padStart(2, "0")}E{String(row.episode_number).padStart(2, "0")}{row.title ? ` · ${row.title}` : ""}</option>)}
                </select>
              </Field>
            </>
          )}

          <div className="flex items-end">
            <Button
              type="submit"
              disabled={create.isPending || (scope === "episode" && !selectedEpisodeId)}
              loading={create.isPending}
              className="w-full"
            >
              {!create.isPending && <SearchIcon className="size-3.5" />}
              {create.isPending ? "正在创建…" : scope === "episode" ? "搜索这一集" : "开始搜索"}
            </Button>
          </div>
        </form>

        {scope === "episode" && selectedEpisode?.current_file && (() => {
          const file = selectedEpisode.current_file;
          const health = healthLabels[file.health_status] || healthLabels.unknown;
          return (
            <div className="mt-4 flex flex-col gap-3 rounded-card border border-line bg-fill/55 p-3.5 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="truncate text-xs font-medium text-ink">当前：{file.filename}</span>
                  <Badge tone={health.tone} dot>{health.label}</Badge>
                  {!file.has_ready_copy && <Badge tone="outline">尚未转存</Badge>}
                </div>
                <p className="mt-1 text-2xs leading-5 text-ink-faint">{file.health_detail?.summary || "可先读取 Emby 已有信息；深入探测只在文件转存后可用。"}</p>
              </div>
              <div className="flex shrink-0 flex-wrap gap-2">
                <Button type="button" size="sm" variant="secondary" onClick={() => healthCheck.mutate(false)} disabled={healthCheck.isPending}>{healthCheck.isPending && healthCheck.variables === false ? "检查中…" : "快速检查"}</Button>
                <Button type="button" size="sm" variant="secondary" onClick={() => healthCheck.mutate(true)} disabled={healthCheck.isPending || !file.has_ready_copy}>{healthCheck.isPending && healthCheck.variables === true ? "探测中…" : "深入检查"}</Button>
                <Button type="button" size="sm" variant="secondary" onClick={() => setDiagnosisFile(file)} disabled={healthCheck.isPending || !file.has_ready_copy}>指定时间段</Button>
              </div>
            </div>
          );
        })()}
      </Card>

      {job.data && (
        <section className="mt-5 space-y-4">
          <div className="sw-card px-4 py-4 sm:px-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3">
                <StatusDot
                  tone={job.data.status === "failed" ? "danger" : job.data.status === "success" ? "success" : ["partial", "interrupted"].includes(job.data.status) ? "warning" : "info"}
                  pulse={["queued", "running"].includes(job.data.status)}
                />
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate text-sm font-semibold text-ink">{job.data.title}</span>
                    {job.data.media_type && <Badge tone="accent">{labels[job.data.media_type]}</Badge>}
                    {job.data.tmdb_id && (
                      <Badge tone={job.data.mode === "upgrade" ? "info" : "success"} dot>
                        {job.data.mode === "upgrade" ? "升级现有资源" : "新增入库"}
                      </Badge>
                    )}
                    {job.data.scope === "episode" && <Badge tone="warning">仅替换单集</Badge>}
                  </div>
                  <div className="mt-0.5 truncate text-xs text-ink-faint">
                    {job.data.tmdb_id
                      ? `${job.data.scope === "episode" ? "应用后只替换所选单集，其他集数保持不变" : job.data.mode === "upgrade" ? "媒体库已有此条目，应用后会替换旧资源" : "媒体库中还没有此条目，应用后将新建入库"} · ${job.data.phase}`
                      : job.data.phase}
                  </div>
                </div>
              </div>
              <div className="flex items-center gap-2">
                {["queued", "running"].includes(job.data.status) && !applicationPending && (
                  <Button
                    variant="secondary"
                    size="sm"
                    loading={cancelJob.isPending}
                    disabled={cancelJob.isPending}
                    onClick={() => cancelJob.mutate()}
                  >
                    <StopIcon className="size-3.5" />
                    取消搜索
                  </Button>
                )}
                <Badge tone={job.data.status === "failed" ? "danger" : job.data.status === "success" ? "success" : ["partial", "interrupted"].includes(job.data.status) ? "warning" : "info"} dot>
                  {statusLabels[job.data.status] || job.data.status}
                </Badge>
              </div>
            </div>
            {job.data.total > 0 && (
              <div className="mt-4">
                <Progress
                  label="候选校验进度"
                  completed={job.data.completed}
                  total={job.data.total}
                  active={["queued", "running"].includes(job.data.status)}
                />
              </div>
            )}
            {job.data.error && <div className="mt-4"><Alert tone="danger">{job.data.error}</Alert></div>}
          </div>

          {job.data.application && (
            <Card title="资源应用" icon={<InfoIcon className="size-[1.05rem]" />}>
              <div className="flex flex-wrap items-center justify-between gap-3" role="status">
                <div>
                  <Badge tone={job.data.application.status === "success" ? "success" : job.data.application.status === "failed" ? "danger" : job.data.application.status === "partial" ? "warning" : "info"} dot>
                    {applicationStatusLabels[job.data.application.status]}
                  </Badge>
                  <p className="mt-2 text-sm text-ink">{job.data.application.phase_label}</p>
                  {job.data.application.error && <p className="mt-1 text-xs text-ink-soft">{job.data.application.error}</p>}
                  {job.data.application.can_retry && !job.data.application.can_cancel && <p className="mt-1 text-xs text-ink-faint">资源来源已切换，需从当前阶段继续完成发布。</p>}
                  {job.data.application.next_retry_at && <p className="mt-1 text-xs text-ink-faint">将在 {new Date(job.data.application.next_retry_at).toLocaleTimeString("zh-CN")} 后自动继续。</p>}
                  {["queued", "running"].includes(job.data.application.status) && <p className="mt-1 text-xs text-ink-faint">任务已保存，离开页面后仍会继续；重新打开搜索历史可查看进度。</p>}
                </div>
                <div className="flex flex-wrap gap-2">
                  {job.data.application.can_retry && <Button variant="secondary" size="sm" onClick={() => retryApply.mutate()} loading={retryApply.isPending} disabled={retryApply.isPending || cancelApply.isPending}>从当前阶段重试</Button>}
                  {job.data.application.can_cancel && <Button variant="secondary" size="sm" onClick={() => cancelApply.mutate()} loading={cancelApply.isPending} disabled={cancelApply.isPending || retryApply.isPending}>放弃未发布的应用</Button>}
                </div>
              </div>
            </Card>
          )}

          {job.data.metadata_candidates.length > 0 && !job.data.tmdb_id && (
            <Card title="确认媒体条目" icon={<InfoIcon className="size-[1.05rem]" />} desc="点选正确的条目，影片类型将按所选候选确定">
              <div className="grid gap-3 md:grid-cols-2">
                {job.data.metadata_candidates.map((row) => (
                  <button
                    key={`${String(row.media_type ?? "unknown")}-${String(row.id)}`}
                    type="button"
                    className="sw-choice p-3.5"
                    disabled={selectMedia.isPending}
                    onClick={() => selectMedia.mutate(row)}
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="min-w-0 truncate text-sm font-medium text-ink">{String(row.title || row.name || "未命名")}</span>
                      {isMediaType(row.media_type) && <Badge tone="accent">{labels[row.media_type]}</Badge>}
                    </div>
                    <div className="mt-1 text-2xs text-ink-faint">
                      {String(row.release_date || row.first_air_date || "年份未知")} · TMDB {String(row.id)}
                    </div>
                  </button>
                ))}
              </div>
            </Card>
          )}

          {job.data.recommended_combination && (
            <div className="sw-card border-positive/30 bg-positive-soft/30 px-4 py-4 sm:px-5">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 text-sm font-semibold text-ink">
                    <CheckCircleIcon className="size-4 text-positive" />
                    已找到可补齐的组合方案
                  </div>
                  <p className="mt-1 text-xs leading-5 text-ink-soft">
                    单个分享都有缺集，但组合 {job.data.recommended_combination.source_count} 个分享后可覆盖 {coverageLabel(job.data.recommended_combination.coverage_detail)}。
                  </p>
                </div>
                <Button size="sm" disabled={loadPreview.isPending || applicationPending || !["success", "partial"].includes(job.data.status)} loading={loadPreview.isPending} onClick={() => loadPreview.mutate({ resultIds: job.data!.recommended_combination!.result_ids })}>
                  查看组合变更
                </Button>
              </div>
              <div className="mt-3 grid gap-2 md:grid-cols-2">
                {job.data.recommended_combination.sources.map((source) => (
                  <div key={source.id} className="rounded-field border border-line bg-surface/70 px-3 py-2 text-xs text-ink-soft">
                    <div className="truncate font-medium text-ink" title={source.candidate_title}>{source.candidate_title}</div>
                    <div className="mt-0.5 text-2xs text-ink-faint">{source.source_channel || "本地索引"} · 分享 {source.share_label} · 贡献 {source.contributed_episodes} 集</div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {job.data.results.length > 0 && (
            <div className="grid gap-3 lg:grid-cols-2">
              {job.data.results.map((row) => {
                const probing = probe.isPending && probe.variables === row.id;
                const probeBadge = probeBadges[row.probe_status];
                const probedParams = row.probe_status === "verified" ? probeSummary(row.probe_data) : "";
                return (
                <article key={row.id} className="sw-card sw-card-interactive flex flex-col overflow-hidden">
                  <div className="flex items-start justify-between gap-3 px-4 pb-3 pt-4">
                    <div className="min-w-0">
                      <div className="truncate text-sm font-medium text-ink" title={row.candidate_title}>{row.candidate_title}</div>
                      <div className="mt-1 truncate text-2xs text-ink-faint">
                        {row.source_channel || "本地索引"} · 分享 {row.share_label} · {row.filename}
                      </div>
                    </div>
                    <Badge tone={row.coverage_status === "complete" ? "success" : "warning"} dot>
                      {job.data!.scope === "episode" && row.coverage_detail.target_episode ? row.coverage_detail.target_episode : row.coverage_status === "complete" ? "完整" : row.coverage_detail.missing_total ? `缺 ${row.coverage_detail.missing_total} 集` : "集数待确认"}
                    </Badge>
                  </div>

                  <div className="flex flex-wrap gap-1.5 px-4">
                    {job.data!.media_type && <Badge tone="accent">{labels[job.data!.media_type]}</Badge>}
                    <Badge tone={job.data!.mode === "upgrade" ? "info" : "success"}>
                      {job.data!.mode === "upgrade" ? "更新" : "新增"}
                    </Badge>
                    {[row.parsed_specs.resolution, row.parsed_specs.hdr, row.parsed_specs.codec, row.parsed_specs.source]
                      .filter(Boolean)
                      .map((tag) => <Badge key={tag}>{tag}</Badge>)}
                    {job.data!.media_type === "movie" ? (
                      <Badge tone="outline">影片 {formatSize(row.file_size)}</Badge>
                    ) : job.data!.scope === "episode" ? (
                      <Badge tone="outline">本集 {formatSize(row.file_size)}</Badge>
                    ) : (
                      <>
                        <Badge tone="outline">代表单集 {formatSize(row.file_size)}</Badge>
                        <Badge tone="outline">整套 {formatSize(row.total_file_size)}</Badge>
                      </>
                    )}
                    <Badge tone="outline">{row.parsed_specs.confidence || "未确认"}</Badge>
                    {probeBadge && <Badge tone={probeBadge.tone} dot>{probeBadge.label}</Badge>}
                  </div>

                  {row.coverage_detail.expected_total ? (
                    <div className="mx-4 mt-3 rounded-field border border-line bg-fill/55 px-3 py-2.5">
                      <div className="flex items-center justify-between gap-3 text-2xs">
                        <span className="text-ink-soft">{job.data!.scope === "episode" ? `已验证目标单集 ${row.coverage_detail.target_episode || ""}` : `已覆盖 ${coverageLabel(row.coverage_detail)}`}</span>
                        <span className="sw-num font-semibold text-ink">{row.coverage_detail.coverage_percent || 0}%</span>
                      </div>
                      <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-fill-strong">
                        <div className={`h-full rounded-full ${row.coverage_status === "complete" ? "bg-positive" : "bg-caution"}`} style={{ width: `${Math.min(100, row.coverage_detail.coverage_percent || 0)}%` }} />
                      </div>
                      {row.coverage_detail.missing_ranges && row.coverage_detail.missing_ranges.length > 0 && (
                        <details className="mt-2 text-2xs text-caution-ink">
                          <summary className="cursor-pointer select-none font-medium">查看缺集明细</summary>
                          <p className="mt-1.5 break-words leading-5">{row.coverage_detail.missing_ranges.join("、")}</p>
                        </details>
                      )}
                      {(row.coverage_detail.extra_ranges?.length || row.coverage_detail.duplicate_ranges?.length || row.coverage_detail.unrecognized_count) ? (
                        <p className="mt-2 text-2xs leading-5 text-ink-faint">
                          {row.coverage_detail.extra_ranges?.length ? `超出已播 ${row.coverage_detail.extra_ranges.join("、")}` : ""}
                          {row.coverage_detail.extra_ranges?.length && (row.coverage_detail.duplicate_ranges?.length || row.coverage_detail.unrecognized_count) ? " · " : ""}
                          {row.coverage_detail.duplicate_ranges?.length ? `重复编号 ${row.coverage_detail.duplicate_ranges.join("、")}` : ""}
                          {row.coverage_detail.duplicate_ranges?.length && row.coverage_detail.unrecognized_count ? " · " : ""}
                          {row.coverage_detail.unrecognized_count ? `${row.coverage_detail.unrecognized_count} 个文件无法识别集数` : ""}
                        </p>
                      ) : null}
                    </div>
                  ) : Object.keys(row.episode_map).length > 0 ? (
                    <p className="mx-4 mt-3 rounded-field bg-caution-soft/60 px-3 py-2 text-2xs text-caution-ink">已识别 {Object.keys(row.episode_map).length} 集，但元数据没有给出可靠的已播集数，暂不允许入库。</p>
                  ) : null}

                  <div className="mt-3.5 flex items-center gap-3 px-4">
                    <div className="min-w-0 flex-1">
                      <div className="mb-1 flex items-baseline justify-between text-2xs">
                        <span className="text-ink-faint">语义匹配</span>
                        <span className="sw-num font-semibold text-ink-soft">{Math.round(row.semantic_score)} 分</span>
                      </div>
                      <div className="h-1 overflow-hidden rounded-full bg-fill-strong">
                        <div
                          className="h-full rounded-full bg-accent transition-[width] duration-500 ease-emphasis"
                          style={{ width: `${Math.min(100, Math.max(0, row.semantic_score))}%` }}
                        />
                      </div>
                    </div>
                    {Object.keys(row.episode_map).length > 0 && job.data!.scope !== "episode" && (
                      <span className="shrink-0 self-end text-2xs text-ink-faint">
                        {coverageLabel(row.coverage_detail)}
                      </span>
                    )}
                  </div>

                  {probedParams && (
                    <p className="mx-4 mt-3 flex gap-2 rounded-field bg-positive-soft/60 px-2.5 py-2 text-2xs leading-4 text-positive-ink">
                      <CheckCircleIcon className="mt-px size-3.5 shrink-0" />
                      <span className="min-w-0">实测参数：{probedParams}</span>
                    </p>
                  )}
                  {row.probe_data.message && (
                    <p className="mx-4 mt-3 flex gap-2 rounded-field bg-caution-soft/60 px-2.5 py-2 text-2xs leading-4 text-caution-ink">
                      <InfoIcon className="mt-px size-3.5 shrink-0" />
                      <span className="min-w-0">{row.probe_data.message}</span>
                    </p>
                  )}

                  <div className="mt-4 flex justify-end gap-2 border-t border-line bg-fill/50 px-4 py-3">
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => probe.mutate(row.id)}
                      disabled={probe.isPending || applicationPending}
                      loading={probing}
                      title="读取夸克真实媒体参数，不转存文件"
                    >
                      {!probing && <SparkleIcon className="size-3.5" />}
                      {probing ? "探测中…" : "精确探测"}
                    </Button>
                    {(() => {
                      const isComplete = row.status === "verified" && row.coverage_status === "complete";
                      const canPartial =
                        !isComplete &&
                        job.data!.scope === "item" &&
                        (job.data!.media_type === "tv" || job.data!.media_type === "anime") &&
                        row.status !== "invalid" &&
                        Object.keys(row.episode_map).length > 0;
                      const isRowLoading =
                        loadPreview.isPending &&
                        loadPreview.variables?.resultIds.length === 1 &&
                        loadPreview.variables.resultIds[0] === row.id;
                      return (
                        <Button
                          size="sm"
                          variant={isComplete ? "primary" : "secondary"}
                          onClick={() => loadPreview.mutate({ resultIds: [row.id], allowPartial: canPartial })}
                          disabled={
                            loadPreview.isPending ||
                            applicationPending ||
                            !["success", "partial"].includes(job.data!.status) ||
                            (!isComplete && !canPartial)
                          }
                          loading={isRowLoading}
                        >
                          {isComplete ? "查看变更" : canPartial ? "缺集先入库" : "不可入库"}
                        </Button>
                      );
                    })()}
                  </div>
                </article>
                );
              })}
            </div>
          )}

          {["success", "partial"].includes(job.data.status) && job.data.tmdb_id && job.data.results.length === 0 && (
            <Card>
              <EmptyState
                icon={<CrosshairIcon className="size-5" />}
                title="没有找到通过验证的资源"
                desc="没有找到通过语义和可用性验证的资源。系统不会用书评、解说、预告或不完整剧集凑数。"
                action={<div className="flex flex-wrap justify-center gap-2"><Button disabled={addWatch.isPending || addWatch.isSuccess} loading={addWatch.isPending} onClick={() => addWatch.mutate()}>{addWatch.isSuccess ? "已加入持续搜索" : "加入持续找资源"}</Button><Button variant="secondary" onClick={() => navigate("/watchlist")}>查看关注清单</Button></div>}
              />
            </Card>
          )}
        </section>
      )}

      {diagnosisFile && <PlaybackDiagnosis fileId={diagnosisFile.id} filename={diagnosisFile.filename} onClose={() => setDiagnosisFile(null)} onComplete={() => client.invalidateQueries({ queryKey: ["directed-search-episodes", selectedItemId] })} />}

      {confirmClearHistory && (
        <Modal
          size="sm"
          title="清除搜索记录"
          eyebrow="定向搜索"
          icon={<TrashIcon className="size-[1.05rem]" />}
          onClose={() => setConfirmClearHistory(false)}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setConfirmClearHistory(false)}>取消</Button>
              <Button variant="danger" onClick={() => clearHistory.mutate()} disabled={clearHistory.isPending} loading={clearHistory.isPending}>{clearHistory.isPending ? "正在清除…" : "确认清除"}</Button>
            </div>
          }
        >
          <p className="text-sm leading-6 text-ink-soft">将清除所有已完成、失败、取消和过期的搜索记录。正在排队或执行的搜索会保留，不会停止任务。</p>
        </Modal>
      )}

      {preview && preview.jobId === jobId && (
        <Modal
          size="md"
          title="确认应用资源"
          eyebrow="定向搜索"
          icon={<CrosshairIcon className="size-[1.05rem]" />}
          onClose={() => { if (!apply.isPending) setPreview(null); }}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" disabled={apply.isPending} onClick={() => setPreview(null)}>取消</Button>
              <Button onClick={() => apply.mutate()} disabled={apply.isPending} loading={apply.isPending}>
                {apply.isPending ? "正在应用…" : preview.allowPartial ? "确认缺集入库" : "确认应用"}
              </Button>
            </div>
          }
        >
          <div className="space-y-3">
            {preview.allowPartial && (
              <Alert tone="warning" title="缺集先入库提醒">
                当前候选已覆盖 {coverageLabel(preview.data.coverage_detail)}
                {preview.data.coverage_detail.missing_total
                  ? `，尚缺 ${preview.data.coverage_detail.missing_total} 集`
                  : ""}
                {preview.data.coverage_detail.missing_ranges?.length
                  ? `（${preview.data.coverage_detail.missing_ranges.slice(0, 6).join("、")}）`
                  : ""}
                。确认后将先上架已有集数供播放，并自动登记后台补库追踪后续补齐。
              </Alert>
            )}
            <div className="rounded-card border border-line bg-fill/70 p-3.5">
              <div className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">{preview.data.scope === "episode" ? "当前单集资源" : "当前主资源"}</div>
              <div className="mt-1.5 break-all text-sm text-ink-soft">
                {preview.data.current ? String(preview.data.current.filename || "已有资源") : "媒体库中暂无此影片"}
              </div>
            </div>

            <div className="flex justify-center text-ink-faint">
              <ArrowDownIcon className="size-4" />
            </div>

            <div className="rounded-card border border-accent-line bg-accent-soft/60 p-3.5">
              <div className="text-2xs font-medium uppercase tracking-eyebrow text-accent-ink">{preview.data.scope === "episode" ? "新单集资源" : "新主资源"}</div>
              <div className="mt-1.5 break-all text-sm font-medium text-ink">{preview.data.selected.filename}</div>
              <div className="mt-2 flex flex-wrap gap-1.5">
                <Badge tone="accent">{preview.data.selected.specs.resolution || "未知"}</Badge>
                <Badge tone="accent">{preview.data.selected.specs.hdr || "未知"}</Badge>
                <Badge tone="accent">{preview.data.selected.specs.codec || "未知"}</Badge>
                <Badge tone="accent">{formatSize(preview.data.selected.file_size)}</Badge>
              </div>
              {preview.data.source_count > 1 && (
                <div className="mt-3 border-t border-accent-line pt-2.5 text-xs text-ink-soft">
                  <div className="font-medium text-ink">组合来源</div>
                  {preview.data.sources.map((source) => (
                    <div key={source.id} className="mt-1 truncate">{source.source_channel || "本地索引"} · 贡献 {source.contributed_episodes} 集 · {source.candidate_title}</div>
                  ))}
                </div>
              )}
            </div>

            <ul className="space-y-2 pt-1 text-xs leading-5 text-ink-soft">
              {[
                preview.data.scope === "episode"
                  ? "新文件转存并验证成功后才切换；只替换目标单集，其他集数保持不变。"
                  : preview.data.old_resources_replaced
                  ? "旧资源、旧来源和库内副本记录会移除；不会删除夸克原始分享或网盘文件。"
                  : "将创建新的媒体资源记录。",
                preview.data.scope === "episode" ? "只替换目标集资源，并对该剧执行增量刷新。" : "仅更新受影响的 STRM、NFO 和 Emby 条目。",
              ].map((line) => (
                <li key={line} className="flex gap-2">
                  <CheckIcon className="mt-0.5 size-3.5 shrink-0 text-positive" />
                  <span className="min-w-0">{line}</span>
                </li>
              ))}
            </ul>
          </div>
        </Modal>
      )}
    </div>
  );
}
