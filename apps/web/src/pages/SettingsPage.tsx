import type React from "react";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import {
  Alert,
  Badge,
  Button,
  fieldClassLg,
  IconButton,
  IconChip,
  LoadingState,
  Modal,
  PageHeader,
} from "../components/ui";
import {
  CloudIcon,
  ExternalLinkIcon,
  EyeIcon,
  FilmIcon,
  FolderIcon,
  InboxIcon,
  PencilIcon,
  PlayCircleIcon,
  ServerIcon,
  ShieldIcon,
  SlidersIcon,
  TrashIcon,
} from "../components/icons";
import {
  notificationChannelLabels,
  NotificationSettingsModal,
  type ChannelType,
  type NotificationSettings,
} from "../components/NotificationSettingsModal";
import { QuarkQrLoginModal } from "../components/QuarkQrLoginModal";
import { useToast } from "../components/Toast";

type SettingValue = { value: unknown; configured: boolean; secret: boolean };
type RuntimeMeta = {
  quark_adapter_mode: string;
  quark_cache_root: string;
  public_api_base: string;
  app_env: string;
};
type SettingsResponse = {
  groups: Record<string, Record<string, SettingValue>>;
  runtime?: RuntimeMeta;
};
type SecretValuesResponse = { values: Record<string, string> };

type FieldDef = {
  key: string;
  label: string;
  type?: "number" | "password" | "select";
  help?: string;
  options?: string[];
  optionLabels?: Record<string, string>;
  visibleWhen?: { key: string; value: string };
  min?: number;
  max?: number;
  wide?: boolean;
};

type Summary = { label: string; keys: string[]; configured?: boolean };
type Section = {
  key: string;
  title: string;
  desc: string;
  fields: FieldDef[];
  summaries: Summary[];
  test?: boolean;
};

