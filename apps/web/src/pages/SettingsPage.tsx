import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, Card, PageHeader } from "../components/ui";

type SettingValue = { value: unknown; configured: boolean; secret: boolean };
type SettingsResponse = { groups: Record<string, Record<string, SettingValue>> };
type Field = { key: string; label: string; type?: "number" | "password" | "select"; help?: string; options?: string[] };

const sections: Array<{ key: string; title: string; desc: string; fields: Field[]; test?: boolean }> = [
  { key: "quark", title: "夸克网盘", desc: "用于个人网盘转存和播放地址获取", test: true, fields: [
    { key: "quark_cookie", label: "Cookie", type: "password", help: "留空表示保持当前 Cookie 不变" },
    { key: "play_url_cache_ttl", label: "播放地址缓存（秒）", type: "number" },
    { key: "quark_min_video_size_mb", label: "最小视频大小（MB）", type: "number" },
  ]},
  { key: "tmdb", title: "热门影视信息源", desc: "选择豆瓣热门/热播新剧或 TMDB 本周热门；TMDB 仍用于统一影片 ID 和上映校验", test: true, fields: [
    { key: "trending_source", label: "热门数据源", type: "select", options: ["douban", "tmdb"], help: "douban（默认）：豆瓣热门电影与热播新剧；tmdb：TMDB 本周热门" },
    { key: "tmdb_read_access_token", label: "API 读访问令牌", type: "password" },
    { key: "tmdb_api_key", label: "API Key", type: "password", help: "令牌与 API Key 配置任意一种即可" },
    { key: "tmdb_language", label: "元数据语言" },
    { key: "tmdb_movie_release_delay_days", label: "电影上映后等待天数", type: "number" },
  ]},
  { key: "emby", title: "Jellyfin", desc: "媒体库刮削与刷新（兼容 Emby API）", test: true, fields: [
    { key: "emby_url", label: "服务地址" },
    { key: "emby_api_key", label: "API Key", type: "password" },
  ]},
  { key: "openlist", title: "OpenList / WebDAV", desc: "虚拟媒体库和 WebDAV 访问", test: true, fields: [
    { key: "openlist_url", label: "OpenList 地址" },
    { key: "openlist_username", label: "管理员用户名" },
    { key: "openlist_password", label: "管理员密码", type: "password" },
    { key: "webdav_url", label: "WebDAV 地址" },
    { key: "openlist_webdav_user", label: "WebDAV 用户名" },
    { key: "openlist_webdav_password", label: "WebDAV 密码", type: "password" },
  ]},
  { key: "playback", title: "播放链路", desc: "播放代理、分段和转存准备超时", fields: [
    { key: "playback_mode", label: "播放模式", type: "select", options: ["proxy", "redirect"] },
    { key: "playback_proxy_chunk_size_mb", label: "代理分段大小（MB）", type: "number" },
    { key: "transfer_wait_timeout", label: "播放准备超时（秒）", type: "number" },
    { key: "transfer_poll_interval", label: "状态轮询间隔（秒）", type: "number" },
  ]},
  { key: "tasks", title: "后台任务", desc: "补库与索引任务的并发和调度参数", fields: [
    { key: "catalog_supplement_target_concurrency", label: "补库目标并发", type: "number" },
    { key: "quark_share_candidate_concurrency", label: "夸克候选验证并发", type: "number" },
    { key: "catalog_supplement_batch_size", label: "补库批量大小", type: "number" },
    { key: "search_index_prefetch_concurrency", label: "索引预抓取并发", type: "number" },
    { key: "search_index_prefetch_interval_minutes", label: "索引预抓取间隔（分钟）", type: "number" },
    { key: "tmdb_sync_interval_hours", label: "热门影视同步间隔（小时）", type: "number" },
    { key: "catalog_target_sync_interval_hours", label: "目标库同步间隔（小时）", type: "number" },
  ]},
];

