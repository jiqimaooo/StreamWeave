import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, LoadingState, Modal } from "./ui";
import { RefreshIcon } from "./icons";

type StartResponse = {
  session_id: string;
  qr_svg_data_url: string;
  expires_in: number;
};

export type QuarkQrPollResponse = {
  status: "pending" | "confirmed" | "expired" | "error";
  message: string;
  nickname?: string | null;
  configured?: boolean;
  member_type?: string | null;
  is_vip?: boolean | null;
  free_bytes?: number | null;
  total_bytes?: number | null;
};

export function QuarkQrLoginModal({
  onClose,
  onSuccess,
  adapterMode,
}: {
  onClose: () => void;
  onSuccess?: (message: string, info?: QuarkQrPollResponse) => void;
  adapterMode?: string;
}) {
  const client = useQueryClient();
  const [session, setSession] = useState<StartResponse | null>(null);
  const [status, setStatus] = useState<"loading" | "pending" | "confirmed" | "expired" | "error">("loading");
  const [message, setMessage] = useState("正在生成夸克登录二维码…");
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
    setMessage("正在生成夸克登录二维码…");
    setSession(null);
    try {
      const data = await api<StartResponse>("/api/v1/settings/quark/qr/start", {
        method: "POST",
        cache: "no-store",
        signal: controller.signal,
      });
      if (seq !== startSeqRef.current || controller.signal.aborted) return;
      setSession(data);
      setRemaining(data.expires_in || 300);
      setStatus("pending");
      setMessage("请使用手机「夸克 App」扫一扫并点击确认登录");
    } catch (error) {
      if (seq !== startSeqRef.current || (error as Error)?.name === "AbortError") return;
      setStatus("error");
      setMessage((error as Error).message || "二维码生成失败，请稍后重试");
    }
  }, []);

  useEffect(() => {
    void startSession();
    return () => {
      startAbortRef.current?.abort();
    };
  }, [startSession]);

  useEffect(() => {
    if (status !== "pending" || !session) return;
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
  }, [status, session]);

  /* 串行轮询：等待上一次请求结束后再安排下一次，避免慢网并发叠发，卸载自动 abort */
  useEffect(() => {
    if (status !== "pending" || !session) return;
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
        const res = await api<QuarkQrPollResponse>(
          `/api/v1/settings/quark/qr/${encodeURIComponent(session.session_id)}`,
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
            client.invalidateQueries({ queryKey: ["dashboard-onboarding"] }),
            client.invalidateQueries({ queryKey: ["seed-bootstrap-status"] }),
            client.invalidateQueries({ queryKey: ["quark-storage"] }),
            client.invalidateQueries({ queryKey: ["global-summary"] }),
            client.invalidateQueries({ queryKey: ["incidents"] }),
          ]);
          onSuccessRef.current?.(res.message, res);
          return;
        }
        if (res.status === "expired") {
          setStatus("expired");
          setMessage(res.message);
          return;
        }
        if (res.status === "error") {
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
  }, [status, session, client]);

  const mins = Math.floor(remaining / 60);
  const secs = remaining % 60;

  return (
    <Modal
      size="sm"
      eyebrow="夸克网盘"
      title="夸克 App 扫码登录"
      desc="扫码确认后自动获取并加密保存 Cookie，无需手动抓包。"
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
        {adapterMode === "mock" && (
          <Alert tone="warning">
            当前服务运行在 <code className="font-mono">mock</code> 沙盒模式，扫码保存的 Cookie 需在{" "}
            <code className="font-mono">.env</code> 中将 <code className="font-mono">QUARK_ADAPTER_MODE=direct</code>{" "}
            并重启后才会真正生效。
          </Alert>
        )}

        {status === "loading" ? (
          <LoadingState label="正在申请夸克登录二维码…" />
        ) : session?.qr_svg_data_url ? (
          <div className="relative rounded-xl border border-line bg-white p-3 shadow-sm">
            <img
              src={session.qr_svg_data_url}
              alt="夸克 App 扫码登录二维码"
              className={`size-52 select-none ${status === "expired" ? "opacity-25 blur-[1px]" : ""}`}
            />
            {status === "expired" && (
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
                : status === "expired" || status === "error"
                  ? "danger"
                  : "info"
            }
            dot
          >
            {status === "confirmed"
              ? "登录成功"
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
              : status === "expired" || status === "error"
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
