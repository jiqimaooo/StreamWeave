import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, PageHeader } from "../components/ui";

type SettingValue = { value: unknown; configured: boolean; secret: boolean };
type SettingsResponse = { groups: Record<string, Record<string, SettingValue>> };
type SecretValuesResponse = { values: Record<string, string> };
type Field = {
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
  fields: Field[];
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
      { key: "play_url_cache_ttl", label: "播放地址缓存（秒）", type: "number" },
      { key: "quark_min_video_size_mb", label: "最小视频大小（MB）", type: "number" },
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
      { key: "trending_source", label: "热门数据源", type: "select", options: ["douban", "tmdb"], help: "douban（默认）：豆瓣热门电影与热播新剧；tmdb：TMDB 本周热门" },
      { key: "tmdb_language", label: "元数据语言" },
      { key: "tmdb_read_access_token", label: "API 读访问令牌", type: "password", wide: true },
      { key: "tmdb_api_key", label: "API Key", type: "password", help: "令牌与 API Key 配置任意一种即可" },
      { key: "tmdb_movie_release_delay_days", label: "电影上映后等待天数", type: "number" },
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
    desc: "虚拟媒体库与 WebDAV 访问",
    test: true,
    fields: [
      { key: "openlist_url", label: "OpenList 地址", wide: true },
      { key: "openlist_username", label: "管理员用户名" },
      { key: "openlist_password", label: "管理员密码", type: "password" },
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
        label: "手动分段大小（MB）",
        type: "number",
        min: 8,
        max: 512,
        help: "可设置 8–512 MB；数值越大，请求次数越少，但单次失败后的重试成本也越高。",
        visibleWhen: { key: "playback_proxy_chunk_mode", value: "manual" },
      },
      { key: "transfer_wait_timeout", label: "播放准备超时（秒）", type: "number" },
      { key: "transfer_poll_interval", label: "状态轮询间隔（秒）", type: "number" },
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
      { key: "catalog_supplement_target_concurrency", label: "补库目标并发", type: "number" },
      { key: "quark_share_candidate_concurrency", label: "夸克候选验证并发", type: "number" },
      { key: "catalog_supplement_batch_size", label: "补库批量大小", type: "number" },
      { key: "search_index_prefetch_concurrency", label: "索引预抓取并发", type: "number" },
    ],
    summaries: [
      { label: "补库目标并发", keys: ["catalog_supplement_target_concurrency"] },
      { label: "候选验证并发", keys: ["quark_share_candidate_concurrency"] },
      { label: "补库批量", keys: ["catalog_supplement_batch_size"] },
      { label: "索引预抓取并发", keys: ["search_index_prefetch_concurrency"] },
    ],
  },
];
const sectionOrder = ["quark", "openlist", "emby", "tmdb", "playback", "tasks"];
const orderedSections = sectionOrder.map((key) => sections.find((section) => section.key === key)!);

export default function SettingsPage() {
  const query = useQuery({ queryKey: ["settings"], queryFn: () => api<SettingsResponse>("/api/v1/settings") });
  const [notice, setNotice] = useState<{ tone: "info" | "danger"; text: string } | null>(null);

  if (query.isLoading) return <div className="text-sm text-slate-500">正在读取配置…</div>;
  if (query.error || !query.data) return <Alert tone="danger">{(query.error as Error)?.message || "配置加载失败"}</Alert>;

  return (
    <div>
      <PageHeader title="系统设置" desc="按功能分组查看配置，编辑后仅保存当前卡片" />
      {notice && <div className="mb-4"><Alert tone={notice.tone}>{notice.text}</Alert></div>}
      <div className="grid grid-cols-1 items-start gap-3 md:grid-cols-2 xl:grid-cols-3">
        {orderedSections.map((section) => (
          <SettingsCard
            key={section.key}
            section={section}
            group={query.data.groups[section.key] || {}}
            onNotice={(next) => setNotice(next)}
          />
        ))}
      </div>
    </div>
  );
}

