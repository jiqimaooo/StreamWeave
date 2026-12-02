import { FormEvent, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { formatShortTime } from "../lib/format";
import { useToast } from "./Toast";
import { Alert, Button, Field, Modal, Segmented, Switch } from "./ui";

export type ChannelType = "webhook" | "telegram" | "feishu" | "wecom";

export type NotificationSettings = {
  enabled: boolean;
  channel_type?: ChannelType;
  url_configured: boolean;
  telegram_configured?: boolean;
  telegram_chat_id?: string;
  telegram_api_base?: string;
  notify_on_ingest?: boolean;
  configured?: boolean;
  last_delivery_at: string | null;
  configuration_error?: boolean;
};

export const notificationChannelLabels: Record<ChannelType, string> = {
  webhook: "通用 Webhook",
  telegram: "Telegram",
  feishu: "飞书",
  wecom: "企业微信",
};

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
      client.invalidateQueries({ queryKey: ["incident-notifications"] });
      toast.success(
        notifEnabled
          ? `已启用「${notificationChannelLabels[channelType]}」通知`
          : "外部通知已关闭",
        notifEnabled
          ? `新的异常${notifyOnIngest ? "与新片入库摘要" : ""}将实时推送。`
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
              { value: "webhook", label: "Webhook" },
              { value: "telegram", label: "Telegram" },
              { value: "feishu", label: "飞书" },
              { value: "wecom", label: "企业微信" },
            ]}
          />
        </div>

        {channelType === "telegram" ? (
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
