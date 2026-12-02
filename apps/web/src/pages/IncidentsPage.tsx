import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Badge,
  Button,
  Card,
  ConfirmModal,
  EmptyState,
  fieldClass,
  LoadingState,
  Modal,
  PageHeader,
  Segmented,
} from "../components/ui";
import { InboxIcon, RefreshIcon } from "../components/icons";
import {
  notificationChannelLabels,
  NotificationSettingsModal,
  type ChannelType,
  type NotificationSettings,
} from "../components/NotificationSettingsModal";
import { useToast } from "../components/Toast";
import { api } from "../lib/api";
import { formatShortTime, isSafeInternalPath } from "../lib/format";
import { navigate } from "../lib/router";

type Incident = {
  id: string;
  kind: string;
  severity: string;
  title: string;
  message: string;
  status: string;
  action_path: string | null;
  occurrences: number;
  first_seen_at: string;
  last_seen_at: string;
  notification_status: string | null;
  notification_error: string | null;
};

const kindLabels: Record<string, string> = {
  task_failure: "任务执行",
  task_failed: "任务执行",
  task_interrupted: "任务中断",
  resource_found: "资源已找到",
  watchlist_found: "资源已找到",
  playback_health: "播放健康",
  playback_repair: "播放修复",
  catalog_failure: "补库停止",
  directory_conflict: "目录冲突",
  directory: "目录冲突",
  publication_failed: "目录发布",
  worker_offline: "后台运行",
  quark_auth: "夸克凭据过期",
};

const kindFilterOptions = [
  { value: "", label: "全部类型" },
  { value: "quark_auth", label: "夸克凭据过期" },
  { value: "task_failure", label: "任务执行" },
  { value: "playback_health", label: "播放健康" },
  { value: "playback_repair", label: "播放修复" },
  { value: "catalog_failure", label: "补库停止" },
  { value: "directory_conflict", label: "目录冲突" },
  { value: "publication_failed", label: "目录发布" },
  { value: "resource_found", label: "资源已找到" },
];

