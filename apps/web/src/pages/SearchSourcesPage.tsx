import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  ConfirmModal,
  EmptyState,
  Field,
  fieldClass,
  IconChip,
  LoadingState,
  Modal,
  PageHeader,
  Stat,
  Switch,
} from "../components/ui";
import {
  ArrowDownIcon,
  BroomIcon,
  CheckIcon,
  ChevronDownIcon,
  ExternalLinkIcon,
  EyeIcon,
  RadarIcon,
  RefreshIcon,
  SearchIcon,
  TrashIcon,
  UploadIcon,
} from "../components/icons";
import { useToast } from "../components/Toast";
import { api, getToken, setToken } from "../lib/api";
import { navigate } from "../lib/router";
import { formatShortTime } from "../lib/format";

type Provider = "hybrid" | "pansou" | "custom";
type HealthStatus = "healthy" | "degraded" | "unhealthy" | "unknown";
type SortField = "health_score" | "indexed_links" | "average_latency_ms" | "fetch_count";
type CleanupCategory = "unhealthy" | "non_quark" | "stale" | "non_media";

type Channel = {
  id: string;
  provider?: "pansou" | "custom";
  channel_id: string;
  name: string;
  enabled: boolean;
  is_curated?: boolean;
  noise_reason?: string | null;
  cleanup_category?: CleanupCategory | null;
  cleanup_reason?: string | null;
  health_status: HealthStatus;
  health_score: number;
  fetch_count: number;
  success_count: number;
  consecutive_failures: number;
  quark_links_found: number;
  indexed_links: number;
  average_latency_ms: number | null;
  last_checked_at: string | null;
  last_success_at: string | null;
  last_post_at: string | null;
  last_indexed_at: string | null;
  last_error: string | null;
};

type MutedChannel = {
  channel_id: string;
  name: string;
  provider?: "pansou" | "custom" | null;
  reason: string;
  category: string;
  muted_at: string | null;
  health_status: HealthStatus;
  health_score: number;
  quark_links_found: number;
  indexed_links: number;
  in_catalog: boolean;
};

type CleanupSummary = {
  total: number;
  unhealthy: number;
  non_quark: number;
  stale: number;
  non_media: number;
};

type CuratedChannelMeta = {
  channel_id: string;
  name: string;
  category: string;
  note: string;
  installed: boolean;
};

type SourcesResponse = {
  provider: Provider;
  view_provider: Provider;
  last_synced_at: string | null;
  last_sync_error: string | null;
  summary: {
    total: number;
    enabled: number;
    healthy: number;
    degraded: number;
    unhealthy: number;
    unknown: number;
  };
  noise_enabled_count?: number;
  cleanup_summary?: CleanupSummary;
  muted_count?: number;
  muted_channels?: MutedChannel[];
  curated_total?: number;
  curated_installed?: number;
  curated_channels?: CuratedChannelMeta[];
  channels: Channel[];
};

const DEAD_TG_TITLE_RE = /^telegram:\s*contact\s*@/i;

function channelSortTier(channel: Channel): number {
  const unhealthy =
    channel.health_status === "unhealthy" || DEAD_TG_TITLE_RE.test(channel.name.trim());
  if (channel.enabled && !unhealthy) return 0;
  if (channel.enabled && unhealthy) return 1;
  if (!channel.enabled && !unhealthy) return 2;
  return 3;
}

const CLEANUP_CATEGORY_META: Array<{
  key: CleanupCategory;
  label: string;
  desc: string;
}> = [
  {
    key: "unhealthy",
    label: "失效 / 异常频道",
    desc: "健康检测判定为异常，或频道已注销/无法公开访问的源",
  },
  {
    key: "non_quark",
    label: "纯非夸克 / 零夸克频道",
    desc: "仅发其他网盘或连续抓取 0 夸克产出（自动保留已稳定索引 100+ 夸克链接的混发源）",
  },
  {
    key: "stale",
    label: "长期停更频道",
    desc: "超过 180 天未再发布新内容的僵尸频道",
  },
  {
    key: "non_media",
    label: "短剧 / 资料 / 软件噪声",
    desc: "短剧、擦边、电子书、考研教程、破解软件等非正片影视源",
  },
];

const providerCopy: Record<Provider, { title: string; desc: string; tag: string; glyph: string }> = {
  hybrid: {
    title: "盘搜 + 精选/自定义叠加",
    desc: "保留盘搜每日自动同步，同时叠加精选与自定义优质夸克频道并自动去重。",
    tag: "推荐模式",
    glyph: "P+",
  },
  pansou: {
    title: "仅盘搜",
    desc: "仅使用社区维护的 PanSou 频道目录同步，保留本地健康状态和启停选择。",
    tag: "社区动态源",
    glyph: "P",
  },
  custom: {
    title: "仅自定义 JSON",
    desc: "完全脱离盘搜，只使用你手动添加、导入或一键载入的精选夸克频道。",
    tag: "完全自主管理",
    glyph: "{ }",
  },
};

