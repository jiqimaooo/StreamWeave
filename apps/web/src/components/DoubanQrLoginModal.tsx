import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, LoadingState, Modal } from "./ui";
import { RefreshIcon } from "./icons";

type StartResponse = {
  session_id: string;
  qr_svg_data_url: string;
  expires_in: number;
  emby_user_id?: string | null;
  emby_user_name?: string | null;
};

type PollResponse = {
  status: "pending" | "scanned" | "confirmed" | "expired" | "cancelled" | "error";
  message: string;
  user_id?: string | null;
  nickname?: string | null;
  emby_user_id?: string | null;
  emby_user_name?: string | null;
  configured?: boolean;
};

export function DoubanQrLoginModal({
  embyUserId,
  embyUserName,
  onClose,
  onSuccess,
}: {
  embyUserId?: string;
  embyUserName?: string;
  onClose: () => void;
  onSuccess?: (message: string, userId?: string | null) => void;
}) {
  const client = useQueryClient();
  const [session, setSession] = useState<StartResponse | null>(null);
  const [status, setStatus] = useState<
    "loading" | "pending" | "scanned" | "confirmed" | "expired" | "cancelled" | "error"
  >("loading");
  const [message, setMessage] = useState("正在生成豆瓣登录二维码…");
  const [remaining, setRemaining] = useState<number>(300);

  const startAbortRef = useRef<AbortController | null>(null);
  const startSeqRef = useRef(0);
  const onSuccessRef = useRef(onSuccess);
  onSuccessRef.current = onSuccess;

  const startSession = useCallback(async () => {
    startAbortRef.current?.abort();
    const controller = new AbortController();
    startAbortRef.current = controller;
    const seq = ++startSeqRef.current;

    setStatus("loading");
    setMessage("正在生成豆瓣登录二维码…");
    setSession(null);
    try {
      const data = await api<StartResponse>("/api/v1/settings/douban/qr/start", {
        method: "POST",
        cache: "no-store",
        signal: controller.signal,
        ...(embyUserId
          ? {
              body: JSON.stringify({
                emby_user_id: embyUserId,
                ...(embyUserName ? { emby_user_name: embyUserName } : {}),
              }),
            }
          : {}),
      });
      if (seq !== startSeqRef.current || controller.signal.aborted) return;
      setSession(data);
      setRemaining(data.expires_in || 300);
      setStatus("pending");
      setMessage(
        embyUserName
          ? `请使用「${embyUserName}」对应的手机「豆瓣 App」扫一扫并确认登录`
          : "请打开手机「豆瓣 App」首页右上角扫一扫并确认登录",
      );
    } catch (error) {
      if (seq !== startSeqRef.current || (error as Error)?.name === "AbortError") return;
      setStatus("error");
      setMessage((error as Error).message || "二维码生成失败，请稍后重试");
    }
  }, [embyUserId, embyUserName]);

  useEffect(() => {
    void startSession();
    return () => {
      startAbortRef.current?.abort();
    };
  }, [startSession]);

  const polling = status === "pending" || status === "scanned";

  useEffect(() => {
    if (!polling || !session) return;
    const timer = window.setInterval(() => {
      setRemaining((prev) => {
        if (prev <= 1) {
          setStatus("expired");
          setMessage("二维码已过期，请点击刷新重新生成");
          return 0;
        }
        return prev - 1;
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [polling, session]);

  /* 串行轮询：等待上一次响应结束后再发下一次，组件卸载自动取消 */
  useEffect(() => {
    if (!polling || !session) return;
    let cancelled = false;
    let timerId: number | null = null;
    let pollController: AbortController | null = null;

    const schedule = () => {
      if (cancelled) return;
      timerId = window.setTimeout(() => {
        void pollOnce();
      }, 2000);
    };

    const pollOnce = async () => {
      if (cancelled) return;
      pollController = new AbortController();
      try {
        const res = await api<PollResponse>(
          `/api/v1/settings/douban/qr/${encodeURIComponent(session.session_id)}`,
          {
            cache: "no-store",
            signal: pollController.signal,
          },
        );
        if (cancelled) return;
        if (res.status === "confirmed") {
          setStatus("confirmed");
          setMessage(res.message);
          await Promise.all([
            client.invalidateQueries({ queryKey: ["settings"] }),
            client.invalidateQueries({ queryKey: ["douban-wish-bindings"] }),
            client.invalidateQueries({ queryKey: ["douban-wish-summary"] }),
            client.invalidateQueries({ queryKey: ["douban-wish-items"] }),
            client.invalidateQueries({ queryKey: ["incidents"] }),
          ]);
          onSuccessRef.current?.(res.message, res.user_id);
          return;
        }
        if (res.status === "scanned") {
          setStatus("scanned");
          setMessage(res.message);
        } else if (res.status === "expired") {
          setStatus("expired");
          setMessage(res.message);
          return;
        } else if (res.status === "cancelled") {
          setStatus("cancelled");
          setMessage(res.message);
          return;
        } else if (res.status === "error") {
          setStatus("error");
          setMessage(res.message);
          return;
        }
      } catch (error) {
        if (!cancelled && (error as Error)?.name !== "AbortError") {
          setMessage((error as Error).message || "轮询状态失败，稍后重试…");
        }
      }
      schedule();
    };

    schedule();
    return () => {
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
      pollController?.abort();
    };
  }, [polling, session, client]);

  const mins = Math.floor(remaining / 60);
  const secs = remaining % 60;
  const expiredOrCancelled = status === "expired" || status === "cancelled";

  const targetLabel = embyUserName || embyUserId;

  return (
    <Modal
      size="sm"
      eyebrow={targetLabel ? `Emby 成员 · ${targetLabel}` : "豆瓣想看"}
      title={targetLabel ? `为 ${targetLabel} 扫码绑定豆瓣` : "豆瓣 App 扫码登录"}
      desc={
        targetLabel
          ? `扫码确认后将绑定至 Emby 用户「${targetLabel}」，默认开启自动追更并立即排队同步其专属「豆瓣想看」合集。`
          : "扫码确认后自动提取豆瓣用户 ID 并加密保存 Cookie，无需手动抓包。"
      }
      onClose={onClose}
      footer={
        <div className="flex items-center justify-between gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={status === "loading"}
            onClick={() => void startSession()}
          >
            <RefreshIcon className="size-3.5" />
            刷新二维码
          </Button>
          <Button
            variant={status === "confirmed" ? "primary" : "secondary"}
            size="sm"
            onClick={onClose}
          >
            {status === "confirmed" ? "完成" : "关闭"}
          </Button>
        </div>
      }
    >
      <div className="flex flex-col items-center gap-4 py-2 text-center">
        {status === "loading" ? (
          <LoadingState label="正在申请豆瓣登录二维码…" />
        ) : session?.qr_svg_data_url ? (
          <div className="relative rounded-xl border border-line bg-white p-3 shadow-sm">
            <img
              src={session.qr_svg_data_url}
              alt="豆瓣 App 扫码登录二维码"
              className={`size-52 select-none ${expiredOrCancelled ? "opacity-25 blur-[1px]" : ""}`}
            />
            {expiredOrCancelled && (
              <div className="absolute inset-0 flex items-center justify-center">
                <Button size="sm" onClick={() => void startSession()}>
                  重新获取
                </Button>
              </div>
            )}
          </div>
        ) : null}

        <div className="flex flex-wrap items-center justify-center gap-2">
          <Badge
            tone={
              status === "confirmed"
                ? "success"
                : status === "scanned"
                  ? "warning"
                  : expiredOrCancelled || status === "error"
                    ? "danger"
                    : "info"
            }
            dot
          >
            {status === "confirmed"
              ? "绑定成功"
              : status === "scanned"
                ? "已扫码 · 等待手机确认"
                : status === "cancelled"
                  ? "已取消"
                  : status === "expired"
                    ? "已过期"
                    : status === "error"
                      ? "获取失败"
                      : `等待扫码 · ${mins}:${String(secs).padStart(2, "0")}`}
          </Badge>
        </div>

        <Alert
          tone={
            status === "confirmed"
              ? "success"
              : status === "scanned"
                ? "warning"
                : expiredOrCancelled || status === "error"
                  ? "danger"
                  : "info"
          }
        >
          {message}
        </Alert>
      </div>
    </Modal>
  );
}
