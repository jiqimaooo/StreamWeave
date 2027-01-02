import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, getToken } from "../lib/api";
import { formatDateTime, formatShortTime } from "../lib/format";
import {
  Alert,
  Badge,
  Button,
  Card,
  ConfirmModal,
  Field,
  fieldClassLg,
  IconChip,
  LoadingState,
  Segmented,
  StatusDot,
} from "./ui";
import {
  CheckCircleIcon,
  CloudIcon,
  DownloadIcon,
  ExternalLinkIcon,
  RefreshIcon,
  ShieldIcon,
  SpinnerIcon,
} from "./icons";
import { useToast } from "./Toast";

type BuildInfo = {
  version: string;
  base_version: string;
  git_sha: string;
  short_sha: string;
  build_time: string;
  build_source: string;
  install_mode: "prebuilt" | "source" | string;
  image_registry: string;
  image_tag: string;
  github_repo: string;
};

type RemoteReleaseInfo = {
  channel: string;
  version: string;
  tag: string;
  git_sha: string;
  short_sha: string;
  build_time: string;
  release_name: string;
  release_notes: string;
  release_url: string;
  prebuilt_available: boolean;
  available_tags: string[];
};

type UpdaterProbe = {
  enabled: boolean;
  reachable: boolean;
  can_self_update: boolean;
  busy: boolean;
  reason?: string | null;
};

type UpdateCheckResponse = {
  channel: "main" | "stable";
  current: BuildInfo;
  latest: RemoteReleaseInfo | null;
  update_available: boolean;
  checked_at: string;
  check_error: string | null;
  updater: UpdaterProbe;
};

type RollbackInfo = {
  available: boolean;
  saved_at?: string | null;
  install_mode?: string | null;
  image_tag?: string | null;
  git_head?: string | null;
  services?: string[];
};

type UpdaterStatusResponse = {
  job_id: string | null;
  action: "apply" | "rollback" | null;
  status: "idle" | "running" | "succeeded" | "failed" | "rolled_back";
  phase: string;
  message: string;
  mode: string | null;
  target_tag: string | null;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  result_version: string | null;
  result_git_sha: string | null;
  logs: string[];
  busy: boolean;
  updater_reachable?: boolean;
  updater_enabled?: boolean;
  rollback?: RollbackInfo;
};

const APPLY_PHASES: Array<{ key: string; label: string }> = [
  { key: "preflight", label: "预检备份" },
  { key: "pull", label: "拉取更新" },
  { key: "migrate", label: "数据迁移" },
  { key: "recreate", label: "重启服务" },
  { key: "healthcheck", label: "健康检查" },
];

function phaseStepIndex(phase: string): number {
  switch (phase) {
    case "preflight":
      return 0;
    case "pull":
    case "source_sync":
    case "build":
      return 1;
    case "migrate":
      return 2;
    case "recreate":
    case "rollback":
      return 3;
    case "healthcheck":
      return 4;
    case "completed":
      return 5;
    default:
      return -1;
  }
}

