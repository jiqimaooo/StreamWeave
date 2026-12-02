/**
 * StreamWeave 设计系统：全部为纯展示组件，不包含业务状态。
 * 配色、间距、圆角、阴影均取自 index.css 中的令牌。
 */
import React, { useEffect, useId, useRef } from "react";
import { createPortal } from "react-dom";
import {
  AlertCircleIcon,
  AlertTriangleIcon,
  CheckCircleIcon,
  CloseIcon,
  InboxIcon,
  InfoIcon,
  SpinnerIcon,
} from "./icons";

export type Tone = "default" | "success" | "warning" | "danger" | "info";

/* ==========================================================================
   排版 / 页头
   ========================================================================== */

export function PageHeader({
  title,
  desc,
  action,
  eyebrow,
}: {
  title: string;
  desc?: string;
  action?: React.ReactNode;
  eyebrow?: string;
}) {
  return (
    <header className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between sm:gap-6">
      <div className="min-w-0">
        {eyebrow && (
          <div className="mb-1.5 text-2xs font-medium uppercase tracking-eyebrow text-accent-ink">
            {eyebrow}
          </div>
        )}
        <h1 className="text-display font-semibold text-ink">{title}</h1>
        {desc && <p className="mt-1.5 max-w-3xl text-sm leading-6 text-ink-soft">{desc}</p>}
      </div>
      {action && <div className="flex shrink-0 items-center gap-2">{action}</div>}
    </header>
  );
}

export function SectionHeader({
  title,
  desc,
  action,
  id,
}: {
  title: string;
  desc?: string;
  action?: React.ReactNode;
  id?: string;
}) {
  return (
    <div className="mb-3.5 flex flex-wrap items-end justify-between gap-x-6 gap-y-2">
      <div className="min-w-0">
        <h2 id={id} className="text-[0.9375rem] font-semibold tracking-[-0.008em] text-ink">
          {title}
        </h2>
        {desc && <p className="mt-1 text-xs leading-5 text-ink-faint">{desc}</p>}
      </div>
      {action && <div className="flex shrink-0 items-center gap-2">{action}</div>}
    </div>
  );
}

/* ==========================================================================
   容器
   ========================================================================== */

export function Card({
  title,
  desc,
  icon,
  action,
  footer,
  children,
  className = "",
  bodyClassName = "p-4 sm:p-5",
}: {
  title?: string;
  desc?: string;
  icon?: React.ReactNode;
  action?: React.ReactNode;
  footer?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  return (
    <section className={`sw-card overflow-hidden ${className}`}>
      {(title || action) && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3.5 sm:px-5">
          <div className="flex min-w-0 flex-1 items-center gap-2.5">
            {icon && <IconChip>{icon}</IconChip>}
            <div className="min-w-0">
              <h2 className="truncate text-sm font-semibold text-ink">{title}</h2>
              {desc && <p className="mt-0.5 truncate text-xs text-ink-faint">{desc}</p>}
            </div>
          </div>
          {action && <div className="flex shrink-0 items-center gap-2">{action}</div>}
        </div>
      )}
      <div className={bodyClassName}>{children}</div>
      {footer && (
        <div className="border-t border-line bg-fill/50 px-4 py-3 sm:px-5">{footer}</div>
      )}
    </section>
  );
}

/** 图标底座：卡片与列表项左侧的方形色块。 */
export function IconChip({
  children,
  tone = "default",
  size = "md",
}: {
  children: React.ReactNode;
  tone?: Tone | "accent";
  size?: "sm" | "md";
}) {
  const tones: Record<string, string> = {
    default: "bg-fill text-ink-soft",
    accent: "bg-accent-soft text-accent-ink",
    info: "bg-accent-soft text-accent-ink",
    success: "bg-positive-soft text-positive-ink",
    warning: "bg-caution-soft text-caution-ink",
    danger: "bg-critical-soft text-critical-ink",
  };
  return (
    <span
      className={`grid shrink-0 place-items-center rounded-field ${
        size === "sm" ? "size-7" : "size-9"
      } ${tones[tone]}`}
    >
      {children}
    </span>
  );
}

