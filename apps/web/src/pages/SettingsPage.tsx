import type React from "react";
import { FormEvent, useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, getToken } from "../lib/api";
import { formatShortTime } from "../lib/format";
import {
  Alert,
  Badge,
  Button,
  Card,
  Field,
  fieldClassLg,
  IconButton,
  IconChip,
  LoadingState,
  PageHeader,
  Segmented,
  StatusDot,
  Switch,
} from "../components/ui";
import {
  CloudIcon,
  DatabaseIcon,
  DownloadIcon,
  ExternalLinkIcon,
  EyeIcon,
  FilmIcon,
  FolderIcon,
  InboxIcon,
  KeyIcon,
  PlayCircleIcon,
  RefreshIcon,
  ServerIcon,
  ShieldIcon,
  SlidersIcon,
  SparkleIcon,
  TrashIcon,
  UploadIcon,
} from "../components/icons";
import { ChangePasswordModal } from "../components/ChangePasswordModal";
import {
  notificationChannelLabels,
  type ChannelType,
  type NotificationSettings,
} from "../components/NotificationSettingsModal";
import { reopenOnboardingWizard } from "../components/OnboardingWizard";
import { QuarkQrLoginModal } from "../components/QuarkQrLoginModal";
import { useToast } from "../components/Toast";
import { navigate } from "../lib/router";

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

type SectionKey =
  | "quark"
  | "emby"
  | "tmdb"
  | "notifications"
  | "openlist"
  | "playback"
  | "tasks"
  | "snapshots"
  | "system";

type ConfigSection = {
  key: Exclude<SectionKey, "notifications" | "snapshots" | "system">;
  title: string;
  desc: string;
  fields: FieldDef[];
  test?: boolean;
  readyKeys?: string[];
};

const configSections: Record<ConfigSection["key"], ConfigSection> = {
  quark: {
    key: "quark",
    title: "夸克网盘",
    desc: "管理个人夸克网盘凭据、直链缓存时间与最小视频过滤体积。",
    test: true,
    readyKeys: ["quark_cookie"],
    fields: [
      { key: "quark_cookie", label: "Cookie（手动覆盖）", type: "password", wide: true },
      { key: "play_url_cache_ttl", label: "播放地址缓存（秒）", type: "number", min: 10, max: 3600 },
      { key: "quark_min_video_size_mb", label: "最小视频大小（MB）", type: "number", min: 0, max: 10240 },
    ],
  },
  emby: {
    key: "emby",
    title: "Emby 服务",
    desc: "对接 Emby 服务器，实现自动建库、Top 250 排序与增量刷新。",
    test: true,
    readyKeys: ["emby_api_key"],
    fields: [
      { key: "emby_url", label: "Emby 服务地址", wide: true },
      { key: "emby_api_key", label: "Emby API Key", type: "password", wide: true },
    ],
  },
  tmdb: {
    key: "tmdb",
    title: "热门榜单与 TMDB",
    desc: "配置热门影视信息源（豆瓣 / TMDB）与统一影片元数据凭据。",
    test: true,
    readyKeys: ["tmdb_read_access_token", "tmdb_api_key"],
    fields: [
      {
        key: "trending_source",
        label: "热门榜单来源",
        type: "select",
        options: ["douban", "tmdb"],
        optionLabels: { douban: "豆瓣热门与 Top 250（推荐）", tmdb: "TMDB 本周热门" },
      },
      { key: "tmdb_language", label: "元数据语言" },
      { key: "tmdb_read_access_token", label: "TMDB 读访问令牌（Read Access Token）", type: "password", wide: true },
      { key: "tmdb_api_key", label: "TMDB API Key", type: "password", help: "读访问令牌与 API Key 填任意一种即可" },
      { key: "tmdb_movie_release_delay_days", label: "院线电影上映后等待天数", type: "number", min: 0, max: 3650 },
    ],
  },
  openlist: {
    key: "openlist",
    title: "OpenList / WebDAV",
    desc: "可选组件：如仅使用 Emby 本地只读扫描 STRM 目录，可保持默认无需配置。",
    test: true,
    readyKeys: ["openlist_password", "openlist_webdav_password"],
    fields: [
      { key: "openlist_url", label: "OpenList 服务地址", wide: true },
      { key: "openlist_username", label: "管理员用户名" },
      { key: "openlist_password", label: "管理员密码", type: "password" },
      { key: "webdav_url", label: "WebDAV 地址", wide: true },
      { key: "openlist_webdav_user", label: "WebDAV 用户名" },
      { key: "openlist_webdav_password", label: "WebDAV 密码", type: "password" },
    ],
  },
  playback: {
    key: "playback",
    title: "播放链路",
    desc: "控制播放代理转发模式、分段大小与转存等待参数。",
    fields: [
      {
        key: "playback_mode",
        label: "播放模式",
        type: "select",
        options: ["proxy", "redirect"],
        optionLabels: { proxy: "代理转发（推荐，隐藏凭据与直链）", redirect: "直连重定向" },
      },
      {
        key: "playback_proxy_chunk_mode",
        label: "代理分段方式",
        type: "select",
        options: ["auto", "manual"],
        optionLabels: { auto: "自动选择（64–512 MB）", manual: "手动指定大小" },
      },
      {
        key: "playback_proxy_chunk_size_mb",
        label: "手动有界分段大小（MB）",
        type: "number",
        min: 8,
        max: 512,
        help: "范围 8–512 MB；Emby / SenPlayer 开放 Range 始终连续传输。",
        visibleWhen: { key: "playback_proxy_chunk_mode", value: "manual" },
      },
      { key: "transfer_wait_timeout", label: "播放转存准备超时（秒）", type: "number", min: 5, max: 600 },
      { key: "transfer_poll_interval", label: "转存状态轮询间隔（秒）", type: "number", min: 0.2, max: 60 },
    ],
  },
  tasks: {
    key: "tasks",
    title: "后台任务并发",
    desc: "调优补库、候选校验与频道索引预抓取的并发和批量参数。",
    fields: [
      { key: "catalog_supplement_target_concurrency", label: "补库目标并发", type: "number", min: 1, max: 128 },
      { key: "quark_share_candidate_concurrency", label: "夸克候选验证并发", type: "number", min: 1, max: 512 },
      { key: "catalog_supplement_batch_size", label: "补库批量大小", type: "number", min: 1, max: 2000 },
      { key: "search_index_prefetch_concurrency", label: "索引预抓取并发", type: "number", min: 1, max: 64 },
    ],
  },
};

