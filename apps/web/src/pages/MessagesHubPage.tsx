import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { InboxIcon, RefreshIcon, ScrollTextIcon, ShieldIcon } from "../components/icons";
import type { GlobalSummary } from "../components/Layout";
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  LoadingState,
  PageHeader,
  Tabs,
} from "../components/ui";
import { api } from "../lib/api";
import { formatDateTime } from "../lib/format";
import { navigate, usePathname } from "../lib/router";
import IncidentsPage from "./IncidentsPage";
import LogsPage from "./LogsPage";

type MessagesTab = "incidents" | "logs" | "audit";

type AuditRow = {
  id: string;
  actor: string;
  action: string;
  detail: string | null;
  created_at: string;
};

const actionLabels: Record<string, string> = {
  "auth.logout": "管理员退出登录",
  "auth.password_changed": "修改管理员密码",
  "settings.updated": "更新系统配置",
  "settings.secrets_revealed": "临时查看明文凭据",
  "quark.qr_login_succeeded": "夸克扫码登录成功",
  "notifications.updated": "更新通知渠道设置",
  "incidents.batch_acknowledge": "批量标记异常跟进中",
  "incidents.batch_resolve": "批量标记异常已解决",
  "tasks.cache_cleanup_confirmed": "确认删除夸克缓存",
  "emby.refresh": "手动触发 Emby 刷新",
  "media.correction_confirmed": "确认执行资源纠错",
  "media.directory_separated": "确认分离冲突目录",
  "search_sources.batch_updated": "批量更新搜索频道",
  "search_sources.custom_channel_added": "新增自定义频道",
  "search_sources.custom_channel_deleted": "删除自定义频道",
};

export default function MessagesHubPage() {
  const pathname = usePathname().replace(/\/+$/, "") || "/incidents";
  const tab: MessagesTab =
    pathname === "/logs" ? "logs" : pathname === "/audit" ? "audit" : "incidents";

  const summary = useQuery<GlobalSummary>({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    staleTime: 10_000,
  });

  const handleTab = (next: MessagesTab) => {
    if (next === "incidents") navigate("/incidents");
    else if (next === "logs") navigate("/logs");
    else navigate("/audit");
  };

  return (
    <div>
      <PageHeader
        title="消息与日志"
        desc="一站式处理待跟进异常、回溯系统运行日志以及核查管理员敏感操作审计记录。"
      />
      <Tabs
        value={tab}
        label="消息中心视图"
        onChange={handleTab}
        options={[
          {
            value: "incidents",
            label: "待处理异常",
            icon: <InboxIcon className="size-4" />,
            badge: summary.data?.open_incidents_count || 0,
            badgeTone: "danger",
          },
          { value: "logs", label: "系统日志", icon: <ScrollTextIcon className="size-4" /> },
          { value: "audit", label: "操作审计", icon: <ShieldIcon className="size-4" /> },
        ]}
      />

      {tab === "incidents" && <IncidentsPage embedded />}
      {tab === "logs" && <LogsPage embedded />}
      {tab === "audit" && <AuditLogsPanel />}
    </div>
  );
}

function AuditLogsPanel() {
  const [offset, setOffset] = useState(0);
  const query = useQuery({
    queryKey: ["system-audit-logs", offset],
    queryFn: () =>
      api<{ items: AuditRow[]; total: number }>(
        `/api/v1/system/audit-logs?limit=30&offset=${offset}`,
      ),
  });

  return (
    <Card
      title="管理员安全审计记录"
      desc="自动记录改密、查看明文凭据、配置变更、缓存清理与资源纠错等关键操作"
      action={
        <Button variant="secondary" size="sm" onClick={() => query.refetch()}>
          <RefreshIcon className="size-3.5" />
          刷新
        </Button>
      }
      bodyClassName="p-0"
    >
      {query.isLoading ? (
        <div className="px-5">
          <LoadingState label="正在读取审计记录…" />
        </div>
      ) : query.error ? (
        <div className="p-4">
          <Alert tone="danger">{(query.error as Error).message}</Alert>
        </div>
      ) : query.data?.items.length ? (
        <>
          <div className="overflow-x-auto">
            <table className="sw-table min-w-[46rem]">
              <thead>
                <tr>
                  <th className="pl-4">时间</th>
                  <th>操作人</th>
                  <th>动作</th>
                  <th className="pr-4">详情</th>
                </tr>
              </thead>
              <tbody>
                {query.data.items.map((row) => (
                  <tr key={row.id} className="hover:bg-fill/50">
                    <td className="sw-num whitespace-nowrap pl-4 text-xs text-ink-faint">
                      {formatDateTime(row.created_at, { withSeconds: true })}
                    </td>
                    <td className="whitespace-nowrap">
                      <Badge tone="outline">{row.actor}</Badge>
                    </td>
                    <td className="whitespace-nowrap">
                      <span className="text-xs font-medium text-ink">
                        {actionLabels[row.action] || row.action}
                      </span>
                      <span className="ml-1.5 font-mono text-3xs text-ink-faint">{row.action}</span>
                    </td>
                    <td className="max-w-md truncate pr-4 font-mono text-2xs text-ink-soft" title={row.detail || ""}>
                      {row.detail || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between gap-3 border-t border-line px-4 py-3">
            <span className="text-xs text-ink-faint">
              共 {query.data.total} 条 · 第 {Math.floor(offset / 30) + 1} 页
            </span>
            <div className="flex gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={!offset}
                onClick={() => setOffset(Math.max(0, offset - 30))}
              >
                上一页
              </Button>
              <Button
                size="sm"
                variant="secondary"
                disabled={offset + 30 >= query.data.total}
                onClick={() => setOffset(offset + 30)}
              >
                下一页
              </Button>
            </div>
          </div>
        </>
      ) : (
        <EmptyState
          icon={<ShieldIcon className="size-5" />}
          title="暂无操作审计记录"
          desc="管理员执行敏感配置更新、密码修改或危险确认操作后，将自动记录在此。"
        />
      )}
    </Card>
  );
}