export default function IncidentsPage({ embedded = false }: { embedded?: boolean } = {}) {
  const client = useQueryClient();
  const toast = useToast();
  const [status, setStatus] = useState("open");
  const [kind, setKind] = useState("");
  const [severity, setSeverity] = useState("");
  const [offset, setOffset] = useState(0);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [resolveTarget, setResolveTarget] = useState<Incident | null>(null);
  const [confirmBatchResolve, setConfirmBatchResolve] = useState<"selected" | "all_open" | null>(null);

  const incidents = useQuery({
    queryKey: ["incidents", status, kind, severity, offset],
    queryFn: () => {
      const params = new URLSearchParams({
        status,
        offset: String(offset),
        limit: "30",
      });
      if (kind) params.set("kind", kind);
      if (severity) params.set("severity", severity);
      return api<{ items: Incident[]; total: number; open_count: number }>(
        `/api/v1/incidents?${params}`,
      );
    },
    refetchInterval: 30_000,
  });

  const settings = useQuery({
    queryKey: ["incident-notifications"],
    queryFn: () => api<NotificationSettings>("/api/v1/incidents/notifications"),
  });

  const refresh = () => {
    client.invalidateQueries({ queryKey: ["incidents"] });
    client.invalidateQueries({ queryKey: ["global-summary"] });
  };

  const action = useMutation({
    mutationFn: ({ id, action }: { id: string; action: "acknowledge" | "resolve" | "retry-notification" }) =>
      api(`/api/v1/incidents/${id}/${action}`, { method: "POST" }),
    onSuccess: (_, variables) => {
      setResolveTarget(null);
      setSelectedIds((prev) => prev.filter((item) => item !== variables.id));
      toast.success(
        variables.action === "resolve"
          ? "已移入已解决"
          : variables.action === "retry-notification"
            ? "已重新安排通知发送"
            : "已标记为处理中",
      );
      refresh();
    },
    onError: (err: Error) => toast.error("操作失败", err.message),
  });

  const batchAction = useMutation({
    mutationFn: (payload: { action: "acknowledge" | "resolve"; ids?: string[]; all_open?: boolean }) =>
      api<{ updated: number }>("/api/v1/incidents/batch", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    onSuccess: (res, vars) => {
      setConfirmBatchResolve(null);
      setSelectedIds([]);
      toast.success(
        vars.action === "resolve"
          ? `已批量标记 ${res.updated} 条异常为已解决`
          : `已批量将 ${res.updated} 条异常标记为处理中`,
      );
      refresh();
    },
    onError: (err: Error) => toast.error("批量操作失败", err.message),
  });

  const rows = incidents.data?.items || [];
  const selectableRows = rows.filter((row) => row.status !== "resolved");
  const allSelected =
    selectableRows.length > 0 && selectableRows.every((row) => selectedIds.includes(row.id));

  const toggleSelect = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  };

  const toggleSelectAll = () => {
    if (allSelected) {
      setSelectedIds([]);
    } else {
      setSelectedIds(selectableRows.map((row) => row.id));
    }
  };

  const activeChannel = (settings.data?.channel_type as ChannelType) || "webhook";

  return (
    <div>
      {!embedded && (
        <PageHeader
          title="待处理异常"
          desc="把失败原因、重复次数和处理入口放在一起，支持筛选与批量跟进。"
          action={
            <>
              <Button variant="secondary" onClick={refresh}>
                <RefreshIcon className="size-3.5" />
                刷新
              </Button>
              {status === "open" && (incidents.data?.open_count ?? 0) > 0 && (
                <Button
                  variant="secondary"
                  disabled={batchAction.isPending}
                  onClick={() => setConfirmBatchResolve("all_open")}
                >
                  全部标记解决
                </Button>
              )}
              <Button variant="secondary" onClick={() => setSettingsOpen(true)} disabled={!settings.data}>
                通知设置
              </Button>
            </>
          }
        />
      )}

      {embedded && (
        <div className="mb-4 flex flex-wrap items-center justify-end gap-2">
          <Button variant="secondary" size="sm" onClick={refresh}>
            <RefreshIcon className="size-3.5" />
            刷新
          </Button>
          {status === "open" && (incidents.data?.open_count ?? 0) > 0 && (
            <Button
              variant="secondary"
              size="sm"
              disabled={batchAction.isPending}
              onClick={() => setConfirmBatchResolve("all_open")}
            >
              全部标记解决
            </Button>
          )}
          <Button variant="secondary" size="sm" onClick={() => setSettingsOpen(true)} disabled={!settings.data}>
            通知设置
          </Button>
        </div>
      )}

      {settings.error && (
        <div className="mb-4">
          <Alert tone="danger">通知设置读取失败：{settings.error.message}</Alert>
        </div>
      )}

      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Segmented
            value={status}
            label="异常状态"
            onChange={(value) => {
              setStatus(value);
              setOffset(0);
              setSelectedIds([]);
            }}
            options={[
              { value: "open", label: "待处理" },
              { value: "acknowledged", label: "处理中" },
              { value: "resolved", label: "已解决" },
              { value: "all", label: "全部" },
            ]}
          />
          <select
            aria-label="按类型筛选"
            className={`${fieldClass} !min-h-9 w-36 text-xs`}
            value={kind}
            onChange={(e) => {
              setKind(e.target.value);
              setOffset(0);
              setSelectedIds([]);
            }}
          >
            {kindFilterOptions.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
          <select
            aria-label="按级别筛选"
            className={`${fieldClass} !min-h-9 w-28 text-xs`}
            value={severity}
            onChange={(e) => {
              setSeverity(e.target.value);
              setOffset(0);
              setSelectedIds([]);
            }}
          >
            <option value="">全部级别</option>
            <option value="critical">严重</option>
            <option value="error">错误</option>
            <option value="warning">警告</option>
            <option value="info">提示</option>
          </select>
        </div>
        <p className="text-xs text-ink-faint">
          {incidents.data?.open_count ?? "—"} 项待处理 ·{" "}
          {settings.data?.enabled ? `${notificationChannelLabels[activeChannel]}已启用` : "仅站内通知"}
        </p>
      </div>

      {selectedIds.length > 0 && (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-card border border-accent-line bg-accent-soft/50 px-4 py-2.5 text-xs">
          <span className="font-medium text-accent-ink">
            已选择 <span className="sw-num">{selectedIds.length}</span> 条记录
          </span>
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="secondary"
              loading={batchAction.isPending && batchAction.variables?.action === "acknowledge"}
              disabled={batchAction.isPending}
              onClick={() => batchAction.mutate({ action: "acknowledge", ids: selectedIds })}
            >
              批量开始跟进
            </Button>
            <Button
              size="sm"
              disabled={batchAction.isPending}
              onClick={() => setConfirmBatchResolve("selected")}
            >
              批量标记解决
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setSelectedIds([])}>
              取消选择
            </Button>
          </div>
        </div>
      )}

      <Card bodyClassName="p-0">
        {incidents.isLoading ? (
          <div className="px-5">
            <LoadingState />
          </div>
        ) : incidents.error ? (
          <div className="p-4">
            <Alert tone="danger">{incidents.error.message}</Alert>
            <Button variant="secondary" className="mt-3" onClick={() => incidents.refetch()}>
              重新加载
            </Button>
          </div>
        ) : rows.length ? (
          <>
            {selectableRows.length > 0 && (
              <div className="flex items-center gap-2.5 border-b border-line bg-fill/40 px-4 py-2.5 text-xs text-ink-soft sm:px-5">
                <label className="inline-flex cursor-pointer items-center gap-2">
                  <input
                    type="checkbox"
                    className="accent-accent"
                    checked={allSelected}
                    onChange={toggleSelectAll}
                  />
                  全选本页未解决项（{selectableRows.length}）
                </label>
              </div>
            )}
            <div className="divide-y divide-line">
              {rows.map((incident) => {
                const selectable = incident.status !== "resolved";
                const checked = selectedIds.includes(incident.id);
                return (
                  <article key={incident.id} className="p-4 sm:p-5">
                    <div className="flex flex-wrap items-center gap-2">
                      {selectable && (
                        <input
                          type="checkbox"
                          className="accent-accent"
                          aria-label={`选择异常 ${incident.title}`}
                          checked={checked}
                          onChange={() => toggleSelect(incident.id)}
                        />
                      )}
                      <Badge
                        tone={
                          ["critical", "error"].includes(incident.severity)
                            ? "danger"
                            : incident.severity === "warning"
                              ? "warning"
                              : "info"
                        }
                      >
                        {kindLabels[incident.kind] || "系统事件"}
                      </Badge>
                      <h2 className="text-sm font-semibold text-ink">{incident.title}</h2>
                      <span className="ml-auto text-2xs text-ink-faint">
                        {incident.status === "resolved"
                          ? "已解决"
                          : incident.status === "acknowledged"
                            ? "处理中"
                            : "待处理"}
                      </span>
                    </div>
                    <p className="mt-3 whitespace-pre-wrap break-words text-sm leading-6 text-ink-soft">
                      {incident.message}
                    </p>
                    <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-2xs text-ink-faint">
                      <span>首次 {formatShortTime(incident.first_seen_at)}</span>
                      <span>最近 {formatShortTime(incident.last_seen_at)}</span>
                      <span>累计 {incident.occurrences} 次</span>
                      {incident.notification_status === "sent" && <span>已发送通知</span>}
                    </div>
                    {incident.notification_error && (
                      <p className="mt-2 text-xs text-caution-ink">
                        通知发送失败：{incident.notification_error}
                      </p>
                    )}
                    <div className="mt-4 flex flex-wrap gap-2">
                      {isSafeInternalPath(incident.action_path) && (
                        <Button size="sm" onClick={() => navigate(incident.action_path!)}>
                          前往处理
                        </Button>
                      )}
                      {incident.status === "open" && incident.notification_status === "failed" && (
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={action.isPending || !settings.data?.enabled}
                          onClick={() => action.mutate({ id: incident.id, action: "retry-notification" })}
                        >
                          重试通知
                        </Button>
                      )}
                      {incident.status === "open" && (
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={action.isPending}
                          onClick={() => action.mutate({ id: incident.id, action: "acknowledge" })}
                        >
                          开始跟进
                        </Button>
                      )}
                      {incident.status !== "resolved" && (
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={action.isPending}
                          onClick={() => {
                            action.reset();
                            setResolveTarget(incident);
                          }}
                        >
                          标记解决
                        </Button>
                      )}
                    </div>
                  </article>
                );
              })}
            </div>
            <div className="flex items-center justify-between gap-3 border-t border-line px-4 py-3">
              <span className="text-xs text-ink-faint">
                共 {incidents.data?.total ?? 0} 项 · 第 {Math.floor(offset / 30) + 1} 页
              </span>
              <div className="flex gap-2">
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={!offset}
                  onClick={() => {
                    setOffset(Math.max(0, offset - 30));
                    setSelectedIds([]);
                  }}
                >
                  上一页
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={offset + 30 >= (incidents.data?.total ?? 0)}
                  onClick={() => {
                    setOffset(offset + 30);
                    setSelectedIds([]);
                  }}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        ) : (
          <EmptyState
            icon={<InboxIcon className="size-5" />}
            title={status === "open" && !kind && !severity ? "没有待处理异常" : "当前筛选条件下暂无记录"}
            desc="后台任务、夸克凭据过期、资源查找和目录发布的新事件会汇集到这里。"
          />
        )}
      </Card>

      {resolveTarget && (
        <Modal
          title="标记异常已解决"
          desc={resolveTarget.title}
          size="sm"
          onClose={() => {
            if (!action.isPending) setResolveTarget(null);
          }}
          footer={
            <div className="flex justify-end gap-2">
              <Button variant="secondary" disabled={action.isPending} onClick={() => setResolveTarget(null)}>
                取消
              </Button>
              <Button
                disabled={action.isPending}
                loading={action.isPending}
                onClick={() => action.mutate({ id: resolveTarget.id, action: "resolve" })}
              >
                确认已解决
              </Button>
            </div>
          }
        >
          <p className="text-sm leading-6 text-ink-soft">
            确认相关问题已处理后，将这条记录移入“已解决”。这个操作只更新跟进状态，实际修复需要在对应功能中完成。
          </p>
          {action.error && (
            <div className="mt-3">
              <Alert tone="danger">{action.error.message}</Alert>
            </div>
          )}
        </Modal>
      )}

      {confirmBatchResolve && (
        <ConfirmModal
          title={
            confirmBatchResolve === "all_open"
              ? "确认将全部待处理异常标记为已解决？"
              : `确认批量标记 ${selectedIds.length} 条异常为已解决？`
          }
          confirmLabel="确认已解决"
          tone="warning"
          pending={batchAction.isPending}
          error={(batchAction.error as Error | null)?.message}
          onClose={() => setConfirmBatchResolve(null)}
          onConfirm={() =>
            batchAction.mutate(
              confirmBatchResolve === "all_open"
                ? { action: "resolve", all_open: true }
                : { action: "resolve", ids: selectedIds },
            )
          }
        >
          该操作仅批量更新异常跟进状态，不会修改底层资源；如后续再次触发新异常会自动重新记录。
        </ConfirmModal>
      )}

      {settingsOpen && settings.data && (
        <NotificationSettingsModal initial={settings.data} onClose={() => setSettingsOpen(false)} />
      )}
    </div>
  );
}