function SettingsCard({ section, group, onNotice }: {
  section: Section;
  group: Record<string, SettingValue>;
  onNotice: (notice: { tone: "info" | "danger"; text: string }) => void;
}) {
  const [editing, setEditing] = useState(false);

  return (
    <article className="flex h-[260px] flex-col rounded-xl border border-slate-200 bg-white p-4 shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
      <div className="flex items-start gap-3">
        <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-slate-100 text-slate-600">
          <SectionIcon kind={section.key} />
        </span>
        <div className="min-w-0">
          <h2 className="font-semibold tracking-tight text-slate-950">{section.title}</h2>
          <p className="mt-0.5 line-clamp-2 text-xs leading-5 text-slate-500">{section.desc}</p>
        </div>
      </div>

      <dl className="mt-3 grid flex-1 content-start gap-1.5">
        {section.summaries.map((summary) => (
          <div key={summary.label} className="flex min-h-7 items-center justify-between gap-3 rounded-lg bg-slate-50 px-2.5 py-1.5">
            <dt className="shrink-0 text-2xs text-slate-400">{summary.label}</dt>
            <dd className="min-w-0 truncate text-right text-xs font-medium text-slate-700" title={summaryTitle(summary, group)}>
              <SummaryValue summary={summary} group={group} />
            </dd>
          </div>
        ))}
      </dl>

      <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-3">
        <span className="text-2xs text-slate-400">{section.fields.length} 项配置</span>
        <Button variant="secondary" onClick={() => setEditing(true)}>
          <EditIcon />
          编辑
        </Button>
      </div>
      {editing && (
        <SettingsDialog
          section={section}
          group={group}
          onClose={() => setEditing(false)}
          onNotice={onNotice}
        />
      )}
    </article>
  );
}

