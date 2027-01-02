import type React from "react";
import { FormEvent, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, getToken, setToken } from "../lib/api";
import { formatShortTime } from "../lib/format";
import {
  Alert,
  Badge,
  Button,
  Card,
  ConfirmModal,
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
  BookmarkIcon,
  CloudIcon,
  DatabaseIcon,
  DownloadIcon,
  ExternalLinkIcon,
  EyeIcon,
  FilmIcon,
  FolderIcon,
  InboxIcon,
  KeyIcon,
  LogoutIcon,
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
  FeishuSetupGuide,
  normalizeSeriesCooldownSeconds,
  normalizeSeriesMode,
  notificationChannelLabels,
  NotificationTypeSwitches,
  type ChannelType,
  type NotificationSettings,
  type NotificationTypeFlags,
  type PlaybackStartSeriesCooldownSeconds,
  type PlaybackStartSeriesMode,
} from "../components/NotificationSettingsModal";
import { reopenOnboardingWizard } from "../components/OnboardingWizard";
import { DoubanQrLoginModal } from "../components/DoubanQrLoginModal";
import { QuarkQrLoginModal } from "../components/QuarkQrLoginModal";
import { SeedBootstrapPanel } from "../components/SeedBootstrapPanel";
import { SystemUpdatePanel } from "../components/SystemUpdatePanel";
import { useToast } from "../components/Toast";
import { navigate, useLocationSearch } from "../lib/router";
import type { GlobalSummary } from "../components/Layout";

type SettingValue = { value: unknown; configured: boolean; secret: boolean };
type RuntimeMeta = {
  quark_adapter_mode: string;
  quark_cache_root: string;
  public_api_base: string;
  app_env: string;
  version?: string;
  short_sha?: string;
  build_time?: string;
  install_mode?: string;
  image_tag?: string;
  updater_enabled?: boolean;
};
type SettingsResponse = {
  groups: Record<string, Record<string, SettingValue>>;
  runtime?: RuntimeMeta;
};
type SecretValuesResponse = { values: Record<string, string> };

