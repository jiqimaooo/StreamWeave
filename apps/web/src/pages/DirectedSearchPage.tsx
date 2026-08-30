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
  Modal,
  PageHeader,
  Progress,
  StatusDot,
  type Tone,
} from "../components/ui";
import {
  ArrowDownIcon,
  CheckCircleIcon,
  CheckIcon,
  CrosshairIcon,
  InfoIcon,
  SearchIcon,
  SparkleIcon,
} from "../components/icons";
import { api } from "../lib/api";

type MediaType = "movie" | "tv" | "anime";
type Specs = { resolution?: string; hdr?: string; codec?: string; source?: string; confidence?: string; audio?: string[]; subtitles?: string[] };
type CoverageDetail = { basis?: string; metadata_source?: string; expected_total?: number; found_total?: number; recognized_total?: number; missing_total?: number; coverage_percent?: number; expected_by_season?: Record<string, number>; found_by_season?: Record<string, number>; missing_ranges?: string[]; extra_ranges?: string[]; duplicate_ranges?: string[]; unrecognized_count?: number; unrecognized_files?: string[] };
type Result = { id: string; candidate_title: string; source_channel: string | null; share_label: string; filename: string; relative_path: string | null; file_size: number | null; parsed_specs: Specs; probe_status: string; probe_data: { message?: string; width?: number | null; height?: number | null; codec?: string | null; duration?: number | null }; semantic_score: number; episode_map: Record<string, Record<string, unknown>>; coverage_status: string; coverage_detail: CoverageDetail; status: string; last_error: string | null };
type Combination = { result_ids: string[]; source_count: number; coverage_status: string; coverage_detail: CoverageDetail; sources: Array<{ id: string; candidate_title: string; source_channel: string | null; share_label: string; contributed_episodes: number }> };
type Job = { id: string; title: string; media_type: MediaType | null; year: number | null; mode: "new" | "upgrade"; tmdb_id: string | null; status: string; phase: string; completed: number; total: number; error: string | null; metadata_candidates: Array<Record<string, unknown>>; results: Result[]; recommended_combination: Combination | null };
type Preview = { confirmation_token: string; current: Record<string, unknown> | null; selected: { filename: string; file_size: number | null; specs: Specs }; source_count: number; sources: Array<{ id: string; candidate_title: string; source_channel: string | null; contributed_episodes: number }>; old_resources_replaced: boolean; personal_copy_removed: boolean; emby_refresh: string; coverage_status: string; coverage_detail: CoverageDetail };

const formatSize = (value: number | null) => value ? `${(value / 1024 ** 3).toFixed(value >= 10 * 1024 ** 3 ? 1 : 2)} GB` : "未知";
const labels: Record<MediaType, string> = { movie: "电影", tv: "电视剧", anime: "动漫" };
const isMediaType = (value: unknown): value is MediaType => value === "movie" || value === "tv" || value === "anime";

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