const navGroups: Array<{
  title: string;
  items: Array<{ key: SectionKey; label: string; icon: React.ReactNode }>;
}> = [
  {
    title: "核心连接",
    items: [
      { key: "quark", label: "夸克网盘", icon: <CloudIcon className="size-4" /> },
      { key: "emby", label: "Emby 服务", icon: <ServerIcon className="size-4" /> },
      { key: "tmdb", label: "榜单与 TMDB", icon: <FilmIcon className="size-4" /> },
      { key: "notifications", label: "消息通知", icon: <InboxIcon className="size-4" /> },
      { key: "openlist", label: "OpenList（可选）", icon: <FolderIcon className="size-4" /> },
    ],
  },
  {
    title: "性能与安全",
    items: [
      { key: "playback", label: "播放链路", icon: <PlayCircleIcon className="size-4" /> },
      { key: "tasks", label: "任务并发", icon: <SlidersIcon className="size-4" /> },
      { key: "snapshots", label: "目录快照", icon: <DatabaseIcon className="size-4" /> },
      { key: "system", label: "运行环境与安全", icon: <ShieldIcon className="size-4" /> },
    ],
  },
];

export default function SettingsPage() {
  const [activeKey, setActiveKey] = useState<SectionKey>("quark");
  const query = useQuery({
    queryKey: ["settings"],
    queryFn: () => api<SettingsResponse>("/api/v1/settings"),
  });
  const notifQuery = useQuery({
    queryKey: ["incident-notifications"],
    queryFn: () => api<NotificationSettings>("/api/v1/incidents/notifications"),
  });

  if (query.isLoading) return <LoadingState label="正在读取系统配置…" />;
  if (query.error || !query.data) {
    return <Alert tone="danger">{(query.error as Error)?.message || "配置加载失败"}</Alert>;
  }

  const groups = query.data.groups;
  const runtime = query.data.runtime;

  const isSectionReady = (key: SectionKey): boolean | null => {
    if (key === "notifications") return Boolean(notifQuery.data?.enabled && notifQuery.data?.configured);
    if (key === "system" || key === "playback" || key === "tasks" || key === "snapshots") return null;
    const sec = configSections[key];
    if (!sec.readyKeys) return null;
    if (key === "quark" && runtime?.quark_adapter_mode === "mock") return true;
    return sec.readyKeys.some((k) => Boolean(groups[key]?.[k]?.configured));
  };

  return (
    <div>
      <PageHeader
        title="系统设置"
        desc="所有核心服务、通知推送与性能参数均在此直接编辑与测试，敏感凭据默认加密只写不回显。"
      />

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-[15rem_minmax(0,1fr)]">
        {/* 左侧分组导航（小屏横排胶囊，桌面端吸顶侧栏） */}
        <aside aria-label="设置分组" className="lg:sticky lg:top-[5rem] lg:self-start">
          <div className="flex gap-1.5 overflow-x-auto pb-1 lg:flex-col lg:gap-5 lg:overflow-visible lg:pb-0">
            {navGroups.map((group) => (
              <div key={group.title} className="flex shrink-0 gap-1.5 lg:flex-col lg:gap-1">
                <div className="hidden px-2.5 text-3xs font-semibold uppercase tracking-eyebrow text-ink-faint lg:block">
                  {group.title}
                </div>
                {group.items.map((item) => {
                  const active = activeKey === item.key;
                  const ready = isSectionReady(item.key);
                  return (
                    <button
                      key={item.key}
                      type="button"
                      onClick={() => setActiveKey(item.key)}
                      className={`sw-focus flex shrink-0 items-center gap-2.5 rounded-field px-3 py-2 text-left text-sm transition ${
                        active
                          ? "bg-surface font-medium text-ink shadow-card ring-1 ring-inset ring-line"
                          : "text-ink-soft hover:bg-fill hover:text-ink"
                      }`}
                    >
                      <span className={active ? "text-accent" : "text-ink-faint"}>{item.icon}</span>
                      <span className="min-w-0 flex-1 truncate">{item.label}</span>
                      {ready !== null && (
                        <StatusDot
                          tone={ready ? "success" : item.key === "openlist" || item.key === "notifications" ? "default" : "warning"}
                        />
                      )}
                    </button>
                  );
                })}
              </div>
            ))}
          </div>
        </aside>

        {/* 右侧直出式主内容区 */}
        <div className="min-w-0">
          {activeKey === "notifications" ? (
            notifQuery.data ? (
              <InlineNotificationPanel initial={notifQuery.data} />
            ) : (
              <LoadingState label="正在读取通知配置…" />
            )
          ) : activeKey === "snapshots" ? (
            <CatalogSnapshotPanel />
          ) : activeKey === "system" ? (
            <SystemAndSecurityPanel runtime={runtime} />
          ) : (
            <InlineSettingsForm
              key={activeKey}
              section={configSections[activeKey]}
              group={groups[activeKey] || {}}
              runtime={runtime}
            />
          )}
        </div>
      </div>
    </div>
  );
}