const sections: Section[] = [
  {
    key: "quark",
    title: "夸克网盘",
    desc: "个人网盘转存与播放地址获取",
    test: true,
    fields: [
      { key: "quark_cookie", label: "Cookie", type: "password", wide: true },
      { key: "play_url_cache_ttl", label: "播放地址缓存（秒）", type: "number", min: 10, max: 3600 },
      { key: "quark_min_video_size_mb", label: "最小视频大小（MB）", type: "number", min: 0, max: 10240 },
    ],
    summaries: [
      { label: "账号凭据", keys: ["quark_cookie"], configured: true },
      { label: "播放地址缓存", keys: ["play_url_cache_ttl"] },
      { label: "最小视频大小", keys: ["quark_min_video_size_mb"] },
    ],
  },
  {
    key: "tmdb",
    title: "热门影视信息源",
    desc: "热门榜单、统一影片 ID 与上映校验",
    test: true,
    fields: [
      {
        key: "trending_source",
        label: "热门数据源",
        type: "select",
        options: ["douban", "tmdb"],
        help: "douban（默认）：豆瓣热门电影与热播新剧；tmdb：TMDB 本周热门",
      },
      { key: "tmdb_language", label: "元数据语言" },
      { key: "tmdb_read_access_token", label: "API 读访问令牌", type: "password", wide: true },
      { key: "tmdb_api_key", label: "API Key", type: "password", help: "令牌与 API Key 配置任意一种即可" },
      { key: "tmdb_movie_release_delay_days", label: "电影上映后等待天数", type: "number", min: 0, max: 3650 },
    ],
    summaries: [
      { label: "热门数据源", keys: ["trending_source"] },
      { label: "TMDB 凭据", keys: ["tmdb_read_access_token", "tmdb_api_key"], configured: true },
      { label: "元数据语言", keys: ["tmdb_language"] },
      { label: "上映等待", keys: ["tmdb_movie_release_delay_days"] },
    ],
  },
  {
    key: "emby",
    title: "Emby",
    desc: "媒体库刮削与刷新服务",
    test: true,
    fields: [
      { key: "emby_url", label: "服务地址", wide: true },
      { key: "emby_api_key", label: "API Key", type: "password", wide: true },
    ],
    summaries: [
      { label: "服务地址", keys: ["emby_url"] },
      { label: "API 凭据", keys: ["emby_api_key"], configured: true },
    ],
  },
  {
    key: "openlist",
    title: "OpenList / WebDAV",
    desc: "虚拟媒体库与 WebDAV 访问（可选）",
    test: true,
    fields: [
      { key: "openlist_url", label: "OpenList 地址", wide: true },
      { key: "openlist_username", label: "管理员用户名" },
      { key: "openlist_password", label: "管理员密码", type: "password", help: "填写后测试连接会同步验证管理员登录凭据" },
      { key: "webdav_url", label: "WebDAV 地址", wide: true },
      { key: "openlist_webdav_user", label: "WebDAV 用户名" },
      { key: "openlist_webdav_password", label: "WebDAV 密码", type: "password" },
    ],
    summaries: [
      { label: "OpenList 地址", keys: ["openlist_url"] },
      { label: "管理凭据", keys: ["openlist_password"], configured: true },
      { label: "WebDAV 地址", keys: ["webdav_url"] },
      { label: "WebDAV 凭据", keys: ["openlist_webdav_password"], configured: true },
    ],
  },
  {
    key: "playback",
    title: "播放链路",
    desc: "代理模式、分段与转存准备参数",
    fields: [
      {
        key: "playback_mode",
        label: "播放模式",
        type: "select",
        options: ["proxy", "redirect"],
        optionLabels: { proxy: "代理转发", redirect: "直连重定向" },
      },
      {
        key: "playback_proxy_chunk_mode",
        label: "代理分段方式",
        type: "select",
        options: ["auto", "manual"],
        optionLabels: { auto: "自动", manual: "手动" },
      },
      {
        key: "playback_proxy_chunk_size_mb",
        label: "手动有界分段大小（MB）",
        type: "number",
        min: 8,
        max: 512,
        help: "可设置 8–512 MB；用于普通或有明确结束位置的请求。Emby/SenPlayer 的开放 Range 会保持连续传输，避免按固定大小反复断线。",
        visibleWhen: { key: "playback_proxy_chunk_mode", value: "manual" },
      },
      { key: "transfer_wait_timeout", label: "播放准备超时（秒）", type: "number", min: 5, max: 600 },
      { key: "transfer_poll_interval", label: "状态轮询间隔（秒）", type: "number", min: 0.2, max: 60 },
    ],
    summaries: [
      { label: "播放模式", keys: ["playback_mode"] },
      { label: "代理分段", keys: ["playback_proxy_chunk_mode", "playback_proxy_chunk_size_mb"] },
      { label: "准备超时", keys: ["transfer_wait_timeout"] },
      { label: "轮询间隔", keys: ["transfer_poll_interval"] },
    ],
  },
  {
    key: "tasks",
    title: "后台任务",
    desc: "补库与索引任务的性能参数",
    fields: [
      { key: "catalog_supplement_target_concurrency", label: "补库目标并发", type: "number", min: 1, max: 128 },
      { key: "quark_share_candidate_concurrency", label: "夸克候选验证并发", type: "number", min: 1, max: 512 },
      { key: "catalog_supplement_batch_size", label: "补库批量大小", type: "number", min: 1, max: 2000 },
      { key: "search_index_prefetch_concurrency", label: "索引预抓取并发", type: "number", min: 1, max: 64 },
    ],
    summaries: [
      { label: "补库目标并发", keys: ["catalog_supplement_target_concurrency"] },
      { label: "候选验证并发", keys: ["quark_share_candidate_concurrency"] },
      { label: "补库批量", keys: ["catalog_supplement_batch_size"] },
      { label: "索引预抓取并发", keys: ["search_index_prefetch_concurrency"] },
    ],
  },
];