export default function DirectedSearchPage() {
  const client = useQueryClient();
  const [jobId, setJobId] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [year, setYear] = useState("");
  const [preview, setPreview] = useState<{ data: Preview; resultIds: string[] } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const job = useQuery({ queryKey: ["directed-search-job", jobId], enabled: Boolean(jobId), queryFn: () => api<Job>(`/api/v1/directed-search/jobs/${jobId}`), refetchInterval: (q) => ["queued", "running"].includes((q.state.data as Job | undefined)?.status || "") ? 1500 : false });

  const create = useMutation({
    /* 类型与新增/升级都不再由表单指定：类型在确认候选时定型，
       媒体库已有同一 TMDB 条目时后端自动按升级处理 */
    mutationFn: () => api<Job>("/api/v1/directed-search/jobs", { method: "POST", body: JSON.stringify({ title, media_type: null, year: year ? Number(year) : null }) }),
    onSuccess: (data) => { setJobId(data.id); setNotice(null); },
    onError: (error) => setNotice((error as Error).message),
  });
  const selectMedia = useMutation({ mutationFn: (candidate: Record<string, unknown>) => api(`/api/v1/directed-search/jobs/${jobId}/select-media`, { method: "POST", body: JSON.stringify({ tmdb_id: String(candidate.id), media_type: isMediaType(candidate.media_type) ? candidate.media_type : null }) }), onSuccess: () => client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }) });
  const probe = useMutation({ mutationFn: (resultId: string) => api(`/api/v1/directed-search/jobs/${jobId}/results/${resultId}/probe`, { method: "POST" }), onSuccess: () => client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }), onError: (error) => setNotice((error as Error).message) });
  const loadPreview = useMutation({ mutationFn: (resultIds: string[]) => api<Preview>(`/api/v1/directed-search/jobs/${jobId}/apply-preview`, { method: "POST", body: JSON.stringify({ result_ids: resultIds }) }).then((data) => ({ data, resultIds })), onSuccess: setPreview, onError: (error) => setNotice((error as Error).message) });
  const apply = useMutation({ mutationFn: () => api(`/api/v1/directed-search/jobs/${jobId}/apply`, { method: "POST", body: JSON.stringify({ result_ids: preview?.resultIds, confirmation_token: preview?.data.confirmation_token }) }), onSuccess: () => { setPreview(null); setNotice("资源已应用，媒体库已按当前结果增量刷新。"); client.invalidateQueries({ queryKey: ["directed-search-job", jobId] }); }, onError: (error) => setNotice((error as Error).message) });

  const submit = (event: FormEvent) => { event.preventDefault(); if (!title.trim()) return; create.mutate(); };

  return (
    <div>
      <PageHeader
        title="定向搜索"
        desc="手动查找缺失影片或更高清的替代资源。搜索和精确探测不会转存文件，也不会直接修改媒体库。"
      />
      {notice && (
        <div className="mb-5">
          <Alert tone={notice.includes("已应用") ? "success" : "danger"}>{notice}</Alert>
        </div>
      )}

      <Card title="搜索条件" icon={<CrosshairIcon className="size-[1.05rem]" />} desc="只需输入标题：影片类型自动识别；媒体库已有的影片自动按升级处理，没有的按新增入库">
        <form onSubmit={submit} className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
          <Field label="标题" htmlFor="ds-title" className="xl:col-span-2">
            <input
              id="ds-title"
              className={fieldClass}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="影片或剧集名称"
              required
            />
          </Field>

          <Field label="年份（可选）" htmlFor="ds-year">
            <input
              id="ds-year"
              type="number"
              min="1888"
              max="2200"
              className={`${fieldClass} sw-num`}
              value={year}
              onChange={(e) => setYear(e.target.value)}
            />
          </Field>

          <div className="flex items-end">
            <Button
              type="submit"
              disabled={create.isPending}
              loading={create.isPending}
              className="w-full"
            >
              {!create.isPending && <SearchIcon className="size-3.5" />}
              {create.isPending ? "正在创建…" : "开始搜索"}
            </Button>
          </div>
        </form>
      </Card>

      {job.data && (
        <section className="mt-5 space-y-4">
          <div className="sw-card px-4 py-4 sm:px-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3">
                <StatusDot
                  tone={job.data.status === "failed" ? "danger" : job.data.status === "success" ? "success" : "info"}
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
                  </div>
                  <div className="mt-0.5 truncate text-xs text-ink-faint">
                    {job.data.tmdb_id
                      ? `${job.data.mode === "upgrade" ? "媒体库已有此条目，应用后会替换旧资源" : "媒体库中还没有此条目，应用后将新建入库"} · ${job.data.phase}`
                      : job.data.phase}
                  </div>
                </div>
              </div>
              <Badge tone={job.data.status === "failed" ? "danger" : job.data.status === "success" ? "success" : "info"} dot>
                {job.data.status === "running" ? "搜索中" : job.data.status === "queued" ? "等待中" : job.data.status === "success" ? "已完成" : job.data.status}
              </Badge>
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

          {job.data.metadata_candidates.length > 0 && !job.data.tmdb_id && (
            <Card title="确认媒体条目" icon={<InfoIcon className="size-[1.05rem]" />} desc="点选正确的条目，影片类型将按所选候选确定">
              <div className="grid gap-3 md:grid-cols-2">
                {job.data.metadata_candidates.map((row) => (
                  <button
                    key={`${String(row.media_type ?? "unknown")}-${String(row.id)}`}
                    className="sw-choice p-3.5"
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
                <Button size="sm" onClick={() => loadPreview.mutate(job.data!.recommended_combination!.result_ids)}>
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
                      {row.coverage_status === "complete" ? "完整" : row.coverage_detail.missing_total ? `缺 ${row.coverage_detail.missing_total} 集` : "集数待确认"}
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
                    <Badge tone="outline">{formatSize(row.file_size)}</Badge>
                    <Badge tone="outline">{row.parsed_specs.confidence || "未确认"}</Badge>
                    {probeBadge && <Badge tone={probeBadge.tone} dot>{probeBadge.label}</Badge>}
                  </div>

                  {row.coverage_detail.expected_total ? (
                    <div className="mx-4 mt-3 rounded-field border border-line bg-fill/55 px-3 py-2.5">
                      <div className="flex items-center justify-between gap-3 text-2xs">
                        <span className="text-ink-soft">已覆盖 {coverageLabel(row.coverage_detail)}</span>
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
                    {Object.keys(row.episode_map).length > 0 && (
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
                      disabled={probe.isPending}
                      loading={probing}
                      title="读取夸克真实媒体参数，不转存文件"
                    >
                      {!probing && <SparkleIcon className="size-3.5" />}
                      {probing ? "探测中…" : "精确探测"}
                    </Button>
                    <Button
                      size="sm"
                      onClick={() => loadPreview.mutate([row.id])}
                      disabled={row.status !== "verified" || row.coverage_status !== "complete"}
                    >
                      {row.coverage_status === "complete" ? "查看变更" : "需组合补齐"}
                    </Button>
                  </div>
                </article>
                );
              })}
            </div>
          )}

          {job.data.status === "success" && job.data.tmdb_id && job.data.results.length === 0 && (
            <Card>
              <EmptyState
                icon={<CrosshairIcon className="size-5" />}
                title="没有找到通过验证的资源"
                desc="没有找到通过语义和可用性验证的资源。系统不会用书评、解说、预告或不完整剧集凑数。"
              />
            </Card>
          )}
        </section>
      )}

      {preview && (
        <Modal
          size="md"
          title="确认应用资源"
          eyebrow="定向搜索"
          icon={<CrosshairIcon className="size-[1.05rem]" />}
          onClose={() => setPreview(null)}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setPreview(null)}>取消</Button>
              <Button onClick={() => apply.mutate()} disabled={apply.isPending} loading={apply.isPending}>
                {apply.isPending ? "正在应用…" : "确认应用"}
              </Button>
            </div>
          }
        >
          <div className="space-y-3">
            <div className="rounded-card border border-line bg-fill/70 p-3.5">
              <div className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">当前主资源</div>
              <div className="mt-1.5 break-all text-sm text-ink-soft">
                {preview.data.current ? String(preview.data.current.filename || "已有资源") : "媒体库中暂无此影片"}
              </div>
            </div>

            <div className="flex justify-center text-ink-faint">
              <ArrowDownIcon className="size-4" />
            </div>

            <div className="rounded-card border border-accent-line bg-accent-soft/60 p-3.5">
              <div className="text-2xs font-medium uppercase tracking-eyebrow text-accent-ink">新主资源</div>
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
                preview.data.old_resources_replaced
                  ? "旧资源、旧来源和库内副本记录会移除；不会删除夸克原始分享或网盘文件。"
                  : "将创建新的媒体资源记录。",
                "仅更新受影响的 STRM、NFO 和 Emby 条目。",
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