export default function SettingsPage() {
  const client = useQueryClient();
  const query = useQuery({ queryKey: ["settings"], queryFn: () => api<SettingsResponse>("/api/v1/settings") });
  const [values, setValues] = useState<Record<string, string>>({});
  const [dirty, setDirty] = useState<Set<string>>(new Set());
  const [notice, setNotice] = useState<{ tone: "info" | "danger"; text: string } | null>(null);

  useEffect(() => {
    if (!query.data) return;
    const next: Record<string, string> = {};
    Object.values(query.data.groups).forEach((group) => Object.entries(group).forEach(([key, item]) => {
      next[key] = item.secret ? "" : String(item.value ?? "");
    }));
    setValues(next);
    setDirty(new Set());
  }, [query.data]);

  const save = useMutation({
    mutationFn: () => api<SettingsResponse>("/api/v1/settings", {
      method: "PATCH", body: JSON.stringify({ values: Object.fromEntries([...dirty].map((key) => [key, values[key]])) }),
    }),
    onSuccess: () => { setNotice({ tone: "info", text: "设置已保存，相关服务将在 5 秒内使用新配置。" }); client.invalidateQueries({ queryKey: ["settings"] }); },
    onError: (error) => setNotice({ tone: "danger", text: (error as Error).message }),
  });

  if (query.isLoading) return <div className="text-sm text-slate-500">正在读取配置…</div>;
  if (query.error || !query.data) return <Alert tone="danger">{(query.error as Error)?.message || "配置加载失败"}</Alert>;

  const change = (key: string, value: string) => { setValues((old) => ({ ...old, [key]: value })); setDirty((old) => new Set(old).add(key)); };
  return (
    <div>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <PageHeader title="系统设置" desc="运行配置保存后自动生效，敏感凭据不会回显" />
        <Button disabled={!dirty.size || save.isPending} onClick={() => save.mutate()}>{save.isPending ? "保存中…" : `保存更改${dirty.size ? `（${dirty.size}）` : ""}`}</Button>
      </div>
      {notice && <div className="mb-4"><Alert tone={notice.tone}>{notice.text}</Alert></div>}
      <div className="grid items-start gap-4 xl:grid-cols-2">
        {sections.map((section) => (
          <SettingsSection key={section.key} section={section} group={query.data.groups[section.key] || {}} values={values} onChange={change} />
        ))}
      </div>
      <p className="mt-5 text-xs text-slate-400">数据库、Redis、加密密钥、媒体库路径和初始管理员凭据仅允许通过服务器环境变量修改。</p>
    </div>
  );
}

function SettingsSection({ section, group, values, onChange }: {
  section: typeof sections[number]; group: Record<string, SettingValue>; values: Record<string, string>; onChange: (key: string, value: string) => void;
}) {
  const [result, setResult] = useState<{ ok: boolean; message: string } | null>(null);
  const test = useMutation({
    mutationFn: () => api<{ ok: boolean; message: string }>("/api/v1/settings/validate", {
      method: "POST", body: JSON.stringify({ target: section.key, values: Object.fromEntries(section.fields.map((field) => [field.key, values[field.key]])) }),
    }),
    onSuccess: setResult,
    onError: (error) => setResult({ ok: false, message: (error as Error).message }),
  });
  return (
    <Card title={section.title} action={section.test ? <Button variant="secondary" disabled={test.isPending} onClick={() => test.mutate()}>{test.isPending ? "检测中…" : "测试连接"}</Button> : undefined}>
      <p className="mb-4 text-xs text-slate-500">{section.desc}</p>
      {section.key === "quark" && <div className="mb-4 rounded-xl border border-dashed border-blue-200 bg-blue-50/60 p-3"><p className="text-xs text-slate-500">请手动从浏览器获取夸克网盘 Cookie 后填入上方输入框。打开 <a href="https://pan.quark.cn" target="_blank" rel="noreferrer" className="text-blue-600 underline">pan.quark.cn</a> 登录后，通过开发者工具 → Application → Cookies 复制。</p></div>}
      <div className="space-y-3">
        {section.fields.map((field) => {
          const meta = group[field.key];
          return <label key={field.key} className="block"><span className="mb-1.5 flex items-center gap-2 text-xs font-medium text-slate-700">{field.label}{meta?.secret && <Badge tone={meta.configured ? "success" : "warning"}>{meta.configured ? "已配置" : "未配置"}</Badge>}</span>
            {field.type === "select" ? (
              <select value={values[field.key] || ""} onChange={(event) => onChange(field.key, event.target.value)} className={inputClass}>{field.options?.map((option) => <option key={option}>{option}</option>)}</select>
            ) : (
              <input type={field.type === "password" ? "password" : field.type === "number" ? "number" : "text"} step={field.key === "transfer_poll_interval" ? "0.1" : undefined} value={values[field.key] || ""} placeholder={meta?.secret && meta.configured ? "留空保持当前值" : ""} onChange={(event) => onChange(field.key, event.target.value)} className={inputClass} autoComplete="off" />
            )}
            {field.help && <span className="mt-1 block text-2xs text-slate-400">{field.help}</span>}
          </label>;
        })}
      </div>
      {result && <div className={`mt-3 text-xs ${result.ok ? "text-green-700" : "text-red-600"}`}>{result.message}</div>}
    </Card>
  );
}


const inputClass = "min-h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm text-slate-900 outline-none transition placeholder:text-slate-300 focus:border-blue-500 focus:ring-2 focus:ring-blue-100";
