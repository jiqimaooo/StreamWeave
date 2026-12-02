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

const TMDB_IMAGE_URL_RE = /^(https?:\/\/image\.tmdb\.org\/t\/p\/)(?:original|w\d+)(\/.+)$/i;

export function tmdbPosterUrl(posterPath?: string | null, size = "w185"): string | null {
  if (!posterPath) return null;
  const trimmed = posterPath.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
    const match = trimmed.match(TMDB_IMAGE_URL_RE);
    return match ? `${match[1]}${size}${match[2]}` : trimmed;
  }
  const normalized = trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
  return `https://image.tmdb.org/t/p/${size}${normalized}`;
}

/** 优先使用服务器本地海报接口（直读 STRM 目录 poster.jpg 或本地缩略图缓存），仅未入库条目回退 TMDB 缩略图。 */
export function resolvePosterUrl(
  item: { poster_url?: string | null; poster_path?: string | null },
  size: "thumb" | "card" | "original" = "card",
): string | null {
  const localUrl = item.poster_url?.trim();
  if (localUrl) {
    if (localUrl.includes("w=")) {
      return localUrl.replace(/([?&])w=[^&]+/, `$1w=${size}`);
    }
    const sep = localUrl.includes("?") ? "&" : "?";
    return `${localUrl}${sep}w=${size}`;
  }
  const fallbackSize = size === "thumb" ? "w185" : size === "original" ? "w780" : "w342";
  return tmdbPosterUrl(item.poster_path, fallbackSize);
}

export function isSafeInternalPath(path?: string | null): path is string {
  return Boolean(path && path.startsWith("/") && !path.startsWith("//") && !path.includes("\\"));
}
