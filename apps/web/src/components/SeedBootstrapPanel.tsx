import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatBytes, formatShortTime } from "../lib/format";
import { Alert, Badge, Button, Card, ConfirmModal, fieldClass, Progress, Switch } from "./ui";
import {
  BoltIcon,
  CheckCircleIcon,
  ClockIcon,
  CloudIcon,
  DownloadIcon,
  LogoutIcon,
  RefreshIcon,
  StopIcon,
} from "./icons";
import { QuarkQrLoginModal } from "./QuarkQrLoginModal";
import { useToast } from "./Toast";

export type SeedQuarkProfile = {
  configured: boolean;
  adapter_mode: string;
  nickname: string | null;
  member_type: string | null;
  is_vip: boolean | null;
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
  error: string | null;
};

export type SeedProgress = {
  stage: string;
  downloaded_bytes: number;
  total_bytes: number;
  speed_bps: number;
  eta_seconds: number | null;
  extracted_files: number;
  total_extract_files: number;
};

export type SeedBootstrapStatus = {
  decision:
    | "pending"
    | "downloading"
    | "completed"
    | "partial_metadata_only"
    | "deferred"
    | "skipped_self_scrape"
    | "existing_library";
  mode: "full" | "metadata_only" | "artwork_only" | null;
  busy: boolean;
  cold_start_hold: boolean;
  show_onboarding_panel: boolean;
  metadata_imported: boolean;
  artwork_imported: boolean;
  needs_artwork: boolean;
  keep_quark_copy: boolean;
  share_url: string;
  has_share_password: boolean;
  manifest: {
    version: number | null;
    generated_at: string | null;
    label: string | null;
  } | null;
  phase: string;
  progress: SeedProgress;
  last_summary: Record<string, unknown> | null;
  last_error: string | null;
  deferred_at: string | null;
  completed_at: string | null;
  updated_at: string;
  quark: SeedQuarkProfile | null;
};

type SeedFileSpec = {
  kind: "metadata" | "artwork";
  filename: string;
  size_bytes: number;
  size_mb: number;
  sha256_prefix: string | null;
  available: boolean;
  includes_episode_thumbs?: boolean;
};

type SeedInspectionResponse = {
  share_url: string;
  manifest: {
    version: number;
    generated_at: string | null;
    label: string;
    counts: Record<string, number>;
    artwork_includes_episode_thumbs: boolean;
  } | null;
  metadata: SeedFileSpec | null;
  artwork: SeedFileSpec | null;
  total_bytes: number;
  total_mb: number;
  required_temp_quark_bytes: number;
  enough_space_for_metadata: boolean | null;
  enough_space_for_full: boolean | null;
  estimates: {
    metadata_vip_seconds: number;
    metadata_non_vip_seconds: number;
    full_vip_seconds: number;
    full_non_vip_seconds: number;
    artwork_vip_seconds: number;
    artwork_non_vip_seconds: number;
  };
  warnings: string[];
};

function formatEta(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || seconds < 0) return "计算中";
  if (seconds === 0) return "即将完成";
  if (seconds < 60) return `约 ${Math.max(1, seconds)} 秒`;
  if (seconds < 3600) {
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return secs ? `约 ${mins} 分 ${secs} 秒` : `约 ${mins} 分钟`;
  }
  const hours = Math.floor(seconds / 3600);
  const mins = Math.round((seconds % 3600) / 60);
  return mins ? `约 ${hours} 小时 ${mins} 分` : `约 ${hours} 小时`;
}

function memberBadge(profile: SeedQuarkProfile | null): {
  label: string;
  tone: "success" | "warning" | "default";
} {
  if (!profile || !profile.configured) {
    return { label: "未登录夸克", tone: "default" };
  }
  if (profile.is_vip === true) {
    const raw = (profile.member_type || "VIP").toUpperCase();
    const label = raw === "SUPER_VIP" || raw === "SVIP" ? "夸克 SVIP · 高速通道" : `夸克 ${raw} · 高速通道`;
    return { label, tone: "success" };
  }
  if (profile.is_vip === false) {
    return { label: "普通非会员 · 下载限速", tone: "warning" };
  }
  return { label: "会员状态待确认", tone: "default" };
}