function InlineSettingsForm({
  section,
  group,
  runtime,
}: {
  section: ConfigSection;
  group: Record<string, SettingValue>;
  runtime?: RuntimeMeta;
}) {
  const client = useQueryClient();
  const toast = useToast();
  const [qrOpen, setQrOpen] = useState(false);
  const [original, setOriginal] = useState(() => sectionDraft(section, group));
  const [values, setValues] = useState(() => sectionDraft(section, group));
  const [dirty, setDirty] = useState<Set<string>>(new Set());
  const [clearedSecrets, setClearedSecrets] = useState<Set<string>>(new Set());
  const [visibleSecrets, setVisibleSecrets] = useState<Set<string>>(new Set());
  const [revealedLoaded, setRevealedLoaded] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);

  useEffect(() => {
    const fresh = sectionDraft(section, group);
    setOriginal(fresh);
    setValues(fresh);
    setDirty(new Set());
    setClearedSecrets(new Set());
    setVisibleSecrets(new Set());
    setRevealedLoaded(false);
    setTestResult(null);
  }, [section, group]);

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
          if (!dirty.has(k) && !clearedSecrets.has(k)) next[k] = v;
        }
        return next;
      });
      setVisibleSecrets(new Set(Object.keys(secrets)));
      toast.info("已临时载入明文凭据", "本次查看已记入管理员安全审计日志。");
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
      toast.success(`「${section.title}」已保存`, "相关服务将在 5 秒内使用新配置。");
    },
    onError: (err: Error) => toast.error("保存失败", err.message),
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
    onError: (err: Error) => setTestResult({ ok: false, message: err.message }),
  });

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (pendingChangeCount > 0) save.mutate();
  };

  return (
    <div className="space-y-4">
      {/* 夸克扫码直通主卡片 */}
      {section.key === "quark" && (
        <div className="sw-card flex flex-wrap items-center justify-between gap-4 border-accent-line bg-accent-soft/35 p-4 sm:p-5">
          <div className="flex min-w-0 items-start gap-3">
            <IconChip tone="accent">
              <CloudIcon className="size-5" />
            </IconChip>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-sm font-semibold text-ink">夸克 App 一键扫码登录（推荐）</h2>
                <Badge tone={group.quark_cookie?.configured ? "success" : "warning"} dot>
                  {group.quark_cookie?.configured ? "Cookie 已配置" : "待授权"}
                </Badge>
                {runtime?.quark_adapter_mode === "mock" && (
                  <Badge tone="warning">当前为 mock 模式</Badge>
                )}
              </div>
              <p className="mt-1 text-xs leading-5 text-ink-soft">
                打开手机夸克 App 扫一扫即自动捕获并加密保存 Cookie，彻底免去手动抓包。
              </p>
            </div>
          </div>
          <Button onClick={() => setQrOpen(true)}>立即扫码登录</Button>
        </div>
      )}

      <form onSubmit={submit}>
        <Card
          title={section.title}
          desc={section.desc}
          footer={
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                {section.test && (
                  <Button
                    type="button"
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
                    type="button"
                    variant="ghost"
                    size="sm"
                    loading={revealSecrets.isPending}
                    disabled={revealSecrets.isPending}
                    onClick={() => revealSecrets.mutate()}
                  >
                    <EyeIcon className="size-3.5" />
                    临时查看已存明文
                  </Button>
                )}
              </div>
              <Button
                type="submit"
                disabled={pendingChangeCount === 0 || save.isPending}
                loading={save.isPending}
              >
                {save.isPending
                  ? "保存中…"
                  : pendingChangeCount > 0
                    ? `保存更改（${pendingChangeCount}）`
                    : "已保存"}
              </Button>
            </div>
          }
        >
          <div className="space-y-4">
            {section.key === "quark" && (
              <p className="flex items-center gap-2 text-xs text-ink-faint">
                <ExternalLinkIcon className="size-3.5 shrink-0" />
                <span>
                  如需手动获取 Cookie，可登录{" "}
                  <a
                    href="https://pan.quark.cn"
                    target="_blank"
                    rel="noreferrer"
                    className="font-medium text-accent-ink underline underline-offset-2"
                  >
                    pan.quark.cn
                  </a>{" "}
                  后从浏览器开发者工具复制。
                </span>
              </p>
            )}

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              {visibleFields.map((field) => {
                const meta = group[field.key];
                const isSecret = Boolean(meta?.secret);
                const isConfigured = Boolean(meta?.configured);
                const isMarkedClear = clearedSecrets.has(field.key);
                const secretVisible = visibleSecrets.has(field.key);
                const inputId = `setting-inline-${section.key}-${field.key}`;
                return (
                  <Field
                    key={field.key}
                    label={field.label}
                    htmlFor={inputId}
                    hint={
                      isSecret && isConfigured && !revealedLoaded && !isMarkedClear
                        ? field.help
                          ? `${field.help}；已加密保存，留空保留原值`
                          : "已加密保存，留空保留原值，输入新值将覆盖"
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
                              {isMarkedClear ? "撤销" : "清空"}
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
                                  ? "已加密保存（留空不变，输入新值覆盖）"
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
                                setVisibleSecrets((current) => {
                                  const next = new Set(current);
                                  if (next.has(field.key)) next.delete(field.key);
                                  else next.add(field.key);
                                  return next;
                                })
                              }
                            >
                              <EyeIcon off={!secretVisible} className="size-4" />
                            </IconButton>
                          </span>
                        )}
                      </div>
                    )}
                  </Field>
                );
              })}
            </div>

            {section.key === "playback" && values.playback_proxy_chunk_mode === "auto" && (
              <Alert tone="info">
                自动模式会根据影片体积和时长在 64–512 MB 中动态选择有界分段，且对 Emby / SenPlayer 的开放 Range 保持连续流传输。
              </Alert>
            )}
            {testResult && <Alert tone={testResult.ok ? "success" : "danger"}>{testResult.message}</Alert>}
            {save.error && <Alert tone="danger">{(save.error as Error).message}</Alert>}
          </div>
        </Card>
      </form>

      {qrOpen && (
        <QuarkQrLoginModal
          adapterMode={runtime?.quark_adapter_mode}
          onClose={() => setQrOpen(false)}
          onSuccess={(msg) => toast.success("夸克凭据已更新", msg)}
        />
      )}
    </div>
  );
}