type FieldDef = {
  key: string;
  label: string;
  type?: "number" | "password" | "select" | "boolean" | "emby_user";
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
  | "douban_wish"
  | "notifications"
  | "openlist"
  | "playback"
  | "tasks"
  | "snapshots"
  | "update"
  | "system";

type ConfigSection = {
  key: Exclude<SectionKey, "notifications" | "snapshots" | "update" | "system">;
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
  douban_wish: {
    key: "douban_wish",
    title: "豆瓣想看同步",
    desc: "接入个人豆瓣账号「想看」，未入库自动加入追更搜源，已入库影片同步至 Emby 原生合集（电影与整部剧集混排）。",
    test: true,
    readyKeys: ["douban_user_id"],
    fields: [
      {
        key: "douban_user_id",
        label: "豆瓣用户 ID（或个人主页链接）",
        wide: true,
        help: "支持数字 ID、个性域名，或直接粘贴 https://www.douban.com/people/你的ID/",
      },
      {
        key: "douban_cookie",
        label: "豆瓣 Cookie（可选，推荐防风控）",
        type: "password",
        wide: true,
        help: "公开主页可留空；若主页私密、历史想看较多或遇风控限流，可登录 douban.com 复制 Cookie 填入",
      },
      {
        key: "douban_wish_collection_name",
        label: "Emby 合集名称",
        help: "在 Emby 与 SenPlayer「合集」分类下显示的名称，默认「豆瓣想看」",
      },
      {
        key: "douban_wish_emby_user_id",
        label: "Emby 目标用户",
        type: "emby_user",
        help: "用于查找媒体库条目与合集上下文，默认自动选择首个管理员用户",
      },
      {
        key: "douban_wish_max_items",
        label: "单次全量同步上限",
        type: "number",
        min: 10,
        max: 2000,
        help: "按豆瓣标记想看时间倒序拉取，范围 10–2000",
      },
      {
        key: "douban_wish_auto_subscribe",
        label: "未入库影片自动加入追更并搜源",
        type: "boolean",
        wide: true,
        help: "开启后，媒体库里暂无片源的豆瓣想看会自动进入追更清单并唤醒补库，上架后自动加入 Emby 合集",
      },
      {
        key: "douban_wish_sync_removals",
        label: "取消想看 / 标为看过后自动移出合集",
        type: "boolean",
        wide: true,
        help: "仅移出 Emby 合集及本功能自动创建的待搜索追更项，绝不删除主库已入库影片",
      },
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
      { key: "douban_wish", label: "豆瓣想看", icon: <BookmarkIcon className="size-4" /> },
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
      { key: "update", label: "系统更新", icon: <DownloadIcon className="size-4" /> },
      { key: "system", label: "运行环境与安全", icon: <ShieldIcon className="size-4" /> },
    ],
  },
];

const VALID_SECTION_KEYS = new Set<SectionKey>([
  "quark",
  "emby",
  "tmdb",
  "douban_wish",
  "notifications",
  "openlist",
  "playback",
  "tasks",
  "snapshots",
  "update",
  "system",
]);

export default function SettingsPage() {
  const locationSearch = useLocationSearch();
  const [activeKey, setActiveKey] = useState<SectionKey>(() => {
    try {
      const section = new URLSearchParams(window.location.search).get("section") as SectionKey | null;
      if (section && VALID_SECTION_KEYS.has(section)) return section;
    } catch {
      /* ignore */
    }
    return "quark";
  });

  useEffect(() => {
    try {
      const section = new URLSearchParams(locationSearch).get("section") as SectionKey | null;
      if (section && VALID_SECTION_KEYS.has(section)) {
        setActiveKey(section);
      }
    } catch {
      /* ignore */
    }
  }, [locationSearch]);

  const query = useQuery({
    queryKey: ["settings"],
    queryFn: () => api<SettingsResponse>("/api/v1/settings"),
  });
  const notifQuery = useQuery({
    queryKey: ["incident-notifications"],
    queryFn: () => api<NotificationSettings>("/api/v1/incidents/notifications"),
  });
  const summaryQuery = useQuery({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    staleTime: 15_000,
  });

  if (query.isLoading) return <LoadingState label="正在读取系统配置…" />;
  if (query.error || !query.data) {
    return <Alert tone="danger">{(query.error as Error)?.message || "配置加载失败"}</Alert>;
  }

  const groups = query.data.groups;
  const runtime = query.data.runtime;
  const hasUpdateAvailable = Boolean(summaryQuery.data?.update_status?.update_available);

  const isSectionReady = (key: SectionKey): boolean | null => {
    if (key === "notifications") return Boolean(notifQuery.data?.enabled && notifQuery.data?.configured);
    if (key === "system" || key === "update" || key === "playback" || key === "tasks" || key === "snapshots") return null;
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
                      onClick={() => {
                        setActiveKey(item.key);
                        navigate(`/settings?section=${item.key}`, true);
                      }}
                      className={`sw-focus flex shrink-0 items-center gap-2.5 rounded-field px-3 py-2 text-left text-sm transition ${
                        active
                          ? "bg-surface font-medium text-ink shadow-card ring-1 ring-inset ring-line"
                          : "text-ink-soft hover:bg-fill hover:text-ink"
                      }`}
                    >
                      <span className={active ? "text-accent" : "text-ink-faint"}>{item.icon}</span>
                      <span className="min-w-0 flex-1 truncate">{item.label}</span>
                      {item.key === "update" && hasUpdateAvailable && (
                        <StatusDot tone="info" pulse />
                      )}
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
            ) : notifQuery.error ? (
              <Alert tone="danger">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <span>{(notifQuery.error as Error)?.message || "通知配置加载失败"}</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => notifQuery.refetch()}
                    loading={notifQuery.isFetching}
                  >
                    重新加载
                  </Button>
                </div>
              </Alert>
            ) : (
              <LoadingState label="正在读取通知配置…" />
            )
          ) : activeKey === "snapshots" ? (
            <CatalogSnapshotPanel />
          ) : activeKey === "update" ? (
            <SystemUpdatePanel />
          ) : activeKey === "system" ? (
            <SystemAndSecurityPanel
              runtime={runtime}
              onGoUpdate={() => setActiveKey("update")}
            />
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
  const [doubanQrOpen, setDoubanQrOpen] = useState(false);
  const [original, setOriginal] = useState(() => sectionDraft(section, group));
  const [values, setValues] = useState(() => sectionDraft(section, group));
  const [dirty, setDirty] = useState<Set<string>>(new Set());
  const [clearedSecrets, setClearedSecrets] = useState<Set<string>>(new Set());
  const [visibleSecrets, setVisibleSecrets] = useState<Set<string>>(new Set());
  const [revealedLoaded, setRevealedLoaded] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const [embyUsername, setEmbyUsername] = useState("admin");
  const [embyPassword, setEmbyPassword] = useState("");
  const [embyEnsureLibraries, setEmbyEnsureLibraries] = useState(true);
  const [embyAutoResult, setEmbyAutoResult] = useState<{ ok: boolean; message: string } | null>(null);
  const hasEmbyUserField = section.fields.some((field) => field.type === "emby_user");
  const embyUsersQuery = useQuery({
    queryKey: ["settings-emby-users"],
    enabled: hasEmbyUserField,
    queryFn: () =>
      api<{
        enabled: boolean;
        users: Array<{ id: string; name: string; is_admin: boolean; disabled: boolean }>;
        message?: string;
      }>("/api/v1/settings/emby/users"),
    staleTime: 60_000,
  });
  const hasDraftRef = useRef(false);
  hasDraftRef.current = dirty.size > 0 || clearedSecrets.size > 0 || revealedLoaded;
  const lastSectionKeyRef = useRef(section.key);

  useEffect(() => {
    const sectionChanged = lastSectionKeyRef.current !== section.key;
    lastSectionKeyRef.current = section.key;
    if (!sectionChanged && hasDraftRef.current) {
      return;
    }
    const fresh = sectionDraft(section, group);
    setOriginal(fresh);
    setValues(fresh);
    setDirty(new Set());
    setClearedSecrets(new Set());
    setVisibleSecrets(new Set());
    setRevealedLoaded(false);
    setTestResult(null);
    if (sectionChanged) {
      setEmbyPassword("");
      setEmbyAutoResult(null);
    }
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
    const isConfiguredSecret = Boolean(isSecret && group[key]?.configured);
    setValues((current) => ({ ...current, [key]: value }));
    if (isSecret && value) {
      setClearedSecrets((current) => {
        if (!current.has(key)) return current;
        const next = new Set(current);
        next.delete(key);
        return next;
      });
    } else if (isConfiguredSecret && revealedLoaded && value === "") {
      setClearedSecrets((current) => {
        if (current.has(key)) return current;
        const next = new Set(current);
        next.add(key);
        return next;
      });
    }
    setDirty((current) => {
      const next = new Set(current);
      if (isSecret && !revealedLoaded) {
        if (value === "") next.delete(key);
        else next.add(key);
      } else if (isConfiguredSecret && revealedLoaded && value === "") {
        next.delete(key);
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

  const fieldByKey = Object.fromEntries(section.fields.map((field) => [field.key, field])) as Record<
    string,
    FieldDef
  >;
  const serializeFieldValue = (key: string, raw: string) => {
    const def = fieldByKey[key];
    if (def?.type === "boolean") return raw === "true";
    return raw;
  };

  const save = useMutation({
    mutationFn: () =>
      api<SettingsResponse>("/api/v1/settings", {
        method: "PATCH",
        body: JSON.stringify({
          values: Object.fromEntries(
            savableDirty
              .filter((key) => !savableClearKeys.includes(key))
              .map((key) => [key, serializeFieldValue(key, values[key])]),
          ),
          ...(savableClearKeys.length ? { clear_keys: savableClearKeys } : {}),
        }),
      }),
    onSuccess: async () => {
      hasDraftRef.current = false;
      setDirty(new Set());
      setClearedSecrets(new Set());
      setVisibleSecrets(new Set());
      setRevealedLoaded(false);
      await Promise.all([
        client.invalidateQueries({ queryKey: ["settings"] }),
        client.invalidateQueries({ queryKey: ["douban-wish-summary"] }),
        client.invalidateQueries({ queryKey: ["douban-wish-items"] }),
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
            Object.entries(values)
              .filter(([key, val]) => !savableClearKeys.includes(key) && val !== "")
              .map(([key, val]) => [key, serializeFieldValue(key, val)]),
          ),
          ...(savableClearKeys.length ? { clear_keys: savableClearKeys } : {}),
        }),
      }),
    onSuccess: setTestResult,
    onError: (err: Error) => setTestResult({ ok: false, message: err.message }),
  });

  const [confirmQuarkLogout, setConfirmQuarkLogout] = useState(false);

  const embyAutoConfig = useMutation({
    mutationFn: () =>
      api<{
        ok: boolean;
        emby_url: string;
        server_name: string;
        version: string;
        wizard_completed: boolean;
        key_created: boolean;
        message: string;
        libraries?: {
          ok: boolean;
          created: string[];
          existing: string[];
          errors: string[];
        } | null;
      }>("/api/v1/settings/emby/auto-configure", {
        method: "POST",
        body: JSON.stringify({
          emby_url: (values.emby_url || "").trim() || undefined,
          username: embyUsername.trim() || "admin",
          password: embyPassword,
          allow_wizard: true,
          ensure_libraries: embyEnsureLibraries,
          refresh_libraries: embyEnsureLibraries,
        }),
      }),
    onSuccess: async (res) => {
      setEmbyPassword("");
      hasDraftRef.current = false;
      setDirty((prev) => {
        const next = new Set(prev);
        next.delete("emby_url");
        next.delete("emby_api_key");
        return next;
      });
      setClearedSecrets((prev) => {
        const next = new Set(prev);
        next.delete("emby_api_key");
        return next;
      });
      const createdLibs = res.libraries?.created ?? [];
      const libHint =
        createdLibs.length > 0
          ? `；已自动创建 ${createdLibs.length} 个媒体库（${createdLibs.join("、")}）`
          : res.libraries && res.libraries.ok
            ? "；标准媒体库均已就绪"
            : res.libraries?.errors?.length
              ? `；媒体库补全提醒：${res.libraries.errors[0]}`
              : "";
      const summary = `${res.message}${res.server_name ? `（${res.server_name}）` : ""}${libHint}`;
      setEmbyAutoResult({ ok: true, message: summary });
      await Promise.all([
        client.invalidateQueries({ queryKey: ["settings"] }),
        client.invalidateQueries({ queryKey: ["settings-emby-users"] }),
        client.invalidateQueries({ queryKey: ["dashboard"] }),
        client.invalidateQueries({ queryKey: ["dashboard-onboarding"] }),
        client.invalidateQueries({ queryKey: ["global-summary"] }),
      ]);
      toast.success("Emby API Key 自动获取成功", summary);
    },
    onError: (err: Error) => {
      setEmbyAutoResult({ ok: false, message: err.message });
      toast.error("自动获取 Emby API Key 失败", err.message);
    },
  });

  const embyEnsureLibs = useMutation({
    mutationFn: () =>
      api<{
        ok: boolean;
        created: string[];
        existing: string[];
        refreshed: boolean;
        errors: string[];
      }>("/api/v1/settings/emby/ensure-libraries", {
        method: "POST",
        body: JSON.stringify({ refresh: true }),
      }),
    onSuccess: async (res) => {
      const created = res.created || [];
      const msg =
        created.length > 0
          ? `已自动补全 ${created.length} 个 Emby 媒体库（${created.join("、")}），并已触发 Emby 扫描刷新。`
          : res.errors?.length
            ? `部分媒体库配置返回提醒：${res.errors[0]}`
            : `全部标准媒体库均已就绪（共 ${res.existing?.length ?? 0} 个），已触发 Emby 刷新扫描。`;
      setEmbyAutoResult({ ok: res.ok, message: msg });
      await Promise.all([
        client.invalidateQueries({ queryKey: ["dashboard"] }),
        client.invalidateQueries({ queryKey: ["dashboard-onboarding"] }),
        client.invalidateQueries({ queryKey: ["global-summary"] }),
      ]);
      if (res.ok) toast.success("Emby 媒体库已同步", msg);
      else toast.error("Emby 媒体库同步存在提醒", msg);
    },
    onError: (err: Error) => {
      setEmbyAutoResult({ ok: false, message: err.message });
      toast.error("自动补全 Emby 媒体库失败", err.message);
    },
  });

  const quarkLogout = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; remote_revoked: boolean; message: string }>(
        "/api/v1/settings/quark/logout",
        { method: "POST" },
      ),
    onSuccess: async (res) => {
      setConfirmQuarkLogout(false);
      hasDraftRef.current = false;
      setDirty((prev) => {
        const next = new Set(prev);
        next.delete("quark_cookie");
        return next;
      });
      setClearedSecrets((prev) => {
        const next = new Set(prev);
        next.delete("quark_cookie");
        return next;
      });
      await Promise.all([
        client.invalidateQueries({ queryKey: ["settings"] }),
        client.invalidateQueries({ queryKey: ["dashboard"] }),
        client.invalidateQueries({ queryKey: ["dashboard-onboarding"] }),
        client.invalidateQueries({ queryKey: ["global-summary"] }),
        client.invalidateQueries({ queryKey: ["quark-storage"] }),
        client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] }),
      ]);
      toast.success("已退出夸克网盘账号", res.message);
    },
    onError: (err: Error) => toast.error("退出夸克账号失败", err.message),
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
                打开手机夸克 App 扫一扫即自动捕获并加密保存 Cookie，彻底免去手动抓包；切换账号或卸载前可随时一键退出登录。
              </p>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {group.quark_cookie?.configured && (
              <Button
                type="button"
                variant="secondary"
                onClick={() => setConfirmQuarkLogout(true)}
              >
                <LogoutIcon className="size-4" />
                退出登录
              </Button>
            )}
            <Button onClick={() => setQrOpen(true)}>
              {group.quark_cookie?.configured ? "重新扫码 / 切换账号" : "立即扫码登录"}
            </Button>
          </div>
        </div>
      )}

      {confirmQuarkLogout && (
        <ConfirmModal
          title="确认退出当前夸克网盘账号？"
          confirmLabel="确认退出并清除凭据"
          tone="danger"
          pending={quarkLogout.isPending}
          error={(quarkLogout.error as Error | null)?.message}
          onClose={() => setConfirmQuarkLogout(false)}
          onConfirm={() => quarkLogout.mutate()}
        >
          确认后将立即清除本机数据库保存的夸克登录 Cookie，并尝试通知夸克服务端注销当前网页会话。本操作<strong>不会删除</strong>你夸克网盘中的任何文件或缓存目录；如需在云端进一步确认下线，可在手机夸克 App「设置 → 账号与安全 → 登录设备管理」检查。
        </ConfirmModal>
      )}

      {/* Emby 管理员账号密码一键获取 API Key 与补全媒体库主卡片 */}
      {section.key === "emby" && (
        <div className="sw-card space-y-3 border-accent-line bg-accent-soft/35 p-4 sm:p-5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex min-w-0 items-start gap-3">
              <IconChip tone="accent">
                <KeyIcon className="size-5" />
              </IconChip>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-sm font-semibold text-ink">
                    一键使用 Emby 账号密码自动获取 API Key（推荐）
                  </h2>
                  <Badge tone={group.emby_api_key?.configured ? "success" : "warning"} dot>
                    {group.emby_api_key?.configured ? "API Key 已配置" : "待配置"}
                  </Badge>
                </div>
                <p className="mt-1 text-xs leading-5 text-ink-soft">
                  输入 Emby 管理员账号和密码，系统会自动完成全新 Emby 初始化向导（若尚未初始化）、向 Emby 签发专属的{" "}
                  <code className="font-mono">StreamWeave</code> 永久 API Key 并加密保存，同时自动补齐全部标准影视媒体库。
                  <strong>密码仅用于本次临时认证，绝不会被保存或写入日志。</strong>
                </p>
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label
                htmlFor="emby-auto-username"
                className="mb-1 block text-xs font-medium text-ink-soft"
              >
                Emby 管理员用户名
              </label>
              <input
                id="emby-auto-username"
                type="text"
                autoComplete="username"
                value={embyUsername}
                onChange={(e) => setEmbyUsername(e.target.value)}
                placeholder="默认内置 Emby 为 admin"
                className={fieldClassLg}
              />
            </div>
            <div>
              <label
                htmlFor="emby-auto-password"
                className="mb-1 block text-xs font-medium text-ink-soft"
              >
                Emby 管理员密码
              </label>
              <input
                id="emby-auto-password"
                type="password"
                autoComplete="current-password"
                value={embyPassword}
                onChange={(e) => setEmbyPassword(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    if (!embyAutoConfig.isPending) embyAutoConfig.mutate();
                  }
                }}
                placeholder="输入 Emby 管理员密码（内置默认 admin）"
                className={fieldClassLg}
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <label className="flex cursor-pointer select-none items-center gap-2 text-xs text-ink-soft">
              <input
                type="checkbox"
                checked={embyEnsureLibraries}
                onChange={(e) => setEmbyEnsureLibraries(e.target.checked)}
                className="rounded border-line-strong"
              />
              <span>获取密钥后自动补全并刷新 StreamWeave 标准 Emby 媒体库</span>
            </label>
            <div className="flex flex-wrap items-center gap-2">
              {group.emby_api_key?.configured && (
                <Button
                  type="button"
                  variant="secondary"
                  loading={embyEnsureLibs.isPending}
                  disabled={embyEnsureLibs.isPending || embyAutoConfig.isPending}
                  onClick={() => embyEnsureLibs.mutate()}
                >
                  <RefreshIcon className="size-4" />
                  自动补全并刷新媒体库
                </Button>
              )}
              <Button
                type="button"
                loading={embyAutoConfig.isPending}
                disabled={embyAutoConfig.isPending || !embyUsername.trim()}
                onClick={() => embyAutoConfig.mutate()}
              >
                <KeyIcon className="size-4" />
                {group.emby_api_key?.configured ? "重新自动获取 API Key" : "自动获取并保存 API Key"}
              </Button>
            </div>
          </div>

          {embyAutoResult && (
            <Alert tone={embyAutoResult.ok ? "success" : "danger"}>{embyAutoResult.message}</Alert>
          )}
        </div>
      )}

      {/* 豆瓣精选榜单合集直通卡片 */}
      {section.key === "tmdb" && (
        <div className="sw-card flex flex-wrap items-center justify-between gap-4 border-accent-line bg-accent-soft/30 p-4 sm:p-5">
          <div className="flex min-w-0 items-start gap-3">
            <IconChip tone="accent">
              <SparkleIcon className="size-5" />
            </IconChip>
            <div className="min-w-0">
              <h2 className="text-sm font-semibold text-ink">Emby 豆瓣精选榜单合集</h2>
              <p className="mt-1 text-xs leading-5 text-ink-soft">
                可在「影视中心 → 豆瓣合集」中按需开启或关闭 Top250、一周口碑、高分恐怖/悬疑/科幻电影及经典高分剧集等 28 个豆瓣榜单。
              </p>
            </div>
          </div>
          <Button size="sm" variant="secondary" onClick={() => navigate("/douban-collections")}>
            管理合集榜单
          </Button>
        </div>
      )}

      {/* 豆瓣想看按 Emby 成员独立管理直通卡片 */}
      {section.key === "douban_wish" && (
        <div className="sw-card flex flex-wrap items-center justify-between gap-4 border-accent-line bg-accent-soft/35 p-4 sm:p-5">
          <div className="flex min-w-0 items-start gap-3">
            <IconChip tone="accent">
              <BookmarkIcon className="size-5" />
            </IconChip>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-sm font-semibold text-ink">按 Emby 成员独立管理「豆瓣想看」</h2>
                <Badge tone="info" dot>
                  多用户隔离已启用
                </Badge>
              </div>
              <p className="mt-1 text-xs leading-5 text-ink-soft">
                每位 Emby 成员拥有彼此隔离的专属「豆瓣想看」合集（客户端统一展示为「豆瓣想看」并置顶最左首位；未绑定成员展示带默认封面的空合集，公共合集全员可见）。请前往「豆瓣想看」页面为每位成员分别扫码或手动绑定，下方仅用于设置全局默认合集名称与回退参数。
              </p>
            </div>
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <Button onClick={() => navigate("/douban-wish")}>前往按用户管理</Button>
            <Button size="sm" variant="secondary" onClick={() => setDoubanQrOpen(true)}>
              默认账号扫码
            </Button>
          </div>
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
                    {field.type === "boolean" ? (
                      <div className="flex items-center justify-between gap-3 rounded-field border border-line bg-surface px-3.5 py-2.5">
                        <span className="text-xs text-ink-soft">
                          {values[field.key] === "true" ? "已启用" : "已关闭"}
                        </span>
                        <Switch
                          checked={values[field.key] === "true"}
                          label={field.label}
                          onChange={() =>
                            change(field.key, values[field.key] === "true" ? "false" : "true")
                          }
                        />
                      </div>
                    ) : field.type === "emby_user" ? (
                      <div className="space-y-1.5">
                        <select
                          id={inputId}
                          value={values[field.key] || ""}
                          onChange={(event) => change(field.key, event.target.value)}
                          className={fieldClassLg}
                        >
                          <option value="">自动选择（首个管理员用户）</option>
                          {(embyUsersQuery.data?.users || []).map((user) => (
                            <option key={user.id} value={user.id}>
                              {user.name}
                              {user.is_admin ? "（管理员）" : ""}
                              {user.disabled ? "（已禁用）" : ""}
                            </option>
                          ))}
                          {values[field.key] &&
                            !(embyUsersQuery.data?.users || []).some((u) => u.id === values[field.key]) && (
                              <option value={values[field.key]}>已配置用户（{values[field.key]}）</option>
                            )}
                        </select>
                        {embyUsersQuery.data?.message && (
                          <p className="text-2xs text-ink-faint">{embyUsersQuery.data.message}</p>
                        )}
                      </div>
                    ) : field.type === "select" ? (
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

      {doubanQrOpen && (
        <DoubanQrLoginModal
          onClose={() => setDoubanQrOpen(false)}
          onSuccess={(msg) => toast.success("豆瓣账号已接入", msg)}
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
  const [fsAppId, setFsAppId] = useState(initial.feishu_app_id || "");
  const [fsAppSecret, setFsAppSecret] = useState("");
  const [fsReceiveId, setFsReceiveId] = useState(initial.feishu_receive_id || "");
  const [fsReceiveIdTouched, setFsReceiveIdTouched] = useState(false);
  const [fsAllowedOpenIds, setFsAllowedOpenIds] = useState(initial.feishu_allowed_open_ids || "");
  const [fsAllowedTouched, setFsAllowedTouched] = useState(false);
  const [fsSearchOnlyOpenIds, setFsSearchOnlyOpenIds] = useState(
    initial.feishu_search_only_open_ids || "",
  );
  const [fsSearchOnlyTouched, setFsSearchOnlyTouched] = useState(false);
  const [fsApiBase, setFsApiBase] = useState(initial.feishu_api_base || "https://open.feishu.cn");
  const [issuedBindCode, setIssuedBindCode] = useState<{ code: string; expires_at: string } | null>(null);
  const [issuedMemberInvite, setIssuedMemberInvite] = useState<{
    code: string;
    expires_at: string;
  } | null>(null);
  const [typeFlags, setTypeFlags] = useState<NotificationTypeFlags>({
    notify_on_playback_error: initial.notify_on_playback_error ?? true,
    notify_on_repair_result: initial.notify_on_repair_result ?? true,
    notify_on_playback_start: initial.notify_on_playback_start ?? false,
    notify_on_system_error: initial.notify_on_system_error ?? true,
    notify_on_ingest: Boolean(initial.notify_on_ingest),
    notify_on_catalog_failure: Boolean(initial.notify_on_catalog_failure),
  });
  const [seriesMode, setSeriesMode] = useState<PlaybackStartSeriesMode>(
    normalizeSeriesMode(initial.playback_start_series_mode),
  );
  const [seriesCooldownSeconds, setSeriesCooldownSeconds] =
    useState<PlaybackStartSeriesCooldownSeconds>(
      normalizeSeriesCooldownSeconds(initial.playback_start_series_cooldown_seconds),
    );
  const toggleFlag = (key: keyof NotificationTypeFlags) =>
    setTypeFlags((prev) => ({ ...prev, [key]: !prev[key] }));
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);

  useEffect(() => {
    if (!fsReceiveIdTouched && initial.feishu_receive_id) {
      setFsReceiveId(initial.feishu_receive_id);
    }
  }, [initial.feishu_receive_id, fsReceiveIdTouched]);

  useEffect(() => {
    if (!fsAllowedTouched && initial.feishu_allowed_open_ids) {
      setFsAllowedOpenIds(initial.feishu_allowed_open_ids);
    }
  }, [initial.feishu_allowed_open_ids, fsAllowedTouched]);

  useEffect(() => {
    if (!fsSearchOnlyTouched && initial.feishu_search_only_open_ids !== undefined) {
      setFsSearchOnlyOpenIds(initial.feishu_search_only_open_ids || "");
    }
  }, [initial.feishu_search_only_open_ids, fsSearchOnlyTouched]);

  const issueBindCode = useMutation({
    mutationFn: () =>
      api<{ code: string; expires_at: string; ttl_seconds: number }>(
        "/api/v1/incidents/notifications/feishu-bind-code",
        { method: "POST" },
      ),
    onSuccess: (res) => {
      setIssuedBindCode({ code: res.code, expires_at: res.expires_at });
      client.invalidateQueries({ queryKey: ["incident-notifications"] });
      toast.success("已生成管理员首次绑定口令", `请在 5 分钟内向飞书机器人发送「绑定 ${res.code}」。`);
    },
    onError: (err: Error) => toast.error("生成绑定口令失败", err.message),
  });

  const issueMemberInvite = useMutation({
    mutationFn: () =>
      api<{ code: string; expires_at: string; ttl_seconds: number }>(
        "/api/v1/incidents/notifications/feishu-member-invite-code",
        { method: "POST" },
      ),
    onSuccess: (res) => {
      setIssuedMemberInvite({ code: res.code, expires_at: res.expires_at });
      client.invalidateQueries({ queryKey: ["incident-notifications"] });
      toast.success(
        "已生成普通用户邀请口令",
        `请让对方在 30 分钟内向飞书机器人发送「加入 ${res.code}」。`,
      );
    },
    onError: (err: Error) => toast.error("生成普通用户邀请口令失败", err.message),
  });

  const canTestDraft =
    channelType === "telegram"
      ? Boolean((tgToken.trim() || initial.telegram_configured) && tgChatId.trim())
      : channelType === "feishu_app"
        ? Boolean(fsAppId.trim() && (fsAppSecret.trim() || initial.feishu_app_configured))
        : Boolean(webhookUrl.trim() || initial.url_configured);

  const save = useMutation({
    mutationFn: () =>
      api<NotificationSettings>("/api/v1/incidents/notifications", {
        method: "PUT",
        body: JSON.stringify({
          enabled: notifEnabled,
          channel_type: channelType,
          ...typeFlags,
          playback_start_series_mode: seriesMode,
          playback_start_series_cooldown_seconds: seriesCooldownSeconds,
          ...(webhookUrl.trim() ? { webhook_url: webhookUrl.trim() } : {}),
          ...(tgToken.trim() ? { telegram_bot_token: tgToken.trim() } : {}),
          ...(channelType === "telegram"
            ? {
                telegram_chat_id: tgChatId.trim(),
                telegram_api_base: tgApiBase.trim() || "https://api.telegram.org",
              }
            : {}),
          ...(channelType === "feishu_app"
            ? {
                feishu_app_id: fsAppId.trim(),
                ...(fsAppSecret.trim() ? { feishu_app_secret: fsAppSecret.trim() } : {}),
                ...(fsReceiveIdTouched || fsReceiveId.trim()
                  ? { feishu_receive_id: fsReceiveId.trim() }
                  : {}),
                ...(fsAllowedTouched || fsAllowedOpenIds.trim()
                  ? { feishu_allowed_open_ids: fsAllowedOpenIds.trim() }
                  : {}),
                ...(fsSearchOnlyTouched || fsSearchOnlyOpenIds.trim()
                  ? { feishu_search_only_open_ids: fsSearchOnlyOpenIds.trim() }
                  : {}),
                feishu_api_base: fsApiBase.trim() || "https://open.feishu.cn",
              }
            : {}),
        }),
      }),
    onSuccess: () => {
      setWebhookUrl("");
      setTgToken("");
      setFsAppSecret("");
      setFsReceiveIdTouched(false);
      setFsAllowedTouched(false);
      setFsSearchOnlyTouched(false);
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
          ...(channelType === "feishu_app"
            ? {
                feishu_app_id: fsAppId.trim(),
                ...(fsAppSecret.trim() ? { feishu_app_secret: fsAppSecret.trim() } : {}),
                feishu_receive_id: fsReceiveId.trim(),
                feishu_api_base: fsApiBase.trim() || "https://open.feishu.cn",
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
                { value: "feishu_app", label: "飞书机器人" },
                { value: "feishu", label: "飞书 Webhook" },
                { value: "telegram", label: "Telegram" },
                { value: "wecom", label: "企业微信" },
                { value: "webhook", label: "Webhook" },
              ]}
            />
          </div>

          {channelType === "feishu_app" ? (
            <div className="space-y-4">
              {initial.feishu_bot_status && (
                <Alert tone={initial.feishu_bot_status.connected ? "success" : "warning"}>
                  {initial.feishu_bot_status.connected
                    ? "飞书长连接机器人已在线：支持 Card 2.0 单卡片控制面板、海报图文通知、底部快捷菜单与表单搜片。"
                    : `飞书长连接未就绪${initial.feishu_bot_status.last_error ? `：${initial.feishu_bot_status.last_error}` : "（保存启用后约 15 秒内自动建连）"}`}
                </Alert>
              )}
              <FeishuSetupGuide />
              <div className="grid gap-4 sm:grid-cols-2">
                <Field
                  label="App ID"
                  htmlFor="s-fs-appid"
                  hint="飞书开放平台自建应用的 App ID（cli_ 开头）。"
                >
                  <input
                    id="s-fs-appid"
                    className={`${fieldClassLg} sw-field-mono`}
                    value={fsAppId}
                    onChange={(e) => {
                      setFsAppId(e.target.value);
                      setTestResult(null);
                    }}
                    placeholder="cli_a1b2c3d4e5f6..."
                    required={notifEnabled}
                  />
                </Field>
                <Field
                  label={initial.feishu_app_configured ? "更新 App Secret" : "App Secret"}
                  htmlFor="s-fs-secret"
                  hint={initial.feishu_app_configured ? "已加密保存，留空保留原 Secret。" : "飞书自建应用凭证。"}
                >
                  <input
                    id="s-fs-secret"
                    type="password"
                    className={`${fieldClassLg} sw-field-mono`}
                    value={fsAppSecret}
                    onChange={(e) => {
                      setFsAppSecret(e.target.value);
                      setTestResult(null);
                    }}
                    placeholder={initial.feishu_app_configured ? "已配置，留空不变" : "请输入 App Secret"}
                    required={notifEnabled && !initial.feishu_app_configured}
                  />
                </Field>
                <Field
                  label="通知接收者 ID（选填，支持一次性口令绑定）"
                  htmlFor="s-fs-receive"
                  className="sm:col-span-2"
                  hint="支持个人 open_id（ou_开头）或群 chat_id（oc_开头）；未手动修改留空不会覆盖后台已绑定的接收者。"
                  aside={
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={issueBindCode.isPending}
                      loading={issueBindCode.isPending}
                      onClick={() => issueBindCode.mutate()}
                    >
                      生成管理员首次绑定口令
                    </Button>
                  }
                >
                  <input
                    id="s-fs-receive"
                    className={`${fieldClassLg} sw-field-mono`}
                    value={fsReceiveId}
                    onChange={(e) => {
                      setFsReceiveIdTouched(true);
                      setFsReceiveId(e.target.value);
                      setTestResult(null);
                    }}
                    placeholder="ou_xxx 或 oc_xxx（未修改留空将保留已绑定目标）"
                  />
                </Field>
                {issuedBindCode && (
                  <div className="sm:col-span-2">
                    <Alert tone="info">
                      请在 5 分钟内（有效期至 {formatShortTime(issuedBindCode.expires_at)}）向飞书机器人私聊发送{" "}
                      <code className="rounded bg-surface px-1.5 py-0.5 font-mono font-semibold text-ink">
                        绑定 {issuedBindCode.code}
                      </code>{" "}
                      完成管理员首次绑定与通知目标设置（仅当管理员白名单为空时生效；单次有效，用完即失效）。
                    </Alert>
                  </div>
                )}
                <Field
                  label="管理员 Open ID 白名单（全权控制）"
                  htmlFor="s-fs-allowed"
                  hint="多个用逗号分隔；拥有全部控制台、告警、修复与任务权限。已有管理员后，他人无法通过绑定口令提权为管理员。"
                >
                  <input
                    id="s-fs-allowed"
                    className={`${fieldClassLg} sw-field-mono`}
                    value={fsAllowedOpenIds}
                    onChange={(e) => {
                      setFsAllowedTouched(true);
                      setFsAllowedOpenIds(e.target.value);
                    }}
                    placeholder="ou_xxx,ou_yyy"
                  />
                </Field>
                <Field label="飞书 API Base（默认国内版）" htmlFor="s-fs-base">
                  <input
                    id="s-fs-base"
                    className={`${fieldClassLg} sw-field-mono`}
                    value={fsApiBase}
                    onChange={(e) => setFsApiBase(e.target.value)}
                    placeholder="https://open.feishu.cn"
                  />
                </Field>
                <Field
                  label="普通用户 Open ID 白名单（仅搜片入库）"
                  htmlFor="s-fs-search-only"
                  className="sm:col-span-2"
                  hint="多个用逗号分隔；仅允许发片名搜索新片并入库，自动禁止访问控制台、告警、想看、修复或替换已有片源。可随时删掉对应 Open ID 收回权限。"
                  aside={
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={issueMemberInvite.isPending}
                      loading={issueMemberInvite.isPending}
                      onClick={() => issueMemberInvite.mutate()}
                    >
                      生成普通用户邀请口令
                    </Button>
                  }
                >
                  <input
                    id="s-fs-search-only"
                    className={`${fieldClassLg} sw-field-mono`}
                    value={fsSearchOnlyOpenIds}
                    onChange={(e) => {
                      setFsSearchOnlyTouched(true);
                      setFsSearchOnlyOpenIds(e.target.value);
                    }}
                    placeholder="ou_guest_1,ou_guest_2（也可生成邀请口令让对方发「加入 口令」自动登记）"
                  />
                </Field>
                {issuedMemberInvite && (
                  <div className="sm:col-span-2">
                    <Alert tone="info">
                      请将以下指令发给家人/朋友，在 30 分钟内（有效期至 {formatShortTime(issuedMemberInvite.expires_at)}）向飞书机器人私聊发送{" "}
                      <code className="rounded bg-surface px-1.5 py-0.5 font-mono font-semibold text-ink">
                        加入 {issuedMemberInvite.code}
                      </code>{" "}
                      即可自动登记为普通用户（仅搜片入库权限，单次有效，绝不会获得管理员权限）。
                    </Alert>
                  </div>
                )}
              </div>
            </div>
          ) : channelType === "telegram" ? (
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

          <NotificationTypeSwitches
            flags={typeFlags}
            onToggle={toggleFlag}
            seriesMode={seriesMode}
            onChangeSeriesMode={setSeriesMode}
            seriesCooldownSeconds={seriesCooldownSeconds}
            onChangeSeriesCooldownSeconds={setSeriesCooldownSeconds}
          />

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
  const fileInputRef = useRef<HTMLInputElement>(null);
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
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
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
      if (res.status === 401) {
        setToken(null);
        navigate("/login");
        throw new Error("登录状态已过期，请重新登录");
      }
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
      <SeedBootstrapPanel variant="settings" />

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
              ref={fileInputRef}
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

function SystemAndSecurityPanel({
  runtime,
  onGoUpdate,
}: {
  runtime?: RuntimeMeta;
  onGoUpdate: () => void;
}) {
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
        <Card
          title="服务端运行环境（只读）"
          desc="来自服务端 .env 环境变量配置与构建元数据，修改需在服务端重启容器生效"
          action={
            <Button type="button" size="sm" variant="secondary" onClick={onGoUpdate}>
              <DownloadIcon className="size-3.5" />
              检查系统更新
            </Button>
          }
        >
          <dl className="divide-y divide-line text-sm">
            {runtime.version && (
              <div className="flex flex-wrap items-center justify-between gap-2 py-3 first:pt-0">
                <dt className="text-ink-soft">当前版本与安装方式</dt>
                <dd className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-xs font-medium text-ink">
                    {runtime.version}
                    {runtime.short_sha ? ` (${runtime.short_sha})` : ""}
                  </span>
                  <Badge tone={runtime.install_mode === "prebuilt" ? "info" : "outline"}>
                    {runtime.install_mode === "prebuilt" ? "GitHub 预构建" : "本地源码构建"}
                  </Badge>
                </dd>
              </div>
            )}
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
      if (item?.secret) return [field.key, ""];
      if (field.type === "boolean") {
        const raw = item?.value;
        const boolVal =
          typeof raw === "boolean"
            ? raw
            : String(raw ?? "").trim().toLowerCase() === "true";
        return [field.key, boolVal ? "true" : "false"];
      }
      return [field.key, String(item?.value ?? "")];
    }),
  );
}