export default function SearchSourcesPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const fileRef = useRef<HTMLInputElement>(null);
  const [viewProvider, setViewProvider] = useState<Provider | null>(null);
  const [search, setSearch] = useState("");
  const [healthFilter, setHealthFilter] = useState<"all" | HealthStatus>("all");
  const [sortBy, setSortBy] = useState<SortField>("health_score");
  const [sortAsc, setSortAsc] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [addOpen, setAddOpen] = useState(false);
  const [newChannelId, setNewChannelId] = useState("");
  const [newChannelName, setNewChannelName] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<Channel | null>(null);
  const [curatedOpen, setCuratedOpen] = useState(false);
  const [curatedActivateHybrid, setCuratedActivateHybrid] = useState(true);
  const [curatedCleanupNoise, setCuratedCleanupNoise] = useState(true);
  const [cleanupOpen, setCleanupOpen] = useState(false);
  const [cleanupCategories, setCleanupCategories] = useState<CleanupCategory[]>([
    "unhealthy",
    "non_quark",
    "stale",
    "non_media",
  ]);
  const [mutedSearch, setMutedSearch] = useState("");
  const [exporting, setExporting] = useState(false);

  const query = useQuery({
    queryKey: ["search-sources", viewProvider],
    queryFn: () =>
      api<SourcesResponse>(`/api/v1/search-sources${viewProvider ? `?provider=${viewProvider}` : ""}`),
  });

  useEffect(() => {
    if (query.data && viewProvider === null) setViewProvider(query.data.provider);
  }, [query.data, viewProvider]);

  useEffect(() => {
    setSelectedIds([]);
  }, [viewProvider]);

  const invalidate = () => {
    client.invalidateQueries({ queryKey: ["search-sources"] });
    client.invalidateQueries({ queryKey: ["dashboard-onboarding"] });
  };

  const activate = useMutation({
    mutationFn: (provider: Provider) =>
      api<SourcesResponse>("/api/v1/search-sources/provider", {
        method: "PUT",
        body: JSON.stringify({ provider }),
      }),
    onSuccess: (data) => {
      setViewProvider(data.provider);
      toast.success(`已切换为${providerCopy[data.provider].title}`, "下一轮抓取开始使用此来源。");
      invalidate();
    },
    onError: (error: Error) => toast.error("切换来源失败", error.message),
  });

  const sync = useMutation({
    mutationFn: () =>
      api<{ result: { total: number }; sources: SourcesResponse }>("/api/v1/search-sources/pansou/sync", {
        method: "POST",
      }),
    onSuccess: (data) => {
      setViewProvider("pansou");
      toast.success("盘搜同步完成", `共读取 ${data.result.total} 个频道。`);
      invalidate();
    },
    onError: (error: Error) => toast.error("盘搜同步失败", error.message),
  });

  const importJson = useMutation({
    mutationFn: (file: File) => {
      const body = new FormData();
      body.append("file", file);
      return api<{ result: { total: number }; sources: SourcesResponse }>(
        "/api/v1/search-sources/custom/import",
        { method: "POST", body },
      );
    },
    onSuccess: (data) => {
      setViewProvider("custom");
      toast.success(`已导入 ${data.result.total} 个自定义频道`, "并已切换为自定义来源。");
      invalidate();
    },
    onError: (error: Error) => toast.error("导入 JSON 失败", error.message),
    onSettled: () => {
      if (fileRef.current) fileRef.current.value = "";
    },
  });

  const toggle = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      api<SourcesResponse>(`/api/v1/search-sources/channels/${id}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled }),
      }),
    onSuccess: () => invalidate(),
    onError: (error: Error) => toast.error("更新频道状态失败", error.message),
  });

  const batchToggle = useMutation({
    mutationFn: (payload: {
      provider: Provider;
      enabled: boolean;
      ids?: string[];
      health_status?: HealthStatus;
    }) =>
      api<{ updated: number; sources: SourcesResponse }>("/api/v1/search-sources/channels/batch", {
        method: "PATCH",
        body: JSON.stringify(payload),
      }),
    onSuccess: (res, vars) => {
      setSelectedIds([]);
      toast.success(`已批量${vars.enabled ? "启用" : "停用"} ${res.updated} 个频道`);
      invalidate();
    },
    onError: (error: Error) => toast.error("批量操作失败", error.message),
  });

  const addCustom = useMutation({
    mutationFn: () =>
      api<SourcesResponse>("/api/v1/search-sources/custom/channels", {
        method: "POST",
        body: JSON.stringify({
          channel_id: newChannelId.trim(),
          name: newChannelName.trim() || undefined,
          enabled: true,
        }),
      }),
    onSuccess: () => {
      setAddOpen(false);
      setNewChannelId("");
      setNewChannelName("");
      toast.success("已添加自定义频道");
      invalidate();
    },
    onError: (error: Error) => toast.error("添加频道失败", error.message),
  });

  const deleteCustom = useMutation({
    mutationFn: (id: string) =>
      api<SourcesResponse>(`/api/v1/search-sources/custom/channels/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      setDeleteTarget(null);
      toast.success("已删除该自定义频道");
      invalidate();
    },
    onError: (error: Error) => toast.error("删除频道失败", error.message),
  });

  const importCurated = useMutation({
    mutationFn: () =>
      api<{
        result: { created: number; updated: number; noise_disabled: number; provider: Provider };
        sources: SourcesResponse;
      }>("/api/v1/search-sources/curated/import", {
        method: "POST",
        body: JSON.stringify({
          activate_hybrid: curatedActivateHybrid,
          cleanup_noise: curatedCleanupNoise,
        }),
      }),
    onSuccess: (res) => {
      setCuratedOpen(false);
      setViewProvider(res.result.provider);
      const extra = res.result.noise_disabled
        ? `，并停用 ${res.result.noise_disabled} 个噪声频道`
        : "";
      toast.success(
        "精选夸克频道已载入",
        `新增 ${res.result.created} 个、更新 ${res.result.updated} 个${extra}。`,
      );
      invalidate();
    },
    onError: (error: Error) => toast.error("导入精选频道失败", error.message),
  });

  const cleanupMute = useMutation({
    mutationFn: (payload: { provider: Provider; categories: CleanupCategory[] }) =>
      api<{ result: { muted: number; total_muted: number }; sources: SourcesResponse }>(
        "/api/v1/search-sources/cleanup-mute",
        {
          method: "POST",
          body: JSON.stringify(payload),
        },
      ),
    onSuccess: (res) => {
      setCleanupOpen(false);
      setSelectedIds([]);
      toast.success(
        res.result.muted > 0
          ? `已一键清理并屏蔽 ${res.result.muted} 个频道`
          : "当前没有命中条件的待清理频道",
        res.result.muted > 0 ? "已移入底部「已屏蔽频道」收纳区，盘搜后续同步不会复活。" : undefined,
      );
      invalidate();
    },
    onError: (error: Error) => toast.error("一键清理失败", error.message),
  });

  const muteChannel = useMutation({
    mutationFn: (payload: { provider: Provider; channel_ids: string[]; reason?: string }) =>
      api<{ result: { muted: number }; sources: SourcesResponse }>(
        "/api/v1/search-sources/channels/mute",
        {
          method: "POST",
          body: JSON.stringify(payload),
        },
      ),
    onSuccess: (res) => {
      setSelectedIds([]);
      toast.success(
        `已屏蔽并移出主列表（${res.result.muted} 个）`,
        "盘搜后续同步不再复活，可在页面底部收纳区随时恢复。",
      );
      invalidate();
    },
    onError: (error: Error) => toast.error("屏蔽频道失败", error.message),
  });

  const unmuteChannel = useMutation({
    mutationFn: (payload: { provider: Provider; channel_ids: string[]; enable?: boolean }) =>
      api<{ result: { restored: number }; sources: SourcesResponse }>(
        "/api/v1/search-sources/channels/unmute",
        {
          method: "POST",
          body: JSON.stringify(payload),
        },
      ),
    onSuccess: (res) => {
      toast.success(`已恢复 ${res.result.restored} 个频道到主列表`);
      invalidate();
    },
    onError: (error: Error) => toast.error("恢复频道失败", error.message),
  });

  const handleExport = async (provider: Provider) => {
    setExporting(true);
    try {
      const token = getToken();
      const res = await fetch(`/api/v1/search-sources/export?provider=${provider}`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (res.status === 401) {
        setToken(null);
        navigate("/login", true);
        throw new Error("登录状态已失效，请重新登录");
      }
      if (!res.ok) throw new Error(`导出失败（HTTP ${res.status}）`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `streamweave-${provider}-channels.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast.success("已导出频道配置 JSON");
    } catch (err) {
      toast.error("导出失败", (err as Error).message);
    } finally {
      setExporting(false);
    }
  };

  const filtered = useMemo(() => {
    const keyword = search.trim().toLowerCase();
    const list = (query.data?.channels || []).filter((channel) => {
      if (healthFilter !== "all" && channel.health_status !== healthFilter) return false;
      return (
        !keyword ||
        channel.name.toLowerCase().includes(keyword) ||
        channel.channel_id.toLowerCase().includes(keyword)
      );
    });
    const sorted = [...list].sort((a, b) => {
      const tierDiff = channelSortTier(a) - channelSortTier(b);
      if (tierDiff !== 0) return tierDiff;
      let va = 0;
      let vb = 0;
      if (sortBy === "average_latency_ms") {
        va = a.average_latency_ms ?? Number.MAX_SAFE_INTEGER;
        vb = b.average_latency_ms ?? Number.MAX_SAFE_INTEGER;
      } else {
        va = a[sortBy];
        vb = b[sortBy];
      }
      if (va !== vb) return sortAsc ? va - vb : vb - va;
      return a.name.localeCompare(b.name, "zh-Hans-CN");
    });
    return sorted;
  }, [healthFilter, query.data?.channels, search, sortBy, sortAsc]);

  const filteredMuted = useMemo(() => {
    const keyword = mutedSearch.trim().toLowerCase();
    return (query.data?.muted_channels || []).filter((item) => {
      if (!keyword) return true;
      return (
        item.name.toLowerCase().includes(keyword) ||
        item.channel_id.toLowerCase().includes(keyword) ||
        item.reason.toLowerCase().includes(keyword)
      );
    });
  }, [mutedSearch, query.data?.muted_channels]);

  if (query.isLoading) return <LoadingState label="正在读取搜索来源…" />;
  if (query.error || !query.data) {
    return <Alert tone="danger">{(query.error as Error)?.message || "搜索来源加载失败"}</Alert>;
  }

  const data = query.data;
  const selected = viewProvider || data.view_provider;
  const cleanupSummary: CleanupSummary = data.cleanup_summary || {
    total: 0,
    unhealthy: 0,
    non_quark: 0,
    stale: 0,
    non_media: 0,
  };
  const selectedCleanupCount = cleanupCategories.reduce(
    (sum, key) => sum + (cleanupSummary[key] || 0),
    0,
  );
  const allFilteredSelected =
    filtered.length > 0 && filtered.every((c) => selectedIds.includes(c.id));
  const selectedChannelIds = (data.channels || [])
    .filter((c) => selectedIds.includes(c.id))
    .map((c) => c.channel_id);

  const toggleSort = (field: SortField) => {
    if (sortBy === field) {
      setSortAsc((prev) => !prev);
    } else {
      setSortBy(field);
      setSortAsc(field === "average_latency_ms");
    }
  };

  const submitAddCustom = (event: FormEvent) => {
    event.preventDefault();
    if (!newChannelId.trim()) return;
    addCustom.mutate();
  };

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="搜索来源"
          desc="选择频道目录、在线管理自定义频道，并支持按健康度排序和批量启停"
        />
      )}

      <section className="mb-4 grid gap-3 md:grid-cols-3" aria-label="搜索来源类型">
        {(["hybrid", "pansou", "custom"] as Provider[]).map((provider) => {
          const copy = providerCopy[provider];
          const active = data.provider === provider;
          const viewing = selected === provider;
          return (
            <button
              key={provider}
              type="button"
              className={`sw-choice flex min-h-[6.5rem] items-start gap-3.5 ${viewing ? "is-active" : ""}`}
              onClick={() => setViewProvider(provider)}
              aria-pressed={viewing}
            >
              <span
                className={`grid size-10 shrink-0 place-items-center rounded-field font-mono text-xs font-semibold transition-colors ${
                  viewing ? "bg-accent text-white" : "bg-brand text-brand-ink"
                }`}
                aria-hidden="true"
              >
                {copy.glyph}
              </span>
              <span className="min-w-0 flex-1 text-left">
                <span className="flex flex-wrap items-center gap-2">
                  <strong className="text-sm font-semibold text-ink">{copy.title}</strong>
                  <Badge tone={active ? "success" : "outline"} dot={active}>
                    {active ? "正在使用" : copy.tag}
                  </Badge>
                </span>
                <span className="mt-1.5 block text-xs leading-5 text-ink-faint">{copy.desc}</span>
              </span>
              {viewing && (
                <span
                  className="grid size-5 shrink-0 place-items-center rounded-full bg-accent text-white"
                  aria-hidden="true"
                >
                  <CheckIcon className="size-3" />
                </span>
              )}
            </button>
          );
        })}
      </section>

      <div className="sw-card mb-4 flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
        <div className="flex min-w-0 items-center gap-3">
          <IconChip tone={selected === "custom" ? "default" : "accent"}>
            {selected === "custom" ? (
              <UploadIcon className="size-[1.05rem]" />
            ) : (
              <RadarIcon className="size-[1.05rem]" />
            )}
          </IconChip>
          <div className="min-w-0">
            <div className="text-sm font-semibold text-ink">{providerCopy[selected].title}</div>
            <div className="mt-0.5 truncate text-xs text-ink-faint">
              {selected === "custom"
                ? "支持单条增删、一键导入精选源、或批量导入导出 JSON"
                : `最近同步盘搜：${formatShortTime(data.last_synced_at, { fallback: "尚未执行" })}`}
            </div>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          {data.provider !== selected && (
            <Button
              disabled={activate.isPending}
              loading={activate.isPending}
              onClick={() => activate.mutate(selected)}
            >
              使用此来源
            </Button>
          )}
          <Button variant="secondary" onClick={() => setCuratedOpen(true)}>
            导入精选夸克源（{data.curated_installed ?? 0}/{data.curated_total ?? 0}）
          </Button>
          {data.summary.total > 0 && (
            <Button
              variant="secondary"
              loading={exporting}
              disabled={exporting}
              onClick={() => void handleExport(selected)}
            >
              <ArrowDownIcon className="size-3.5" />
              导出 JSON
            </Button>
          )}
          {(selected === "pansou" || selected === "hybrid") && (
            <Button
              variant="secondary"
              disabled={sync.isPending}
              loading={sync.isPending}
              onClick={() => sync.mutate()}
            >
              {!sync.isPending && <RefreshIcon className="size-3.5" />}
              {sync.isPending ? "同步中…" : "立即同步盘搜"}
            </Button>
          )}
          {(selected === "custom" || selected === "hybrid") && (
            <Button variant="secondary" onClick={() => setAddOpen(true)}>
              新增频道
            </Button>
          )}
          {(data.muted_count ?? 0) > 0 && (
        <details className="sw-card group mt-4 overflow-hidden">
          <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3 text-xs font-medium text-ink-soft hover:bg-fill/40 [&::-webkit-details-marker]:hidden">
            <span className="flex items-center gap-2">
              <ChevronDownIcon className="size-3.5 text-ink-faint transition-transform group-open:rotate-180" />
              <span className="text-sm font-semibold text-ink">
                已屏蔽 / 已清理频道（{data.muted_count}）
              </span>
              <span className="hidden text-2xs text-ink-faint sm:inline">
                已停用并移出主列表，盘搜每日同步自动跳过，随时可恢复
              </span>
            </span>
            <Badge tone="outline">{data.muted_count} 个</Badge>
          </summary>
          <div className="border-t border-line px-4 py-3">
            <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <div className="relative">
                <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
                <input
                  value={mutedSearch}
                  onChange={(event) => setMutedSearch(event.target.value)}
                  placeholder="在已屏蔽频道中搜索…"
                  aria-label="在已屏蔽频道中搜索"
                  className={`${fieldClass} pl-9 sm:w-64`}
                />
              </div>
              <Button
                size="sm"
                variant="secondary"
                disabled={unmuteChannel.isPending || !(data.muted_channels?.length)}
                onClick={() =>
                  unmuteChannel.mutate({
                    provider: selected,
                    channel_ids: (data.muted_channels || []).map((item) => item.channel_id),
                    enable: true,
                  })
                }
              >
                全部恢复
              </Button>
            </div>
            <div className="max-h-80 space-y-1.5 overflow-y-auto">
              {filteredMuted.map((item) => (
                <div
                  key={item.channel_id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-field border border-line/70 bg-fill/30 px-3 py-2 text-xs"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-ink">{item.name}</span>
                      <Badge tone={item.category === "unhealthy" ? "danger" : "warning"}>
                        {item.reason}
                      </Badge>
                    </div>
                    <div className="mt-0.5 flex flex-wrap items-center gap-2 text-2xs text-ink-faint">
                      <span>@{item.channel_id}</span>
                      {item.indexed_links > 0 && (
                        <span className="sw-num">历史已索引 {item.indexed_links}</span>
                      )}
                      {item.muted_at && (
                        <span>屏蔽于 {formatShortTime(item.muted_at, { fallback: "" })}</span>
                      )}
                    </div>
                  </div>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={unmuteChannel.isPending}
                    onClick={() =>
                      unmuteChannel.mutate({
                        provider: selected,
                        channel_ids: [item.channel_id],
                        enable: true,
                      })
                    }
                  >
                    恢复
                  </Button>
                </div>
              ))}
              {!filteredMuted.length && (
                <div className="py-4 text-center text-xs text-ink-faint">没有匹配的已屏蔽频道</div>
              )}
            </div>
          </div>
        </details>
      )}

      {selected === "custom" && (
            <>
              <input
                ref={fileRef}
                className="sr-only"
                type="file"
                accept="application/json,.json"
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) importJson.mutate(file);
                }}
              />
              <Button
                disabled={importJson.isPending}
                loading={importJson.isPending}
                onClick={() => fileRef.current?.click()}
              >
                {!importJson.isPending && <UploadIcon className="size-3.5" />}
                {importJson.isPending ? "导入中…" : "导入 JSON"}
              </Button>
            </>
          )}
        </div>
      </div>

      {data.last_sync_error && selected !== "custom" && (
        <div className="mb-4">
          <Alert tone="warning">上次盘搜同步失败：{data.last_sync_error}</Alert>
        </div>
      )}

      <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-5">
        <Stat label="频道总数" value={data.summary.total} />
        <Stat label="已启用" value={data.summary.enabled} tone="success" />
        <Stat label="健康" value={data.summary.healthy} tone="success" />
        <Stat label="待观察" value={data.summary.degraded + data.summary.unknown} tone="warning" />
        <Stat label="异常" value={data.summary.unhealthy} tone="danger" />
      </div>

      {selectedIds.length > 0 && (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-card border border-accent-line bg-accent-soft/50 px-4 py-2.5 text-xs">
          <span className="font-medium text-accent-ink">
            已勾选 <span className="sw-num">{selectedIds.length}</span> 个频道
          </span>
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="secondary"
              disabled={batchToggle.isPending}
              onClick={() =>
                batchToggle.mutate({ provider: selected, enabled: true, ids: selectedIds })
              }
            >
              批量启用
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={batchToggle.isPending}
              onClick={() =>
                batchToggle.mutate({ provider: selected, enabled: false, ids: selectedIds })
              }
            >
              批量停用
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={muteChannel.isPending || selectedChannelIds.length === 0}
              onClick={() =>
                muteChannel.mutate({
                  provider: selected,
                  channel_ids: selectedChannelIds,
                  reason: "手动屏蔽",
                })
              }
            >
              <EyeIcon off className="size-3.5" />
              批量屏蔽
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setSelectedIds([])}>
              取消选择
            </Button>
          </div>
        </div>
      )}

      <section className="sw-card overflow-hidden">
        <div className="flex flex-col gap-3 border-b border-line px-4 py-3.5 lg:flex-row lg:items-center lg:justify-between">
          <div className="min-w-0">
            <h2 className="text-sm font-semibold text-ink">频道健康度</h2>
            <p className="mt-0.5 text-xs text-ink-faint">
              默认按「已开启 → 已关闭 → 失效异常」分段排列，段内可点击表头排序
            </p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            {cleanupSummary.total > 0 && (
              <Button
                size="sm"
                variant="secondary"
                disabled={cleanupMute.isPending}
                onClick={() => setCleanupOpen(true)}
              >
                <BroomIcon className="size-3.5" />
                一键清理（{cleanupSummary.total}）
              </Button>
            )}
            <div className="relative">
              <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
              <input
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="搜索频道名称或 ID"
                aria-label="搜索频道名称或 ID"
                className={`${fieldClass} pl-9 sm:w-56`}
              />
            </div>
            <select
              value={healthFilter}
              onChange={(event) => setHealthFilter(event.target.value as typeof healthFilter)}
              aria-label="按健康状态筛选"
              className={`${fieldClass} sm:w-32`}
            >
              <option value="all">全部状态</option>
              <option value="healthy">健康</option>
              <option value="degraded">待观察</option>
              <option value="unhealthy">异常</option>
              <option value="unknown">未检测</option>
            </select>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="sw-table min-w-[64rem]">
            <thead>
              <tr>
                <th className="w-10 pl-4">
                  <input
                    type="checkbox"
                    className="accent-accent"
                    aria-label="全选当前列表频道"
                    checked={allFilteredSelected}
                    onChange={() =>
                      setSelectedIds(allFilteredSelected ? [] : filtered.map((c) => c.id))
                    }
                  />
                </th>
                <th>频道</th>
                <th>
                  <SortButton
                    label="健康度"
                    active={sortBy === "health_score"}
                    asc={sortAsc}
                    onClick={() => toggleSort("health_score")}
                  />
                </th>
                <th>
                  <SortButton
                    label="抓取成功"
                    active={sortBy === "fetch_count"}
                    asc={sortAsc}
                    onClick={() => toggleSort("fetch_count")}
                  />
                </th>
                <th>
                  <SortButton
                    label="夸克链接"
                    active={sortBy === "indexed_links"}
                    asc={sortAsc}
                    onClick={() => toggleSort("indexed_links")}
                  />
                </th>
                <th>
                  <SortButton
                    label="响应"
                    active={sortBy === "average_latency_ms"}
                    asc={sortAsc}
                    onClick={() => toggleSort("average_latency_ms")}
                  />
                </th>
                <th>最近检测</th>
                <th className="pr-4 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((channel) => (
                <tr key={channel.id} className="hover:bg-fill/60">
                  <td className="pl-4">
                    <input
                      type="checkbox"
                      className="accent-accent"
                      aria-label={`选择频道 ${channel.name}`}
                      checked={selectedIds.includes(channel.id)}
                      onChange={() =>
                        setSelectedIds((prev) =>
                          prev.includes(channel.id)
                            ? prev.filter((id) => id !== channel.id)
                            : [...prev, channel.id],
                        )
                      }
                    />
                  </td>
                  <td>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-sm font-medium text-ink">{channel.name}</span>
                      {selected === "hybrid" && channel.provider && (
                        <Badge tone={channel.provider === "custom" ? "info" : "outline"}>
                          {channel.provider === "custom"
                            ? channel.is_curated
                              ? "精选叠加"
                              : "自定义"
                            : "盘搜"}
                        </Badge>
                      )}
                      {(channel.cleanup_reason || channel.noise_reason) && (
                        <Badge tone={channel.cleanup_category === "unhealthy" ? "danger" : "warning"}>
                          {channel.cleanup_reason || channel.noise_reason}
                        </Badge>
                      )}
                    </div>
                    <a
                      className="mt-0.5 inline-flex items-center gap-1 text-xs text-ink-faint transition-colors hover:text-accent-ink"
                      href={`https://t.me/s/${channel.channel_id}`}
                      target="_blank"
                      rel="noreferrer"
                    >
                      @{channel.channel_id}
                      <ExternalLinkIcon className="size-3" />
                    </a>
                    {channel.last_error && (
                      <div
                        className="mt-1 max-w-md truncate text-2xs text-critical-ink"
                        title={channel.last_error}
                      >
                        {channel.last_error}
                      </div>
                    )}
                  </td>
                  <td>
                    <Health score={channel.health_score} status={channel.health_status} />
                  </td>
                  <td className="sw-num">
                    {channel.fetch_count ? `${channel.success_count}/${channel.fetch_count}` : "—"}
                  </td>
                  <td>
                    <div className="sw-num text-ink">{channel.indexed_links} 已索引</div>
                    <div className="sw-num text-2xs text-ink-faint">
                      累计发现 {channel.quark_links_found}
                    </div>
                  </td>
                  <td className="sw-num">
                    {channel.average_latency_ms === null ? "—" : `${channel.average_latency_ms} ms`}
                  </td>
                  <td className="sw-num text-xs text-ink-faint">
                    {formatShortTime(channel.last_checked_at, { fallback: "尚未执行" })}
                  </td>
                  <td className="pr-4 text-right">
                    <div className="inline-flex items-center gap-2">
                      <button
                        type="button"
                        aria-label={`屏蔽频道 ${channel.name}`}
                        title="屏蔽并移出主列表（盘搜后续同步不再复活）"
                        disabled={muteChannel.isPending}
                        onClick={() =>
                          muteChannel.mutate({
                            provider: selected,
                            channel_ids: [channel.channel_id],
                            reason: channel.cleanup_reason || "手动屏蔽",
                          })
                        }
                        className="sw-focus grid size-7 place-items-center rounded-field text-ink-faint hover:bg-fill-strong hover:text-ink disabled:opacity-40"
                      >
                        <EyeIcon off className="size-3.5" />
                      </button>
                      {(selected === "custom" || (selected === "hybrid" && channel.provider === "custom")) && (
                        <button
                          type="button"
                          aria-label={`删除频道 ${channel.name}`}
                          title="删除该自定义频道"
                          onClick={() => setDeleteTarget(channel)}
                          className="sw-focus grid size-7 place-items-center rounded-field text-ink-faint hover:bg-critical-soft hover:text-critical-ink"
                        >
                          <TrashIcon className="size-3.5" />
                        </button>
                      )}
                      <Switch
                        checked={channel.enabled}
                        disabled={toggle.isPending && toggle.variables?.id === channel.id}
                        label={`${channel.enabled ? "停用" : "启用"} ${channel.name}`}
                        onChange={() => toggle.mutate({ id: channel.id, enabled: !channel.enabled })}
                      />
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!filtered.length && (
            <EmptyState
              icon={<RadarIcon className="size-5" />}
              title={
                data.summary.total
                  ? "没有符合筛选条件的频道"
                  : selected === "pansou"
                    ? "尚未同步盘搜频道"
                    : "请新增或导入频道 JSON 文件"
              }
              desc={
                data.summary.total
                  ? "调整关键词或健康状态筛选后再试。"
                  : selected === "pansou"
                    ? "点击「立即同步盘搜」拉取社区维护的频道目录。"
                    : "可点击「新增频道」逐个添加，或导入 JSON 批量覆盖。"
              }
            />
          )}
        </div>
      </section>

      {(data.muted_count ?? 0) > 0 && (
        <details className="sw-card group mt-4 overflow-hidden">
          <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3 text-xs font-medium text-ink-soft hover:bg-fill/40 [&::-webkit-details-marker]:hidden">
            <span className="flex items-center gap-2">
              <ChevronDownIcon className="size-3.5 text-ink-faint transition-transform group-open:rotate-180" />
              <span className="text-sm font-semibold text-ink">
                已屏蔽 / 已清理频道（{data.muted_count}）
              </span>
              <span className="hidden text-2xs text-ink-faint sm:inline">
                已停用并移出主列表，盘搜每日同步自动跳过，随时可恢复
              </span>
            </span>
            <Badge tone="outline">{data.muted_count} 个</Badge>
          </summary>
          <div className="border-t border-line px-4 py-3">
            <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <div className="relative">
                <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
                <input
                  value={mutedSearch}
                  onChange={(event) => setMutedSearch(event.target.value)}
                  placeholder="在已屏蔽频道中搜索…"
                  aria-label="在已屏蔽频道中搜索"
                  className={`${fieldClass} pl-9 sm:w-64`}
                />
              </div>
              <Button
                size="sm"
                variant="secondary"
                disabled={unmuteChannel.isPending || !(data.muted_channels?.length)}
                onClick={() =>
                  unmuteChannel.mutate({
                    provider: selected,
                    channel_ids: (data.muted_channels || []).map((item) => item.channel_id),
                    enable: true,
                  })
                }
              >
                全部恢复
              </Button>
            </div>
            <div className="max-h-80 space-y-1.5 overflow-y-auto">
              {filteredMuted.map((item) => (
                <div
                  key={item.channel_id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-field border border-line/70 bg-fill/30 px-3 py-2 text-xs"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-ink">{item.name}</span>
                      <Badge tone={item.category === "unhealthy" ? "danger" : "warning"}>
                        {item.reason}
                      </Badge>
                    </div>
                    <div className="mt-0.5 flex flex-wrap items-center gap-2 text-2xs text-ink-faint">
                      <span>@{item.channel_id}</span>
                      {item.indexed_links > 0 && (
                        <span className="sw-num">历史已索引 {item.indexed_links}</span>
                      )}
                      {item.muted_at && (
                        <span>屏蔽于 {formatShortTime(item.muted_at, { fallback: "" })}</span>
                      )}
                    </div>
                  </div>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={unmuteChannel.isPending}
                    onClick={() =>
                      unmuteChannel.mutate({
                        provider: selected,
                        channel_ids: [item.channel_id],
                        enable: true,
                      })
                    }
                  >
                    恢复
                  </Button>
                </div>
              ))}
              {!filteredMuted.length && (
                <div className="py-4 text-center text-xs text-ink-faint">没有匹配的已屏蔽频道</div>
              )}
            </div>
          </div>
        </details>
      )}

      {selected === "custom" && (
        <details className="sw-card group mt-4 px-4 py-3">
          <summary className="flex cursor-pointer list-none items-center gap-2 text-xs font-medium text-ink-soft [&::-webkit-details-marker]:hidden">
            <ChevronDownIcon className="size-3.5 text-ink-faint transition-transform group-open:rotate-180" />
            查看 JSON 格式示例
          </summary>
          <pre className="mt-3 overflow-x-auto rounded-field bg-brand p-3.5 font-mono text-2xs leading-5 text-brand-ink">{`{
  "channels": [
    { "name": "电影频道", "channel_id": "example_movies" },
    { "name": "剧集频道", "channel_id": "example_tv", "enabled": false }
  ]
}`}</pre>
        </details>
      )}

      {addOpen && (
        <Modal
          size="sm"
          title="新增自定义频道"
          desc="输入 Telegram 公开频道 ID、@用户名 或完整 t.me 链接。"
          onClose={() => {
            if (!addCustom.isPending) setAddOpen(false);
          }}
        >
          <form onSubmit={submitAddCustom} className="space-y-4">
            <Field label="频道 ID 或链接" htmlFor="custom-ch-id" hint="例如 example_movies 或 https://t.me/example_movies">
              <input
                id="custom-ch-id"
                className={fieldClass}
                value={newChannelId}
                onChange={(e) => setNewChannelId(e.target.value)}
                placeholder="example_movies"
                required
                autoFocus
              />
            </Field>
            <Field label="显示名称（可选）" htmlFor="custom-ch-name">
              <input
                id="custom-ch-name"
                className={fieldClass}
                value={newChannelName}
                onChange={(e) => setNewChannelName(e.target.value)}
                placeholder="例如：4K 电影分享频道"
              />
            </Field>
            {addCustom.error && <Alert tone="danger">{addCustom.error.message}</Alert>}
            <div className="flex justify-end gap-2 border-t border-line pt-4">
              <Button variant="secondary" onClick={() => setAddOpen(false)}>
                取消
              </Button>
              <Button type="submit" loading={addCustom.isPending} disabled={addCustom.isPending}>
                添加频道
              </Button>
            </div>
          </form>
        </Modal>
      )}

      {curatedOpen && (
        <Modal
          title="导入实测精选夸克影视频道"
          desc="增量写入自定义频道池，不会覆盖你已手动添加的频道；在叠加模式下自动与盘搜去重合并。"
          onClose={() => {
            if (!importCurated.isPending) setCuratedOpen(false);
          }}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setCuratedOpen(false)}>
                取消
              </Button>
              <Button
                loading={importCurated.isPending}
                disabled={importCurated.isPending}
                onClick={() => importCurated.mutate()}
              >
                一键导入并应用
              </Button>
            </div>
          }
        >
          <div className="space-y-4">
            <div className="max-h-72 space-y-2 overflow-y-auto rounded-field border border-line bg-fill/40 p-3">
              {(data.curated_channels || []).map((item) => (
                <div
                  key={item.channel_id}
                  className="flex items-start justify-between gap-3 rounded-field border border-line/70 bg-surface px-3 py-2 text-xs"
                >
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-ink">{item.name}</span>
                      <Badge tone={item.category.startsWith("新增") ? "info" : "outline"}>
                        {item.category}
                      </Badge>
                    </div>
                    <div className="mt-0.5 text-2xs text-ink-faint">
                      @{item.channel_id} · {item.note}
                    </div>
                  </div>
                  <Badge tone={item.installed ? "success" : "default"}>
                    {item.installed ? "已载入" : "待新增"}
                  </Badge>
                </div>
              ))}
            </div>
            <div className="space-y-2 rounded-field border border-line bg-fill/40 p-3 text-xs text-ink">
              <label className="flex items-center gap-2.5">
                <input
                  type="checkbox"
                  checked={curatedActivateHybrid}
                  onChange={(e) => setCuratedActivateHybrid(e.target.checked)}
                  className="size-4 accent-accent"
                />
                同时切换为「盘搜 + 精选/自定义叠加」模式（推荐）
              </label>
              <label className="flex items-center gap-2.5">
                <input
                  type="checkbox"
                  checked={curatedCleanupNoise}
                  onChange={(e) => setCuratedCleanupNoise(e.target.checked)}
                  className="size-4 accent-accent"
                />
                自动停用盘搜里的短剧、电子书、非夸克与长期停更噪声频道
              </label>
            </div>
            {importCurated.error && <Alert tone="danger">{importCurated.error.message}</Alert>}
          </div>
        </Modal>
      )}

      {cleanupOpen && (
        <Modal
          title="一键清理失效与非夸克频道"
          desc="勾选要清理的类别。命中的频道会立即停用并移出主列表至底部收纳区，盘搜后续每日同步不会复活。"
          onClose={() => {
            if (!cleanupMute.isPending) setCleanupOpen(false);
          }}
          footer={
            <div className="flex items-center justify-between gap-3">
              <span className="text-xs text-ink-faint">
                预计移出主列表 <strong className="sw-num text-ink">{selectedCleanupCount}</strong> 个频道
              </span>
              <div className="flex items-center gap-2">
                <Button variant="secondary" onClick={() => setCleanupOpen(false)}>
                  取消
                </Button>
                <Button
                  loading={cleanupMute.isPending}
                  disabled={cleanupMute.isPending || selectedCleanupCount === 0}
                  onClick={() =>
                    cleanupMute.mutate({
                      provider: selected,
                      categories: cleanupCategories,
                    })
                  }
                >
                  <BroomIcon className="size-3.5" />
                  确认一键清理（{selectedCleanupCount}）
                </Button>
              </div>
            </div>
          }
        >
          <div className="space-y-2.5">
            {CLEANUP_CATEGORY_META.map((item) => {
              const count = cleanupSummary[item.key] || 0;
              const checked = cleanupCategories.includes(item.key);
              return (
                <label
                  key={item.key}
                  className={`flex cursor-pointer items-start gap-3 rounded-field border px-3.5 py-3 transition ${
                    checked
                      ? "border-accent-line bg-accent-soft/30"
                      : "border-line bg-surface hover:bg-fill/40"
                  } ${count === 0 ? "opacity-60" : ""}`}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={(event) => {
                      const next = event.target.checked
                        ? [...cleanupCategories, item.key]
                        : cleanupCategories.filter((cat) => cat !== item.key);
                      setCleanupCategories(next);
                    }}
                    className="mt-0.5 size-4 accent-accent"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-sm font-medium text-ink">{item.label}</span>
                      <Badge tone={count > 0 ? (item.key === "unhealthy" ? "danger" : "warning") : "outline"}>
                        {count} 个
                      </Badge>
                    </div>
                    <p className="mt-1 text-xs leading-5 text-ink-faint">{item.desc}</p>
                  </div>
                </label>
              );
            })}
            <p className="pt-1 text-2xs leading-5 text-ink-faint">
              提示：清理仅隐藏并停用频道，不会删除已入库影片或已索引链接；需要时可随时在底部「已屏蔽频道」收纳区一键恢复。
            </p>
            {cleanupMute.error && <Alert tone="danger">{cleanupMute.error.message}</Alert>}
          </div>
        </Modal>
      )}

      {deleteTarget && (
        <ConfirmModal
          title="确认删除该自定义频道？"
          desc={`${deleteTarget.name} (@${deleteTarget.channel_id})`}
          confirmLabel="确认删除"
          tone="danger"
          pending={deleteCustom.isPending}
          error={(deleteCustom.error as Error | null)?.message}
          onClose={() => setDeleteTarget(null)}
          onConfirm={() => deleteCustom.mutate(deleteTarget.id)}
        >
          删除后将不再抓取该频道的新消息，已入库的媒体条目不受影响。
        </ConfirmModal>
      )}
    </div>
  );
}