const sectionOrder = ["quark", "emby", "tmdb", "openlist", "playback", "tasks"];
const orderedSections = sectionOrder.map((key) => sections.find((section) => section.key === key)!);

export default function SettingsPage() {
  const query = useQuery({ queryKey: ["settings"], queryFn: () => api<SettingsResponse>("/api/v1/settings") });
  const notifQuery = useQuery({
    queryKey: ["incident-notifications"],
    queryFn: () => api<NotificationSettings>("/api/v1/incidents/notifications"),
  });
  const [notifOpen, setNotifOpen] = useState(false);

  if (query.isLoading) return <LoadingState label="正在读取配置…" />;
  if (query.error || !query.data) {
    return <Alert tone="danger">{(query.error as Error)?.message || "配置加载失败"}</Alert>;
  }

  const runtime = query.data.runtime;
  const notif = notifQuery.data;
  const notifChannel = ((notif?.channel_type as ChannelType) || "webhook");

  return (
    <div>
      <PageHeader
        title="系统设置"
        desc="按功能分组管理凭据、播放链路、任务并发与通知推送；敏感凭据默认加密只写不回显"
        action={
          <span className="hidden items-center gap-1.5 rounded-full bg-fill px-2.5 py-1 text-2xs text-ink-faint sm:inline-flex">
            <ShieldIcon className="size-3.5" />
            Write-Only 凭据保护
          </span>
        }
      />

      {runtime && (
        <section
          aria-label="运行环境概览"
          className="sw-card mb-5 flex flex-wrap items-center gap-x-6 gap-y-2.5 px-4 py-3 text-xs"
        >
          <div className="flex items-center gap-2">
            <span className="text-ink-faint">夸克模式</span>
            <Badge tone={runtime.quark_adapter_mode === "direct" ? "success" : "warning"} dot>
              {runtime.quark_adapter_mode === "direct"
                ? "direct（正式网盘）"
                : `${runtime.quark_adapter_mode}（非正式）`}
            </Badge>
          </div>
          <div className="flex items-center gap-2">
            <span className="text-ink-faint">缓存目录</span>
            <code className="rounded bg-fill px-1.5 py-0.5 font-mono text-2xs text-ink-soft">
              {runtime.quark_cache_root}
            </code>
          </div>
          <div className="flex min-w-0 items-center gap-2">
            <span className="shrink-0 text-ink-faint">播放入口基址</span>
            <code className="truncate rounded bg-fill px-1.5 py-0.5 font-mono text-2xs text-ink-soft">
              {runtime.public_api_base}
            </code>
          </div>
          <div className="flex items-center gap-2 sm:ml-auto">
            <span className="text-ink-faint">环境</span>
            <Badge tone="outline">{runtime.app_env}</Badge>
          </div>
        </section>
      )}

      <div className="grid grid-cols-1 items-start gap-3 md:grid-cols-2 xl:grid-cols-3">
        {orderedSections.map((section) => (
          <SettingsCard
            key={section.key}
            section={section}
            group={query.data.groups[section.key] || {}}
            runtime={runtime}
          />
        ))}

        {/* 统一收口的消息通知配置卡片 */}
        <article className="sw-card sw-card-interactive flex h-[17.5rem] flex-col overflow-hidden">
          <div className="flex shrink-0 items-start gap-3 px-4 pb-3 pt-4">
            <IconChip tone="accent">
              <InboxIcon className="size-[1.05rem]" />
            </IconChip>
            <div className="min-w-0">
              <h2 className="text-sm font-semibold tracking-[-0.008em] text-ink">消息通知</h2>
              <p className="mt-0.5 line-clamp-2 text-xs leading-5 text-ink-faint">
                Telegram / 飞书 / 企业微信 / Webhook 异常告警与新片入库摘要推送
              </p>
            </div>
          </div>

          <dl className="min-h-0 flex-1 content-start space-y-1 overflow-y-auto px-4">
            <div className="flex min-h-7 items-center justify-between gap-3 rounded-md px-2 py-1.5 hover:bg-fill">
              <dt className="shrink-0 text-2xs text-ink-faint">外部推送</dt>
              <dd className="text-xs font-medium">
                <Badge tone={notif?.enabled ? "success" : "default"} dot>
                  {notif?.enabled ? "已启用" : "未启用"}
                </Badge>
              </dd>
            </div>
            <div className="flex min-h-7 items-center justify-between gap-3 rounded-md px-2 py-1.5 hover:bg-fill">
              <dt className="shrink-0 text-2xs text-ink-faint">当前渠道</dt>
              <dd className="text-xs font-medium text-ink-soft">
                {notif ? notificationChannelLabels[notifChannel] : "读取中…"}
              </dd>
            </div>
            <div className="flex min-h-7 items-center justify-between gap-3 rounded-md px-2 py-1.5 hover:bg-fill">
              <dt className="shrink-0 text-2xs text-ink-faint">新片入库摘要</dt>
              <dd className="text-xs font-medium text-ink-soft">
                {notif?.notify_on_ingest ? "开启" : "关闭"}
              </dd>
            </div>
          </dl>

          <div className="flex shrink-0 items-center justify-between gap-2 border-t border-line bg-fill/50 px-4 py-3">
            <span className="text-2xs text-ink-faint">4 种通知渠道</span>
            <Button variant="secondary" size="sm" disabled={!notif} onClick={() => setNotifOpen(true)}>
              <PencilIcon className="size-3.5" />
              配置渠道
            </Button>
          </div>
        </article>
      </div>

      {notifOpen && notif && (
        <NotificationSettingsModal initial={notif} onClose={() => setNotifOpen(false)} />
      )}
    </div>
  );
}

