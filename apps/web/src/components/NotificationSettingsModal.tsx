import { FormEvent, useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatShortTime } from "../lib/format";
import { useToast } from "./Toast";
import { Alert, Button, Field, Modal, Segmented, Switch } from "./ui";

export type ChannelType = "webhook" | "telegram" | "feishu" | "feishu_app" | "wecom";
export type PlaybackStartSeriesMode = "series_once" | "every_episode";
export type PlaybackStartSeriesCooldownSeconds = 0 | 7200 | 10800;

export function normalizeSeriesMode(value: unknown): PlaybackStartSeriesMode {
  return value === "every_episode" ? "every_episode" : "series_once";
}

export function normalizeSeriesCooldownSeconds(
  value: unknown,
): PlaybackStartSeriesCooldownSeconds {
  const num = Number(value);
  if (num === 7200 || num === 10800) return num;
  return 0;
}

export type FeishuBotRuntimeStatus = {
  connected?: boolean;
  app_id?: string;
  connected_at?: string | null;
  last_pong_at?: string | null;
  last_error?: string | null;
  updated_at?: number;
};

export type NotificationSettings = {
  enabled: boolean;
  channel_type?: ChannelType;
  url_configured: boolean;
  telegram_configured?: boolean;
  telegram_chat_id?: string;
  telegram_api_base?: string;
  feishu_app_configured?: boolean;
  feishu_app_id?: string;
  feishu_receive_id?: string;
  feishu_api_base?: string;
  feishu_allowed_open_ids?: string;
  feishu_search_only_open_ids?: string;
  feishu_bind_code_expires_at?: string | null;
  feishu_member_invite_code_expires_at?: string | null;
  feishu_bot_status?: FeishuBotRuntimeStatus | null;
  notify_on_playback_error?: boolean;
  notify_on_repair_result?: boolean;
  notify_on_playback_start?: boolean;
  playback_start_series_mode?: PlaybackStartSeriesMode;
  playback_start_series_cooldown_seconds?: PlaybackStartSeriesCooldownSeconds;
  notify_on_system_error?: boolean;
  notify_on_ingest?: boolean;
  notify_on_catalog_failure?: boolean;
  configured?: boolean;
  last_delivery_at: string | null;
  configuration_error?: boolean;
};

export const notificationChannelLabels: Record<ChannelType, string> = {
  feishu_app: "飞书机器人（互动）",
  feishu: "飞书 Webhook",
  telegram: "Telegram",
  wecom: "企业微信",
  webhook: "通用 Webhook",
};

export type NotificationTypeFlags = {
  notify_on_playback_error: boolean;
  notify_on_repair_result: boolean;
  notify_on_playback_start: boolean;
  notify_on_system_error: boolean;
  notify_on_ingest: boolean;
  notify_on_catalog_failure: boolean;
};

const notificationTypeItems: Array<{
  key: keyof NotificationTypeFlags;
  label: string;
  desc: string;
}> = [
  {
    key: "notify_on_playback_error",
    label: "播放报错通知",
    desc: "播放遇到 500/502、源失效或自动修复失败/重试时，推送详细错误原因与快捷修复按钮。",
  },
  {
    key: "notify_on_repair_result",
    label: "自动修复结果通知",
    desc: "后台自动替换有效新源并验证可播，或整部巡检补源完成时推送结果反馈。",
  },
  {
    key: "notify_on_playback_start",
    label: "正常播放动态通知",
    desc: "有人在 Emby 开始观影时，实时推送「谁在用什么设备播放什么」。",
  },
  {
    key: "notify_on_system_error",
    label: "系统异常告警",
    desc: "夸克凭据过期、后台任务失败、目录冲突或播放健康巡检异常时推送告警。",
  },
  {
    key: "notify_on_ingest",
    label: "新片入库与资源找到通知",
    desc: "自动补库上架新作品摘要，或追更/想看清单匹配到可用资源时推送。",
  },
  {
    key: "notify_on_catalog_failure",
    label: "自动补源失败通知",
    desc: "自动补库或历史补源连续失败达到上限停止时推送提醒（临时网络抖动会自动延后重试，不再刷屏）。",
  },
];

