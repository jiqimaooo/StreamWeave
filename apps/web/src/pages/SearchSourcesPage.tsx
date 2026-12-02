import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  EmptyState,
  fieldClass,
  IconChip,
  LoadingState,
  PageHeader,
  Stat,
  Switch,
} from "../components/ui";
import {
  ChevronDownIcon,
  CheckIcon,
  ExternalLinkIcon,
  RadarIcon,
  RefreshIcon,
  SearchIcon,
  UploadIcon,
} from "../components/icons";
import { api } from "../lib/api";

type Provider = "pansou" | "custom";
type HealthStatus = "healthy" | "degraded" | "unhealthy" | "unknown";

type Channel = {
  id: string;
  channel_id: string;
  name: string;
  enabled: boolean;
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
  channels: Channel[];
};

const providerCopy: Record<Provider, { title: string; desc: string; tag: string }> = {
  pansou: {
    title: "盘搜",
    desc: "从社区维护的 PanSou 频道目录同步，保留本地健康状态和启停选择。",
    tag: "社区动态源",
  },
  custom: {
    title: "自定义 JSON",
    desc: "导入你自己的 Telegram 频道配置；再次导入会替换原自定义列表。",
    tag: "完全自主管理",
  },
};

export default function SearchSourcesPage() {
  const client = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [viewProvider, setViewProvider] = useState<Provider | null>(null);
  const [search, setSearch] = useState("");
  const [healthFilter, setHealthFilter] = useState<"all" | HealthStatus>("all");
  const [notice, setNotice] = useState<{ tone: "info" | "danger"; text: string } | null>(null);

  const query = useQuery({
    queryKey: ["search-sources", viewProvider],
    queryFn: () => api<SourcesResponse>(`/api/v1/search-sources${viewProvider ? `?provider=${viewProvider}` : ""}`),
  });

  useEffect(() => {
    if (query.data && viewProvider === null) setViewProvider(query.data.provider);
  }, [query.data, viewProvider]);

  const activate = useMutation({
    mutationFn: (provider: Provider) => api<SourcesResponse>("/api/v1/search-sources/provider", {
      method: "PUT",
      body: JSON.stringify({ provider }),
    }),
    onSuccess: (data) => {
      setViewProvider(data.provider);
      setNotice({ tone: "info", text: `已切换为${providerCopy[data.provider].title}，下一轮抓取开始使用此来源。` });
      client.invalidateQueries({ queryKey: ["search-sources"] });
    },
    onError: (error) => setNotice({ tone: "danger", text: (error as Error).message }),
  });

  const sync = useMutation({
    mutationFn: () => api<{ result: { total: number }; sources: SourcesResponse }>("/api/v1/search-sources/pansou/sync", { method: "POST" }),
    onSuccess: (data) => {
      setViewProvider("pansou");
      setNotice({ tone: "info", text: `盘搜同步完成，共读取 ${data.result.total} 个频道。` });
      client.invalidateQueries({ queryKey: ["search-sources"] });
    },
    onError: (error) => setNotice({ tone: "danger", text: (error as Error).message }),
  });

  const importJson = useMutation({
    mutationFn: (file: File) => {
      const body = new FormData();
      body.append("file", file);
      return api<{ result: { total: number }; sources: SourcesResponse }>("/api/v1/search-sources/custom/import", { method: "POST", body });
    },
    onSuccess: (data) => {
      setViewProvider("custom");
      setNotice({ tone: "info", text: `已导入 ${data.result.total} 个自定义频道，并切换为自定义来源。` });
      client.invalidateQueries({ queryKey: ["search-sources"] });
    },
    onError: (error) => setNotice({ tone: "danger", text: (error as Error).message }),
    onSettled: () => {
      if (fileRef.current) fileRef.current.value = "";
    },
  });

  const toggle = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) => api<SourcesResponse>(`/api/v1/search-sources/channels/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["search-sources"] }),
    onError: (error) => setNotice({ tone: "danger", text: (error as Error).message }),
  });

  const filtered = useMemo(() => {
    const keyword = search.trim().toLowerCase();
    return (query.data?.channels || []).filter((channel) => {
      if (healthFilter !== "all" && channel.health_status !== healthFilter) return false;
      return !keyword || channel.name.toLowerCase().includes(keyword) || channel.channel_id.toLowerCase().includes(keyword);
    });
  }, [healthFilter, query.data?.channels, search]);

  if (query.isLoading) return <LoadingState label="正在读取搜索来源…" />;
  if (query.error || !query.data) return <Alert tone="danger">{(query.error as Error)?.message || "搜索来源加载失败"}</Alert>;

  const data = query.data;
  const selected = viewProvider || data.view_provider;
  return (
    <div>
      <PageHeader title="搜索来源" desc="选择频道目录、导入自定义配置，并根据实际抓取表现管理频道质量" />
      {notice && <div className="mb-5"><Alert tone={notice.tone}>{notice.text}</Alert></div>}

      <section className="mb-4 grid gap-3 md:grid-cols-2" aria-label="搜索来源类型">
        {(["pansou", "custom"] as Provider[]).map((provider) => {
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
                {provider === "pansou" ? "P" : "{ }"}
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
                <span className="grid size-5 shrink-0 place-items-center rounded-full bg-accent text-white" aria-hidden="true">
                  <CheckIcon className="size-3" />
                </span>
              )}
            </button>
          );
        })}
      </section>

      <div className="sw-card mb-4 flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
        <div className="flex min-w-0 items-center gap-3">
          <IconChip tone={selected === "pansou" ? "accent" : "default"}>
            {selected === "pansou" ? <RadarIcon className="size-[1.05rem]" /> : <UploadIcon className="size-[1.05rem]" />}
          </IconChip>
          <div className="min-w-0">
            <div className="text-sm font-semibold text-ink">{providerCopy[selected].title}</div>
            <div className="mt-0.5 truncate text-xs text-ink-faint">
              {selected === "pansou"
                ? `最近同步：${formatTime(data.last_synced_at)}`
                : "支持字符串数组、频道对象数组或包含 channels 的对象"}
            </div>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          {data.provider !== selected && (
            <Button disabled={activate.isPending} loading={activate.isPending} onClick={() => activate.mutate(selected)}>
              使用此来源
            </Button>
          )}
          {selected === "pansou" ? (
            <Button variant="secondary" disabled={sync.isPending} loading={sync.isPending} onClick={() => sync.mutate()}>
              {!sync.isPending && <RefreshIcon className="size-3.5" />}
              {sync.isPending ? "同步中…" : "立即同步盘搜"}
            </Button>
          ) : (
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
              <Button disabled={importJson.isPending} loading={importJson.isPending} onClick={() => fileRef.current?.click()}>
                {!importJson.isPending && <UploadIcon className="size-3.5" />}
                {importJson.isPending ? "导入中…" : "导入 JSON"}
              </Button>
            </>
          )}
        </div>
      </div>

      {data.last_sync_error && selected === "pansou" && (
        <div className="mb-4"><Alert tone="warning">上次盘搜同步失败：{data.last_sync_error}</Alert></div>
      )}

      <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-5">
        <Stat label="频道总数" value={data.summary.total} />
        <Stat label="已启用" value={data.summary.enabled} tone="success" />
        <Stat label="健康" value={data.summary.healthy} tone="success" />
        <Stat label="待观察" value={data.summary.degraded + data.summary.unknown} tone="warning" />
        <Stat label="异常" value={data.summary.unhealthy} tone="danger" />
      </div>

      <section className="sw-card overflow-hidden">
        <div className="flex flex-col gap-3 border-b border-line px-4 py-3.5 lg:flex-row lg:items-center lg:justify-between">
          <div className="min-w-0">
            <h2 className="text-sm font-semibold text-ink">频道健康度</h2>
            <p className="mt-0.5 text-xs text-ink-faint">按抓取成功率、夸克链接产出和响应速度综合排序</p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row">
            <div className="relative">
              <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-ink-faint" />
              <input
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="搜索频道名称或 ID"
                aria-label="搜索频道名称或 ID"
                className={`${fieldClass} pl-9 sm:w-60`}
              />
            </div>
            <select
              value={healthFilter}
              onChange={(event) => setHealthFilter(event.target.value as typeof healthFilter)}
              aria-label="按健康状态筛选"
              className={`${fieldClass} sm:w-36`}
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
          <table className="sw-table min-w-[62rem]">
            <thead>
              <tr>
                <th className="pl-4">频道</th>
                <th>健康度</th>
                <th>抓取成功</th>
                <th>夸克链接</th>
                <th>响应</th>
                <th>最近检测</th>
                <th className="pr-4 text-right">启用</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((channel) => (
                <tr key={channel.id} className="hover:bg-fill/60">
                  <td className="pl-4">
                    <div className="text-sm font-medium text-ink">{channel.name}</div>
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
                      <div className="mt-1 max-w-md truncate text-2xs text-critical-ink" title={channel.last_error}>
                        {channel.last_error}
                      </div>
                    )}
                  </td>
                  <td><Health score={channel.health_score} status={channel.health_status} /></td>
                  <td className="sw-num">{channel.fetch_count ? `${channel.success_count}/${channel.fetch_count}` : "—"}</td>
                  <td>
                    <div className="sw-num text-ink">{channel.indexed_links} 已索引</div>
                    <div className="sw-num text-2xs text-ink-faint">累计发现 {channel.quark_links_found}</div>
                  </td>
                  <td className="sw-num">{channel.average_latency_ms === null ? "—" : `${channel.average_latency_ms} ms`}</td>
                  <td className="sw-num text-xs text-ink-faint">{formatTime(channel.last_checked_at)}</td>
                  <td className="pr-4 text-right">
                    <Switch
                      checked={channel.enabled}
                      disabled={toggle.isPending && toggle.variables?.id === channel.id}
                      label={`${channel.enabled ? "停用" : "启用"} ${channel.name}`}
                      onChange={() => toggle.mutate({ id: channel.id, enabled: !channel.enabled })}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!filtered.length && (
            <EmptyState
              icon={<RadarIcon className="size-5" />}
              title={data.summary.total ? "没有符合筛选条件的频道" : selected === "pansou" ? "尚未同步盘搜频道" : "请导入频道 JSON 文件"}
              desc={
                data.summary.total
                  ? "调整关键词或健康状态筛选后再试。"
                  : selected === "pansou"
                    ? "点击「立即同步盘搜」拉取社区维护的频道目录。"
                    : "导入后会替换现有的自定义频道列表。"
              }
            />
          )}
        </div>
      </section>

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
    </div>
  );
}

function Health({ score, status }: { score: number; status: HealthStatus }) {
  const tone = status === "healthy" ? "success" : status === "unhealthy" ? "danger" : status === "degraded" ? "warning" : "default";
  const label = status === "healthy" ? "健康" : status === "unhealthy" ? "异常" : status === "degraded" ? "待观察" : "未检测";
  const ring = {
    success: "border-positive-line bg-positive-soft text-positive-ink",
    danger: "border-critical-line bg-critical-soft text-critical-ink",
    warning: "border-caution-line bg-caution-soft text-caution-ink",
    default: "border-line bg-fill text-ink-faint",
  }[tone];
  return (
    <div className="flex items-center gap-2">
      <span className={`sw-num inline-grid h-8 min-w-8 place-items-center rounded-field border px-1 text-xs font-semibold ${ring}`}>
        {score}
      </span>
      <Badge tone={tone} dot>{label}</Badge>
    </div>
  );
}

function formatTime(value: string | null) {
  if (!value) return "尚未执行";
  return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value));
}
