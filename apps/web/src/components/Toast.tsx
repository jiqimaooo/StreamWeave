import React, { createContext, useCallback, useContext, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertCircleIcon,
  AlertTriangleIcon,
  CheckCircleIcon,
  CloseIcon,
  InfoIcon,
  SpinnerIcon,
} from "./icons";

export type ToastTone = "success" | "danger" | "warning" | "info" | "loading";

export type ToastInput = {
  id?: string;
  tone?: ToastTone;
  title: string;
  detail?: string;
  durationMs?: number;
};

type ToastItem = Required<Pick<ToastInput, "id" | "tone" | "title">> & {
  detail?: string;
};

type ToastContextValue = {
  show: (toast: ToastInput) => string;
  dismiss: (id: string) => void;
  success: (title: string, detail?: string) => string;
  error: (title: string, detail?: string) => string;
  warning: (title: string, detail?: string) => string;
  info: (title: string, detail?: string) => string;
};

const ToastContext = createContext<ToastContextValue | null>(null);

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const timers = useRef<Map<string, number>>(new Map());
  const seq = useRef(0);

  const dismiss = useCallback((id: string) => {
    const timer = timers.current.get(id);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      timers.current.delete(id);
    }
    setItems((current) => current.filter((item) => item.id !== id));
  }, []);

  const show = useCallback(
    (input: ToastInput) => {
      const id = input.id || `toast-${Date.now()}-${++seq.current}`;
      const tone: ToastTone = input.tone || "info";
      const prevTimer = timers.current.get(id);
      if (prevTimer !== undefined) {
        window.clearTimeout(prevTimer);
        timers.current.delete(id);
      }

      setItems((current) => {
        const next: ToastItem = { id, tone, title: input.title, detail: input.detail };
        const exists = current.some((item) => item.id === id);
        const list = exists
          ? current.map((item) => (item.id === id ? next : item))
          : [...current.slice(-3), next];
        return list;
      });

      const duration =
        input.durationMs !== undefined
          ? input.durationMs
          : tone === "loading"
            ? 0
            : tone === "danger"
              ? 6500
              : 4200;
      if (duration > 0) {
        const timer = window.setTimeout(() => dismiss(id), duration);
        timers.current.set(id, timer);
      }
      return id;
    },
    [dismiss],
  );

  const value = useMemo<ToastContextValue>(
    () => ({
      show,
      dismiss,
      success: (title, detail) => show({ tone: "success", title, detail }),
      error: (title, detail) => show({ tone: "danger", title, detail }),
      warning: (title, detail) => show({ tone: "warning", title, detail }),
      info: (title, detail) => show({ tone: "info", title, detail }),
    }),
    [show, dismiss],
  );

  return (
    <ToastContext.Provider value={value}>
      {children}
      {items.length > 0 &&
        createPortal(
          <div
            className="pointer-events-none fixed inset-x-4 top-[calc(env(safe-area-inset-top)+0.75rem)] z-[80] flex flex-col items-center gap-2 sm:top-4 sm:items-end"
            aria-live="polite"
          >
            {items.map((item) => {
              const styleMap: Record<ToastTone, { border: string; chip: string; icon: React.ReactNode }> = {
                success: {
                  border: "border-positive-line",
                  chip: "bg-positive-soft text-positive-ink",
                  icon: <CheckCircleIcon className="size-4" />,
                },
                danger: {
                  border: "border-critical-line",
                  chip: "bg-critical-soft text-critical-ink",
                  icon: <AlertCircleIcon className="size-4" />,
                },
                warning: {
                  border: "border-caution-line",
                  chip: "bg-caution-soft text-caution-ink",
                  icon: <AlertTriangleIcon className="size-4" />,
                },
                info: {
                  border: "border-accent-line",
                  chip: "bg-accent-soft text-accent-ink",
                  icon: <InfoIcon className="size-4" />,
                },
                loading: {
                  border: "border-accent-line",
                  chip: "bg-accent-soft text-accent-ink",
                  icon: <SpinnerIcon className="size-4" />,
                },
              };
              const style = styleMap[item.tone];
              return (
                <div
                  key={item.id}
                  role={item.tone === "danger" ? "alert" : "status"}
                  className={`pointer-events-auto flex w-full max-w-md animate-pop items-start gap-3 rounded-card border bg-raised p-3.5 shadow-pop ${style.border}`}
                >
                  <span className={`mt-0.5 grid size-7 shrink-0 place-items-center rounded-full ${style.chip}`}>
                    {style.icon}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-semibold text-ink">{item.title}</div>
                    {item.detail && (
                      <p className="mt-0.5 break-words text-xs leading-5 text-ink-soft">{item.detail}</p>
                    )}
                  </div>
                  {item.tone !== "loading" && (
                    <button
                      type="button"
                      aria-label="关闭通知"
                      onClick={() => dismiss(item.id)}
                      className="sw-focus -mr-1 -mt-1 grid size-7 shrink-0 place-items-center rounded-field text-ink-faint hover:bg-fill hover:text-ink"
                    >
                      <CloseIcon className="size-3.5" />
                    </button>
                  )}
                </div>
              );
            })}
          </div>,
          document.body,
        )}
    </ToastContext.Provider>
  );
}

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext);
  if (!ctx) {
    throw new Error("useToast must be used inside ToastProvider");
  }
  return ctx;
}
