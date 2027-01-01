import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  Drawer,
  EmptyState,
  IconChip,
  LoadingState,
  MetricPill,
  PageHeader,
  Progress,
  Segmented,
  StatusDot,
  Switch,
} from "../components/ui";
import {
  CheckIcon,
  ClockIcon,
  CrosshairIcon,
  EyeIcon,
  FilmIcon,
  RefreshIcon,
  SearchIcon,
  SparkleIcon,
} from "../components/icons";
import { useToast } from "../components/Toast";
import { api } from "../lib/api";
import { formatShortTime, tmdbPosterUrl } from "../lib/format";
import { navigate } from "../lib/router";

type CollectionGroupKey = "classic_weekly" | "movie_genre" | "tv_high_score";

type DoubanCollectionItem = {
  key: string;
  name: string;
  group: CollectionGroupKey;
  group_label: string;
  media_type: "movie" | "tv";
  limit: number;
  sort_weight: number;
  description: string;
  sample_titles: string[];
  source_label: string;
  enabled: boolean;
  recommended: boolean;
  total_entries: number;
  in_library_count: number;
  missing_count: number;
  emby_collection_id: string | null;
  last_synced_at: string | null;
};

type PosterStyle = "douban_list" | "douban_stack" | "douban_minimal" | "emby_native";

type CollectionsOverview = {
  emby_enabled: boolean;
  enabled_keys: string[];
  recommended_keys: string[];
  show_rank_prefix: boolean;
  auto_supplement: boolean;
  poster_style: PosterStyle;
  poster_style_options: Array<{ value: PosterStyle; label: string; description: string }>;
  groups: Array<{ key: CollectionGroupKey; label: string; description: string }>;
  items: DoubanCollectionItem[];
  sync: {
    running: boolean;
    active_keys: string[];
    last_finished_at: string | null;
    last_error: string | null;
  };
};

type CollectionEntry = {
  rank: number;
  douban_id: string | null;
  title: string;
  year: number | null;
  rating: number | null;
  media_type: "movie" | "tv" | "anime" | "documentary";
  tmdb_id: string | null;
  in_library: boolean;
  media_item_id: string | null;
  poster_path: string | null;
  poster_url: string | null;
  in_watchlist: boolean;
};

type CollectionItemsResponse = {
  chart: {
    key: string;
    name: string;
    group: CollectionGroupKey;
    group_label: string;
    media_type: "movie" | "tv";
    limit: number;
    description: string;
    source_label: string;
  };
  total: number;
  in_library_count: number;
  items: CollectionEntry[];
};

type FilterTab = "all" | "enabled" | CollectionGroupKey;