function SettingsDialog({ section, group, onClose, onNotice }: {
  section: Section;
  group: Record<string, SettingValue>;
  onClose: () => void;
  onNotice: (notice: { tone: "info" | "danger"; text: string }) => void;
}) {
  const client = useQueryClient();
  const [original, setOriginal] = useState(() => sectionDraft(section, group));
  const [values, setValues] = useState(() => sectionDraft(section, group));
  const [dirty, setDirty] = useState<Set<string>>(new Set());
  const [visibleSecrets, setVisibleSecrets] = useState<Set<string>>(new Set());
  const configuredSecretKeys = section.fields
    .filter((field) => group[field.key]?.secret && group[field.key]?.configured)
    .map((field) => field.key);
  const [secretsLoading, setSecretsLoading] = useState(configuredSecretKeys.length > 0);
  const [secretsError, setSecretsError] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const visibleFields = section.fields.filter((field) => (
    !field.visibleWhen || values[field.visibleWhen.key] === field.visibleWhen.value
  ));
  const visibleKeys = new Set(visibleFields.map((field) => field.key));
  const savableDirty = [...dirty].filter((key) => visibleKeys.has(key));

  useEffect(() => {
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [onClose]);

  useEffect(() => {
    if (!configuredSecretKeys.length) return;
    let cancelled = false;
    api<SecretValuesResponse>(`/api/v1/settings/${section.key}/secrets`, { cache: "no-store" })
      .then(({ values: secrets }) => {
        if (cancelled) return;
        setOriginal((current) => ({ ...current, ...secrets }));
        setValues((current) => ({ ...current, ...secrets }));
      })
      .catch((error) => {
        if (!cancelled) setSecretsError((error as Error).message);
      })
      .finally(() => {
        if (!cancelled) setSecretsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [section.key]);

  const change = (key: string, value: string) => {
    setValues((current) => ({ ...current, [key]: value }));
    setDirty((current) => {
      const next = new Set(current);
      if (value === original[key]) next.delete(key);
      else next.add(key);
      return next;
    });
    setTestResult(null);
  };

  const save = useMutation({
    mutationFn: () => api<SettingsResponse>("/api/v1/settings", {
      method: "PATCH",
      body: JSON.stringify({ values: Object.fromEntries(savableDirty.map((key) => [key, values[key]])) }),
    }),
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["settings"] });
      onNotice({ tone: "info", text: `「${section.title}」已保存，相关服务将在 5 秒内使用新配置。` });
      onClose();
    },
    onError: (error) => onNotice({ tone: "danger", text: (error as Error).message }),
  });

  const test = useMutation({
    mutationFn: () => api<{ ok: boolean; message: string }>("/api/v1/settings/validate", {
      method: "POST",
      body: JSON.stringify({ target: section.key, values }),
    }),
    onSuccess: setTestResult,
    onError: (error) => setTestResult({ ok: false, message: (error as Error).message }),
  });

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/35 p-0 backdrop-blur-[2px] sm:items-center sm:p-6"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        role="dialog"
        aria-modal="true"
        aria-labelledby={`settings-dialog-title-${section.key}`}
        className="max-h-[92vh] w-full overflow-y-auto rounded-t-2xl border border-white/70 bg-white shadow-2xl sm:max-w-2xl sm:rounded-2xl"
      >
        <div className="flex items-start justify-between border-b border-slate-100 px-5 py-4">
          <div className="flex min-w-0 items-start gap-3">
            <span className="mt-0.5 grid size-9 shrink-0 place-items-center rounded-lg bg-slate-100 text-slate-600">
              <SectionIcon kind={section.key} />
            </span>
            <div className="min-w-0">
              <div className="text-2xs font-medium uppercase tracking-[0.16em] text-blue-600">系统设置</div>
              <h2 id={`settings-dialog-title-${section.key}`} className="mt-0.5 text-lg font-semibold tracking-tight text-slate-950">
                编辑「{section.title}」
              </h2>
              <p className="mt-1 text-xs leading-5 text-slate-500">{section.desc}</p>
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭编辑窗口"
            onClick={onClose}
            className="grid size-9 shrink-0 cursor-pointer place-items-center rounded-full text-slate-400 transition hover:bg-slate-100 hover:text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-200"
          >
            <CloseIcon />
          </button>
        </div>

        <div className="space-y-4 px-5 py-5">
          {section.key === "quark" && (
            <div className="rounded-xl border border-blue-100 bg-blue-50/60 px-3.5 py-3 text-xs leading-5 text-slate-600">
              从浏览器获取夸克 Cookie：打开 <a href="https://pan.quark.cn" target="_blank" rel="noreferrer" className="font-medium text-blue-700 underline underline-offset-2">pan.quark.cn</a> 登录后，通过开发者工具 → Application → Cookies 复制。
            </div>
          )}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {visibleFields.map((field) => {
              const meta = group[field.key];
              const isSecret = Boolean(meta?.secret);
              const secretVisible = visibleSecrets.has(field.key);
              return (
                <label key={field.key} htmlFor={`setting-${section.key}-${field.key}`} className={field.wide ? "sm:col-span-2" : ""}>
                  <span className="mb-1.5 flex items-center gap-2 text-xs font-medium text-slate-700">
                    {field.label}
                    {meta?.secret && (
                      <Badge tone={meta.configured ? "success" : "warning"}>{meta.configured ? "已配置" : "未配置"}</Badge>
                    )}
                  </span>
                  {field.type === "select" ? (
                    <select
                      id={`setting-${section.key}-${field.key}`}
                      value={values[field.key] || ""}
                      onChange={(event) => change(field.key, event.target.value)}
                      className={inputClass}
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
                        id={`setting-${section.key}-${field.key}`}
                        type={isSecret ? (secretVisible ? "text" : "password") : field.type === "number" ? "number" : "text"}
                        step={field.key === "transfer_poll_interval" ? "0.1" : undefined}
                        min={field.min}
                        max={field.max}
                        value={values[field.key] || ""}
                        placeholder={isSecret && secretsLoading ? "正在读取已保存的凭据…" : ""}
                        onChange={(event) => change(field.key, event.target.value)}
                        className={`${inputClass}${isSecret ? " pr-11" : ""}`}
                        autoComplete="off"
                        spellCheck={isSecret ? false : undefined}
                        disabled={isSecret && secretsLoading}
                      />
                      {isSecret && (
                        <button
                          type="button"
                          aria-label={secretVisible ? `隐藏${field.label}` : `显示${field.label}`}
                          aria-pressed={secretVisible}
                          title={secretVisible ? "隐藏内容" : "显示内容"}
                          disabled={secretsLoading || !values[field.key]}
                          onClick={() => setVisibleSecrets((current) => toggleSetValue(current, field.key))}
                          className="absolute inset-y-0 right-0 grid w-11 cursor-pointer place-items-center rounded-r-xl text-slate-400 transition hover:text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-blue-200 disabled:cursor-default disabled:opacity-35"
                        >
                          <EyeIcon visible={secretVisible} />
                        </button>
                      )}
                    </div>
                  )}
                  {field.help && <span className="mt-1 block text-2xs leading-4 text-slate-400">{field.help}</span>}
                </label>
              );
            })}
          </div>
          {section.key === "playback" && values.playback_proxy_chunk_mode === "auto" && (
            <div role="note" className="rounded-xl border border-blue-100 bg-blue-50/60 px-3.5 py-3 text-xs leading-5 text-slate-600">
              自动模式会根据影片体积和时长，在 64、128、256、512 MB 中选择至少覆盖约一分钟平均播放数据的分段；元数据不足时会把已保存的手动值限制在 64–512 MB 范围内作为兜底。此设置仅对“代理转发”生效。
            </div>
          )}
          {secretsError && <Alert tone="danger">已保存的凭据读取失败：{secretsError}</Alert>}
          {testResult && <Alert tone={testResult.ok ? "info" : "danger"}>{testResult.message}</Alert>}
          {save.error && <Alert tone="danger">{(save.error as Error).message}</Alert>}
        </div>

        <div className="flex flex-col-reverse gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-4 sm:flex-row sm:items-center sm:justify-between">
          <div>
            {section.test && (
              <Button variant="secondary" disabled={test.isPending} onClick={() => test.mutate()}>
                {test.isPending ? "检测中…" : "测试连接"}
              </Button>
            )}
          </div>
          <div className="flex items-center justify-end gap-2">
            <Button variant="secondary" onClick={onClose}>取消</Button>
            <Button disabled={!savableDirty.length || save.isPending} onClick={() => save.mutate()}>
              {save.isPending ? "保存中…" : savableDirty.length ? `保存更改（${savableDirty.length}）` : "保存更改"}
            </Button>
          </div>
        </div>
      </section>
    </div>,
    document.body,
  );
}