function SettingsCard({
  section,
  group,
  runtime,
}: {
  section: Section;
  group: Record<string, SettingValue>;
  runtime?: RuntimeMeta;
}) {
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const [qrOpen, setQrOpen] = useState(false);

  return (
    <article className="sw-card sw-card-interactive flex h-[17.5rem] flex-col overflow-hidden">
      <div className="flex shrink-0 items-start gap-3 px-4 pb-3 pt-4">
        <IconChip>
          <SectionIcon kind={section.key} />
        </IconChip>
        <div className="min-w-0">
          <h2 className="text-sm font-semibold tracking-[-0.008em] text-ink">{section.title}</h2>
          <p className="mt-0.5 line-clamp-2 text-xs leading-5 text-ink-faint">{section.desc}</p>
        </div>
      </div>

      <dl className="min-h-0 flex-1 content-start space-y-1 overflow-y-auto px-4">
        {section.summaries.map((summary) => (
          <div
            key={summary.label}
            className="flex min-h-7 items-center justify-between gap-3 rounded-md px-2 py-1.5 transition-colors hover:bg-fill"
          >
            <dt className="shrink-0 text-2xs text-ink-faint">{summary.label}</dt>
            <dd
              className="min-w-0 truncate text-right text-xs font-medium text-ink-soft"
              title={summaryTitle(summary, group)}
            >
              <SummaryValue summary={summary} group={group} />
            </dd>
          </div>
        ))}
      </dl>

      <div className="flex shrink-0 items-center justify-between gap-2 border-t border-line bg-fill/50 px-4 py-3">
        <span className="text-2xs text-ink-faint">{section.fields.length} 项配置</span>
        <div className="flex items-center gap-2">
          {section.key === "quark" && (
            <Button variant="primary" size="sm" onClick={() => setQrOpen(true)}>
              扫码登录
            </Button>
          )}
          <Button variant="secondary" size="sm" onClick={() => setEditing(true)}>
            <PencilIcon className="size-3.5" />
            编辑
          </Button>
        </div>
      </div>

      {editing && (
        <SettingsDialog section={section} group={group} onClose={() => setEditing(false)} />
      )}
      {qrOpen && (
        <QuarkQrLoginModal
          adapterMode={runtime?.quark_adapter_mode}
          onClose={() => setQrOpen(false)}
          onSuccess={(msg) => toast.success("夸克凭据已更新", msg)}
        />
      )}
    </article>
  );
}

