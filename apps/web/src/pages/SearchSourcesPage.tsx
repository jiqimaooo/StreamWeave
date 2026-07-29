import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Badge, Button, PageHeader, Stat } from "../components/ui";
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
      if (fileRef.current) fileRef.current.value = "";
      client.invalidateQueries({ queryKey: ["search-sources"] });
    },
    onError: (error) => setNotice({ tone: "danger", text: (error as Error).message }),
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

  if (query.isLoading) return <div className="text-sm text-slate-500">正在读取搜索来源…</div>;
  if (query.error || !query.data) return <Alert tone="danger">{(query.error as Error)?.message || "搜索来源加载失败"}</Alert>;

  const data = query.data;
  const selected = viewProvider || data.view_provider;
  return (
    <div>
      <PageHeader title="搜索来源" desc="选择频道目录、导入自定义配置，并根据实际抓取表现管理频道质量" />
      {notice && <div className="mb-4"><Alert tone={notice.tone}>{notice.text}</Alert></div>}

      <section className="source-provider-grid" aria-label="搜索来源类型">
        {(["pansou", "custom"] as Provider[]).map((provider) => {
          const copy = providerCopy[provider];
          const active = data.provider === provider;
          const viewing = selected === provider;
          return (
            <button
              key={provider}
              type="button"
              className={`source-provider-card ${viewing ? "is-viewing" : ""}`}
              onClick={() => setViewProvider(provider)}
              aria-pressed={viewing}
            >
              <span className="source-provider-mark" aria-hidden="true">{provider === "pansou" ? "P" : "{ }"}</span>
              <span className="min-w-0 flex-1 text-left">
                <span className="flex flex-wrap items-center gap-2">
                  <strong className="text-sm text-slate-950">{copy.title}</strong>
                  <Badge tone={active ? "success" : "default"}>{active ? "正在使用" : copy.tag}</Badge>
                </span>
                <span className="mt-1 block text-xs leading-5 text-slate-500">{copy.desc}</span>
              </span>
              {viewing && <span className="source-provider-check" aria-hidden="true">✓</span>}
            </button>
          );
        })}
      </section>

      <div className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-white px-4 py-3 shadow-card">
        <div>
          <div className="text-sm font-medium text-slate-900">{providerCopy[selected].title}</div>
          <div className="mt-0.5 text-xs text-slate-500">
            {selected === "pansou"
              ? `最近同步：${formatTime(data.last_synced_at)}`
              : "支持字符串数组、频道对象数组或包含 channels 的对象"}
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          {data.provider !== selected && <Button disabled={activate.isPending} onClick={() => activate.mutate(selected)}>使用此来源</Button>}
          {selected === "pansou" ? (
            <Button variant="secondary" disabled={sync.isPending} onClick={() => sync.mutate()}>{sync.isPending ? "同步中…" : "立即同步盘搜"}</Button>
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
              <Button disabled={importJson.isPending} onClick={() => fileRef.current?.click()}>{importJson.isPending ? "导入中…" : "导入 JSON"}</Button>
            </>
          )}
        </div>
      </div>

      {data.last_sync_error && selected === "pansou" && <div className="mb-4"><Alert tone="warning">上次盘搜同步失败：{data.last_sync_error}</Alert></div>}

      <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-5">
        <Stat label="频道总数" value={data.summary.total} />
        <Stat label="已启用" value={data.summary.enabled} tone="success" />
        <Stat label="健康" value={data.summary.healthy} tone="success" />
        <Stat label="待观察" value={data.summary.degraded + data.summary.unknown} tone="warning" />
        <Stat label="异常" value={data.summary.unhealthy} tone="danger" />
      </div>

      <section className="overflow-hidden rounded-xl border border-border bg-white shadow-card">
        <div className="flex flex-col gap-3 border-b border-border px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-sm font-semibold text-slate-900">频道健康度</h2>
            <p className="mt-0.5 text-xs text-slate-500">按抓取成功率、夸克链接产出和响应速度综合排序</p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row">
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="搜索频道名称或 ID"
              className="min-h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-100 sm:w-56"
            />
            <select
              value={healthFilter}
              onChange={(event) => setHealthFilter(event.target.value as typeof healthFilter)}
              className="min-h-9 rounded-lg border border-slate-200 bg-white px-3 text-sm text-slate-700 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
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
          <table className="w-full min-w-[940px] text-sm">
            <thead>
              <tr className="border-b border-border bg-slate-50/70 text-left text-2xs uppercase tracking-wide text-slate-400">
                <th className="px-4 py-2.5 font-medium">频道</th>
                <th className="px-3 py-2.5 font-medium">健康度</th>
                <th className="px-3 py-2.5 font-medium">抓取成功</th>
                <th className="px-3 py-2.5 font-medium">夸克链接</th>
                <th className="px-3 py-2.5 font-medium">响应</th>
                <th className="px-3 py-2.5 font-medium">最近检测</th>
                <th className="px-4 py-2.5 text-right font-medium">启用</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((channel) => (
                <tr key={channel.id} className="border-b border-border/70 last:border-0 hover:bg-slate-50/60">
                  <td className="px-4 py-3">
                    <div className="font-medium text-slate-900">{channel.name}</div>
                    <a className="mt-0.5 inline-block text-xs text-slate-400 hover:text-blue-600" href={`https://t.me/s/${channel.channel_id}`} target="_blank" rel="noreferrer">@{channel.channel_id}</a>
                    {channel.last_error && <div className="mt-1 max-w-md truncate text-2xs text-red-500" title={channel.last_error}>{channel.last_error}</div>}
                  </td>
                  <td className="px-3 py-3"><Health score={channel.health_score} status={channel.health_status} /></td>
                  <td className="px-3 py-3 tabular-nums text-slate-600">{channel.fetch_count ? `${channel.success_count}/${channel.fetch_count}` : "—"}</td>
                  <td className="px-3 py-3"><div className="tabular-nums text-slate-700">{channel.indexed_links} 已索引</div><div className="text-2xs text-slate-400">累计发现 {channel.quark_links_found}</div></td>
                  <td className="px-3 py-3 tabular-nums text-slate-600">{channel.average_latency_ms === null ? "—" : `${channel.average_latency_ms} ms`}</td>
                  <td className="px-3 py-3 text-xs text-slate-500">{formatTime(channel.last_checked_at)}</td>
                  <td className="px-4 py-3 text-right"><Toggle checked={channel.enabled} disabled={toggle.isPending} label={`${channel.enabled ? "停用" : "启用"} ${channel.name}`} onChange={() => toggle.mutate({ id: channel.id, enabled: !channel.enabled })} /></td>
                </tr>
              ))}
            </tbody>
          </table>
          {!filtered.length && <div className="px-4 py-12 text-center text-sm text-slate-400">{data.summary.total ? "没有符合筛选条件的频道" : selected === "pansou" ? "尚未同步盘搜频道" : "请导入频道 JSON 文件"}</div>}
        </div>
      </section>

      {selected === "custom" && (
        <details className="mt-4 rounded-xl border border-border bg-white px-4 py-3 text-xs text-slate-500">
          <summary className="cursor-pointer font-medium text-slate-700">查看 JSON 格式示例</summary>
          <pre className="mt-3 overflow-x-auto rounded-lg bg-slate-950 p-3 text-2xs leading-5 text-slate-200">{`{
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
  return <div className="flex items-center gap-2"><span className={`health-score health-score-${tone}`}>{score}</span><Badge tone={tone}>{label}</Badge></div>;
}

function Toggle({ checked, disabled, label, onChange }: { checked: boolean; disabled: boolean; label: string; onChange: () => void }) {
  return <button type="button" role="switch" aria-checked={checked} aria-label={label} disabled={disabled} onClick={onChange} className={`source-toggle ${checked ? "is-on" : ""}`}><span /></button>;
}

function formatTime(value: string | null) {
  if (!value) return "尚未执行";
  return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value));
}