function InlineNotificationPanel({ initial }: { initial: NotificationSettings }) {
  const client = useQueryClient();
  const toast = useToast();
  const [notifEnabled, setNotifEnabled] = useState(Boolean(initial.enabled));
  const [channelType, setChannelType] = useState<ChannelType>(
    (initial.channel_type as ChannelType) || "webhook",
  );
  const [webhookUrl, setWebhookUrl] = useState("");
  const [tgToken, setTgToken] = useState("");
  const [tgChatId, setTgChatId] = useState(initial.telegram_chat_id || "");
  const [tgApiBase, setTgApiBase] = useState(
    initial.telegram_api_base || "https://api.telegram.org",
  );
  const [notifyOnIngest, setNotifyOnIngest] = useState(Boolean(initial.notify_on_ingest));
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);

  const canTestDraft =
    channelType === "telegram"
      ? Boolean((tgToken.trim() || initial.telegram_configured) && tgChatId.trim())
      : Boolean(webhookUrl.trim() || initial.url_configured);

  const save = useMutation({
    mutationFn: () =>
      api<NotificationSettings>("/api/v1/incidents/notifications", {
        method: "PUT",
        body: JSON.stringify({
          enabled: notifEnabled,
          channel_type: channelType,
          notify_on_ingest: notifyOnIngest,
          ...(webhookUrl.trim() ? { webhook_url: webhookUrl.trim() } : {}),
          ...(tgToken.trim() ? { telegram_bot_token: tgToken.trim() } : {}),
          ...(channelType === "telegram"
            ? {
                telegram_chat_id: tgChatId.trim(),
                telegram_api_base: tgApiBase.trim() || "https://api.telegram.org",
              }
            : {}),
        }),
      }),
    onSuccess: () => {
      setWebhookUrl("");
      setTgToken("");
      client.invalidateQueries({ queryKey: ["incident-notifications"] });
      toast.success(
        notifEnabled
          ? `已启用「${notificationChannelLabels[channelType]}」通知`
          : "外部推送已关闭",
      );
    },
    onError: (err: Error) => toast.error("保存通知设置失败", err.message),
  });

  const testPush = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; message: string }>("/api/v1/incidents/notifications/test", {
        method: "POST",
        body: JSON.stringify({
          channel_type: channelType,
          ...(webhookUrl.trim() ? { webhook_url: webhookUrl.trim() } : {}),
          ...(tgToken.trim() ? { telegram_bot_token: tgToken.trim() } : {}),
          ...(channelType === "telegram"
            ? {
                telegram_chat_id: tgChatId.trim(),
                telegram_api_base: tgApiBase.trim() || "https://api.telegram.org",
              }
            : {}),
        }),
      }),
    onSuccess: setTestResult,
    onError: (err: Error) => setTestResult({ ok: false, message: err.message }),
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    save.mutate();
  };

  return (
    <form onSubmit={submit}>
      <Card
        title="消息通知与推送渠道"
        desc="夸克 Cookie 过期告警、任务异常告警与新入库影视摘要实时推送；支持直接测试未保存草稿。"
        footer={
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button
              type="button"
              variant="outline"
              disabled={testPush.isPending || !canTestDraft}
              loading={testPush.isPending}
              onClick={() => testPush.mutate()}
            >
              发送测试通知
            </Button>
            <Button type="submit" disabled={save.isPending} loading={save.isPending}>
              保存通知设置
            </Button>
          </div>
        }
      >
        <div className="space-y-4">
          <div className="flex items-center justify-between gap-4 rounded-card border border-line p-3.5">
            <div>
              <p className="text-sm font-medium text-ink">启用外部消息推送</p>
              <p className="mt-1 text-xs text-ink-faint">开启后自动推送告警与凭据过期提醒。</p>
            </div>
            <Switch
              label="启用外部消息推送"
              checked={notifEnabled}
              onChange={() => setNotifEnabled((v) => !v)}
            />
          </div>

          <div className="space-y-2">
            <span className="block text-xs font-medium text-ink-soft">推送渠道</span>
            <Segmented
              value={channelType}
              label="通知渠道"
              onChange={(v) => {
                setChannelType(v as ChannelType);
                setTestResult(null);
              }}
              options={[
                { value: "webhook", label: "Webhook" },
                { value: "telegram", label: "Telegram" },
                { value: "feishu", label: "飞书" },
                { value: "wecom", label: "企业微信" },
              ]}
            />
          </div>

          {channelType === "telegram" ? (
            <div className="grid gap-4 sm:grid-cols-2">
              <Field
                label={initial.telegram_configured ? "更新 Bot Token" : "Bot Token"}
                htmlFor="s-tg-token"
                className="sm:col-span-2"
                hint={initial.telegram_configured ? "已加密保存，留空保留原 Token。" : "从 @BotFather 获取。"}
              >
                <input
                  id="s-tg-token"
                  type="password"
                  className={`${fieldClassLg} sw-field-mono`}
                  value={tgToken}
                  onChange={(e) => {
                    setTgToken(e.target.value);
                    setTestResult(null);
                  }}
                  placeholder={initial.telegram_configured ? "已配置，留空不变" : "123456:ABC-DEF…"}
                  required={notifEnabled && !initial.telegram_configured}
                />
              </Field>
              <Field label="Chat ID" htmlFor="s-tg-chat">
                <input
                  id="s-tg-chat"
                  className={`${fieldClassLg} sw-field-mono`}
                  value={tgChatId}
                  onChange={(e) => {
                    setTgChatId(e.target.value);
                    setTestResult(null);
                  }}
                  placeholder="-1001234567890"
                  required={notifEnabled}
                />
              </Field>
              <Field label="API Base（可选反代）" htmlFor="s-tg-base">
                <input
                  id="s-tg-base"
                  className={`${fieldClassLg} sw-field-mono`}
                  value={tgApiBase}
                  onChange={(e) => {
                    setTgApiBase(e.target.value);
                    setTestResult(null);
                  }}
                  placeholder="https://api.telegram.org"
                />
              </Field>
            </div>
          ) : (
            <Field
              label={
                initial.url_configured
                  ? `更新 ${notificationChannelLabels[channelType]} 地址`
                  : `${notificationChannelLabels[channelType]} 地址`
              }
              htmlFor="s-webhook-url"
              hint={initial.url_configured ? "已加密保存，留空保留原地址。" : "请输入完整 http(s) Webhook 地址。"}
            >
              <input
                id="s-webhook-url"
                type="password"
                className={`${fieldClassLg} sw-field-mono`}
                value={webhookUrl}
                onChange={(e) => {
                  setWebhookUrl(e.target.value);
                  setTestResult(null);
                }}
                placeholder={initial.url_configured ? "已配置，留空不变" : "https://…"}
                required={notifEnabled && !initial.url_configured}
              />
            </Field>
          )}

          <div className="flex items-center justify-between gap-4 rounded-card border border-line p-3.5">
            <div>
              <p className="text-sm font-medium text-ink">新入库作品摘要推送</p>
              <p className="mt-1 text-xs text-ink-faint">每轮自动补库有新电影/剧集/综艺上架时推送汇总。</p>
            </div>
            <Switch
              label="新入库作品摘要推送"
              checked={notifyOnIngest}
              onChange={() => setNotifyOnIngest((v) => !v)}
            />
          </div>

          {initial.last_delivery_at && (
            <p className="text-xs text-ink-faint">
              最近成功发送：{formatShortTime(initial.last_delivery_at)}
            </p>
          )}
          {testResult && <Alert tone={testResult.ok ? "success" : "danger"}>{testResult.message}</Alert>}
          {save.error && <Alert tone="danger">{save.error.message}</Alert>}
        </div>
      </Card>
    </form>
  );
}