export default function DoubanCollectionsPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const [filterTab, setFilterTab] = useState<FilterTab>("all");
  const [keyword, setKeyword] = useState("");
  const [pendingKey, setPendingKey] = useState<string | null>(null);
  const [inspecting, setInspecting] = useState<DoubanCollectionItem | null>(null);
  const [drawerFilter, setDrawerFilter] = useState<"all" | "in_library" | "missing">("all");
  const [subscribingTmdb, setSubscribingTmdb] = useState<string | null>(null);

  const overviewQuery = useQuery({
    queryKey: ["douban-collections"],
    queryFn: () => api<CollectionsOverview>("/api/v1/douban-collections"),
    refetchInterval: (query) => (query.state.data?.sync?.running ? 2500 : 20_000),
  });

  const detailQuery = useQuery({
    queryKey: ["douban-collection-items", inspecting?.key],
    enabled: Boolean(inspecting?.key),
    queryFn: () =>
      api<CollectionItemsResponse>(`/api/v1/douban-collections/${inspecting!.key}/items`),
  });

  const updateConfig = useMutation({
    mutationFn: (payload: {
      enabled_keys?: string[];
      toggle?: { key: string; enabled: boolean };
      show_rank_prefix?: boolean;
      auto_supplement?: boolean;
      poster_style?: PosterStyle;
      sync_now?: boolean;
    }) =>
      api<CollectionsOverview & { sync_triggered?: boolean }>("/api/v1/douban-collections/config", {
        method: "PATCH",
        body: JSON.stringify(payload),
      }),
    onMutate: (variables) => {
      if (variables.toggle) setPendingKey(variables.toggle.key);
    },
    onSuccess: (res, variables) => {
      client.setQueryData(["douban-collections"], res);
      if (variables.toggle) {
        const target = res.items.find((item) => item.key === variables.toggle!.key);
        const name = target?.name || variables.toggle.key;
        toast.success(
          variables.toggle.enabled ? `已开启「${name}」` : `已关闭「${name}」`,
          variables.toggle.enabled
            ? "后台正在匹配片库并创建 Emby 合集，几秒后生效。"
            : "后台正在安全移除该 Emby 合集（保留全部主库原片）。",
        );
      } else if (variables.enabled_keys) {
        toast.success(
          `已更新启用榜单（共 ${res.enabled_keys.length} 个）`,
          "后台正在同步至 Emby 合集。",
        );
      } else if (variables.poster_style) {
        const opt = res.poster_style_options?.find((o) => o.value === variables.poster_style);
        toast.success(
          `封面风格已切换为「${opt?.label || variables.poster_style}」`,
          "后台正在为全部已开合集重绘并上传封面，刷新 Emby 即可看到新效果。",
        );
      } else if (typeof variables.show_rank_prefix === "boolean") {
        toast.success(
          variables.show_rank_prefix ? "已开启 Top 排名显示" : "已关闭 Top 排名显示",
          "已更新代理排序规则，刷新播放器即可生效。",
        );
      } else if (typeof variables.auto_supplement === "boolean") {
        toast.success(
          variables.auto_supplement ? "已开启新榜单缺片自动补库" : "已关闭新榜单缺片自动补库",
          variables.auto_supplement
            ? "后续同步新榜单时，库内暂缺影片将自动加入补库队列。"
            : "新榜单仅关联主库已有影片，不会主动向补库队列塞入缺片。",
        );
      }
      setTimeout(() => {
        client.invalidateQueries({ queryKey: ["douban-collections"] });
        if (inspecting) {
          client.invalidateQueries({ queryKey: ["douban-collection-items", inspecting.key] });
        }
      }, 2500);
    },
    onError: (err: Error) => toast.error("更新配置失败", err.message),
    onSettled: () => setPendingKey(null),
  });

  const syncMutation = useMutation({
    mutationFn: (payload: {
      keys?: string[];
      refresh_source?: boolean;
      force_posters?: boolean;
    }) =>
      api<{ ok: boolean; queued: boolean; message: string }>("/api/v1/douban-collections/sync", {
        method: "POST",
        body: JSON.stringify({
          keys: payload.keys,
          refresh_source: payload.refresh_source ?? true,
          force_posters: payload.force_posters ?? false,
        }),
      }),
    onSuccess: (res) => {
      toast.success("已提交同步任务", res.message);
      client.invalidateQueries({ queryKey: ["douban-collections"] });
      setTimeout(() => {
        client.invalidateQueries({ queryKey: ["douban-collections"] });
        if (inspecting) {
          client.invalidateQueries({ queryKey: ["douban-collection-items", inspecting.key] });
        }
      }, 3000);
    },
    onError: (err: Error) => toast.error("同步触发失败", err.message),
  });

  const subscribeMissing = useMutation({
    mutationFn: (entry: CollectionEntry) => {
      const targetType = entry.media_type === "documentary" ? "movie" : entry.media_type;
      return api("/api/v1/watchlist", {
        method: "POST",
        body: JSON.stringify({
          tmdb_id: entry.tmdb_id,
          media_type: targetType,
        }),
      });
    },
    onMutate: (entry) => setSubscribingTmdb(entry.tmdb_id),
    onSuccess: (_res, entry) => {
      toast.success(`已将「${entry.title}」加入追更`, "找到可用片源并入库后会自动加入合集。");
      if (inspecting) {
        client.invalidateQueries({ queryKey: ["douban-collection-items", inspecting.key] });
      }
      client.invalidateQueries({ queryKey: ["watchlist"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
    },
    onError: (err: Error) => toast.error("加入追更失败", err.message),
    onSettled: () => setSubscribingTmdb(null),
  });

  const data = overviewQuery.data;

  const filteredGroups = useMemo(() => {
    if (!data) return [];
    const q = keyword.trim().toLowerCase();
    return data.groups
      .filter((group) => filterTab === "all" || filterTab === "enabled" || filterTab === group.key)
      .map((group) => {
        const groupItems = data.items.filter((item) => {
          if (item.group !== group.key) return false;
          if (filterTab === "enabled" && !item.enabled) return false;
          if (q) {
            const hay = [item.name, item.description, ...item.sample_titles].join(" ").toLowerCase();
            if (!hay.includes(q)) return false;
          }
          return true;
        });
        return { ...group, items: groupItems };
      })
      .filter((group) => group.items.length > 0);
  }, [data, filterTab, keyword]);

  const drawerEntries = useMemo(() => {
    const raw = detailQuery.data?.items || [];
    if (drawerFilter === "in_library") return raw.filter((item) => item.in_library);
    if (drawerFilter === "missing") return raw.filter((item) => !item.in_library);
    return raw;
  }, [detailQuery.data, drawerFilter]);

  if (overviewQuery.isLoading) {
    return <LoadingState label="正在读取豆瓣精选榜单合集配置…" />;
  }
  if (overviewQuery.error || !data) {
    return (
      <Alert tone="danger">
        {(overviewQuery.error as Error)?.message || "读取豆瓣合集榜单失败"}
      </Alert>
    );
  }

  const enabledItems = data.items.filter((item) => item.enabled);
  const totalInLibrary = enabledItems.reduce((acc, item) => acc + item.in_library_count, 0);
  const applyRecommended = () => {
    const merged = Array.from(new Set([...data.enabled_keys, ...data.recommended_keys]));
    updateConfig.mutate({ enabled_keys: merged, sync_now: true });
  };
  const allRecommendedEnabled = data.recommended_keys.every((key) =>
    data.enabled_keys.includes(key),
  );

  return (
    <div className="space-y-5">
      {!embedded && (
        <PageHeader
          title="豆瓣合集"
          desc="自由开启或关闭 Emby「合集」中的豆瓣经典与题材高分榜单，支持精准排序与仿豆瓣榜单定制封面。"
        />
      )}

      {!data.emby_enabled && (
        <Alert tone="warning" title="尚未配置 Emby 服务">
          您仍可以先挑选榜单并拉取缓存，但在「系统设置 → Emby 服务」完成配置后才会同步生成 Emby 合集。
        </Alert>
      )}

      {data.sync?.last_error && (
        <Alert tone="danger" title="最近一次榜单同步出现异常">
          {data.sync.last_error}
        </Alert>
      )}

      {/* 顶部总览与全局开关卡片 */}
      <div className="sw-card space-y-4 p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="flex min-w-0 items-start gap-3">
            <IconChip tone="accent">
              <SparkleIcon className="size-5" />
            </IconChip>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-sm font-semibold text-ink">豆瓣精选榜单 · Emby 合集开关</h2>
                {data.sync?.running ? (
                  <Badge tone="info">
                    <StatusDot tone="info" pulse className="mr-0.5" />
                    同步中…
                  </Badge>
                ) : (
                  <Badge tone="success" dot>
                    {enabledItems.length} 个榜单展示中
                  </Badge>
                )}
              </div>
              <p className="mt-1 text-xs leading-5 text-ink-soft">
                开启后自动从主库匹配影片并建为有序 Emby 合集，支持仿豆瓣官方榜单封面与原生四宫格自由切换；关闭后仅安全移除对应合集，绝不删除主库原片。
              </p>
            </div>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-2">
            {!allRecommendedEnabled && (
              <Button
                size="sm"
                variant="secondary"
                disabled={updateConfig.isPending}
                onClick={applyRecommended}
              >
                <SparkleIcon className="size-3.5" />
                一键开启推荐 6 榜
              </Button>
            )}
            <Button
              size="sm"
              loading={syncMutation.isPending || data.sync?.running}
              disabled={enabledItems.length === 0 || syncMutation.isPending}
              onClick={() => syncMutation.mutate({ refresh_source: true })}
            >
              <RefreshIcon className="size-3.5" />
              立即同步已开榜单
            </Button>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <MetricPill label="已开启榜单" value={`${enabledItems.length} / ${data.items.length}`} tone="info" />
          <MetricPill label="已开榜单入库影片" value={totalInLibrary} tone="success" />
          <MetricPill
            label="合集置顶排序"
            value="豆瓣想看 → Top250 → 口碑/题材"
            tone="default"
          />
          {data.sync?.last_finished_at && (
            <MetricPill
              label="最近同步"
              value={formatShortTime(data.sync.last_finished_at)}
              tone="default"
            />
          )}
        </div>

        {/* 全局偏好开关 */}
        <div className="grid grid-cols-1 gap-3 border-t border-line pt-4 sm:grid-cols-2">
          <div className="flex items-center justify-between gap-3 rounded-field border border-line bg-surface px-3.5 py-2.5">
            <div className="min-w-0">
              <div className="text-xs font-medium text-ink">合集内展示 Top N. 排名</div>
              <div className="mt-0.5 text-2xs text-ink-faint">
                通过代理在榜单合集内动态展示「Top 1. 片名」，不影响主库片名与「豆瓣想看」
              </div>
            </div>
            <Switch
              checked={data.show_rank_prefix}
              label="合集内展示 Top N. 排名"
              disabled={updateConfig.isPending}
              onChange={() =>
                updateConfig.mutate({
                  show_rank_prefix: !data.show_rank_prefix,
                  sync_now: true,
                })
              }
            />
          </div>

          <div className="flex items-center justify-between gap-3 rounded-field border border-line bg-surface px-3.5 py-2.5">
            <div className="min-w-0">
              <div className="text-xs font-medium text-ink">新榜单缺片自动加入补库</div>
              <div className="mt-0.5 text-2xs text-ink-faint">
                默认关闭（仅关联已有片库，秒级建合集）；Top 250 保持原有自动补库与 4K 洗版
              </div>
            </div>
            <Switch
              checked={data.auto_supplement}
              label="新榜单缺片自动加入补库"
              disabled={updateConfig.isPending}
              onChange={() =>
                updateConfig.mutate({
                  auto_supplement: !data.auto_supplement,
                  sync_now: false,
                })
              }
            />
          </div>

          <div className="flex flex-col gap-2.5 rounded-field border border-line bg-surface px-3.5 py-3 sm:col-span-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0">
                <div className="text-xs font-medium text-ink">合集封面视觉风格</div>
                <div className="mt-0.5 text-2xs text-ink-faint">
                  {data.poster_style_options?.find((o) => o.value === data.poster_style)
                    ?.description ||
                    "自动为全部豆瓣榜单合集生成 2:3 高斯模糊榜单封面（保留「豆瓣想看」原生拼图）"}
                </div>
              </div>
              <Button
                size="sm"
                variant="secondary"
                disabled={enabledItems.length === 0 || syncMutation.isPending || data.sync?.running}
                onClick={() =>
                  syncMutation.mutate({ refresh_source: false, force_posters: true })
                }
              >
                <SparkleIcon className="size-3.5" />
                重绘全部封面
              </Button>
            </div>
            <div className="overflow-x-auto pb-0.5">
              <Segmented
                value={data.poster_style || "douban_list"}
                label="合集封面视觉风格"
                size="sm"
                onChange={(nextStyle) => {
                  if (nextStyle !== data.poster_style) {
                    updateConfig.mutate({
                      poster_style: nextStyle as PosterStyle,
                      sync_now: true,
                    });
                  }
                }}
                options={(
                  data.poster_style_options || [
                    { value: "douban_list", label: "豆瓣列表卡" },
                    { value: "douban_stack", label: "影院画廊卡" },
                    { value: "douban_minimal", label: "艺术杂志卡" },
                    { value: "emby_native", label: "Emby 原生四宫格" },
                  ]
                ).map((opt) => ({ value: opt.value, label: opt.label }))}
              />
            </div>
          </div>
        </div>
      </div>

      {/* 筛选与搜索条 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="overflow-x-auto pb-0.5">
          <Segmented
            value={filterTab}
            label="榜单分类筛选"
            size="sm"
            onChange={setFilterTab}
            options={[
              { value: "all", label: `全部 (${data.items.length})` },
              { value: "enabled", label: `已开启 (${enabledItems.length})` },
              { value: "classic_weekly", label: "经典与周榜 (6)" },
              { value: "movie_genre", label: "电影题材 (14)" },
              { value: "tv_high_score", label: "剧集高分 (8)" },
            ]}
          />
        </div>
        <div className="relative w-full sm:w-60">
          <SearchIcon className="pointer-events-none absolute left-3 top-1/2 size-3.5 -translate-y-1/2 text-ink-faint" />
          <input
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            placeholder="搜索恐怖、悬疑、美剧…"
            className="sw-field w-full pl-8 pr-3 text-xs"
          />
        </div>
      </div>

      {/* 分组卡片网格 */}
      {filteredGroups.length === 0 ? (
        <EmptyState
          title="没有匹配的豆瓣榜单"
          desc={
            filterTab === "enabled"
              ? "当前暂无已开启的榜单，可切换到「全部」或点击上方「一键开启推荐 6 榜」。"
              : "换个关键词试试吧。"
          }
          icon={<FilmIcon className="size-5" />}
        />
      ) : (
        <div className="space-y-6">
          {filteredGroups.map((group) => (
            <section key={group.key} className="space-y-3">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-ink">{group.label}</h3>
                  <p className="mt-0.5 text-2xs text-ink-faint">{group.description}</p>
                </div>
                <span className="text-2xs text-ink-faint">
                  已开 {group.items.filter((i) => i.enabled).length} / {group.items.length}
                </span>
              </div>

              <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2 xl:grid-cols-3">
                {group.items.map((item) => {
                  const isBusy =
                    pendingKey === item.key ||
                    (data.sync?.running && data.sync.active_keys?.includes(item.key));
                  return (
                    <div
                      key={item.key}
                      className={`sw-card flex flex-col justify-between gap-3 p-4 transition ${
                        item.enabled
                          ? "border-accent-line/70 bg-surface"
                          : "bg-surface/70 opacity-90 hover:opacity-100"
                      }`}
                    >
                      <div className="space-y-2">
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <h4 className="truncate text-sm font-semibold text-ink">
                                {item.name}
                              </h4>
                              {item.recommended && (
                                <Badge tone="accent">推荐</Badge>
                              )}
                            </div>
                            <div className="mt-1 flex flex-wrap items-center gap-1.5">
                              <Badge tone="outline">{item.source_label}</Badge>
                              {item.enabled ? (
                                item.emby_collection_id ? (
                                  <Badge tone="success" dot>Emby 已同步</Badge>
                                ) : (
                                  <Badge tone="info" dot>待同步</Badge>
                                )
                              ) : (
                                <Badge tone="default">未展示</Badge>
                              )}
                            </div>
                          </div>

                          <Switch
                            checked={item.enabled}
                            label={`开关 ${item.name}`}
                            disabled={updateConfig.isPending && pendingKey === item.key}
                            onChange={() =>
                              updateConfig.mutate({
                                toggle: { key: item.key, enabled: !item.enabled },
                                sync_now: true,
                              })
                            }
                          />
                        </div>

                        <p className="text-xs leading-5 text-ink-soft">{item.description}</p>

                        {item.sample_titles.length > 0 && (
                          <div className="truncate text-2xs text-ink-faint">
                            代表作：{item.sample_titles.join(" · ")}
                          </div>
                        )}
                      </div>

                      <div className="space-y-2.5 border-t border-line/70 pt-3">
                        {item.total_entries > 0 ? (
                          <Progress
                            label="主库覆盖率"
                            completed={item.in_library_count}
                            total={item.total_entries}
                            tone={item.in_library_count === item.total_entries ? "positive" : "accent"}
                            active={Boolean(isBusy)}
                          />
                        ) : (
                          <div className="text-2xs text-ink-faint">
                            {item.enabled
                              ? isBusy
                                ? "正在拉取豆瓣片单并匹配片库…"
                                : "开启后点击同步即可拉取最新片单并生成 Emby 合集"
                              : "开启开关后自动匹配片库并创建 Emby 合集"}
                          </div>
                        )}

                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-3xs text-ink-faint">
                            {item.last_synced_at
                              ? `更新于 ${formatShortTime(item.last_synced_at)}`
                              : "尚未抓取缓存"}
                          </span>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() => {
                                setDrawerFilter("all");
                                setInspecting(item);
                              }}
                            >
                              <EyeIcon className="size-3.5" />
                              片单
                            </Button>
                            {item.enabled && (
                              <Button
                                size="sm"
                                variant="secondary"
                                loading={Boolean(isBusy)}
                                disabled={syncMutation.isPending}
                                onClick={() =>
                                  syncMutation.mutate({ keys: [item.key], refresh_source: true })
                                }
                              >
                                <RefreshIcon className="size-3.5" />
                                刷新
                              </Button>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}

      {/* 片单详情抽屉 */}
      {inspecting && (
        <Drawer
          title={inspecting.name}
          desc={`${inspecting.source_label} · ${inspecting.description}`}
          onClose={() => setInspecting(null)}
          headerExtra={
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Segmented
                value={drawerFilter}
                label="片单筛选"
                size="sm"
                onChange={setDrawerFilter}
                options={[
                  { value: "all", label: `全部 (${detailQuery.data?.total ?? 0})` },
                  {
                    value: "in_library",
                    label: `已在库 (${detailQuery.data?.in_library_count ?? 0})`,
                  },
                  {
                    value: "missing",
                    label: `暂缺 (${Math.max(0, (detailQuery.data?.total ?? 0) - (detailQuery.data?.in_library_count ?? 0))})`,
                  },
                ]}
              />
              <Button
                size="sm"
                variant="secondary"
                loading={syncMutation.isPending}
                onClick={() =>
                  syncMutation.mutate({ keys: [inspecting.key], refresh_source: true })
                }
              >
                <RefreshIcon className="size-3.5" />
                刷新此榜
              </Button>
            </div>
          }
        >
          {detailQuery.isLoading ? (
            <LoadingState label="正在读取榜单片单…" />
          ) : detailQuery.error ? (
            <Alert tone="danger">
              {(detailQuery.error as Error)?.message || "读取榜单片单失败"}
            </Alert>
          ) : drawerEntries.length === 0 ? (
            <EmptyState
              title={
                detailQuery.data?.total === 0
                  ? "暂无已缓存片单"
                  : "当前筛选条件下没有影片"
              }
              desc={
                detailQuery.data?.total === 0
                  ? inspecting.enabled
                    ? "点击下方按钮立即抓取豆瓣榜单并匹配您的片库。"
                    : "先开启该榜单开关或点击下方按钮抓取预览。"
                  : "可切换上方筛选条件查看完整列表。"
              }
              action={
                detailQuery.data?.total === 0 ? (
                  <Button
                    size="sm"
                    loading={syncMutation.isPending}
                    onClick={() => {
                      if (!inspecting.enabled) {
                        updateConfig.mutate({
                          toggle: { key: inspecting.key, enabled: true },
                          sync_now: true,
                        });
                      } else {
                        syncMutation.mutate({ keys: [inspecting.key], refresh_source: true });
                      }
                    }}
                  >
                    {inspecting.enabled ? "立即拉取并同步" : "开启并同步此榜单"}
                  </Button>
                ) : undefined
              }
            />
          ) : (
            <div className="divide-y divide-line">
              {drawerEntries.map((entry) => {
                const poster = entry.poster_path
                  ? tmdbPosterUrl(entry.poster_path, "w92")
                  : entry.poster_url || null;
                return (
                  <div
                    key={`${entry.rank}-${entry.douban_id || entry.tmdb_id || entry.title}`}
                    className="flex items-center gap-3 py-3"
                  >
                    <span className="sw-num w-8 shrink-0 text-center text-xs font-semibold text-ink-faint">
                      #{entry.rank}
                    </span>
                    <div className="grid h-12 w-8 shrink-0 place-items-center overflow-hidden rounded bg-fill text-ink-faint">
                      {poster ? (
                        <img
                          src={poster}
                          alt=""
                          loading="lazy"
                          referrerPolicy="no-referrer"
                          onError={(e) => {
                            e.currentTarget.style.display = "none";
                          }}
                          className="size-full object-cover"
                        />
                      ) : (
                        <FilmIcon className="size-4" />
                      )}
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="truncate text-sm font-medium text-ink">{entry.title}</span>
                        {entry.year && (
                          <span className="sw-num text-2xs text-ink-faint">{entry.year}</span>
                        )}
                        {entry.rating && entry.rating > 0 && (
                          <Badge tone="warning">★ {entry.rating.toFixed(1)}</Badge>
                        )}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-1.5">
                        {entry.in_library ? (
                          <Badge tone="success" dot>已在片库</Badge>
                        ) : entry.in_watchlist ? (
                          <Badge tone="info" dot>追更找源中</Badge>
                        ) : (
                          <Badge tone="default">暂缺片源</Badge>
                        )}
                        {entry.tmdb_id && (
                          <span className="font-mono text-3xs text-ink-faint">
                            TMDB #{entry.tmdb_id}
                          </span>
                        )}
                      </div>
                    </div>
                    <div className="shrink-0">
                      {entry.in_library && entry.media_item_id ? (
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setInspecting(null);
                            navigate(`/media?item=${encodeURIComponent(entry.media_item_id!)}`);
                          }}
                        >
                          查看
                        </Button>
                      ) : entry.in_watchlist ? (
                        <Badge tone="info">
                          <CheckIcon className="size-3" />
                          已追更
                        </Badge>
                      ) : entry.tmdb_id ? (
                        <Button
                          size="sm"
                          variant="secondary"
                          loading={subscribingTmdb === entry.tmdb_id && subscribeMissing.isPending}
                          onClick={() => subscribeMissing.mutate(entry)}
                        >
                          <ClockIcon className="size-3.5" />
                          加入追更
                        </Button>
                      ) : (
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setInspecting(null);
                            navigate(`/directed-search?title=${encodeURIComponent(entry.title)}`);
                          }}
                        >
                          <CrosshairIcon className="size-3.5" />
                          找资源
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </Drawer>
      )}
    </div>
  );
}