/**
 * Write-Only 安全编辑弹窗：
 * - 打开时绝不自动拉取已保存密钥的明文；
 * - 密钥框留空即保留原值，输入新值即覆盖，点击“清空”按钮标记清空；
 * - 仅在管理员主动点击「临时查看明文」时按需请求 /secrets 并写入后端审计日志。
 */
function SettingsDialog({
  section,
  group,
  onClose,
}: {
  section: Section;
  group: Record<string, SettingValue>;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const toast = useToast();
  const [original, setOriginal] = useState(() => sectionDraft(section, group));
  const [values, setValues] = useState(() => sectionDraft(section, group));
  const [dirty, setDirty] = useState<Set<string>>(new Set());
  const [clearedSecrets, setClearedSecrets] = useState<Set<string>>(new Set());
  const [visibleSecrets, setVisibleSecrets] = useState<Set<string>>(new Set());
  const [revealedLoaded, setRevealedLoaded] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);

  const hasConfiguredSecrets = section.fields.some(
    (field) => group[field.key]?.secret && group[field.key]?.configured,
  );
  const visibleFields = section.fields.filter(
    (field) => !field.visibleWhen || values[field.visibleWhen.key] === field.visibleWhen.value,
  );
  const visibleKeys = new Set(visibleFields.map((field) => field.key));
  const savableDirty = [...dirty].filter((key) => visibleKeys.has(key));
  const savableClearKeys = [...clearedSecrets].filter((key) => visibleKeys.has(key));
  const pendingChangeCount = new Set([...savableDirty, ...savableClearKeys]).size;

  const revealSecrets = useMutation({
    mutationFn: () =>
      api<SecretValuesResponse>(`/api/v1/settings/${section.key}/secrets`, { cache: "no-store" }),
    onSuccess: ({ values: secrets }) => {
      setRevealedLoaded(true);
      setOriginal((current) => ({ ...current, ...secrets }));
      setValues((current) => {
        const next = { ...current };
        for (const [k, v] of Object.entries(secrets)) {
          if (!dirty.has(k) && !clearedSecrets.has(k)) {
            next[k] = v;
          }
        }
        return next;
      });
      setVisibleSecrets(new Set(Object.keys(secrets)));
      toast.info("已临时载入明文凭据", "本次查看已记入管理员审计日志。");
    },
    onError: (err: Error) => toast.error("读取明文凭据失败", err.message),
  });

  const change = (key: string, value: string) => {
    const isSecret = Boolean(group[key]?.secret);
    setValues((current) => ({ ...current, [key]: value }));
    if (isSecret && value) {
      setClearedSecrets((current) => {
        if (!current.has(key)) return current;
        const next = new Set(current);
        next.delete(key);
        return next;
      });
    }
    setDirty((current) => {
      const next = new Set(current);
      if (isSecret && !revealedLoaded) {
        if (value === "") next.delete(key);
        else next.add(key);
      } else if (value === original[key]) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
    setTestResult(null);
  };

  const toggleClearSecret = (key: string) => {
    setClearedSecrets((current) => {
      const next = new Set(current);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
        setValues((prev) => ({ ...prev, [key]: "" }));
        setDirty((prev) => {
          const copy = new Set(prev);
          copy.delete(key);
          return copy;
        });
      }
      return next;
    });
    setTestResult(null);
  };

  const save = useMutation({
    mutationFn: () =>
      api<SettingsResponse>("/api/v1/settings", {
        method: "PATCH",
        body: JSON.stringify({
          values: Object.fromEntries(
            savableDirty
              .filter((key) => !savableClearKeys.includes(key))
              .map((key) => [key, values[key]]),
          ),
          ...(savableClearKeys.length ? { clear_keys: savableClearKeys } : {}),
        }),
      }),
    onSuccess: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: ["settings"] }),
        client.invalidateQueries({ queryKey: ["dashboard"] }),
        client.invalidateQueries({ queryKey: ["dashboard-onboarding"] }),
        client.invalidateQueries({ queryKey: ["global-summary"] }),
      ]);
      toast.success(`「${section.title}」已保存`, "相关服务将在 5 秒内生效。");
      onClose();
    },
    onError: (error: Error) => toast.error("保存失败", error.message),
  });

  const test = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; message: string }>("/api/v1/settings/validate", {
        method: "POST",
        body: JSON.stringify({
          target: section.key,
          values: Object.fromEntries(
            Object.entries(values).filter(([key, val]) => !savableClearKeys.includes(key) && val !== ""),
          ),
          ...(savableClearKeys.length ? { clear_keys: savableClearKeys } : {}),
        }),
      }),
    onSuccess: setTestResult,
    onError: (error: Error) => setTestResult({ ok: false, message: error.message }),
  });

  return (
    <Modal
      size="lg"
      eyebrow="系统设置"
      title={`编辑「${section.title}」`}
      desc={section.desc}
      icon={<SectionIcon kind={section.key} />}
      onClose={onClose}
      footer={
        <div className="flex flex-col-reverse gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex flex-wrap items-center gap-2">
            {section.test && (
              <Button
                variant="outline"
                disabled={test.isPending}
                loading={test.isPending}
                onClick={() => test.mutate()}
              >
                {test.isPending ? "检测中…" : "测试连接"}
              </Button>
            )}
            {hasConfiguredSecrets && !revealedLoaded && (
              <Button
                variant="ghost"
                size="sm"
                loading={revealSecrets.isPending}
                disabled={revealSecrets.isPending}
                onClick={() => revealSecrets.mutate()}
                title="仅在需要核对凭据内容时点击，将记录审计日志"
              >
                <EyeIcon className="size-3.5" />
                临时查看已存明文
              </Button>
            )}
          </div>
          <div className="flex items-center justify-end gap-2">
            <Button variant="secondary" onClick={onClose}>
              取消
            </Button>
            <Button
              disabled={pendingChangeCount === 0 || save.isPending}
              loading={save.isPending}
              onClick={() => save.mutate()}
            >
              {save.isPending
                ? "保存中…"
                : pendingChangeCount > 0
                  ? `保存更改（${pendingChangeCount}）`
                  : "保存更改"}
            </Button>
          </div>
        </div>
      }
    >
      <div className="space-y-4">
        {section.key === "quark" && (
          <div className="flex gap-2.5 rounded-card border border-accent-line bg-accent-soft/50 px-3.5 py-3 text-xs leading-5 text-ink-soft">
            <ExternalLinkIcon className="mt-0.5 size-3.5 shrink-0 text-accent" />
            <span>
              推荐使用卡片上的「扫码登录」自动捕获 Cookie；如需手动填写，可打开{" "}
              <a
                href="https://pan.quark.cn"
                target="_blank"
                rel="noreferrer"
                className="font-medium text-accent-ink underline underline-offset-2"
              >
                pan.quark.cn
              </a>{" "}
              登录后从浏览器开发者工具复制。
            </span>
          </div>
        )}

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          {visibleFields.map((field) => {
            const meta = group[field.key];
            const isSecret = Boolean(meta?.secret);
            const isConfigured = Boolean(meta?.configured);
            const isMarkedClear = clearedSecrets.has(field.key);
            const secretVisible = visibleSecrets.has(field.key);
            const inputId = `setting-${section.key}-${field.key}`;
            return (
              <FieldRow
                key={field.key}
                label={field.label}
                htmlFor={inputId}
                hint={
                  isSecret && isConfigured && !revealedLoaded && !isMarkedClear
                    ? field.help
                      ? `${field.help}；当前已加密保存，留空即保留原值`
                      : "当前已加密保存，留空即保留原值，填写新值将覆盖"
                    : field.help
                }
                className={field.wide ? "sm:col-span-2" : ""}
                aside={
                  meta?.secret ? (
                    <span className="inline-flex items-center gap-1.5">
                      <Badge tone={isMarkedClear ? "danger" : isConfigured ? "success" : "warning"} dot>
                        {isMarkedClear ? "保存后清空" : isConfigured ? "已配置" : "未配置"}
                      </Badge>
                      {isConfigured && (
                        <button
                          type="button"
                          onClick={() => toggleClearSecret(field.key)}
                          className="sw-focus inline-flex items-center gap-0.5 rounded px-1 text-2xs text-ink-faint underline underline-offset-2 hover:text-critical-ink"
                        >
                          <TrashIcon className="size-3" />
                          {isMarkedClear ? "撤销清空" : "清空"}
                        </button>
                      )}
                    </span>
                  ) : undefined
                }
              >
                {field.type === "select" ? (
                  <select
                    id={inputId}
                    value={values[field.key] || ""}
                    onChange={(event) => change(field.key, event.target.value)}
                    className={fieldClassLg}
                  >
                    {field.options?.map((option) => (
                      <option key={option} value={option}>
                        {field.optionLabels?.[option] || option}
                      </option>
                    ))}
                  </select>
                ) : (
                  <div className={isSecret ? "relative" : ""}>
                    <input
                      id={inputId}
                      type={
                        isSecret
                          ? secretVisible
                            ? "text"
                            : "password"
                          : field.type === "number"
                            ? "number"
                            : "text"
                      }
                      step={field.key === "transfer_poll_interval" ? "0.1" : undefined}
                      min={field.min}
                      max={field.max}
                      value={values[field.key] || ""}
                      placeholder={
                        isSecret
                          ? isMarkedClear
                            ? "已标记清空，输入新值可撤销"
                            : isConfigured && !revealedLoaded
                              ? "已加密保存（留空保留原值，或输入新值覆盖）"
                              : "请输入凭据"
                          : ""
                      }
                      onChange={(event) => change(field.key, event.target.value)}
                      className={`${fieldClassLg}${field.type === "number" ? " sw-num" : ""}${
                        isSecret ? " sw-field-mono pr-11" : ""
                      }`}
                      autoComplete="off"
                      spellCheck={isSecret ? false : undefined}
                    />
                    {isSecret && values[field.key] && (
                      <span className="absolute inset-y-0 right-1 grid place-items-center">
                        <IconButton
                          label={secretVisible ? `隐藏${field.label}` : `显示${field.label}`}
                          size="sm"
                          onClick={() =>
                            setVisibleSecrets((current) => toggleSetValue(current, field.key))
                          }
                        >
                          <EyeIcon off={!secretVisible} className="size-4" />
                        </IconButton>
                      </span>
                    )}
                  </div>
                )}
              </FieldRow>
            );
          })}
        </div>

        {section.key === "playback" && values.playback_proxy_chunk_mode === "auto" && (
          <div
            role="note"
            className="rounded-card border border-accent-line bg-accent-soft/50 px-3.5 py-3 text-xs leading-5 text-ink-soft"
          >
            自动模式会根据影片体积和时长，在 64、128、256、512 MB 中选择有界请求大小；Emby/SenPlayer 的开放 Range 始终连续传输，不会按该大小反复断线。此设置仅对“代理转发”生效。
          </div>
        )}
        {testResult && <Alert tone={testResult.ok ? "success" : "danger"}>{testResult.message}</Alert>}
        {save.error && <Alert tone="danger">{(save.error as Error).message}</Alert>}
      </div>
    </Modal>
  );
}