const feishuBottomMenuRows: Array<{ group: string; key: string; label: string; desc: string }> = [
  { group: "左格（直达）", key: "menu_home", label: "🎛️ 控制面板", desc: "主控制台：影库统计与全部功能入口" },
  { group: "中格（直达）", key: "menu_playing", label: "📺 正在播放", desc: "实时查看 Emby 观影设备、画质与进度" },
  { group: "右格 → 更多功能", key: "menu_incidents", label: "🚨 告警中心", desc: "分页查看未处理告警，支持已解决/全部忽略" },
  { group: "右格 → 更多功能", key: "menu_repairs", label: "🔧 修复队列", desc: "查看播放失败与自动修复队列，支持一键重修" },
  { group: "右格 → 更多功能", key: "menu_watchlist", label: "⭐ 想看清单", desc: "管理追更/想看条目（催搜/暂停/移除）" },
  { group: "右格 → 更多功能", key: "menu_status", label: "📊 系统状态", desc: "查看系统概况、夸克状态与会话绑定入口" },
  { group: "右格 → 更多功能", key: "menu_tasks", label: "⚙️ 后台任务", desc: "手动触发 TMDB 同步、健康巡检等定时任务" },
];

export function FeishuSetupGuide() {
  return (
    <details className="rounded-card border border-line bg-fill/30 px-3.5 py-2.5 text-xs text-ink-soft">
      <summary className="cursor-pointer select-none font-semibold text-ink">
        飞书开放平台权限与底部菜单配置指引（支持海报图文与 Card 2.0 控制面板）
      </summary>
      <div className="mt-3 space-y-3 border-t border-line pt-3">
        <div>
          <p className="font-medium text-ink">1. 应用权限（权限管理）</p>
          <p className="mt-1 leading-relaxed text-ink-faint">
            需开通 <code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">im:message</code>、
            <code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">im:message:send_as_bot</code>；
            如需在卡片展示影视海报，请额外开通{" "}
            <code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">im:resource</code>
            （未开通时海报会自动降级为纯文字，不影响告警送达）。
          </p>
        </div>
        <div>
          <p className="font-medium text-ink">2. 事件与回调（使用长连接接收）</p>
          <p className="mt-1 leading-relaxed text-ink-faint">
            订阅事件：<code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">im.message.receive_v1</code>、
            <code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">application.bot.menu_v6</code>（底部菜单）；
            订阅回调：<code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">card.action.trigger</code>。
          </p>
        </div>
        <div>
          <p className="font-medium text-ink">3. 分享给普通用户（仅搜片入库，可选）</p>
          <p className="mt-1 leading-relaxed text-ink-faint">
            将家人/朋友加入同一飞书组织并在开放平台「可用范围」中勾选对方发布后，点击下方{" "}
            <strong className="text-ink">「生成普通用户邀请口令」</strong>，让对方私聊机器人发送{" "}
            <code className="rounded bg-surface px-1 py-0.5 font-mono text-ink">加入 &lt;口令&gt;</code>{" "}
            即可自动加入普通用户白名单（仅允许搜片入库，自动拦截管理操作与已有片源覆盖）。
          </p>
        </div>
        <div>
          <p className="font-medium text-ink">4. 机器人自定义底部菜单（可选）</p>
          <p className="mt-1 text-ink-faint">
            默认推荐保持关闭以直出文字输入框（直接发片名搜片、发「面板」呼出控制台）。如确需底部菜单，可按以下{" "}
            <code className="font-mono text-ink">event_key</code> 配置 3 格方案：
          </p>
          <div className="mt-2 overflow-hidden rounded border border-line bg-surface">
            <table className="w-full text-left text-2xs">
              <thead className="border-b border-line bg-fill/50 text-ink-faint">
                <tr>
                  <th className="px-2.5 py-1.5 font-medium">底栏位置</th>
                  <th className="px-2.5 py-1.5 font-medium">建议菜单名</th>
                  <th className="px-2.5 py-1.5 font-medium">event_key</th>
                  <th className="px-2.5 py-1.5 font-medium">说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {feishuBottomMenuRows.map((row) => (
                  <tr key={row.key}>
                    <td className="px-2.5 py-1.5 text-ink-faint">{row.group}</td>
                    <td className="px-2.5 py-1.5 text-ink">{row.label}</td>
                    <td className="px-2.5 py-1.5 font-mono font-medium text-ink">{row.key}</td>
                    <td className="px-2.5 py-1.5 text-ink-faint">{row.desc}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </details>
  );
}

export function NotificationTypeSwitches({
  flags,
  onToggle,
  seriesMode,
  onChangeSeriesMode,
  seriesCooldownSeconds,
  onChangeSeriesCooldownSeconds,
}: {
  flags: NotificationTypeFlags;
  onToggle: (key: keyof NotificationTypeFlags) => void;
  seriesMode: PlaybackStartSeriesMode;
  onChangeSeriesMode: (mode: PlaybackStartSeriesMode) => void;
  seriesCooldownSeconds: PlaybackStartSeriesCooldownSeconds;
  onChangeSeriesCooldownSeconds: (seconds: PlaybackStartSeriesCooldownSeconds) => void;
}) {
  const seriesModeDesc =
    seriesMode === "series_once"
      ? "同一用户连续观看同一部剧时，仅首次开播推送一次，后续切集不再打扰；电影、换剧或其他用户观影不受影响。"
      : "每次切换到新一集都会推送一条开播通知（单集播放期间仍会自动防重）。";

  const seriesCooldownDesc =
    seriesCooldownSeconds === 0
      ? "中途停播退出后，再次打开观看就会重新提醒；连续追剧切集仍只提醒一次。"
      : seriesCooldownSeconds === 7200
        ? "停播后 2 小时内再次观看同一部剧不再重复提醒，超过 2 小时重新提醒。"
        : "停播后 3 小时内再次观看同一部剧不再重复提醒，超过 3 小时重新提醒。";

  return (
    <div className="rounded-card border border-line">
      <div className="border-b border-line bg-fill/40 px-3.5 py-2.5">
        <p className="text-xs font-semibold text-ink">通知类型开关</p>
        <p className="mt-0.5 text-2xs text-ink-faint">按需勾选你想接收的消息类型，关闭后仍可在后台异常中心查看记录。</p>
      </div>
      <div className="divide-y divide-line">
        {notificationTypeItems.map((item) => (
          <div key={item.key} className="px-3.5 py-3">
            <div className="flex items-center justify-between gap-4">
              <div className="min-w-0">
                <p className="text-sm font-medium text-ink">{item.label}</p>
                <p className="mt-0.5 text-xs text-ink-faint">{item.desc}</p>
              </div>
              <Switch
                label={item.label}
                checked={flags[item.key]}
                onChange={() => onToggle(item.key)}
              />
            </div>
            {item.key === "notify_on_playback_start" && flags.notify_on_playback_start && (
              <div className="mt-3 space-y-3 rounded-field border border-line/80 bg-fill/40 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-medium text-ink">剧集连播通知</span>
                  <Segmented
                    size="sm"
                    label="剧集连播通知"
                    value={seriesMode}
                    onChange={(v) => onChangeSeriesMode(v as PlaybackStartSeriesMode)}
                    options={[
                      { value: "series_once", label: "仅首集提醒" },
                      { value: "every_episode", label: "每集都提醒" },
                    ]}
                  />
                </div>
                <p className="text-2xs leading-relaxed text-ink-faint">{seriesModeDesc}</p>

                {seriesMode === "series_once" && (
                  <div className="space-y-2 border-t border-line/70 pt-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-xs font-medium text-ink">停播后重播冷却</span>
                      <Segmented
                        size="sm"
                        label="停播后重播冷却"
                        value={String(seriesCooldownSeconds)}
                        onChange={(v) =>
                          onChangeSeriesCooldownSeconds(
                            normalizeSeriesCooldownSeconds(v),
                          )
                        }
                        options={[
                          { value: "0", label: "无冷却" },
                          { value: "7200", label: "2 小时" },
                          { value: "10800", label: "3 小时" },
                        ]}
                      />
                    </div>
                    <p className="text-2xs leading-relaxed text-ink-faint">{seriesCooldownDesc}</p>
                  </div>
                )}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

export function NotificationSettingsModal({
  initial,
  onClose,
}: {
  initial: NotificationSettings;
  onClose: () => void;
}) {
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
  const [issuedMemberInvite, setIssuedMemberInvite] = useState<{
    code: string;
    expires_at: string;
  } | null>(null);
  const [fsApiBase, setFsApiBase] = useState(initial.feishu_api_base || "https://open.feishu.cn");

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
      client.invalidateQueries({ queryKey: ["incident-notifications"] });
      toast.success(
        notifEnabled
          ? `已启用「${notificationChannelLabels[channelType]}」通知`
          : "外部通知已关闭",
        notifEnabled
          ? "已按勾选的通知类型启用实时推送。"
          : "站内待处理列表仍会继续记录异常。",
      );
      onClose();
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

  const submit = (event: FormEvent) => {
    event.preventDefault();
    save.mutate();
  };

  return (
    <Modal
      title="通知渠道设置"
      eyebrow="告警与推送"
      desc="支持夸克凭据过期告警、任务异常告警与新入库影视摘要推送。可先测试草稿再保存。"
      onClose={() => {
        if (!save.isPending) onClose();
      }}
    >
      <form onSubmit={submit} className="space-y-4">
        <div className="flex items-center justify-between gap-4 rounded-card border border-line p-3.5">
          <div>
            <p className="text-sm font-medium text-ink">启用外部消息推送</p>
            <p className="mt-1 text-xs text-ink-faint">开启后自动推送异常与夸克 Cookie 过期告警。</p>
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
          <div className="space-y-3">
            {initial.feishu_bot_status && (
              <Alert tone={initial.feishu_bot_status.connected ? "success" : "warning"}>
                {initial.feishu_bot_status.connected
                  ? "飞书长连接机器人已在线（支持 Card 2.0 控制面板、海报图文卡片、底部菜单与表单搜片）。"
                  : `飞书长连接未就绪${initial.feishu_bot_status.last_error ? `：${initial.feishu_bot_status.last_error}` : "（保存启用后约 15 秒内自动建连）"}`}
              </Alert>
            )}
            <FeishuSetupGuide />
            <Field label="App ID" htmlFor="notif-fs-appid" hint="飞书开放平台自建应用的 App ID（以 cli_ 开头）。">
              <input
                id="notif-fs-appid"
                className="sw-field sw-field-mono"
                type="text"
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
              htmlFor="notif-fs-secret"
              hint={
                initial.feishu_app_configured
                  ? "已加密保存（不回显明文），留空保留原 Secret。"
                  : "飞书自建应用的 App Secret。"
              }
            >
              <input
                id="notif-fs-secret"
                className="sw-field sw-field-mono"
                type="password"
                autoComplete="off"
                value={fsAppSecret}
                onChange={(e) => {
                  setFsAppSecret(e.target.value);
                  setTestResult(null);
                }}
                placeholder={initial.feishu_app_configured ? "已配置，留空保持不变" : "请输入 App Secret"}
                required={notifEnabled && !initial.feishu_app_configured}
              />
            </Field>
            <Field
              label="通知接收者 ID（选填，可在设置页生成绑定口令）"
              htmlFor="notif-fs-receive"
              hint="支持个人 open_id（ou_开头）或群 chat_id（oc_开头）；留空时不覆盖已绑定目标，可在「系统设置 → 消息通知」生成一次性口令后发「绑定 <口令>」完成绑定。"
            >
              <input
                id="notif-fs-receive"
                className="sw-field sw-field-mono"
                type="text"
                value={fsReceiveId}
                onChange={(e) => {
                  setFsReceiveIdTouched(true);
                  setFsReceiveId(e.target.value);
                  setTestResult(null);
                }}
                placeholder="ou_xxx 或 oc_xxx（未修改留空将保留已绑定目标）"
              />
            </Field>
            <Field
              label="管理员 Open ID 白名单（全权控制）"
              htmlFor="notif-fs-allowed"
              hint="多个用逗号分隔；拥有全部控制台、告警、修复、任务权限。已有管理员后，他人无法通过绑定口令成为管理员。"
            >
              <input
                id="notif-fs-allowed"
                className="sw-field sw-field-mono"
                type="text"
                value={fsAllowedOpenIds}
                onChange={(e) => {
                  setFsAllowedTouched(true);
                  setFsAllowedOpenIds(e.target.value);
                }}
                placeholder="ou_xxx,ou_yyy"
              />
            </Field>
            <Field
              label="普通用户 Open ID 白名单（仅搜片入库）"
              htmlFor="notif-fs-search-only"
              hint="仅允许发片名搜索新片并入库，无法访问控制台或替换已有片源；可随时删除 Open ID 收回权限。"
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
                id="notif-fs-search-only"
                className="sw-field sw-field-mono"
                type="text"
                value={fsSearchOnlyOpenIds}
                onChange={(e) => {
                  setFsSearchOnlyTouched(true);
                  setFsSearchOnlyOpenIds(e.target.value);
                }}
                placeholder="ou_guest_1,ou_guest_2（也可通过邀请口令自动加入）"
              />
            </Field>
            {issuedMemberInvite && (
              <Alert tone="info">
                请让对方在 30 分钟内（有效期至 {formatShortTime(issuedMemberInvite.expires_at)}）私聊机器人发送{" "}
                <code className="rounded bg-surface px-1.5 py-0.5 font-mono font-semibold text-ink">
                  加入 {issuedMemberInvite.code}
                </code>{" "}
                （单次有效，仅加入普通用户白名单，不会获得管理员权限）。
              </Alert>
            )}
            <Field label="飞书 API Base（默认国内飞书）" htmlFor="notif-fs-base">
              <input
                id="notif-fs-base"
                className="sw-field sw-field-mono"
                type="text"
                value={fsApiBase}
                onChange={(e) => setFsApiBase(e.target.value)}
                placeholder="https://open.feishu.cn"
              />
            </Field>
          </div>
        ) : channelType === "telegram" ? (
          <div className="space-y-3">
            <Field
              label={initial.telegram_configured ? "更新 Bot Token" : "Bot Token"}
              htmlFor="notif-tg-token"
              hint={
                initial.telegram_configured
                  ? "已加密保存（不回显明文），留空保留原 Token。"
                  : "从 @BotFather 获取的 Bot Token。"
              }
            >
              <input
                id="notif-tg-token"
                className="sw-field sw-field-mono"
                type="password"
                autoComplete="off"
                value={tgToken}
                onChange={(e) => {
                  setTgToken(e.target.value);
                  setTestResult(null);
                }}
                placeholder={initial.telegram_configured ? "已配置，留空保持不变" : "123456:ABC-DEF…"}
                required={notifEnabled && !initial.telegram_configured}
              />
            </Field>
            <Field
              label="Chat ID"
              htmlFor="notif-tg-chat"
              hint="个人或群组 Chat ID（例如 123456789 或 -100...）。"
            >
              <input
                id="notif-tg-chat"
                className="sw-field sw-field-mono"
                type="text"
                value={tgChatId}
                onChange={(e) => {
                  setTgChatId(e.target.value);
                  setTestResult(null);
                }}
                placeholder="-1001234567890"
                required={notifEnabled}
              />
            </Field>
            <Field
              label="API Base（可选反代）"
              htmlFor="notif-tg-base"
              hint="默认 https://api.telegram.org，可填自建反代地址。"
            >
              <input
                id="notif-tg-base"
                className="sw-field sw-field-mono"
                type="text"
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
            htmlFor="incident-webhook"
            hint={
              initial.url_configured
                ? "地址已加密保存（不回显明文），留空保留原地址。"
                : channelType === "feishu"
                  ? "请输入飞书自定义机器人 Webhook 地址（https://open.feishu.cn/open-apis/bot/v2/hook/...）。"
                  : channelType === "wecom"
                    ? "请输入企业微信群机器人 Webhook 地址（https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...）。"
                    : "请输入接收 JSON 事件的 HTTP(S) Webhook 地址。"
            }
          >
            <input
              id="incident-webhook"
              className="sw-field sw-field-mono"
              type="password"
              autoComplete="off"
              value={webhookUrl}
              onChange={(event) => {
                setWebhookUrl(event.target.value);
                setTestResult(null);
              }}
              placeholder={initial.url_configured ? "已配置，留空保持不变" : "https://…"}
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

        {initial.configuration_error && (
          <Alert tone="warning">已保存的通知配置无法读取，请重新填写后保存。</Alert>
        )}
        {initial.last_delivery_at && (
          <p className="text-xs text-ink-faint">
            最近成功发送：{formatShortTime(initial.last_delivery_at)}
          </p>
        )}
        {testResult && <Alert tone={testResult.ok ? "success" : "danger"}>{testResult.message}</Alert>}
        {save.error && <Alert tone="danger">{save.error.message}</Alert>}

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-4">
          <Button
            type="button"
            variant="outline"
            disabled={testPush.isPending || !canTestDraft}
            loading={testPush.isPending}
            onClick={() => testPush.mutate()}
          >
            发送测试通知
          </Button>
          <div className="flex gap-2">
            <Button type="button" variant="secondary" disabled={save.isPending} onClick={onClose}>
              取消
            </Button>
            <Button type="submit" disabled={save.isPending} loading={save.isPending}>
              保存设置
            </Button>
          </div>
        </div>
      </form>
    </Modal>
  );
}