function SummaryValue({ summary, group }: { summary: Summary; group: Record<string, SettingValue> }) {
  if (summary.configured) {
    const configured = summary.keys.some((key) => group[key]?.configured);
    return <Badge tone={configured ? "success" : "warning"}>{configured ? "已配置" : "未配置"}</Badge>;
  }
  const key = summary.keys[0];
  const value = group[key]?.value;
  if (value === null || value === undefined || value === "") return <span className="font-normal text-slate-400">未设置</span>;
  if (key === "trending_source") return <>{value === "douban" ? "豆瓣" : "TMDB"}</>;
  if (key === "playback_mode") return <>{value === "proxy" ? "代理转发" : "直连重定向"}</>;
  if (key === "playback_proxy_chunk_mode") return <>{playbackChunkSummary(group)}</>;
  return <>{String(value)}{summaryUnit(key)}</>;
}

function summaryTitle(summary: Summary, group: Record<string, SettingValue>) {
  if (summary.configured) return summary.keys.some((key) => group[key]?.configured) ? "已配置" : "未配置";
  if (summary.keys[0] === "playback_proxy_chunk_mode") return playbackChunkSummary(group);
  const value = group[summary.keys[0]]?.value;
  return value === null || value === undefined || value === "" ? "未设置" : String(value);
}

function playbackChunkSummary(group: Record<string, SettingValue>) {
  const mode = group.playback_proxy_chunk_mode?.value;
  const size = group.playback_proxy_chunk_size_mb?.value;
  if (mode === "auto") return "自动 · 64–512 MB";
  return `手动 · ${size ?? 256} MB`;
}

function summaryUnit(key: string) {
  if (key === "play_url_cache_ttl" || key === "transfer_wait_timeout" || key === "transfer_poll_interval") return " 秒";
  if (key === "quark_min_video_size_mb" || key === "playback_proxy_chunk_size_mb") return " MB";
  if (key === "tmdb_movie_release_delay_days") return " 天";
  return "";
}

function sectionDraft(section: Section, group: Record<string, SettingValue>) {
  return Object.fromEntries(section.fields.map((field) => {
    const item = group[field.key];
    return [field.key, item?.secret ? "" : String(item?.value ?? "")];
  }));
}

function toggleSetValue(current: Set<string>, key: string) {
  const next = new Set(current);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  return next;
}

function SectionIcon({ kind }: { kind: string }) {
  const paths: Record<string, string> = {
    quark: "M5 14.5 8.5 8l3 4 3.5-6.5 4 9H5Z",
    tmdb: "m12 4 2.2 4.6 5 .7-3.6 3.5.9 5-4.5-2.4L8 17.3l.9-5-3.6-3.5 5-.7L12 4Z",
    emby: "M5 6.5h14v11H5z M10 9.5l5 2.5-5 2.5v-5Z",
    openlist: "M4.5 7h6l1.5 2H19.5v8.5h-15V7Z",
    playback: "M7 5.5v13l11-6.5L7 5.5Z",
    tasks: "M6 5v14M12 5v14M18 5v14M4 9h4M10 15h4M16 11h4",
  };
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" className="size-5">
      <path d={paths[kind] || paths.tasks} stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function EditIcon() {
  return <svg aria-hidden="true" viewBox="0 0 20 20" fill="none" className="mr-1.5 size-4"><path d="M13.7 3.3a1.4 1.4 0 0 1 2 2L7.2 13.8l-3 .8.8-3 8.7-8.3Z" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" /><path d="m12.5 4.7 2.8 2.8" stroke="currentColor" strokeWidth="1.5" /></svg>;
}

function CloseIcon() {
  return <svg aria-hidden="true" viewBox="0 0 20 20" fill="none" className="size-4"><path d="m5 5 10 10M15 5 5 15" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" /></svg>;
}

function EyeIcon({ visible }: { visible: boolean }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 20 20" fill="none" className="size-4.5">
      <path d="M2.4 10s2.6-4.2 7.6-4.2 7.6 4.2 7.6 4.2-2.6 4.2-7.6 4.2S2.4 10 2.4 10Z" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
      <circle cx="10" cy="10" r="2.1" stroke="currentColor" strokeWidth="1.45" />
      {!visible && <path d="m3.4 3.4 13.2 13.2" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />}
    </svg>
  );
}

const inputClass = "min-h-11 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm text-slate-900 outline-none transition placeholder:text-slate-300 focus:border-blue-500 focus:ring-2 focus:ring-blue-100";