/* ==========================================================================
   指标
   ========================================================================== */

export function Stat({
  label,
  value,
  hint,
  icon,
  tone = "default",
}: {
  label: string;
  value: React.ReactNode;
  hint?: React.ReactNode;
  icon?: React.ReactNode;
  tone?: Tone;
}) {
  const colors: Record<Tone, string> = {
    default: "text-ink",
    info: "text-accent-ink",
    success: "text-positive-ink",
    warning: "text-caution-ink",
    danger: "text-critical-ink",
  };
  return (
    <div className="sw-card px-4 py-3.5">
      <div className="flex items-start justify-between gap-2">
        <div className="truncate text-2xs font-medium uppercase tracking-eyebrow text-ink-faint">
          {label}
        </div>
        {icon && <span className="shrink-0 text-ink-faint">{icon}</span>}
      </div>
      <div className={`sw-num mt-2 text-[1.375rem] font-semibold leading-7 ${colors[tone]}`}>
        {value}
      </div>
      {hint && <div className="mt-1 truncate text-2xs text-ink-faint">{hint}</div>}
    </div>
  );
}

/* ==========================================================================
   状态标记
   ========================================================================== */

export function Badge({
  children,
  tone = "default",
  dot = false,
  className = "",
  title,
}: {
  children: React.ReactNode;
  tone?: Tone | "accent" | "outline";
  dot?: boolean;
  className?: string;
  title?: string;
}) {
  const map: Record<string, string> = {
    default: "bg-fill text-ink-soft ring-line",
    outline: "bg-transparent text-ink-soft ring-line-strong",
    accent: "bg-accent-soft text-accent-ink ring-accent-line",
    info: "bg-accent-soft text-accent-ink ring-accent-line",
    success: "bg-positive-soft text-positive-ink ring-positive-line",
    warning: "bg-caution-soft text-caution-ink ring-caution-line",
    danger: "bg-critical-soft text-critical-ink ring-critical-line",
  };
  const dotColor: Record<string, string> = {
    default: "bg-ink-faint",
    outline: "bg-ink-faint",
    accent: "bg-accent",
    info: "bg-accent",
    success: "bg-positive",
    warning: "bg-caution",
    danger: "bg-critical",
  };
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2 py-0.5 text-2xs font-medium ring-1 ring-inset ${map[tone]} ${className}`}
    >
      {dot && <span className={`size-1.5 shrink-0 rounded-full ${dotColor[tone]}`} />}
      {children}
    </span>
  );
}

export function StatusDot({
  tone = "default",
  pulse = false,
  className = "",
}: {
  tone?: Tone;
  pulse?: boolean;
  className?: string;
}) {
  const colors: Record<Tone, string> = {
    default: "bg-ink-faint",
    info: "bg-accent",
    success: "bg-positive",
    warning: "bg-caution",
    danger: "bg-critical",
  };
  return (
    <span className={`relative grid size-2.5 shrink-0 place-items-center ${className}`}>
      <span className={`size-2.5 rounded-full ${colors[tone]}`} />
      {pulse && (
        <span
          className={`absolute size-2.5 animate-ping rounded-full opacity-40 motion-reduce:animate-none ${colors[tone]}`}
        />
      )}
    </span>
  );
}

/* ==========================================================================
   按钮
   ========================================================================== */

type ButtonVariant = "primary" | "secondary" | "danger" | "ghost" | "outline" | "accent";

const buttonStyles: Record<ButtonVariant, string> = {
  primary: "bg-solid text-solid-ink hover:bg-solid-hover shadow-card",
  accent: "bg-accent text-white hover:bg-accent-ink shadow-card",
  secondary: "border border-line bg-surface text-ink hover:bg-fill hover:border-line-strong",
  outline: "border border-line-strong bg-transparent text-ink-soft hover:bg-fill hover:text-ink",
  danger: "bg-critical text-white hover:brightness-95 shadow-card",
  ghost: "bg-transparent text-ink-soft hover:bg-fill hover:text-ink",
};

export function Button({
  children,
  onClick,
  variant = "primary",
  size = "md",
  disabled,
  loading = false,
  type = "button",
  title,
  className = "",
}: {
  children: React.ReactNode;
  onClick?: () => void;
  variant?: ButtonVariant;
  size?: "sm" | "md";
  disabled?: boolean;
  loading?: boolean;
  type?: "button" | "submit";
  title?: string;
  className?: string;
}) {
  return (
    <button
      type={type}
      disabled={disabled || loading}
      onClick={onClick}
      title={title}
      className={`sw-focus inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-field font-medium transition duration-150
        disabled:cursor-not-allowed disabled:opacity-45 disabled:shadow-none
        ${size === "sm" ? "min-h-8 px-2.5 text-xs" : "min-h-9 px-3.5 text-sm"}
        ${buttonStyles[variant]} ${className}`}
    >
      {loading && <SpinnerIcon className="size-3.5" />}
      {children}
    </button>
  );
}

export function IconButton({
  children,
  label,
  onClick,
  variant = "ghost",
  size = "md",
  disabled,
  className = "",
}: {
  children: React.ReactNode;
  label: string;
  onClick?: () => void;
  variant?: "ghost" | "secondary";
  size?: "sm" | "md";
  disabled?: boolean;
  className?: string;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={onClick}
      className={`sw-focus grid shrink-0 place-items-center rounded-field text-ink-soft transition duration-150
        hover:bg-fill hover:text-ink disabled:cursor-not-allowed disabled:opacity-45
        ${size === "sm" ? "size-7" : "size-9"}
        ${variant === "secondary" ? "border border-line bg-surface" : ""} ${className}`}
    >
      {children}
    </button>
  );
}

/* ==========================================================================
   提示
   ========================================================================== */

export function Alert({
  children,
  tone = "info",
  title,
}: {
  children: React.ReactNode;
  tone?: "info" | "warning" | "danger" | "success";
  title?: string;
}) {
  const map = {
    info: { box: "border-accent-line bg-accent-soft/60 text-accent-ink", icon: <InfoIcon className="size-4" /> },
    success: { box: "border-positive-line bg-positive-soft/70 text-positive-ink", icon: <CheckCircleIcon className="size-4" /> },
    warning: { box: "border-caution-line bg-caution-soft/70 text-caution-ink", icon: <AlertTriangleIcon className="size-4" /> },
    danger: { box: "border-critical-line bg-critical-soft/70 text-critical-ink", icon: <AlertCircleIcon className="size-4" /> },
  }[tone];

  return (
    <div className={`flex gap-2.5 rounded-field border px-3 py-2.5 text-sm leading-6 ${map.box}`}>
      <span className="mt-[0.2rem] shrink-0">{map.icon}</span>
      <div className="min-w-0 flex-1">
        {title && <div className="font-semibold">{title}</div>}
        <div className={title ? "mt-0.5 text-ink-soft" : ""}>{children}</div>
      </div>
    </div>
  );
}

/* ==========================================================================
   表单元件
   ========================================================================== */

export const fieldClass = "sw-field";
export const fieldClassLg = "sw-field sw-field-lg";

export function Field({
  label,
  hint,
  htmlFor,
  aside,
  className = "",
  children,
}: {
  label: React.ReactNode;
  hint?: React.ReactNode;
  htmlFor?: string;
  aside?: React.ReactNode;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div className={className}>
      <label
        htmlFor={htmlFor}
        className="mb-1.5 flex items-center gap-2 text-xs font-medium text-ink-soft"
      >
        <span className="min-w-0">{label}</span>
        {aside}
      </label>
      {children}
      {hint && <p className="mt-1.5 text-2xs leading-4 text-ink-faint">{hint}</p>}
    </div>
  );
}

export function Switch({
  checked,
  onChange,
  label,
  disabled,
  className = "",
}: {
  checked: boolean;
  onChange: () => void;
  label: string;
  disabled?: boolean;
  className?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={onChange}
      className={`sw-switch ${checked ? "is-on" : ""} ${className}`}
    >
      <span aria-hidden="true" />
    </button>
  );
}

/** 分段控件：用于少量互斥选项。 */
export function Segmented<T extends string>({
  value,
  options,
  onChange,
  label,
  size = "md",
  className = "",
}: {
  value: T;
  options: Array<{ value: T; label: React.ReactNode; title?: string }>;
  onChange: (value: T) => void;
  label?: string;
  size?: "sm" | "md";
  className?: string;
}) {
  return (
    <div
      role="radiogroup"
      aria-label={label}
      className={`inline-flex items-center gap-0.5 rounded-field border border-line bg-fill p-0.5 ${className}`}
    >
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={active}
            title={option.title}
            onClick={() => onChange(option.value)}
            className={`sw-focus inline-flex items-center justify-center gap-1.5 rounded-[7px] font-medium transition duration-150
              ${size === "sm" ? "min-h-7 px-2 text-2xs" : "min-h-8 px-3 text-xs"}
              ${active ? "bg-surface text-ink shadow-card" : "text-ink-faint hover:text-ink-soft"}`}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

/* ==========================================================================
   进度
   ========================================================================== */

export function Progress({
  label,
  completed,
  total,
  tone = "accent",
  active = false,
}: {
  label: string;
  completed: number;
  total: number;
  tone?: "accent" | "positive" | "caution";
  active?: boolean;
}) {
  const progress = total > 0 ? Math.min(100, Math.round((completed * 100) / total)) : 0;
  const bar = {
    accent: "bg-accent",
    positive: "bg-positive",
    caution: "bg-caution",
  }[tone];
  return (
    <div>
      <div className="mb-1.5 flex items-baseline justify-between gap-3 text-2xs">
        <span className="truncate text-ink-faint">{label}</span>
        <span className="sw-num shrink-0 font-medium text-ink-soft">
          {completed.toLocaleString()} / {total.toLocaleString()}
          <span className="ml-1.5 text-ink-faint">{progress}%</span>
        </span>
      </div>
      <div
        className="h-1.5 overflow-hidden rounded-full bg-fill-strong"
        role="progressbar"
        aria-label={label}
        aria-valuenow={progress}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div
          className={`h-full rounded-full transition-[width] duration-500 ease-emphasis ${bar} ${
            active ? "sw-progress-active" : ""
          }`}
          style={{ width: `${progress}%` }}
        />
      </div>
    </div>
  );
}

/** 小型指标胶囊，用于成功/失败等成组数字。 */
export function MetricPill({
  label,
  value,
  tone = "default",
  title,
}: {
  label: string;
  value: React.ReactNode;
  tone?: Tone;
  title?: string;
}) {
  const colors: Record<Tone, string> = {
    default: "text-ink-soft",
    info: "text-accent-ink",
    success: "text-positive-ink",
    warning: "text-caution-ink",
    danger: "text-critical-ink",
  };
  return (
    <span
      title={title}
      className={`inline-flex items-baseline gap-1.5 rounded-md bg-fill px-2 py-1 text-2xs ${
        title ? "cursor-help" : ""
      }`}
    >
      <span className={`text-ink-faint ${title ? "underline decoration-dotted underline-offset-2" : ""}`}>
        {label}
      </span>
      <span className={`sw-num font-semibold ${colors[tone]}`}>{value}</span>
    </span>
  );
}

/* ==========================================================================
   空态 / 载入态
   ========================================================================== */

export function EmptyState({
  title,
  desc,
  icon,
  action,
  className = "",
}: {
  title: string;
  desc?: string;
  icon?: React.ReactNode;
  action?: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={`grid place-items-center px-6 py-14 text-center ${className}`}>
      <span className="grid size-11 place-items-center rounded-panel bg-fill text-ink-faint">
        {icon || <InboxIcon className="size-5" />}
      </span>
      <p className="mt-3.5 text-sm font-medium text-ink">{title}</p>
      {desc && <p className="mt-1 max-w-sm text-xs leading-5 text-ink-faint">{desc}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function LoadingState({ label = "正在载入…" }: { label?: string }) {
  return (
    <div className="flex items-center gap-2.5 py-10 text-sm text-ink-faint">
      <SpinnerIcon className="size-4" />
      {label}
    </div>
  );
}

/* ==========================================================================
   悬浮面板（沿用原有 hover / focus-within 显隐方式）
   ========================================================================== */

export function HoverPanel({
  trigger,
  panelId,
  label,
  align = "left",
  width = "w-80",
  children,
}: {
  trigger: React.ReactNode;
  panelId: string;
  label: string;
  align?: "left" | "right";
  width?: string;
  children: React.ReactNode;
}) {
  return (
    <span className="group relative inline-flex align-middle">
      <button
        type="button"
        aria-label={label}
        aria-describedby={panelId}
        className="sw-focus inline-flex cursor-help items-center rounded-full"
      >
        {trigger}
      </button>
      <span
        id={panelId}
        role="tooltip"
        className={`pointer-events-none absolute top-full z-40 mt-2 max-w-[calc(100vw-2rem)] translate-y-1 rounded-card border border-line bg-raised p-3 text-left opacity-0 shadow-pop transition duration-200 ease-emphasis
          group-hover:translate-y-0 group-hover:opacity-100 group-focus-within:translate-y-0 group-focus-within:opacity-100
          ${align === "right" ? "right-0" : "left-0"} ${width}`}
      >
        {children}
      </span>
    </span>
  );
}

/* ==========================================================================
   弹窗
   ========================================================================== */

/**
 * 弹层通用行为：弹层栈管理（仅栈顶响应 Esc）、引用计数滚动锁、
 * 初始聚焦面板、Tab 焦点圈禁、关闭后归还焦点。
 */
const overlayStack: symbol[] = [];
let lockedBodyOverflow: string | null = null;

function useOverlayBehavior(
  onClose: () => void,
  panelRef: React.RefObject<HTMLElement | null>,
) {
  const tokenRef = useRef<symbol | null>(null);
  if (!tokenRef.current) {
    tokenRef.current = Symbol("sw-overlay");
  }
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    const token = tokenRef.current!;
    const previousFocus = document.activeElement as HTMLElement | null;
    if (overlayStack.length === 0) {
      lockedBodyOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
    }
    overlayStack.push(token);
    panelRef.current?.focus({ preventScroll: true });

    return () => {
      const idx = overlayStack.lastIndexOf(token);
      if (idx !== -1) overlayStack.splice(idx, 1);
      if (overlayStack.length === 0) {
        document.body.style.overflow = lockedBodyOverflow ?? "";
        lockedBodyOverflow = null;
      }
      previousFocus?.focus?.({ preventScroll: true });
    };
    // 仅在挂载/卸载时执行，避免轮询触发的重渲染反复抢焦点
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const token = tokenRef.current!;
    const handleKeydown = (event: KeyboardEvent) => {
      if (overlayStack[overlayStack.length - 1] !== token) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const panel = panelRef.current;
      if (!panel) return;
      const focusables = panel.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      if (!focusables.length) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (event.shiftKey) {
        if (active === first || active === panel) {
          event.preventDefault();
          last.focus();
        }
      } else if (active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", handleKeydown);
    return () => window.removeEventListener("keydown", handleKeydown);
  }, [panelRef]);
}

export function Modal({
  title,
  eyebrow,
  desc,
  icon,
  onClose,
  footer,
  children,
  size = "md",
  role = "dialog",
  tone = "default",
}: {
  title: string;
  eyebrow?: string;
  desc?: string;
  icon?: React.ReactNode;
  onClose: () => void;
  footer?: React.ReactNode;
  children: React.ReactNode;
  size?: "sm" | "md" | "lg";
  role?: "dialog" | "alertdialog";
  tone?: Tone;
}) {
  const titleId = useId();
  const panelRef = useRef<HTMLElement>(null);
  useOverlayBehavior(onClose, panelRef);

  const widths = { sm: "sm:max-w-md", md: "sm:max-w-lg", lg: "sm:max-w-2xl" }[size];

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex animate-fade items-end justify-center bg-overlay/50 p-0 backdrop-blur-[3px] sm:items-center sm:p-6"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        ref={panelRef}
        tabIndex={-1}
        role={role}
        aria-modal="true"
        aria-labelledby={titleId}
        className={`flex max-h-[92dvh] w-full animate-sheet flex-col overflow-hidden rounded-t-panel border border-line bg-raised shadow-modal outline-hidden sm:rounded-panel ${widths}`}
      >
        <div className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-5 py-4">
          <div className="flex min-w-0 items-start gap-3">
            {icon && (
              <span className="mt-0.5">
                <IconChip tone={tone === "default" ? "default" : tone}>{icon}</IconChip>
              </span>
            )}
            <div className="min-w-0">
              {eyebrow && (
                <div className="text-2xs font-medium uppercase tracking-eyebrow text-accent-ink">
                  {eyebrow}
                </div>
              )}
              <h2 id={titleId} className="mt-0.5 text-base font-semibold tracking-[-0.01em] text-ink">
                {title}
              </h2>
              {desc && <p className="mt-1 text-xs leading-5 text-ink-faint">{desc}</p>}
            </div>
          </div>
          <IconButton label="关闭窗口" onClick={onClose} className="-mr-1.5 rounded-full">
            <CloseIcon className="size-4" />
          </IconButton>
        </div>

        <div
          className={`min-h-0 flex-1 overflow-y-auto px-5 py-5 ${
            footer ? "" : "pb-[calc(1.25rem+env(safe-area-inset-bottom))] sm:pb-5"
          }`}
        >
          {children}
        </div>

        {footer && (
          <div className="shrink-0 border-t border-line bg-fill/60 px-5 pb-[calc(1rem+env(safe-area-inset-bottom))] pt-4 sm:py-4">
            {footer}
          </div>
        )}
      </section>
    </div>,
    document.body,
  );
}

/** 右侧抽屉，用于详情查看。 */
export function Drawer({
  title,
  desc,
  onClose,
  footer,
  headerExtra,
  children,
}: {
  title: string;
  desc?: string;
  onClose: () => void;
  footer?: React.ReactNode;
  headerExtra?: React.ReactNode;
  children: React.ReactNode;
}) {
  const titleId = useId();
  const panelRef = useRef<HTMLElement>(null);
  useOverlayBehavior(onClose, panelRef);

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex animate-fade justify-end bg-overlay/45 backdrop-blur-[2px]"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <aside
        ref={panelRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="flex h-[100dvh] w-full max-w-xl animate-slide-left flex-col border-l border-line bg-raised shadow-modal outline-hidden"
      >
        <div className="shrink-0 border-b border-line px-5 pb-4 pt-[calc(1rem+env(safe-area-inset-top))] sm:py-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <h2 id={titleId} className="text-base font-semibold tracking-[-0.01em] text-ink">
                {title}
              </h2>
              {desc && <p className="mt-0.5 text-xs text-ink-faint">{desc}</p>}
            </div>
            <IconButton label="关闭详情" onClick={onClose} className="-mr-1.5 rounded-full">
              <CloseIcon className="size-4" />
            </IconButton>
          </div>
          {headerExtra && <div className="mt-3">{headerExtra}</div>}
        </div>
        <div
          className={`min-h-0 flex-1 overflow-y-auto px-5 py-5 ${
            footer ? "" : "pb-[calc(1.25rem+env(safe-area-inset-bottom))] sm:pb-5"
          }`}
        >
          {children}
        </div>
        {footer && (
          <div className="shrink-0 border-t border-line bg-fill/60 px-5 pb-[calc(0.875rem+env(safe-area-inset-bottom))] pt-3.5 sm:py-3.5">
            {footer}
          </div>
        )}
      </aside>
    </div>,
    document.body,
  );
}

/** 通用确认弹窗，替代浏览器原生 window.confirm。 */
export function ConfirmModal({
  title,
  desc,
  confirmLabel = "确认",
  cancelLabel = "取消",
  tone = "warning",
  pending = false,
  error,
  onClose,
  onConfirm,
  children,
}: {
  title: string;
  desc?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: "warning" | "danger" | "info";
  pending?: boolean;
  error?: string | null;
  onClose: () => void;
  onConfirm: () => void;
  children: React.ReactNode;
}) {
  return (
    <Modal
      role="alertdialog"
      size="sm"
      tone={tone}
      icon={<AlertTriangleIcon className="size-[1.05rem]" />}
      title={title}
      desc={desc}
      onClose={() => {
        if (!pending) onClose();
      }}
      footer={
        <div className="flex justify-end gap-2">
          <Button variant="secondary" disabled={pending} onClick={onClose}>
            {cancelLabel}
          </Button>
          <Button
            variant={tone === "danger" ? "danger" : "primary"}
            loading={pending}
            disabled={pending}
            onClick={onConfirm}
          >
            {confirmLabel}
          </Button>
        </div>
      }
    >
      <div className="text-sm leading-6 text-ink-soft">{children}</div>
      {error && (
        <div className="mt-4">
          <Alert tone="danger">{error}</Alert>
        </div>
      )}
    </Modal>
  );
}

/** 工作台顶部标签栏，用于整合型页面的子视图切换。 */
export function Tabs<T extends string>({
  value,
  options,
  onChange,
  label,
  extra,
}: {
  value: T;
  options: Array<{
    value: T;
    label: string;
    icon?: React.ReactNode;
    badge?: number | string;
    badgeTone?: Tone | "accent";
  }>;
  onChange: (value: T) => void;
  label?: string;
  extra?: React.ReactNode;
}) {
  return (
    <div className="mb-6 flex flex-wrap items-center justify-between gap-3 border-b border-line">
      <div
        role="tablist"
        aria-label={label}
        className="sw-no-scrollbar -mx-4 -mb-px flex items-center gap-1 overflow-x-auto px-4 sm:mx-0 sm:px-0"
      >
        {options.map((opt) => {
          const active = opt.value === value;
          return (
            <button
              key={opt.value}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => onChange(opt.value)}
              className={`sw-focus relative inline-flex shrink-0 items-center gap-2 border-b-2 px-3.5 py-2.5 text-sm font-medium transition-colors ${
                active
                  ? "border-accent text-ink"
                  : "border-transparent text-ink-soft hover:border-line-strong hover:text-ink"
              }`}
            >
              {opt.icon && (
                <span className={active ? "text-accent" : "text-ink-faint"}>{opt.icon}</span>
              )}
              <span>{opt.label}</span>
              {opt.badge !== undefined && opt.badge !== 0 && opt.badge !== "" && (
                <Badge tone={opt.badgeTone || (active ? "accent" : "default")} className="sw-num px-1.5 py-0 text-3xs">
                  {opt.badge}
                </Badge>
              )}
            </button>
          );
        })}
      </div>
      {extra && <div className="pb-2">{extra}</div>}
    </div>
  );
}