function SortButton({
  label,
  active,
  asc,
  onClick,
}: {
  label: string;
  active: boolean;
  asc: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`sw-focus inline-flex items-center gap-1 rounded uppercase tracking-eyebrow transition ${
        active ? "text-ink" : "text-ink-faint hover:text-ink-soft"
      }`}
    >
      {label}
      <span aria-hidden="true" className="text-3xs">
        {active ? (asc ? "↑" : "↓") : "↕"}
      </span>
    </button>
  );
}

function Health({ score, status }: { score: number; status: HealthStatus }) {
  const tone =
    status === "healthy"
      ? "success"
      : status === "unhealthy"
        ? "danger"
        : status === "degraded"
          ? "warning"
          : "default";
  const label =
    status === "healthy"
      ? "健康"
      : status === "unhealthy"
        ? "异常"
        : status === "degraded"
          ? "待观察"
          : "未检测";
  const ring = {
    success: "border-positive-line bg-positive-soft text-positive-ink",
    danger: "border-critical-line bg-critical-soft text-critical-ink",
    warning: "border-caution-line bg-caution-soft text-caution-ink",
    default: "border-line bg-fill text-ink-faint",
  }[tone];
  return (
    <div className="flex items-center gap-2">
      <span
        className={`sw-num inline-grid h-8 min-w-8 place-items-center rounded-field border px-1 text-xs font-semibold ${ring}`}
      >
        {score}
      </span>
      <Badge tone={tone} dot>
        {label}
      </Badge>
    </div>
  );
}