type SnapshotItem = {
  filename: string;
  scope: "curated" | "full" | "custom";
  size_bytes: number;
  size_mb: number;
  modified_at: string;
};

type SnapshotListResponse = {
  items: SnapshotItem[];
  busy: boolean;
};

type SnapshotExportResponse = {
  filename: string;
  scope: string;
  size_bytes: number;
  size_mb: number;
  sha256_prefix: string;
  counts: Record<string, number>;
  skipped_unsafe_rows: number;
  audit_passed: boolean;
  audit_lines_scanned: number;
};

type SnapshotImportResponse = {
  ok: boolean;
  source: string;
  imported: Record<string, number>;
  audit_lines_scanned: number;
  publish_queued: boolean;
};

function CatalogSnapshotPanel() {
  const client = useQueryClient();
  const toast = useToast();
  const [exportScope, setExportScope] = useState<"curated" | "full">("curated");
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [importSearchIndex, setImportSearchIndex] = useState(true);
  const [publishAfterImport, setPublishAfterImport] = useState(true);
  const [downloadingName, setDownloadingName] = useState<string | null>(null);
  const [lastSummary, setLastSummary] = useState<{ tone: "success" | "danger"; text: string } | null>(null);

  const listQuery = useQuery({
    queryKey: ["catalog-snapshots"],
    queryFn: () => api<SnapshotListResponse>("/api/v1/catalog/snapshots"),
  });

  const exportMut = useMutation({
    mutationFn: () =>
      api<SnapshotExportResponse>("/api/v1/catalog/snapshots/export", {
        method: "POST",
        timeoutMs: 300_000,
        body: JSON.stringify({
          scope: exportScope,
          include_search_index: true,
          include_credits: true,
        }),
      }),
    onSuccess: (res) => {
      const msg = `已导出 ${res.filename}（${res.size_mb} MB，作品 ${res.counts.media_item ?? 0} 部，资源源 ${res.counts.media_source ?? 0} 条，安全审计扫描 ${res.audit_lines_scanned} 行全部通过）`;
      setLastSummary({ tone: "success", text: msg });
      toast.success("脱敏目录快照已导出并通过安全审计");
      client.invalidateQueries({ queryKey: ["catalog-snapshots"] });
    },
    onError: (err: Error) => {
      setLastSummary({ tone: "danger", text: `导出失败：${err.message}` });
      toast.error(err.message);
    },
  });

  const importMut = useMutation({
    mutationFn: async (opts: { file?: File; localFilename?: string }) => {
      const form = new FormData();
      if (opts.file) form.append("file", opts.file);
      if (opts.localFilename) form.append("local_filename", opts.localFilename);
      form.append("import_search_index", String(importSearchIndex));
      form.append("publish", String(publishAfterImport));
      return api<SnapshotImportResponse>("/api/v1/catalog/snapshots/import", {
        method: "POST",
        timeoutMs: 600_000,
        body: form,
      });
    },
    onSuccess: (res) => {
      const addedItems = res.imported.media_item ?? 0;
      const addedSources = res.imported.media_source ?? 0;
      const extra = res.publish_queued ? "；后台正在重建 STRM/NFO 并通知 Emby 刷新。" : "。";
      setLastSummary({
        tone: "success",
        text: `快照 ${res.source} 导入完成：新增作品 ${addedItems} 部、资源源 ${addedSources} 条（已幂等跳过重复项）${extra}`,
      });
      setSelectedFile(null);
      toast.success("目录快照导入成功");
      client.invalidateQueries({ queryKey: ["catalog-snapshots"] });
    },
    onError: (err: Error) => {
      setLastSummary({ tone: "danger", text: `导入失败：${err.message}` });
      toast.error(err.message);
    },
  });

  const deleteMut = useMutation({
    mutationFn: (filename: string) =>
      api<{ ok: boolean }>(`/api/v1/catalog/snapshots/${encodeURIComponent(filename)}`, {
        method: "DELETE",
      }),
    onSuccess: () => {
      toast.success("快照已删除");
      client.invalidateQueries({ queryKey: ["catalog-snapshots"] });
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const handleDownload = async (filename: string) => {
    setDownloadingName(filename);
    try {
      const token = getToken();
      const res = await fetch(`/api/v1/catalog/snapshots/${encodeURIComponent(filename)}/download`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (!res.ok) {
        throw new Error(`下载失败（HTTP ${res.status}）`);
      }
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "下载快照失败");
    } finally {
      setDownloadingName(null);
    }
  };

  const items = listQuery.data?.items ?? [];

  return (
    <div className="space-y-4">
      <Card
        title="导出脱敏目录快照"
        desc="生成可安全迁移或分享的 .swsnap.gz 快照包；强制白名单脱敏并通过零敏感信息审计。"
      >
        <div className="space-y-4">
          <Alert tone="info">
            快照仅包含公开影视元数据与规范化分享链接，不含任何封面大图、夸克 Cookie、管理员密码、播放记录、个人缓存或内网地址；未通过安全审计的文件会自动销毁。
          </Alert>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <Segmented
              value={exportScope}
              label="快照导出范围"
              onChange={(v) => setExportScope(v as "curated" | "full")}
              options={[
                { value: "curated", label: "精选开箱包（热门 + Top250 + 综艺）" },
                { value: "full", label: "全量目录包（全部有效库与索引）" },
              ]}
            />
            <Button
              type="button"
              disabled={exportMut.isPending || importMut.isPending}
              loading={exportMut.isPending}
              onClick={() => exportMut.mutate()}
            >
              <DownloadIcon className="size-3.5" />
              立即导出快照
            </Button>
          </div>
        </div>
      </Card>

      <Card
        title="上传并导入目录快照"
        desc="上传任意合规的 .swsnap.gz 目录快照，幂等合并入当前数据库（重复作品自动跳过，不覆盖个人配置）。"
      >
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-3">
            <input
              type="file"
              accept=".gz,.swsnap.gz"
              onChange={(e) => setSelectedFile(e.target.files?.[0] ?? null)}
              className="block max-w-full text-sm text-ink-soft file:mr-3 file:rounded-field file:border file:border-line file:bg-fill file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-ink hover:file:bg-surface"
            />
            <Button
              type="button"
              disabled={!selectedFile || importMut.isPending || exportMut.isPending}
              loading={importMut.isPending}
              onClick={() => selectedFile && importMut.mutate({ file: selectedFile })}
            >
              <UploadIcon className="size-3.5" />
              校验并导入
            </Button>
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="flex items-center justify-between gap-3 rounded-card border border-line p-3">
              <div>
                <p className="text-sm font-medium text-ink">同步导入分享搜索索引</p>
                <p className="mt-0.5 text-xs text-ink-faint">加速后续自动补库与定向搜索命中。</p>
              </div>
              <Switch
                label="同步导入分享搜索索引"
                checked={importSearchIndex}
                onChange={() => setImportSearchIndex((v) => !v)}
              />
            </div>
            <div className="flex items-center justify-between gap-3 rounded-card border border-line p-3">
              <div>
                <p className="text-sm font-medium text-ink">导入后重建 STRM/NFO</p>
                <p className="mt-0.5 text-xs text-ink-faint">后台快速生成目录并通知 Emby 扫描。</p>
              </div>
              <Switch
                label="导入后重建 STRM/NFO"
                checked={publishAfterImport}
                onChange={() => setPublishAfterImport((v) => !v)}
              />
            </div>
          </div>

          {lastSummary && <Alert tone={lastSummary.tone}>{lastSummary.text}</Alert>}
        </div>
      </Card>

      <Card
        title="本机已有快照包"
        desc="保存在服务端 snapshots 目录下的已审计快照，可下载留存或直接再次导入。"
        action={
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => listQuery.refetch()}
            disabled={listQuery.isFetching}
          >
            <RefreshIcon className="size-3.5" />
            刷新列表
          </Button>
        }
      >
        {listQuery.isLoading ? (
          <LoadingState label="正在读取快照列表…" />
        ) : items.length === 0 ? (
          <p className="text-sm text-ink-faint">暂无本地快照文件，可在上方点击「立即导出快照」。</p>
        ) : (
          <div className="divide-y divide-line">
            {items.map((item) => (
              <div
                key={item.filename}
                className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate font-mono text-sm font-medium text-ink">{item.filename}</span>
                    <Badge tone={item.scope === "curated" ? "accent" : item.scope === "full" ? "success" : "outline"}>
                      {item.scope === "curated" ? "精选包" : item.scope === "full" ? "全量包" : "自定义"}
                    </Badge>
                  </div>
                  <p className="mt-1 text-xs text-ink-faint">
                    体积 {item.size_mb} MB · 生成于 {formatShortTime(item.modified_at)}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={downloadingName === item.filename}
                    loading={downloadingName === item.filename}
                    onClick={() => handleDownload(item.filename)}
                  >
                    <DownloadIcon className="size-3.5" />
                    下载
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    disabled={importMut.isPending || exportMut.isPending}
                    onClick={() => importMut.mutate({ localFilename: item.filename })}
                  >
                    导入
                  </Button>
                  <IconButton
                    label={`删除 ${item.filename}`}
                    size="sm"
                    disabled={deleteMut.isPending}
                    onClick={() => {
                      if (window.confirm(`确认删除快照文件 ${item.filename}？`)) {
                        deleteMut.mutate(item.filename);
                      }
                    }}
                  >
                    <TrashIcon className="size-3.5" />
                  </IconButton>
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>
    </div>
  );
}

function SystemAndSecurityPanel({ runtime }: { runtime?: RuntimeMeta }) {
  const [cpOpen, setCpOpen] = useState(false);
  const meQuery = useQuery({
    queryKey: ["auth-me"],
    queryFn: () => api<{ username: string; is_active: boolean }>("/api/v1/auth/me"),
    staleTime: 5 * 60_000,
  });

  return (
    <div className="space-y-4">
      <Card title="账号与会话安全" desc="修改管理员登录密码会立即吊销其他设备上的旧令牌">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <div className="text-sm font-medium text-ink">
              当前管理员：{meQuery.data?.username || "admin"}
            </div>
            <p className="mt-1 text-xs text-ink-faint">
              支持随时在线修改密码；所有敏感凭据与危险操作均已自动写入「消息与日志 → 操作审计」。
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button variant="secondary" onClick={() => navigate("/audit")}>
              <ShieldIcon className="size-3.5" />
              查看审计记录
            </Button>
            <Button onClick={() => setCpOpen(true)}>
              <KeyIcon className="size-3.5" />
              修改管理员密码
            </Button>
          </div>
        </div>
      </Card>

      {runtime && (
        <Card title="服务端运行环境（只读）" desc="来自服务端 .env 环境变量配置，修改需在服务端重启容器生效">
          <dl className="divide-y divide-line text-sm">
            <div className="flex flex-wrap items-center justify-between gap-2 py-3 first:pt-0">
              <dt className="text-ink-soft">夸克适配器模式</dt>
              <dd>
                <Badge tone={runtime.quark_adapter_mode === "direct" ? "success" : "warning"} dot>
                  {runtime.quark_adapter_mode}
                </Badge>
              </dd>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 py-3">
              <dt className="text-ink-soft">夸克个人缓存目录</dt>
              <dd className="font-mono text-xs text-ink">{runtime.quark_cache_root}</dd>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 py-3">
              <dt className="text-ink-soft">播放入口基址（PUBLIC_API_BASE）</dt>
              <dd className="break-all font-mono text-xs text-ink">{runtime.public_api_base}</dd>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 py-3 last:pb-0">
              <dt className="text-ink-soft">运行环境（APP_ENV）</dt>
              <dd>
                <Badge tone="outline">{runtime.app_env}</Badge>
              </dd>
            </div>
          </dl>
        </Card>
      )}

      <Card title="首次开箱配置引导" desc="如需重新逐项核对夸克、TMDB、Emby 与搜索源就绪状态">
        <Button
          variant="secondary"
          onClick={() => {
            reopenOnboardingWizard();
            navigate("/");
          }}
        >
          <SparkleIcon className="size-3.5" />
          在首页重新打开开箱引导
        </Button>
      </Card>

      {cpOpen && (
        <ChangePasswordModal
          username={meQuery.data?.username || "admin"}
          onClose={() => setCpOpen(false)}
        />
      )}
    </div>
  );
}

function sectionDraft(section: ConfigSection, group: Record<string, SettingValue>) {
  return Object.fromEntries(
    section.fields.map((field) => {
      const item = group[field.key];
      return [field.key, item?.secret ? "" : String(item?.value ?? "")];
    }),
  );
}
