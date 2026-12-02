import { useEffect, useState } from "react";
import { mediaTypeLabels, resolvePosterUrl } from "../lib/format";
import { AlertTriangleIcon, FilmIcon } from "./icons";

export type PosterMediaItem = {
  id: string;
  title: string;
  original_title?: string | null;
  year: number | null;
  media_type: string;
  poster_path?: string | null;
  poster_url?: string | null;
  resolution?: string | null;
  file_count: number;
  available_source_count: number;
  warning_file_count?: number;
  status: string;
  publication_pending?: boolean;
};

function shortResolution(res?: string | null): string | null {
  if (!res) return null;
  const lower = res.toLowerCase();
  if (lower.includes("2160") || lower.includes("4k")) return "4K";
  if (lower.includes("1440")) return "2K";
  if (lower.includes("1080")) return "1080P";
  if (lower.includes("720")) return "720P";
  return res.slice(0, 8);
}

export function PosterCard({
  item,
  onClick,
}: {
  item: PosterMediaItem;
  onClick: () => void;
}) {
  const [imgFailed, setImgFailed] = useState(false);
  const rawPoster = resolvePosterUrl(item, "card");
  useEffect(() => {
    setImgFailed(false);
  }, [rawPoster]);
  const poster = !imgFailed ? rawPoster : null;
  const resTag = shortResolution(item.resolution);
  const hasWarning = (item.warning_file_count || 0) > 0;
  const noSource = item.status === "active" && item.available_source_count === 0;

  return (
    <button
      type="button"
      onClick={onClick}
      className="sw-focus group flex flex-col overflow-hidden rounded-card border border-line bg-surface text-left shadow-card transition duration-200 ease-emphasis hover:-translate-y-1 hover:border-line-strong hover:shadow-raised"
    >
      <div className="relative aspect-[2/3] w-full overflow-hidden bg-fill">
        {poster ? (
          <img
            src={poster}
            alt={item.title}
            loading="lazy"
            onError={() => setImgFailed(true)}
            className="size-full object-cover transition duration-300 ease-emphasis group-hover:scale-[1.04]"
          />
        ) : (
          <div className="flex size-full flex-col items-center justify-center bg-gradient-to-br from-fill via-fill-strong/70 to-accent-soft/60 p-4 text-center">
            <FilmIcon className="size-7 text-ink-faint/60" />
            <span className="mt-2 line-clamp-3 text-xs font-medium text-ink-soft">
              {item.title}
            </span>
          </div>
        )}

        {/* 顶部角标：左画质，右异常警示 */}
        <div className="pointer-events-none absolute inset-x-2 top-2 flex items-start justify-between gap-1.5">
          {resTag ? (
            <span className="rounded-md bg-black/70 px-1.5 py-0.5 text-3xs font-semibold tracking-wide text-white backdrop-blur-sm">
              {resTag}
            </span>
          ) : (
            <span />
          )}
          {(hasWarning || noSource) && (
            <span
              className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-3xs font-medium text-white backdrop-blur-sm ${
                hasWarning ? "bg-critical/90" : "bg-caution/90"
              }`}
              title={hasWarning ? `${item.warning_file_count} 个文件健康异常` : "暂无可用来源"}
            >
              <AlertTriangleIcon className="size-3" />
              {hasWarning ? "异常" : "缺源"}
            </span>
          )}
        </div>

        {/* 底部渐隐与文件数 */}
        <div className="pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/75 via-black/30 to-transparent px-2.5 pb-2 pt-8">
          <div className="flex items-center justify-between gap-2 text-3xs text-white/85">
            <span>{mediaTypeLabels[item.media_type] || item.media_type}</span>
            <span className="sw-num">{item.file_count > 1 ? `${item.file_count} 集` : item.year || ""}</span>
          </div>
        </div>
      </div>

      <div className="flex flex-1 flex-col justify-between px-2.5 py-2.5">
        <div className="line-clamp-1 text-xs font-semibold text-ink group-hover:text-accent-ink">
          {item.title}
        </div>
        <div className="mt-0.5 flex items-center justify-between gap-2 text-3xs text-ink-faint">
          <span className="sw-num">{item.year || "年份未知"}</span>
          <span className="sw-num">{item.available_source_count} 源</span>
        </div>
      </div>
    </button>
  );
}