export function SystemUpdatePanel() {
  const client = useQueryClient();
  const toast = useToast();
  const [channel, setChannel] = useState<"auto" | "main" | "stable">("auto");
  const [selectedTag, setSelectedTag] = useState<string>("");
  const [confirmApplyOpen, setConfirmApplyOpen] = useState(false);
  const [confirmRollbackOpen, setConfirmRollbackOpen] = useState(false);
  const [logsExpanded, setLogsExpanded] = useState(false);
  const [trackingJobId, setTrackingJobId] = useState<string | null>(null);
  const [reconnectingSince, setReconnectingSince] = useState<number | null>(null);
  const [reconnectElapsedSec, setReconnectElapsedSec] = useState(0);
  const [liveStatus, setLiveStatus] = useState<UpdaterStatusResponse | null>(null);
  const prevJobFinishedRef = useRef<string | null>(null);

  const checkQuery = useQuery({
    queryKey: ["system-update-check", channel],
    queryFn: () =>
      api<UpdateCheckResponse>(
        `/api/v1/system/update/check?channel=${encodeURIComponent(channel)}`,
      ),
    staleTime: 60_000,
  });

  const forceCheck = useMutation({
    mutationFn: () =>
      api<UpdateCheckResponse>(
        `/api/v1/system/update/check?force=true&channel=${encodeURIComponent(channel)}`,
      ),
    onSuccess: (data) => {
      client.setQueryData(["system-update-check", channel], data);
      client.invalidateQueries({ queryKey: ["global-summary"] });
      if (data.check_error) {
        toast.error("检查更新遇到问题", data.check_error);
      } else if (data.update_available) {
        toast.success("发现可用新版本", `最新版本：${data.latest?.version || data.latest?.tag}`);
      } else {
        toast.success("当前已是最新版本");
      }
    },
    onError: (err: Error) => toast.error("检查更新失败", err.message),
  });

  const statusQuery = useQuery({
    queryKey: ["system-update-status"],
    queryFn: () => api<UpdaterStatusResponse>("/api/v1/system/update/status"),
    staleTime: 5_000,
  });

  const effectiveStatus = liveStatus ?? statusQuery.data ?? null;
  const isTrackingActive = Boolean(
    trackingJobId || effectiveStatus?.busy || effectiveStatus?.status === "running",
  );

  // Sync default selected tag when check data loads
  useEffect(() => {
    const latestTag = checkQuery.data?.latest?.tag || checkQuery.data?.current?.image_tag || "latest";
    if (!selectedTag && latestTag) {
      setSelectedTag(latestTag);
    }
  }, [checkQuery.data?.latest?.tag, checkQuery.data?.current?.image_tag, selectedTag]);

  // Resilient polling loop while an update/rollback is active; tolerates 502/network drops during API/Web restart
  useEffect(() => {
    if (!isTrackingActive) {
      setReconnectingSince(null);
      setReconnectElapsedSec(0);
      return;
    }

    let cancelled = false;
    let timerId: number | null = null;

    const pollOnce = async () => {
      if (cancelled) return;
      try {
        const token = getToken();
        const res = await fetch("/api/v1/system/update/status", {
          headers: token ? { Authorization: `Bearer ${token}` } : {},
          cache: "no-store",
        });
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}`);
        }
        const data = (await res.json()) as UpdaterStatusResponse;
        if (cancelled) return;
        setReconnectingSince(null);
        setReconnectElapsedSec(0);
        setLiveStatus(data);
        client.setQueryData(["system-update-status"], data);

        if (data.status === "running" || data.busy) {
          timerId = window.setTimeout(pollOnce, 2200);
        } else {
          setTrackingJobId(null);
          if (data.job_id && prevJobFinishedRef.current !== data.job_id) {
            prevJobFinishedRef.current = data.job_id;
            client.invalidateQueries({ queryKey: ["system-update-check"] });
            client.invalidateQueries({ queryKey: ["global-summary"] });
            client.invalidateQueries({ queryKey: ["settings"] });
            if (data.status === "succeeded") {
              toast.success(
                data.action === "rollback" ? "版本回滚完成" : "系统在线更新完成",
                "建议刷新浏览器页面以加载最新前端资源。",
              );
            } else if (data.status === "rolled_back") {
              toast.error("新版本启动失败，已自动回滚", data.error || data.message);
            } else if (data.status === "failed") {
              toast.error(
                data.action === "rollback" ? "版本回滚失败" : "在线更新失败",
                data.error || data.message,
              );
            }
          }
        }
      } catch {
        if (cancelled) return;
        setReconnectingSince((prev) => prev ?? Date.now());
        timerId = window.setTimeout(pollOnce, 2500);
      }
    };

    timerId = window.setTimeout(pollOnce, 1500);
    return () => {
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [isTrackingActive, client, toast]);

  useEffect(() => {
    if (!reconnectingSince) return;
    const id = window.setInterval(() => {
      setReconnectElapsedSec(Math.max(1, Math.floor((Date.now() - reconnectingSince) / 1000)));
    }, 1000);
    return () => window.clearInterval(id);
  }, [reconnectingSince]);

  const applyMutation = useMutation({
    mutationFn: () =>
      api<UpdaterStatusResponse>("/api/v1/system/update/apply", {
        method: "POST",
        body: JSON.stringify({
          target_tag: selectedTag || checkQuery.data?.latest?.tag || "latest",
        }),
      }),
    onSuccess: (res) => {
      setConfirmApplyOpen(false);
      setLiveStatus(res);
      setTrackingJobId(res.job_id || "active");
      setLogsExpanded(true);
      client.setQueryData(["system-update-status"], res);
      toast.success("已启动在线更新", "更新过程中页面可能会短暂重连，请勿关闭服务器。");
    },
    onError: (err: Error) => toast.error("无法启动在线更新", err.message),
  });

  const rollbackMutation = useMutation({
    mutationFn: () =>
      api<UpdaterStatusResponse>("/api/v1/system/update/rollback", {
        method: "POST",
      }),
    onSuccess: (res) => {
      setConfirmRollbackOpen(false);
      setLiveStatus(res);
      setTrackingJobId(res.job_id || "rollback");
      setLogsExpanded(true);
      client.setQueryData(["system-update-status"], res);
      toast.success("已启动版本回滚", "正在恢复上一版本容器与配置…");
    },
    onError: (err: Error) => toast.error("无法启动版本回滚", err.message),
  });

  const copyCommand = async (cmd: string) => {
    try {
      await navigator.clipboard.writeText(cmd);
      toast.success("已复制命令到剪贴板");
    } catch {
      toast.error("复制失败，请手动选中复制");
    }
  };

  const checkData = checkQuery.data;
  const current = checkData?.current;
  const latest = checkData?.latest;
  const updater = checkData?.updater;

  const availableTags = useMemo(() => {
    const set = new Set<string>();
    if (latest?.tag) set.add(latest.tag);
    for (const t of latest?.available_tags ?? []) {
      if (t) set.add(t);
    }
    if (current?.image_tag) set.add(current.image_tag);
    if (set.size === 0) set.add("latest");
    return Array.from(set);
  }, [latest, current]);

  const targetTagToApply = selectedTag || latest?.tag || current?.image_tag || "latest";
  const cliUpdateCmd =
    current?.install_mode === "source"
      ? "./scripts/update.sh"
      : `./scripts/update.sh --tag ${targetTagToApply}`;

  if (checkQuery.isLoading && !checkData) {
    return <LoadingState label="正在检查 StreamWeave 版本与更新状态…" />;
  }

  const activeStepIdx = effectiveStatus ? phaseStepIndex(effectiveStatus.phase) : -1;
  const showProgressCard = Boolean(
    reconnectingSince ||
      (effectiveStatus &&
        effectiveStatus.status !== "idle" &&
        (effectiveStatus.job_id || effectiveStatus.logs.length > 0)),
  );

  return (
    <div className="space-y-4">
      {/* 顶部版本态势横幅 */}
      <div
        className={`sw-card flex flex-wrap items-center justify-between gap-4 p-4 sm:p-5 ${
          checkData?.update_available
            ? "border-accent-line bg-accent-soft/35"
            : "border-line bg-surface"
        }`}
      >
        <div className="flex min-w-0 items-start gap-3">
          <IconChip tone={checkData?.update_available ? "accent" : "default"}>
            {checkData?.update_available ? (
              <DownloadIcon className="size-5" />
            ) : (
              <CheckCircleIcon className="size-5" />
            )}
          </IconChip>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-semibold text-ink">
                {checkData?.update_available
                  ? `发现新版本：${latest?.version || latest?.tag}`
                  : "当前版本与更新通道"}
              </h2>
              <Badge tone={checkData?.update_available ? "accent" : "success"} dot>
                {checkData?.update_available ? "可升级" : "已是最新"}
              </Badge>
              {current && (
                <Badge tone={current.install_mode === "prebuilt" ? "info" : "outline"}>
                  {current.install_mode === "prebuilt" ? "GitHub 预构建镜像" : "本地源码构建"}
                </Badge>
              )}
            </div>
            <p className="mt-1 text-xs leading-5 text-ink-soft">
              当前运行 <span className="font-mono font-medium text-ink">{current?.version || "1.0.0"}</span>
              {current?.short_sha ? (
                <>
                  {" "}
                  (<span className="font-mono">{current.short_sha}</span>)
                </>
              ) : null}
              {checkData?.checked_at ? ` · 上次检查于 ${formatShortTime(checkData.checked_at)}` : ""}
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Segmented
            value={channel}
            label="更新通道"
            size="sm"
            onChange={(val) => {
              setChannel(val as "auto" | "main" | "stable");
              setSelectedTag("");
            }}
            options={[
              { value: "auto", label: "自动" },
              { value: "main", label: "最新构建" },
              { value: "stable", label: "正式版" },
            ]}
          />
          <Button
            type="button"
            variant="outline"
            size="sm"
            loading={forceCheck.isPending || checkQuery.isFetching}
            disabled={forceCheck.isPending || isTrackingActive}
            onClick={() => forceCheck.mutate()}
          >
            <RefreshIcon className="size-3.5" />
            检查更新
          </Button>
        </div>
      </div>

      {/* 实时升级 / 重连进度卡片 */}
      {showProgressCard && (
        <Card
          title={
            effectiveStatus?.action === "rollback"
              ? "版本回滚进度"
              : "在线更新执行进度"
          }
          desc={
            reconnectingSince
              ? `API / 前端容器正在切换重启，页面正在自动重连（已等待 ${reconnectElapsedSec} 秒）…`
              : effectiveStatus?.message || "正在处理更新任务…"
          }
          action={
            effectiveStatus?.status === "succeeded" ? (
              <Button type="button" size="sm" onClick={() => window.location.reload()}>
                <RefreshIcon className="size-3.5" />
                刷新加载新版页面
              </Button>
            ) : undefined
          }
        >
          <div className="space-y-4">
            {reconnectingSince && (
              <Alert tone="info">
                <div className="flex items-center gap-2">
                  <SpinnerIcon className="size-4 shrink-0" />
                  <span>
                    正在无缝重启 API 与 Web 容器（数据库与 Emby 保持运行不受影响），已等待{" "}
                    <strong className="sw-num">{reconnectElapsedSec}s</strong>，恢复后会自动显示最终结果…
                  </span>
                </div>
              </Alert>
            )}

            {effectiveStatus?.action !== "rollback" && (
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
                {APPLY_PHASES.map((step, idx) => {
                  const done =
                    effectiveStatus?.status === "succeeded" ||
                    (activeStepIdx > idx && effectiveStatus?.status !== "failed");
                  const active =
                    (effectiveStatus?.status === "running" || Boolean(reconnectingSince)) &&
                    activeStepIdx === idx;
                  const failed =
                    (effectiveStatus?.status === "failed" ||
                      effectiveStatus?.status === "rolled_back") &&
                    activeStepIdx === idx;
                  return (
                    <div
                      key={step.key}
                      className={`rounded-field border px-3 py-2 text-xs transition ${
                        failed
                          ? "border-critical-line bg-critical-soft text-critical-ink"
                          : done
                            ? "border-positive-line bg-positive-soft/70 text-positive-ink"
                            : active
                              ? "border-accent-line bg-accent-soft text-accent-ink"
                              : "border-line bg-fill/40 text-ink-faint"
                      }`}
                    >
                      <div className="flex items-center gap-1.5 font-medium">
                        {active ? (
                          <SpinnerIcon className="size-3.5 shrink-0" />
                        ) : (
                          <StatusDot
                            tone={failed ? "danger" : done ? "success" : "default"}
                          />
                        )}
                        <span className="truncate">{step.label}</span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {effectiveStatus?.status === "succeeded" && (
              <Alert tone="success">
                {effectiveStatus.message}
                {effectiveStatus.result_version ? (
                  <>
                    {" "}
                    当前运行版本：<code className="font-mono font-semibold">{effectiveStatus.result_version}</code>
                  </>
                ) : null}
              </Alert>
            )}

            {(effectiveStatus?.status === "failed" ||
              effectiveStatus?.status === "rolled_back") && (
              <Alert tone="danger">
                {effectiveStatus.error || effectiveStatus.message}
              </Alert>
            )}

            {effectiveStatus && effectiveStatus.logs.length > 0 && (
              <div>
                <button
                  type="button"
                  onClick={() => setLogsExpanded((v) => !v)}
                  className="sw-focus text-xs font-medium text-accent-ink underline underline-offset-2"
                >
                  {logsExpanded
                    ? "收起执行日志"
                    : `展开执行日志（${effectiveStatus.logs.length} 行）`}
                </button>
                {logsExpanded && (
                  <pre className="mt-2 max-h-60 overflow-auto rounded-field border border-line bg-canvas p-3 font-mono text-2xs leading-5 text-ink-soft">
                    {effectiveStatus.logs.join("\n")}
                  </pre>
                )}
              </div>
            )}
          </div>
        </Card>
      )}

      {/* 版本详情与一键升级卡片 */}
      <Card
        title="版本详情与在线升级"
        desc="升级时仅更新业务容器并执行数据库迁移，PostgreSQL、Redis、Emby 与你的个人网盘数据均不受影响。"
      >
        <div className="space-y-4">
          {checkData?.check_error && <Alert tone="warning">{checkData.check_error}</Alert>}

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="rounded-card border border-line bg-fill/35 p-3.5">
              <div className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">
                当前运行版本
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-2">
                <span className="font-mono text-base font-semibold text-ink">
                  {current?.version || "1.0.0"}
                </span>
                {current?.short_sha && (
                  <Badge tone="outline" className="font-mono">
                    {current.short_sha}
                  </Badge>
                )}
              </div>
              <dl className="mt-2.5 space-y-1 text-xs text-ink-soft">
                <div className="flex justify-between gap-2">
                  <dt className="text-ink-faint">镜像标签</dt>
                  <dd className="font-mono text-ink">{current?.image_tag || "latest"}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-ink-faint">构建时间</dt>
                  <dd className="text-ink">
                    {current?.build_time ? formatDateTime(current.build_time) : "本地开发/未注入"}
                  </dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-ink-faint">在线更新器</dt>
                  <dd>
                    <Badge
                      tone={updater?.can_self_update ? "success" : updater?.enabled ? "warning" : "outline"}
                      dot
                    >
                      {updater?.can_self_update
                        ? "已就绪 (sw-updater)"
                        : updater?.enabled
                          ? "未连接"
                          : "未启用"}
                    </Badge>
                  </dd>
                </div>
              </dl>
            </div>

            <div className="rounded-card border border-line bg-fill/35 p-3.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">
                  GitHub 远程最新（{checkData?.channel === "stable" ? "正式版" : "main 自动构建"}）
                </span>
                {latest?.release_url && (
                  <a
                    href={latest.release_url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-2xs font-medium text-accent-ink hover:underline"
                  >
                    查看 Release
                    <ExternalLinkIcon className="size-3" />
                  </a>
                )}
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-2">
                <span className="font-mono text-base font-semibold text-ink">
                  {latest?.version || "暂无发布记录"}
                </span>
                {latest?.short_sha && (
                  <Badge tone="outline" className="font-mono">
                    {latest.short_sha}
                  </Badge>
                )}
                {latest && (
                  <Badge tone={latest.prebuilt_available ? "success" : "warning"}>
                    {latest.prebuilt_available ? "含预构建镜像" : "仅源码提交"}
                  </Badge>
                )}
              </div>
              <dl className="mt-2.5 space-y-1 text-xs text-ink-soft">
                <div className="flex justify-between gap-2">
                  <dt className="text-ink-faint">发布标签</dt>
                  <dd className="font-mono text-ink">{latest?.tag || "—"}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-ink-faint">发布时间</dt>
                  <dd className="text-ink">
                    {latest?.build_time ? formatDateTime(latest.build_time) : "—"}
                  </dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-ink-faint">仓库来源</dt>
                  <dd className="truncate font-mono text-ink">{current?.github_repo || "jiqimaooo/StreamWeave"}</dd>
                </div>
              </dl>
            </div>
          </div>

          {latest?.release_notes && (
            <div className="rounded-card border border-line bg-canvas/70 p-3.5">
              <div className="text-xs font-medium text-ink">版本更新说明</div>
              <pre className="mt-1.5 max-h-48 overflow-auto whitespace-pre-wrap font-sans text-xs leading-5 text-ink-soft">
                {latest.release_notes}
              </pre>
            </div>
          )}

          {/* 操作区：支持方案 B 一键后台升级，并在未启用 sw-updater 时优雅降级为宿主机 CLI 命令 */}
          <div className="flex flex-wrap items-end justify-between gap-3 border-t border-line pt-4">
            <Field label="目标版本标签" htmlFor="update-target-tag" className="min-w-[12rem] flex-1 sm:max-w-xs">
              <select
                id="update-target-tag"
                value={targetTagToApply}
                onChange={(e) => setSelectedTag(e.target.value)}
                disabled={isTrackingActive}
                className={fieldClassLg}
              >
                {availableTags.map((tag) => (
                  <option key={tag} value={tag}>
                    {tag === "latest" ? "latest（跟随 main 最新自动构建）" : tag}
                  </option>
                ))}
              </select>
            </Field>

            {updater?.can_self_update ? (
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  disabled={isTrackingActive || applyMutation.isPending}
                  loading={applyMutation.isPending}
                  onClick={() => setConfirmApplyOpen(true)}
                >
                  <CloudIcon className="size-4" />
                  {checkData?.update_available ? "立即在线更新" : "重新拉取 / 切换此版本"}
                </Button>
              </div>
            ) : (
              <Button
                type="button"
                variant="secondary"
                onClick={() => void copyCommand(cliUpdateCmd)}
              >
                复制宿主机更新命令
              </Button>
            )}
          </div>

          {!updater?.can_self_update && (
            <Alert tone="info">
              <div className="space-y-1.5">
                <p>{updater?.reason || "当前实例未启用后台隔离更新服务（sw-updater）。"}</p>
                <p>
                  你可以在服务器项目目录执行{" "}
                  <code className="rounded bg-surface px-1.5 py-0.5 font-mono font-semibold text-ink">
                    {cliUpdateCmd}
                  </code>{" "}
                  一键升级；或重新运行 <code className="font-mono">./scripts/install.sh</code> 勾选启用「后台一键在线更新」服务。
                </p>
              </div>
            </Alert>
          )}
        </div>
      </Card>

      {/* 回滚卡片 */}
      {effectiveStatus?.rollback?.available && (
        <Card
          title="版本回滚保护"
          desc="每次在线更新前系统会自动保存原容器镜像与配置快照，升级异常时可随时一键回退。"
        >
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="space-y-1 text-xs text-ink-soft">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium text-ink">可用回滚点</span>
                <Badge tone="outline" className="font-mono">
                  {effectiveStatus.rollback.image_tag || "previous"}
                </Badge>
                {effectiveStatus.rollback.install_mode && (
                  <Badge tone="outline">{effectiveStatus.rollback.install_mode}</Badge>
                )}
              </div>
              <p className="text-ink-faint">
                保存时间：{formatDateTime(effectiveStatus.rollback.saved_at)}
              </p>
            </div>
            {updater?.can_self_update ? (
              <Button
                type="button"
                variant="outline"
                disabled={isTrackingActive || rollbackMutation.isPending}
                loading={rollbackMutation.isPending}
                onClick={() => setConfirmRollbackOpen(true)}
              >
                <ShieldIcon className="size-3.5" />
                回滚至上一版本
              </Button>
            ) : (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => void copyCommand("./scripts/update.sh --rollback")}
              >
                复制回滚命令
              </Button>
            )}
          </div>
        </Card>
      )}

      {confirmApplyOpen && (
        <ConfirmModal
          title="确认开始在线更新 StreamWeave？"
          confirmLabel="确认并开始更新"
          pending={applyMutation.isPending}
          error={(applyMutation.error as Error | null)?.message}
          onClose={() => setConfirmApplyOpen(false)}
          onConfirm={() => applyMutation.mutate()}
        >
          系统将通过内网隔离更新服务（<code>sw-updater</code>）自动执行：
          <ol className="mt-2 list-decimal space-y-1 pl-5 text-xs text-ink-soft">
            <li>保存当前版本镜像与配置回滚快照；</li>
            <li>
              {current?.install_mode === "source"
                ? "拉取最新源码并在本地重新构建业务镜像；"
                : `从 GHCR 拉取目标版本（${targetTagToApply}）预构建镜像；`}
            </li>
            <li>自动运行数据库结构迁移，并平滑重启 Worker / API / Web 容器；</li>
            <li>PostgreSQL、Redis、Emby 与 OpenList 保持运行不受影响，期间页面将短暂自动重连约 5–15 秒。</li>
          </ol>
        </ConfirmModal>
      )}

      {confirmRollbackOpen && (
        <ConfirmModal
          title="确认回滚至升级前的上一版本？"
          confirmLabel="确认回滚"
          tone="danger"
          pending={rollbackMutation.isPending}
          error={(rollbackMutation.error as Error | null)?.message}
          onClose={() => setConfirmRollbackOpen(false)}
          onConfirm={() => rollbackMutation.mutate()}
        >
          回滚将把业务容器（Worker / API / Web）恢复至{" "}
          <strong>{formatDateTime(effectiveStatus?.rollback?.saved_at)}</strong>{" "}
          保存的旧版镜像与配置，不会删除数据库或媒体库文件。回滚期间页面会短暂重连。
        </ConfirmModal>
      )}
    </div>
  );
}