function FieldRow({
  label,
  htmlFor,
  hint,
  aside,
  className,
  children,
}: {
  label: React.ReactNode;
  htmlFor?: string;
  hint?: React.ReactNode;
  aside?: React.ReactNode;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div className={className}>
      <label
        htmlFor={htmlFor}
        className="mb-1.5 flex flex-wrap items-center gap-2 text-xs font-medium text-ink-soft"
      >
        <span className="min-w-0">{label}</span>
        {aside}
      </label>
      {children}
      {hint && <p className="mt-1.5 text-2xs leading-4 text-ink-faint">{hint}</p>}
    </div>
  );
}

function SummaryValue({ summary, group }: { summary: Summary; group: Record<string, SettingValue> }) {
  if (summary.configured) {
    const configured = summary.keys.some((key) => group[key]?.configured);
    return (
      <Badge tone={configured ? "success" : "warning"} dot>
        {configured ? "已配置" : "未配置"}
      </Badge>
    );
  }
  const key = summary.keys[0];
  const value = group[key]?.value;
  if (value === null || value === undefined || value === "") {
    return <span className="font-normal text-ink-faint">未设置</span>;
  }
  if (key === "trending_source") return <>{value === "douban" ? "豆瓣" : "TMDB"}</>;
  if (key === "playback_mode") return <>{value === "proxy" ? "代理转发" : "直连重定向"}</>;
  if (key === "playback_proxy_chunk_mode") return <>{playbackChunkSummary(group)}</>;
  return (
    <>
      {String(value)}
      {summaryUnit(key)}
    </>
  );
}

