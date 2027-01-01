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
  CheckIcon,
  ChevronDownIcon,
  ExternalLinkIcon,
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

type Provider = "pansou" | "custom";
type HealthStatus = "healthy" | "degraded" | "unhealthy" | "unknown";
type SortField = "health_score" | "indexed_links" | "average_latency_ms" | "fetch_count";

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
    desc: "支持在线增删单个频道，或批量导入 / 导出你的 Telegram 频道配置。",
    tag: "完全自主管理",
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
      let va = 0;
      let vb = 0;
      if (sortBy === "average_latency_ms") {
        va = a.average_latency_ms ?? Number.MAX_SAFE_INTEGER;
        vb = b.average_latency_ms ?? Number.MAX_SAFE_INTEGER;
      } else {
        va = a[sortBy];
        vb = b[sortBy];
      }
      return sortAsc ? va - vb : vb - va;
    });
    return sorted;
  }, [healthFilter, query.data?.channels, search, sortBy, sortAsc]);

  if (query.isLoading) return <LoadingState label="正在读取搜索来源…" />;
  if (query.error || !query.data) {
    return <Alert tone="danger">{(query.error as Error)?.message || "搜索来源加载失败"}</Alert>;
  }

  const data = query.data;
  const selected = viewProvider || data.view_provider;
  const allFilteredSelected =
    filtered.length > 0 && filtered.every((c) => selectedIds.includes(c.id));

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
          <IconChip tone={selected === "pansou" ? "accent" : "default"}>
            {selected === "pansou" ? (
              <RadarIcon className="size-[1.05rem]" />
            ) : (
              <UploadIcon className="size-[1.05rem]" />
            )}
          </IconChip>
          <div className="min-w-0">
            <div className="text-sm font-semibold text-ink">{providerCopy[selected].title}</div>
            <div className="mt-0.5 truncate text-xs text-ink-faint">
              {selected === "pansou"
                ? `最近同步：${formatShortTime(data.last_synced_at, { fallback: "尚未执行" })}`
                : "支持单条增删、批量导入或导出当前列表为 JSON"}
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
          {selected === "pansou" ? (
            <Button
              variant="secondary"
              disabled={sync.isPending}
              loading={sync.isPending}
              onClick={() => sync.mutate()}
            >
              {!sync.isPending && <RefreshIcon className="size-3.5" />}
              {sync.isPending ? "同步中…" : "立即同步盘搜"}
            </Button>
          ) : (
            <>
              <Button variant="secondary" onClick={() => setAddOpen(true)}>
                新增频道
              </Button>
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

      {data.last_sync_error && selected === "pansou" && (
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
              点击表头可切换排序；支持勾选批量启停或一键停用异常频道
            </p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            {data.summary.unhealthy > 0 && (
              <Button
                size="sm"
                variant="secondary"
                disabled={batchToggle.isPending}
                onClick={() =>
                  batchToggle.mutate({
                    provider: selected,
                    enabled: false,
                    health_status: "unhealthy",
                  })
                }
              >
                一键停用异常（{data.summary.unhealthy}）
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
                      {selected === "custom" && (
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
