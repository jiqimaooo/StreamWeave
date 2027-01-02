import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatBytes } from "../lib/format";
import { navigate } from "../lib/router";
import { Badge, Button, IconChip } from "./ui";
import { HardDriveIcon, RefreshIcon } from "./icons";

export type QuarkStorageStatus = {
  available: boolean;
  adapter_mode: string;
  member_type: string | null;
  cache_root: string;
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
  other_used_bytes: number;
  cache_bytes: number;
  cache_files: number;
  checked_at: string;
  error: string | null;
};

export type CleanupWatermarkConfig = {
  mode: "time" | "after_playback" | "capacity";
  min_free_gb?: number;
  target_free_gb?: number;
  max_cache_gb?: number;
  target_cache_gb?: number;
  protect_recent_hours?: number;
};

const GIB = 1024 ** 3;

function memberBadgeLabel(memberType: string | null): string | null {
  if (!memberType) return null;
  const upper = memberType.toUpperCase();
  if (upper === "SUPER_VIP") return "SVIP";
  if (upper === "VIP") return "VIP";
  if (upper === "Z_VIP") return "Z-VIP";
  return memberType;
}

export function QuarkStorageCard({
  variant = "card",
  cleanupConfig,
}: {
  variant?: "card" | "compact";
  cleanupConfig?: CleanupWatermarkConfig | null;
}) {
  const client = useQueryClient();
  const query = useQuery<QuarkStorageStatus>({
    queryKey: ["quark-storage"],
    queryFn: () => api<QuarkStorageStatus>("/api/v1/dashboard/quark-storage"),
    staleTime: 5 * 60_000,
    refetchInterval: false,
    refetchOnWindowFocus: false,
  });

  const refresh = useMutation({
    mutationFn: () => api<QuarkStorageStatus>("/api/v1/dashboard/quark-storage?refresh=true"),
    onSuccess: (fresh) => {
      client.setQueryData(["quark-storage"], fresh);
    },
  });

  const data = query.data;

  if (query.isLoading) {
    return variant === "compact" ? (
      <div className="mt-3 rounded-field border border-line bg-fill/40 px-3 py-2.5 text-2xs text-ink-faint">
        正在读取夸克网盘实时容量…
      </div>
    ) : (
      <div className="sw-card flex items-center justify-between px-4 py-3 text-xs text-ink-faint">
        正在读取夸克网盘实时容量…
      </div>
    );
  }

  if (!data || !data.available || data.total_bytes <= 0) {
    if (variant === "compact") {
      return (
        <div className="mt-3 flex items-center justify-between gap-2 rounded-field border border-line bg-fill/40 px-3 py-2 text-2xs text-ink-faint">
          <span>
            夸克容量暂不可用{data?.error ? `（${data.error}）` : ""}
            {data ? ` · 已登记缓存 ${formatBytes(data.cache_bytes)}（${data.cache_files} 个）` : ""}
          </span>
          <button
            type="button"
            disabled={refresh.isPending}
            onClick={() => refresh.mutate()}
            className="shrink-0 font-medium text-accent-ink hover:underline disabled:opacity-50"
          >
            刷新
          </button>
        </div>
      );
    }
    return null;
  }

  const total = Math.max(1, data.total_bytes);
  const cachePct = Math.min(100, (data.cache_bytes / total) * 100);
  const otherPct = Math.min(100 - cachePct, (data.other_used_bytes / total) * 100);
  const usedPct = Math.min(100, (data.used_bytes / total) * 100);

  const minFreeBytes =
    cleanupConfig?.mode === "capacity" && (cleanupConfig.min_free_gb || 0) > 0
      ? (cleanupConfig.min_free_gb || 0) * GIB
      : 0;
  const maxCacheBytes =
    cleanupConfig?.mode === "capacity" && (cleanupConfig.max_cache_gb || 0) > 0
      ? (cleanupConfig.max_cache_gb || 0) * GIB
      : 0;
  const freeTriggered = minFreeBytes > 0 && data.free_bytes < minFreeBytes;
  const cacheTriggered = maxCacheBytes > 0 && data.cache_bytes > maxCacheBytes;
  const watermarkTriggered = freeTriggered || cacheTriggered;
  const lowSpace = watermarkTriggered || data.free_bytes / total < 0.15;
  const memberLabel = memberBadgeLabel(data.member_type);

  if (variant === "compact") {
    return (
      <div className="mt-3 rounded-field border border-line bg-fill/40 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-medium text-ink">
            <span>夸克实时空间</span>
            {memberLabel && <Badge tone="info">{memberLabel}</Badge>}
            {cleanupConfig?.mode === "capacity" && (
              <Badge tone={watermarkTriggered ? "warning" : "success"}>
                {watermarkTriggered ? "已触及水位" : "安全水位"}
              </Badge>
            )}
          </div>
          <div className="flex items-center gap-2 text-2xs">
            <span className="sw-num text-ink-soft">
              剩余 <strong className={lowSpace ? "text-caution-ink" : "text-ink"}>{formatBytes(data.free_bytes)}</strong> / {formatBytes(data.total_bytes)}
            </span>
            <button
              type="button"
              aria-label="刷新夸克空间"
              disabled={refresh.isPending}
              onClick={() => refresh.mutate()}
              className="sw-focus inline-flex items-center text-ink-faint transition hover:text-ink disabled:opacity-50"
            >
              <RefreshIcon className={`size-3 ${refresh.isPending ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>

        <div
          className="mt-2 flex h-2 w-full overflow-hidden rounded-full bg-fill-strong"
          role="img"
          aria-label={`夸克空间已用 ${usedPct.toFixed(1)}%，其中缓存占 ${cachePct.toFixed(1)}%`}
        >
          <div
            className="h-full bg-accent transition-all"
            style={{ width: `${cachePct}%` }}
            title={`StreamWeave 缓存：${formatBytes(data.cache_bytes)}`}
          />
          <div
            className="h-full bg-ink-faint/55 transition-all"
            style={{ width: `${otherPct}%` }}
            title={`夸克其他文件：${formatBytes(data.other_used_bytes)}`}
          />
        </div>

        <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-[11px] text-ink-faint">
          <div className="flex flex-wrap items-center gap-3">
            <span className="inline-flex items-center gap-1">
              <span className="size-2 rounded-full bg-accent" />
              缓存 <span className="sw-num text-ink-soft">{formatBytes(data.cache_bytes)}</span>（{data.cache_files} 个）
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="size-2 rounded-full bg-ink-faint/55" />
              其他 <span className="sw-num text-ink-soft">{formatBytes(data.other_used_bytes)}</span>
            </span>
          </div>
          {cleanupConfig?.mode === "capacity" && (
            <span className="sw-num">
              {minFreeBytes > 0 ? `保底剩余 ${cleanupConfig.min_free_gb}→${cleanupConfig.target_free_gb} GB` : ""}
              {minFreeBytes > 0 && maxCacheBytes > 0 ? " · " : ""}
              {maxCacheBytes > 0 ? `缓存上限 ${cleanupConfig.max_cache_gb}→${cleanupConfig.target_cache_gb} GB` : ""}
            </span>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="sw-card px-4 py-3.5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <IconChip tone={lowSpace ? "warning" : "accent"}>
            <HardDriveIcon className="size-4" />
          </IconChip>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-sm font-semibold text-ink">夸克个人网盘空间</span>
              {memberLabel && <Badge tone="info">{memberLabel}</Badge>}
              <Badge tone={lowSpace ? "warning" : "success"}>
                剩余 {formatBytes(data.free_bytes)}（{(100 - usedPct).toFixed(1)}%）
              </Badge>
            </div>
            <p className="mt-0.5 text-xs text-ink-faint">
              总计 <span className="sw-num text-ink-soft">{formatBytes(data.total_bytes)}</span> ·
              已用 <span className="sw-num text-ink-soft">{formatBytes(data.used_bytes)}</span>（
              其中 {data.cache_root} 缓存{" "}
              <span className="sw-num font-medium text-ink">{formatBytes(data.cache_bytes)}</span> /{" "}
              <span className="sw-num">{data.cache_files}</span> 个副本）
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="ghost"
            size="sm"
            loading={refresh.isPending}
            disabled={refresh.isPending}
            onClick={() => refresh.mutate()}
          >
            {!refresh.isPending && <RefreshIcon className="size-3.5" />}
            刷新
          </Button>
          <Button variant="secondary" size="sm" onClick={() => navigate("/automation")}>
            水位与清理
          </Button>
        </div>
      </div>

      <div
        className="mt-3 flex h-2.5 w-full overflow-hidden rounded-full bg-fill-strong"
        role="img"
        aria-label={`夸克网盘已用 ${usedPct.toFixed(1)}%，其中缓存占 ${cachePct.toFixed(1)}%`}
      >
        <div
          className="h-full bg-accent transition-all"
          style={{ width: `${cachePct}%` }}
          title={`StreamWeave 缓存：${formatBytes(data.cache_bytes)}`}
        />
        <div
          className="h-full bg-ink-faint/55 transition-all"
          style={{ width: `${otherPct}%` }}
          title={`夸克其他已用：${formatBytes(data.other_used_bytes)}`}
        />
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-4 text-2xs text-ink-faint">
        <span className="inline-flex items-center gap-1.5">
          <span className="size-2 rounded-full bg-accent" />
          StreamWeave 缓存 <span className="sw-num text-ink-soft">{formatBytes(data.cache_bytes)}</span>
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="size-2 rounded-full bg-ink-faint/55" />
          夸克其他文件 <span className="sw-num text-ink-soft">{formatBytes(data.other_used_bytes)}</span>
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="size-2 rounded-full bg-fill-strong ring-1 ring-line" />
          剩余可用 <span className="sw-num text-ink-soft">{formatBytes(data.free_bytes)}</span>
        </span>
      </div>
    </div>
  );
}