export function SeedBootstrapPanel({
  variant = "wizard",
}: {
  variant?: "wizard" | "settings";
}) {
  const client = useQueryClient();
  const toast = useToast();

  const [qrOpen, setQrOpen] = useState(false);
  const [confirmLogout, setConfirmLogout] = useState(false);
  const [editingSource, setEditingSource] = useState(false);
  const [shareUrlInput, setShareUrlInput] = useState("");
  const [sharePwdInput, setSharePwdInput] = useState("");
  const [vipIncludeArtwork, setVipIncludeArtwork] = useState(true);
  const [keepQuarkCopy, setKeepQuarkCopy] = useState(false);
  const [inspection, setInspection] = useState<SeedInspectionResponse | null>(null);
  const [autoInspectedKey, setAutoInspectedKey] = useState<string>("");

  const statusQuery = useQuery<SeedBootstrapStatus>({
    queryKey: ["seed-bootstrap-status"],
    queryFn: () => api<SeedBootstrapStatus>("/api/v1/seed-bootstrap/status"),
    refetchInterval: (q) => (q.state.data?.busy ? 2000 : false),
    staleTime: 10_000,
  });

  const status = statusQuery.data;
  const quark = status?.quark ?? null;
  const isMock = quark?.adapter_mode === "mock";
  const effectiveShareUrl = (shareUrlInput || status?.share_url || "").trim();

  useEffect(() => {
    if (status?.share_url && !shareUrlInput) {
      setShareUrlInput(status.share_url);
    }
  }, [status?.share_url, shareUrlInput]);

  const inspectMut = useMutation({
    mutationFn: (opts?: { share_url?: string; share_password?: string }) =>
      api<SeedInspectionResponse>("/api/v1/seed-bootstrap/inspect", {
        method: "POST",
        timeoutMs: 60_000,
        body: JSON.stringify({
          share_url: opts?.share_url ?? (effectiveShareUrl || undefined),
          share_password: opts?.share_password ?? (sharePwdInput || undefined),
        }),
      }),
    onSuccess: (res) => {
      setInspection(res);
    },
    onError: (err: Error) => {
      toast.error("检测夸克种子数据包失败", err.message);
    },
  });

  // Auto-inspect once Quark is logged in and a share URL is configured.
  useEffect(() => {
    if (!status || status.busy || isMock) return;
    if (!quark?.configured || !status.share_url) return;
    const key = `${status.share_url}|${quark.nickname ?? ""}|${quark.is_vip ?? ""}`;
    if (key === autoInspectedKey || inspectMut.isPending) return;
    setAutoInspectedKey(key);
    inspectMut.mutate({ share_url: status.share_url });
  }, [status, quark, isMock, autoInspectedKey, inspectMut]);

  const saveSourceMut = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; share_url: string }>("/api/v1/seed-bootstrap/source", {
        method: "PUT",
        body: JSON.stringify({
          share_url: shareUrlInput.trim(),
          share_password: sharePwdInput.trim(),
        }),
      }),
    onSuccess: (res) => {
      toast.success("已保存种子包夸克分享链接");
      setEditingSource(false);
      setAutoInspectedKey("");
      client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] });
      if (res.share_url) {
        inspectMut.mutate({ share_url: res.share_url, share_password: sharePwdInput.trim() });
      }
    },
    onError: (err: Error) => toast.error("保存分享链接失败", err.message),
  });

  const startMut = useMutation({
    mutationFn: (mode: "full" | "metadata_only" | "artwork_only") =>
      api<SeedBootstrapStatus>("/api/v1/seed-bootstrap/start", {
        method: "POST",
        body: JSON.stringify({
          mode,
          keep_quark_copy: keepQuarkCopy,
          share_url: effectiveShareUrl || undefined,
          share_password: sharePwdInput.trim() || undefined,
          publish: true,
        }),
      }),
    onSuccess: () => {
      toast.success("已启动种子数据包下载与导入", "可随时切换页面，后台会持续运行并支持断点续传。");
      client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] });
      client.invalidateQueries({ queryKey: ["dashboard-onboarding"] });
      client.invalidateQueries({ queryKey: ["dashboard"] });
    },
    onError: (err: Error) => toast.error("启动种子包下载失败", err.message),
  });

  const cancelMut = useMutation({
    mutationFn: (cleanupTemp: boolean) =>
      api<SeedBootstrapStatus>("/api/v1/seed-bootstrap/cancel", {
        method: "POST",
        body: JSON.stringify({ cleanup_temp: cleanupTemp }),
      }),
    onSuccess: (_, cleanupTemp) => {
      toast.info(cleanupTemp ? "已取消下载并清理临时文件" : "已暂停下载，断点缓存已保留");
      client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] });
      client.invalidateQueries({ queryKey: ["dashboard-onboarding"] });
    },
    onError: (err: Error) => toast.error("取消任务失败", err.message),
  });

  const decisionMut = useMutation({
    mutationFn: (action: "defer" | "skip_self_scrape" | "reset") =>
      api<SeedBootstrapStatus>("/api/v1/seed-bootstrap/decision", {
        method: "POST",
        body: JSON.stringify({ action }),
      }),
    onSuccess: (_, action) => {
      if (action === "defer") {
        toast.info("已延后下载种子数据包", "自动刮削任务将继续暂缓，随时可在首页或设置页恢复。");
      } else if (action === "skip_self_scrape") {
        toast.success("已切换为自行刮削模式", "日常定时刮削任务将自动启用。");
      } else {
        toast.info("已重新打开种子包初始化引导");
      }
      client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] });
      client.invalidateQueries({ queryKey: ["dashboard-onboarding"] });
      client.invalidateQueries({ queryKey: ["tasks"] });
    },
    onError: (err: Error) => toast.error("更新引导状态失败", err.message),
  });

  const logoutMut = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; message: string }>("/api/v1/settings/quark/logout", {
        method: "POST",
      }),
    onSuccess: async (res) => {
      setConfirmLogout(false);
      setInspection(null);
      setAutoInspectedKey("");
      await Promise.all([
        client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] }),
        client.invalidateQueries({ queryKey: ["settings"] }),
        client.invalidateQueries({ queryKey: ["dashboard-onboarding"] }),
        client.invalidateQueries({ queryKey: ["global-summary"] }),
        client.invalidateQueries({ queryKey: ["quark-storage"] }),
      ]);
      toast.success("已退出夸克网盘账号", res.message);
    },
    onError: (err: Error) => toast.error("退出夸克账号失败", err.message),
  });

  if (statusQuery.isLoading || !status) {
    return null;
  }

  const badge = memberBadge(quark);
  const progress = status.progress;
  const isDownloading = status.busy || status.decision === "downloading";
  const hasMetadataPack = Boolean(inspection?.metadata);
  const hasArtworkPack = Boolean(inspection?.artwork);
  const dlPercent =
    progress.stage.startsWith("downloading") && progress.total_bytes > 0
      ? Math.min(100, Math.round((progress.downloaded_bytes / progress.total_bytes) * 100))
      : progress.stage === "extracting_artwork" && progress.total_extract_files > 0
        ? Math.min(100, Math.round((progress.extracted_files / progress.total_extract_files) * 100))
        : null;

  const content = (
    <div className="space-y-4">
      {/* 顶部状态行：夸克会员识别 + 空间 + 冷启动暂缓标记 */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-card border border-line bg-fill/40 px-3.5 py-2.5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <CloudIcon className="size-4 text-accent-ink" />
          <span className="font-medium text-ink">
            {quark?.configured ? quark.nickname || "夸克账号已连接" : "尚未连接夸克网盘"}
          </span>
          <Badge tone={badge.tone} dot>
            {badge.label}
          </Badge>
          {quark?.configured && quark.total_bytes > 0 && (
            <span className="text-ink-faint">
              网盘剩余 <strong className="sw-num text-ink-soft">{formatBytes(quark.free_bytes)}</strong>
            </span>
          )}
          {status.cold_start_hold && (
            <Badge tone="info" title="在完成种子包导入或选择自行刮削前，后台重型定时刮削任务自动暂缓，避免偷跑流量">
              自动刮削已暂缓待命
            </Badge>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {!isMock && (
            <Button
              type="button"
              variant={quark?.configured ? "ghost" : "primary"}
              size="sm"
              onClick={() => setQrOpen(true)}
            >
              {quark?.configured ? "重新扫码 / 切换账号" : "夸克 App 扫码登录"}
            </Button>
          )}
          {!isMock && quark?.configured && !isDownloading && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => setConfirmLogout(true)}
            >
              <LogoutIcon className="size-3.5" />
              退出账号
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => setEditingSource((v) => !v)}
          >
            {editingSource ? "收起分享源" : status.share_url ? "更换种子源" : "填写种子分享链接"}
          </Button>
        </div>
      </div>

      {/* 沙盒提示 */}
      {isMock && (
        <Alert tone="info">
          当前服务运行在沙盒体验模式（<code className="font-mono">QUARK_ADAPTER_MODE=mock</code>），正式通过夸克会员高速拉取预置种子数据包请将 <code className="font-mono">.env</code> 切换为 <code className="font-mono">direct</code> 后重启。
        </Alert>
      )}

      {/* 种子分享链接配置区 */}
      {(editingSource || (!status.share_url && !isMock)) && (
        <div className="rounded-card border border-line bg-surface p-3.5 space-y-3">
          <div className="text-xs text-ink-soft">
            {status.share_url
              ? "当前使用以下固定夸克公开分享文件夹获取最新元数据包与图片包，也可替换为自定义分享链接："
              : "尚未配置默认官方种子源，可粘贴维护者提供的固定夸克分享文件夹链接（或点击下方「不下载，自行刮削」）："}
          </div>
          <div className="grid gap-2.5 sm:grid-cols-3">
            <input
              type="url"
              value={shareUrlInput}
              onChange={(e) => setShareUrlInput(e.target.value)}
              placeholder="https://pan.quark.cn/s/xxxxxxxx"
              className={`${fieldClass} sm:col-span-2`}
            />
            <input
              type="text"
              value={sharePwdInput}
              onChange={(e) => setSharePwdInput(e.target.value)}
              placeholder="提取码（无则留空）"
              className={fieldClass}
            />
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              size="sm"
              loading={saveSourceMut.isPending}
              disabled={saveSourceMut.isPending}
              onClick={() => saveSourceMut.mutate()}
            >
              保存并检测数据包
            </Button>
            {effectiveShareUrl && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                loading={inspectMut.isPending}
                disabled={inspectMut.isPending}
                onClick={() =>
                  inspectMut.mutate({
                    share_url: effectiveShareUrl,
                    share_password: sharePwdInput.trim() || undefined,
                  })
                }
              >
                <RefreshIcon className="size-3.5" />
                仅检测
              </Button>
            )}
          </div>
        </div>
      )}

      {/* 正在下载/导入实时进度区 */}
      {isDownloading && (
        <div className="rounded-card border border-accent-line bg-accent-soft/20 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Badge tone="info" dot>
                进行中
              </Badge>
              <span className="text-sm font-medium text-ink">
                {status.phase || "正在准备种子数据包…"}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                loading={cancelMut.isPending}
                onClick={() => cancelMut.mutate(false)}
              >
                <StopIcon className="size-3.5" />
                暂停（保留断点）
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={cancelMut.isPending}
                onClick={() => cancelMut.mutate(true)}
              >
                取消并清缓存
              </Button>
            </div>
          </div>

          {progress.stage.startsWith("downloading") && progress.total_bytes > 0 ? (
            <Progress
              label={`${formatBytes(progress.downloaded_bytes)} / ${formatBytes(progress.total_bytes)} · ${formatBytes(progress.speed_bps)}/s · 剩余 ${formatEta(progress.eta_seconds)}`}
              completed={progress.downloaded_bytes}
              total={progress.total_bytes}
              tone="accent"
            />
          ) : progress.stage === "extracting_artwork" && progress.total_extract_files > 0 ? (
            <Progress
              label={`已校验并解压图片 ${progress.extracted_files} / ${progress.total_extract_files} 张`}
              completed={progress.extracted_files}
              total={progress.total_extract_files}
              tone="accent"
            />
          ) : (
            <div className="text-xs text-ink-soft">
              {dlPercent !== null ? `当前进度 ${dlPercent}%` : "正在处理中，请稍候…（可自由切页，后台持续运行）"}
            </div>
          )}
        </div>
      )}

      {/* 上次异常提示 */}
      {!isDownloading && status.last_error && (
        <Alert tone="danger">
          上次导入未完成：{status.last_error}（已支持断点续传，可直接点击重试）。
        </Alert>
      )}

      {/* 已完成或部分完成状态 */}
      {!isDownloading && status.metadata_imported && (
        <Alert tone={status.artwork_imported ? "success" : "info"}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>
              {status.artwork_imported
                ? `已完成种子包初始化（元数据与预缓存图片均已就绪${status.completed_at ? ` · ${formatShortTime(status.completed_at)}` : ""}）。`
                : "目录元数据包已导入并重建完成；预缓存图片包尚未下载，开通会员或空闲时可随时一键补齐全部海报与剧照。"}
            </span>
            {!status.artwork_imported && !isMock && quark?.configured && effectiveShareUrl && (
              <Button
                type="button"
                size="sm"
                loading={startMut.isPending}
                onClick={() => startMut.mutate("artwork_only")}
              >
                <DownloadIcon className="size-3.5" />
                补下载预缓存图片包
              </Button>
            )}
          </div>
        </Alert>
      )}

      {/* 未登录夸克时的第一步操作引导 */}
      {!isDownloading && !isMock && !quark?.configured && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-card border border-accent-line/70 bg-surface p-4">
          <div className="space-y-1">
            <h3 className="text-sm font-semibold text-ink">
              第一步：扫码登录夸克网盘以检测会员高速通道
            </h3>
            <p className="text-xs text-ink-faint">
              登录夸克后系统将自动识别会员身份：夸克会员可高速拉取整理好的全量脱敏源数据与预缓存海报/剧照，免去长时间自动刮削与外网流量消耗；非会员也可按需选择仅下极小的元数据包、延后下载或自行刮削。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" onClick={() => setQrOpen(true)}>
              立即夸克扫码登录
            </Button>
            {variant === "wizard" && (
              <Button
                type="button"
                variant="secondary"
                disabled={decisionMut.isPending}
                onClick={() => decisionMut.mutate("skip_self_scrape")}
              >
                不下载，自行刮削
              </Button>
            )}
          </div>
        </div>
      )}

      {/* 已登录夸克且非下载中：展示包详情 + 会员 / 非会员差异化决策区 */}
      {!isDownloading && !isMock && quark?.configured && (
        <div className="space-y-3">
          {effectiveShareUrl && (
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-ink-faint">
              <span>
                {inspection?.manifest
                  ? `数据包：${inspection.manifest.label}${inspection.manifest.generated_at ? ` · 更新于 ${formatShortTime(inspection.manifest.generated_at)}` : ""}`
                  : inspectMut.isPending
                    ? "正在读取夸克分享目录与文件体积…"
                    : "点击「检查更新」读取最新夸克种子数据包体积与校验清单"}
              </span>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                loading={inspectMut.isPending}
                onClick={() =>
                  inspectMut.mutate({
                    share_url: effectiveShareUrl,
                    share_password: sharePwdInput.trim() || undefined,
                  })
                }
              >
                <RefreshIcon className="size-3.5" />
                检查种子包
              </Button>
            </div>
          )}

          {inspection && (
            <div className="grid gap-2.5 sm:grid-cols-2">
              <div className="rounded-card border border-line bg-surface p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-ink">1. 脱敏目录元数据包</span>
                  <Badge tone={hasMetadataPack ? "success" : "default"}>
                    {inspection.metadata ? formatBytes(inspection.metadata.size_bytes) : "未提供"}
                  </Badge>
                </div>
                <p className="mt-1 text-2xs leading-5 text-ink-faint">
                  含全部影片/剧集元数据、演职员、已校验公开夸克源、榜单映射与分享搜索索引；经零敏感信息审计，体积小、极速入库。
                </p>
                {inspection.manifest?.counts && (
                  <p className="mt-1.5 text-2xs text-ink-soft sw-num">
                    作品 {inspection.manifest.counts.media_item ?? 0} 部 · 剧集{" "}
                    {inspection.manifest.counts.media_episode ?? 0} 集 · 资源源{" "}
                    {inspection.manifest.counts.media_source ?? 0} 条
                  </p>
                )}
              </div>

              <div className="rounded-card border border-line bg-surface p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-ink">2. 全量预缓存图片包</span>
                  <Badge tone={hasArtworkPack ? "accent" : "default"}>
                    {inspection.artwork ? formatBytes(inspection.artwork.size_bytes) : "未提供"}
                  </Badge>
                </div>
                <p className="mt-1 text-2xs leading-5 text-ink-faint">
                  含本地海报、背景图、季海报及全部单集剧照，解压后 Emby 零外网图片刮削直接出图。
                </p>
                {inspection.manifest?.counts?.artwork_files ? (
                  <p className="mt-1.5 text-2xs text-ink-soft sw-num">
                    共收录 {inspection.manifest.counts.artwork_files} 张校验图片
                  </p>
                ) : null}
              </div>
            </div>
          )}

          {inspection?.warnings?.map((w, idx) => (
            <Alert key={idx} tone="warning">
              {w}
            </Alert>
          ))}

          {inspection?.enough_space_for_full === false && (
            <Alert tone="warning">
              检测到夸克个人网盘剩余空间可能不足以中转最大单包（至少需要{" "}
              {formatBytes(inspection.required_temp_quark_bytes)} 临时空间）。下载元数据包仍可正常尝试，或先清理部分网盘空间。
            </Alert>
          )}

          {/* 临时转存副本勾选框（默认关闭） */}
          {effectiveShareUrl && (
            <div className="flex items-center justify-between gap-3 rounded-card border border-line bg-fill/30 px-3.5 py-2.5">
              <div>
                <p className="text-xs font-medium text-ink">保留一份副本到我的夸克网盘</p>
                <p className="text-2xs text-ink-faint">
                  默认关闭：本地下载并完成 SHA-256 校验后，将自动精确删除本次临时转存的压缩包，不占用您的夸克容量（绝不触碰其他任何文件）。
                </p>
              </div>
              <Switch
                label="保留一份副本到我的夸克网盘"
                checked={keepQuarkCopy}
                onChange={() => setKeepQuarkCopy((v) => !v)}
              />
            </div>
          )}

          {/* 会员分支 */}
          {effectiveShareUrl && quark.is_vip === true && (
            <div className="rounded-card border border-positive-line/70 bg-positive-soft/20 p-4 space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <BoltIcon className="size-4 text-positive-ink" />
                  <span className="text-sm font-semibold text-ink">
                    已识别为夸克会员，可启用高速通道一键初始化
                  </span>
                </div>
                {inspection && (
                  <span className="text-xs text-positive-ink">
                    预计耗时：
                    {formatEta(
                      vipIncludeArtwork && hasArtworkPack
                        ? inspection.estimates.full_vip_seconds
                        : inspection.estimates.metadata_vip_seconds,
                    )}
                  </span>
                )}
              </div>

              {hasArtworkPack && (
                <label className="flex items-center gap-2 text-xs text-ink-soft cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={vipIncludeArtwork}
                    onChange={(e) => setVipIncludeArtwork(e.target.checked)}
                    className="rounded border-line-strong"
                  />
                  <span>同时下载并解压全量预缓存图片包（海报 + 背景图 + 季海报 + 单集剧照）</span>
                </label>
              )}

              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  loading={startMut.isPending}
                  disabled={startMut.isPending}
                  onClick={() =>
                    startMut.mutate(vipIncludeArtwork && hasArtworkPack ? "full" : "metadata_only")
                  }
                >
                  <DownloadIcon className="size-3.5" />
                  {vipIncludeArtwork && hasArtworkPack
                    ? "立即高速下载全量包并导入"
                    : "立即下载元数据包并导入"}
                </Button>
                {status.metadata_imported && !status.artwork_imported && hasArtworkPack && (
                  <Button
                    type="button"
                    variant="secondary"
                    disabled={startMut.isPending}
                    onClick={() => startMut.mutate("artwork_only")}
                  >
                    仅补下载图片包
                  </Button>
                )}
                {variant === "wizard" && (
                  <>
                    <Button
                      type="button"
                      variant="secondary"
                      disabled={decisionMut.isPending}
                      onClick={() => decisionMut.mutate("defer")}
                    >
                      <ClockIcon className="size-3.5" />
                      后续再下载
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      disabled={decisionMut.isPending}
                      onClick={() => decisionMut.mutate("skip_self_scrape")}
                    >
                      不下载，自行刮削
                    </Button>
                  </>
                )}
              </div>
            </div>
          )}

          {/* 非会员 / 状态未知分支 */}
          {effectiveShareUrl && quark.is_vip !== true && (
            <div className="rounded-card border border-caution-line/80 bg-caution-soft/20 p-4 space-y-3">
              <div className="space-y-1">
                <p className="text-sm font-semibold text-ink">
                  {quark.is_vip === false
                    ? "提示：当前夸克账号非会员，下载大体积图片包可能较慢"
                    : "请选择种子数据包下载方式"}
                </p>
                <p className="text-xs leading-5 text-ink-soft">
                  {inspection
                    ? `夸克非会员下载会受限速影响：仅下元数据小包约需 ${formatEta(inspection.estimates.metadata_non_vip_seconds)}；下载全量包（含图片）约需 ${formatEta(inspection.estimates.full_non_vip_seconds)}（后台支持断点续传）。你可以按需选择以下方案：`
                    : "非会员下载大体积图片包会受到夸克限速影响，建议优先仅下载体积很小的目录元数据包，或选择后续下载 / 自行刮削。"}
                </p>
              </div>

              <div className="grid gap-2 sm:grid-cols-2">
                <Button
                  type="button"
                  loading={startMut.isPending}
                  disabled={startMut.isPending}
                  onClick={() => startMut.mutate("metadata_only")}
                >
                  <DownloadIcon className="size-3.5" />
                  仅先下元数据小包（推荐·快）
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  loading={startMut.isPending}
                  disabled={startMut.isPending}
                  onClick={() => startMut.mutate("full")}
                >
                  <DownloadIcon className="size-3.5" />
                  立即全量下载（慢·断点续传）
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  disabled={decisionMut.isPending}
                  onClick={() => decisionMut.mutate("defer")}
                >
                  <ClockIcon className="size-3.5" />
                  后续再下载
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  disabled={decisionMut.isPending}
                  onClick={() => decisionMut.mutate("skip_self_scrape")}
                >
                  <CheckCircleIcon className="size-3.5" />
                  不下载，自行刮削
                </Button>
              </div>
            </div>
          )}

          {/* 尚未填链接但在开箱引导中仍需允许直接自行刮削 */}
          {!effectiveShareUrl && variant === "wizard" && (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="secondary"
                disabled={decisionMut.isPending}
                onClick={() => decisionMut.mutate("defer")}
              >
                后续再配置下载
              </Button>
              <Button
                type="button"
                variant="ghost"
                disabled={decisionMut.isPending}
                onClick={() => decisionMut.mutate("skip_self_scrape")}
              >
                不下载，直接自行刮削
              </Button>
            </div>
          )}
        </div>
      )}

      {qrOpen && (
        <QuarkQrLoginModal
          adapterMode={quark?.adapter_mode}
          onClose={() => setQrOpen(false)}
          onSuccess={(msg) => {
            toast.success("夸克账号已连接", msg);
            setAutoInspectedKey("");
          }}
        />
      )}
      {confirmLogout && (
        <ConfirmModal
          title="确认退出当前夸克网盘账号？"
          confirmLabel="确认退出并清除凭据"
          tone="danger"
          pending={logoutMut.isPending}
          error={(logoutMut.error as Error | null)?.message}
          onClose={() => setConfirmLogout(false)}
          onConfirm={() => logoutMut.mutate()}
        >
          将立即清除本机已保存的夸克登录 Cookie 并尝试注销网页会话，不会删除夸克网盘中的任何文件。
        </ConfirmModal>
      )}
    </div>
  );

  if (variant === "settings") {
    return (
      <Card
        title="夸克云端种子数据包"
        desc="从固定夸克公开分享文件夹快速拉取脱敏目录元数据包与全量预缓存图片包，支持会员高速下载与断点续传。"
        action={
          status.decision === "skipped_self_scrape" || status.decision === "deferred" ? (
            <Badge tone="warning">
              {status.decision === "deferred" ? "已延后下载" : "当前为自行刮削模式"}
            </Badge>
          ) : status.decision === "completed" ? (
            <Badge tone="success" dot>
              已导入完成
            </Badge>
          ) : null
        }
      >
        {content}
      </Card>
    );
  }

  return (
    <div className="mb-4 rounded-card border border-accent-line/60 bg-fill/25 p-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-ink">
              开箱极速初始化（夸克云端种子数据包）
            </h3>
            {status.decision === "deferred" && <Badge tone="warning">已延后 · 可随时恢复</Badge>}
            {status.decision === "partial_metadata_only" && (
              <Badge tone="info">元数据已就绪 · 可补图片包</Badge>
            )}
          </div>
          <p className="mt-0.5 text-xs text-ink-faint">
            扫码登录夸克即可直接下载已整理脱敏的源数据与本地图片包，避免新装机耗时全网刮削与额外流量消耗。
          </p>
        </div>
      </div>
      {content}
    </div>
  );
}