function summaryTitle(summary: Summary, group: Record<string, SettingValue>) {
  if (summary.configured) {
    return summary.keys.some((key) => group[key]?.configured) ? "已配置" : "未配置";
  }
  if (summary.keys[0] === "playback_proxy_chunk_mode") return playbackChunkSummary(group);
  const value = group[summary.keys[0]]?.value;
  return value === null || value === undefined || value === "" ? "未设置" : String(value);
}

function playbackChunkSummary(group: Record<string, SettingValue>) {
  const mode = group.playback_proxy_chunk_mode?.value;
  const size = group.playback_proxy_chunk_size_mb?.value;
  if (mode === "auto") return "自动 · 有界 64–512 MB";
  return `手动 · 有界 ${size ?? 256} MB`;
}

function summaryUnit(key: string) {
  if (key === "play_url_cache_ttl" || key === "transfer_wait_timeout" || key === "transfer_poll_interval") {
    return " 秒";
  }
  if (key === "quark_min_video_size_mb" || key === "playback_proxy_chunk_size_mb") return " MB";
  if (key === "tmdb_movie_release_delay_days") return " 天";
  return "";
}

function sectionDraft(section: Section, group: Record<string, SettingValue>) {
  return Object.fromEntries(
    section.fields.map((field) => {
      const item = group[field.key];
      return [field.key, item?.secret ? "" : String(item?.value ?? "")];
    }),
  );
}

function toggleSetValue(current: Set<string>, key: string) {
  const next = new Set(current);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  return next;
}

function SectionIcon({ kind }: { kind: string }) {
  const icons: Record<string, React.ReactNode> = {
    quark: <CloudIcon className="size-[1.05rem]" />,
    tmdb: <FilmIcon className="size-[1.05rem]" />,
    emby: <ServerIcon className="size-[1.05rem]" />,
    openlist: <FolderIcon className="size-[1.05rem]" />,
    playback: <PlayCircleIcon className="size-[1.05rem]" />,
    tasks: <SlidersIcon className="size-[1.05rem]" />,
  };
  return <>{icons[kind] || <SlidersIcon className="size-[1.05rem]" />}</>;
}
