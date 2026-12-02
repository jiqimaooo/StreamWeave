/** 通用展示格式化与领域标签（前后端共用语义映射）。 */

export const mediaTypeLabels: Record<string, string> = {
  movie: "电影",
  tv: "电视剧",
  series: "剧集",
  variety: "综艺",
  short_drama: "短剧",
  anime: "动漫",
  documentary: "纪录片",
};

export const itemStatusLabels: Record<string, string> = {
  active: "已启用",
  inactive: "已停用",
  invalid: "已停用",
  unmatched: "未匹配",
  pending: "待处理",
  available: "可用",
  ready: "已转存",
  missing: "已失效",
};

export function formatDateTime(
  value?: string | null,
  options: { withSeconds?: boolean; timeZone?: string; fallback?: string } = {},
): string {
  if (!value) return options.fallback ?? "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return options.fallback ?? "—";
  return date.toLocaleString("zh-CN", {
    hour12: false,
    ...(options.timeZone ? { timeZone: options.timeZone } : {}),
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    ...(options.withSeconds ? { second: "2-digit" } : {}),
  });
}

export function formatShortTime(
  value?: string | null,
  options: { withSeconds?: boolean; timeZone?: string; fallback?: string } = {},
): string {
  if (!value) return options.fallback ?? "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return options.fallback ?? "—";
  return date.toLocaleString("zh-CN", {
    hour12: false,
    ...(options.timeZone ? { timeZone: options.timeZone } : {}),
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    ...(options.withSeconds ? { second: "2-digit" } : {}),
  });
}

export function formatBytes(value?: number | null, fallback = "0 B"): string {
  if (value === null || value === undefined) return fallback;
  const bytes = Math.max(0, value);
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let amount = bytes / 1024;
  let unit = units[0];
  for (let index = 1; index < units.length && amount >= 1024; index += 1) {
    amount /= 1024;
    unit = units[index];
  }
  return `${amount >= 10 ? amount.toFixed(1) : amount.toFixed(2)} ${unit}`;
}

export function formatDuration(seconds?: number | null): string {
  if (!seconds || seconds <= 0) return "—";
  const h = Math.floor(seconds / 3600);
  const m = Math.ceil((seconds % 3600) / 60);
  return h ? `${h} 小时 ${m} 分` : `${m} 分钟`;
}

export function tmdbPosterUrl(posterPath?: string | null, size = "w185"): string | null {
  if (!posterPath) return null;
  if (posterPath.startsWith("http://") || posterPath.startsWith("https://")) return posterPath;
  const normalized = posterPath.startsWith("/") ? posterPath : `/${posterPath}`;
  return `https://image.tmdb.org/t/p/${size}${normalized}`;
}

export function isSafeInternalPath(path?: string | null): path is string {
  return Boolean(path && path.startsWith("/") && !path.startsWith("//") && !path.includes("\\"));
}
