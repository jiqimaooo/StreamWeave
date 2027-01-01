/**
 * 统一图标集：24×24 线性图标，1.7 描边，跟随 currentColor。
 * 纯展示组件，不含任何状态或副作用。
 */
import { useId, type SVGProps } from "react";

type IconProps = SVGProps<SVGSVGElement>;

function Icon({ className = "size-4", children, ...props }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.7}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      {...props}
    >
      {children}
    </svg>
  );
}

/* ---------- 导航 ---------- */

export function GaugeIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M4 18a9 9 0 1 1 16 0" />
      <path d="m12 13 4-4" />
      <circle cx="12" cy="14" r="1.4" />
    </Icon>
  );
}

export function RadarIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M12 12 6.9 6.9" />
      <path d="M19.8 8.4A8.5 8.5 0 1 1 15.6 4.2" />
      <path d="M16.6 10.6a4.8 4.8 0 1 1-3.2-3.2" />
      <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none" />
    </Icon>
  );
}

export function CrosshairIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="7.5" />
      <circle cx="12" cy="12" r="2.8" />
      <path d="M12 2.2v2.6M12 19.2v2.6M2.2 12h2.6M19.2 12h2.6" />
    </Icon>
  );
}

export function SlidersIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M5 5v5M5 14v5M12 5v9M12 18v1M19 5v2M19 11v8" />
      <circle cx="5" cy="12" r="1.8" />
      <circle cx="12" cy="16" r="1.8" />
      <circle cx="19" cy="9" r="1.8" />
    </Icon>
  );
}

export function ScrollTextIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M6.5 3.5h11a1.5 1.5 0 0 1 1.5 1.5v13a2.5 2.5 0 0 1-2.5 2.5H7A2.5 2.5 0 0 1 4.5 18V5A1.5 1.5 0 0 1 6 3.5Z" />
      <path d="M8.5 8h7M8.5 12h7M8.5 16h4" />
    </Icon>
  );
}

/* ---------- 通用操作 ---------- */

export function MenuIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M4 7h16M4 12h16M4 17h11" />
    </Icon>
  );
}

export function CloseIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="m6 6 12 12M18 6 6 18" />
    </Icon>
  );
}

export function CheckIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="m5 12.8 4.4 4.2L19 6.6" />
    </Icon>
  );
}

export function ChevronDownIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="m6 9.5 6 6 6-6" />
    </Icon>
  );
}

export function ChevronRightIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="m9.5 6 6 6-6 6" />
    </Icon>
  );
}

export function PencilIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M16.4 3.6a2 2 0 0 1 2.8 2.8L8.6 17H5v-3.6Z" />
      <path d="m14.6 5.4 4 4" />
    </Icon>
  );
}

export function PlayIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M8 5.5 18.5 12 8 18.5Z" />
    </Icon>
  );
}

export function StopIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <rect x="6.5" y="6.5" width="11" height="11" rx="2" />
    </Icon>
  );
}

export function RefreshIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M19.5 12a7.5 7.5 0 1 1-2.6-5.7" />
      <path d="M19.8 4.6v4.1h-4.1" />
    </Icon>
  );
}

export function SearchIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="11" cy="11" r="6.5" />
      <path d="m16.2 16.2 4 4" />
    </Icon>
  );
}

export function FilterIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M4 6h16l-6.2 7.3v5.4L10.2 17v-3.7Z" />
    </Icon>
  );
}

export function UploadIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M12 16V4.8" />
      <path d="m7.8 9 4.2-4.2L16.2 9" />
      <path d="M4.5 15.5v2A2.5 2.5 0 0 0 7 20h10a2.5 2.5 0 0 0 2.5-2.5v-2" />
    </Icon>
  );
}

export function DownloadIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M12 4.8V16" />
      <path d="m7.8 11.8 4.2 4.2 4.2-4.2" />
      <path d="M4.5 15.5v2A2.5 2.5 0 0 0 7 20h10a2.5 2.5 0 0 0 2.5-2.5v-2" />
    </Icon>
  );
}

export function ExternalLinkIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M14 4.5h5.5V10" />
      <path d="M19 5 11.5 12.5" />
      <path d="M17 14.5v3.2a1.8 1.8 0 0 1-1.8 1.8H6.3a1.8 1.8 0 0 1-1.8-1.8V8.8A1.8 1.8 0 0 1 6.3 7h3.2" />
    </Icon>
  );
}

export function BookmarkIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M6.5 4.5A1.5 1.5 0 0 1 8 3h8a1.5 1.5 0 0 1 1.5 1.5V20l-5.5-3.4L6.5 20V4.5Z" />
    </Icon>
  );
}

export function EyeIcon({ off = false, ...props }: IconProps & { off?: boolean }) {
  return (
    <Icon {...props}>
      <path d="M2.6 12S6 6.4 12 6.4 21.4 12 21.4 12 18 17.6 12 17.6 2.6 12 2.6 12Z" />
      <circle cx="12" cy="12" r="2.6" />
      {off && <path d="m4 4 16 16" />}
    </Icon>
  );
}

export function InfoIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 11v5.2" />
      <circle cx="12" cy="8.1" r="0.95" fill="currentColor" stroke="none" />
    </Icon>
  );
}

export function AlertTriangleIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M10.6 4.2a1.6 1.6 0 0 1 2.8 0l7 12.4a1.6 1.6 0 0 1-1.4 2.4H5a1.6 1.6 0 0 1-1.4-2.4Z" />
      <path d="M12 9.5v4" />
      <circle cx="12" cy="16.2" r="0.95" fill="currentColor" stroke="none" />
    </Icon>
  );
}

export function CheckCircleIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="8.5" />
      <path d="m8.4 12.2 2.5 2.4 4.7-5" />
    </Icon>
  );
}

export function AlertCircleIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 7.8v4.6" />
      <circle cx="12" cy="15.9" r="0.95" fill="currentColor" stroke="none" />
    </Icon>
  );
}

export function WrenchIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M15.2 6.1a4.7 4.7 0 0 0-6 6L4 17.3a1.8 1.8 0 0 0 2.5 2.5l5.2-5.2a4.7 4.7 0 0 0 6-6l-2.9 2.9-2.1-2.1Z" />
    </Icon>
  );
}

export function ClockIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 7.6V12l3.1 1.9" />
    </Icon>
  );
}

export function CalendarIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <rect x="4" y="5.5" width="16" height="14" rx="2.5" />
      <path d="M4 10h16M9 3.8v3M15 3.8v3" />
    </Icon>
  );
}

export function BoltIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M13.4 3 6 13.4h4.6L10.2 21l7.4-10.4H13Z" />
    </Icon>
  );
}

export function LogoutIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M14.5 4.5H17A2.5 2.5 0 0 1 19.5 7v10a2.5 2.5 0 0 1-2.5 2.5h-2.5" />
      <path d="M11 8 7 12l4 4" />
      <path d="M7 12h8" />
    </Icon>
  );
}

export function SunIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2.8v2M12 19.2v2M2.8 12h2M19.2 12h2M5.5 5.5l1.4 1.4M17.1 17.1l1.4 1.4M18.5 5.5l-1.4 1.4M6.9 17.1l-1.4 1.4" />
    </Icon>
  );
}

export function MoonIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M20 14.4A8.2 8.2 0 0 1 9.6 4a8.5 8.5 0 1 0 10.4 10.4Z" />
    </Icon>
  );
}

export function MonitorIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <rect x="3" y="4.5" width="18" height="12" rx="2.2" />
      <path d="M9 20h6M12 16.5V20" />
    </Icon>
  );
}

export function InboxIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M3.5 13.5 6 5.5h12l2.5 8v4A2 2 0 0 1 18.5 19h-13a2 2 0 0 1-2-1.5Z" />
      <path d="M3.5 13.5H9a3 3 0 0 0 6 0h5.5" />
    </Icon>
  );
}

export function TrashIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M4.5 7h15M9.5 7V5.2A1.2 1.2 0 0 1 10.7 4h2.6a1.2 1.2 0 0 1 1.2 1.2V7" />
      <path d="M6.5 7l.8 11.2A2 2 0 0 0 9.3 20h5.4a2 2 0 0 0 2-1.8L17.5 7" />
      <path d="M10.5 11v5M13.5 11v5" />
    </Icon>
  );
}

export function LayersIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="m12 3.5 8 4.2-8 4.3-8-4.3Z" />
      <path d="m4 12.2 8 4.3 8-4.3" />
      <path d="m4 16.5 8 4.2 8-4.2" />
    </Icon>
  );
}

export function DatabaseIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <ellipse cx="12" cy="6.4" rx="7.5" ry="2.9" />
      <path d="M4.5 6.4v11.2c0 1.6 3.4 2.9 7.5 2.9s7.5-1.3 7.5-2.9V6.4" />
      <path d="M4.5 12c0 1.6 3.4 2.9 7.5 2.9s7.5-1.3 7.5-2.9" />
    </Icon>
  );
}

export function FilmIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <rect x="3.5" y="4.5" width="17" height="15" rx="2.4" />
      <path d="M3.5 9.5h17M3.5 14.5h17M8.5 4.5v15M15.5 4.5v15" />
    </Icon>
  );
}

export function CloudIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M7.4 18.5h9.4a3.6 3.6 0 0 0 .5-7.2 5.3 5.3 0 0 0-10.2-1.1 3.9 3.9 0 0 0 .3 8.3Z" />
    </Icon>
  );
}

export function ServerIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <rect x="3.5" y="4.5" width="17" height="6" rx="1.8" />
      <rect x="3.5" y="13.5" width="17" height="6" rx="1.8" />
      <path d="M7 7.5h.01M7 16.5h.01" />
    </Icon>
  );
}

export function FolderIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M3.5 7.4A1.9 1.9 0 0 1 5.4 5.5h3.4l1.9 2.4h7.9a1.9 1.9 0 0 1 1.9 1.9v7.3a1.9 1.9 0 0 1-1.9 1.9H5.4a1.9 1.9 0 0 1-1.9-1.9Z" />
    </Icon>
  );
}

export function PlayCircleIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="12" cy="12" r="8.5" />
      <path d="M10.2 8.9 15.4 12l-5.2 3.1Z" />
    </Icon>
  );
}

export function SparkleIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="m12 3.5 1.9 4.6 4.6 1.9-4.6 1.9L12 16.5l-1.9-4.6L5.5 10l4.6-1.9Z" />
      <path d="M18.5 16.5l.7 1.8 1.8.7-1.8.7-.7 1.8-.7-1.8-1.8-.7 1.8-.7Z" />
    </Icon>
  );
}

export function FlameIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M12 3.2s4.6 3.6 4.6 8.1a4.6 4.6 0 0 1-9.2 0c0-1.6.6-2.9 1.4-4 .3 1.4 1.1 2.2 2 2.2 1.3 0 1.9-1.2 1.2-6.3Z" />
      <path d="M12 20.8a4.6 4.6 0 0 0 4.6-4.6" />
    </Icon>
  );
}

export function BroomIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M19.5 4.5 12 12" />
      <path d="M13.6 9.4 8 15l-3.3 3.3 1.4 1.4L9.4 16.4 15 10.8Z" />
      <path d="m8.6 15.6 2.3 2.3" />
    </Icon>
  );
}

export function HardDriveIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M3.5 13.5 6 5.8A2 2 0 0 1 7.9 4.5h8.2a2 2 0 0 1 1.9 1.3l2.5 7.7" />
      <rect x="3.5" y="13.5" width="17" height="6" rx="2" />
      <path d="M7.2 16.5h.01M10.4 16.5h.01" />
    </Icon>
  );
}

export function KeyIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <circle cx="8" cy="8" r="3.6" />
      <path d="m10.6 10.6 8 8" />
      <path d="m15.4 15.4 2 2 1.8-1.8-2-2" />
    </Icon>
  );
}

export function ShieldIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M12 3.5 19 6v5.5c0 4-3 7.3-7 9-4-1.7-7-5-7-9V6Z" />
      <path d="m9.2 12 2 2 3.6-3.8" />
    </Icon>
  );
}

export function ArrowDownIcon(props: IconProps) {
  return (
    <Icon {...props}>
      <path d="M12 4.5v15M6.5 14l5.5 5.5L17.5 14" />
    </Icon>
  );
}

export function SpinnerIcon({ className = "size-4", ...props }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      className={`animate-spin ${className}`}
      {...props}
    >
      <circle cx="12" cy="12" r="8.5" stroke="currentColor" strokeWidth={2} opacity={0.22} />
      <path
        d="M20.5 12a8.5 8.5 0 0 0-8.5-8.5"
        stroke="currentColor"
        strokeWidth={2}
        strokeLinecap="round"
      />
    </svg>
  );
}

/**
 * 品牌标记（方案 A · 流光播放 Prism Weave）：
 * - variant="color"：蓝紫流光丝带编织播放三角（完整圆角彩标）；
 * - variant="mono"：极简黑白编织播放线条（跟随 currentColor，适合侧边栏徽章与纯色场景）；
 * - variant="auto"：浅色模式自动展示流光彩标，深色模式自动切换为极简黑白徽标。
 */
export function BrandMark({
  className = "size-8",
  variant = "auto",
  boxed = false,
  ...props
}: IconProps & { variant?: "color" | "mono" | "auto"; boxed?: boolean }) {
  const uid = useId().replace(/:/g, "");

  const colorSvg = (extraClass = "") => (
    <svg
      viewBox="0 0 48 48"
      fill="none"
      aria-hidden="true"
      className={`${className} ${extraClass}`.trim()}
      {...props}
    >
      <defs>
        <linearGradient id={`sw_bg_${uid}`} x1="4" y1="4" x2="44" y2="44" gradientUnits="userSpaceOnUse">
          <stop stopColor="#1E1B4B" />
          <stop offset="0.55" stopColor="#312E81" />
          <stop offset="1" stopColor="#0F172A" />
        </linearGradient>
        <linearGradient id={`sw_rib1_${uid}`} x1="12" y1="12" x2="38" y2="32" gradientUnits="userSpaceOnUse">
          <stop stopColor="#38BDF8" />
          <stop offset="0.5" stopColor="#818CF8" />
          <stop offset="1" stopColor="#C084FC" />
        </linearGradient>
        <linearGradient id={`sw_rib2_${uid}`} x1="14" y1="36" x2="36" y2="18" gradientUnits="userSpaceOnUse">
          <stop stopColor="#6366F1" />
          <stop offset="1" stopColor="#A855F7" />
        </linearGradient>
      </defs>
      <rect x="2" y="2" width="44" height="44" rx="12" fill={`url(#sw_bg_${uid})`} />
      <rect
        x="2.75"
        y="2.75"
        width="42.5"
        height="42.5"
        rx="11.25"
        stroke="white"
        strokeOpacity="0.14"
        strokeWidth="1.5"
      />
      <path
        d="M16.5 32.5V21.5C16.5 18.8 19.4 17.2 21.7 18.6L32.8 25.4C34.4 26.4 34.4 28.7 32.8 29.7L21.3 36.2C18.9 37.5 16.5 35.8 16.5 32.5Z"
        fill={`url(#sw_rib2_${uid})`}
        fillOpacity="0.82"
      />
      <path
        d="M14.5 15.6C14.5 13.4 16.9 12.1 18.8 13.2L34.2 22.4C36.1 23.5 36.1 26.2 34.2 27.3L25.4 32.5C29.4 26.5 23.4 22.8 14.5 23.8V15.6Z"
        fill={`url(#sw_rib1_${uid})`}
      />
      <path
        d="M10.5 25.5C15.5 24.2 19.8 27.4 25.2 26.4C29.1 25.7 32.2 23.8 35.8 23.9"
        stroke="white"
        strokeOpacity="0.72"
        strokeWidth="2"
        strokeLinecap="round"
      />
    </svg>
  );

  const monoSvg = (withBox: boolean, extraClass = "") => (
    <svg
      viewBox="0 0 48 48"
      fill="none"
      aria-hidden="true"
      className={`${className} ${extraClass}`.trim()}
      {...props}
    >
      {withBox && (
        <>
          <rect x="2" y="2" width="44" height="44" rx="12" fill="currentColor" fillOpacity="0.12" />
          <rect
            x="2.75"
            y="2.75"
            width="42.5"
            height="42.5"
            rx="11.25"
            stroke="currentColor"
            strokeOpacity="0.2"
            strokeWidth="1.5"
          />
        </>
      )}
      <path
        d="M16 14.5C16 12.9 17.75 11.95 19.1 12.8L34.4 22.3C35.65 23.08 35.65 24.92 34.4 25.7L19.1 35.2C17.75 36.05 16 35.1 16 33.5V14.5Z"
        stroke="currentColor"
        strokeWidth="2.8"
        strokeLinejoin="round"
      />
      <path
        d="M10.5 20.5C15.2 20.5 18 26.5 23.8 26.5C28.5 26.5 31.3 22.8 36.5 22.8"
        stroke="currentColor"
        strokeWidth="2.8"
        strokeLinecap="round"
      />
      <path
        d="M10.5 27.5C15.6 27.5 19 22.2 25.2 22.2"
        stroke="currentColor"
        strokeWidth="2.5"
        strokeLinecap="round"
        opacity="0.52"
      />
    </svg>
  );

  if (variant === "color") return colorSvg();
  if (variant === "mono") return monoSvg(boxed);

  return (
    <>
      {colorSvg("sw-brand-light-only")}
      {monoSvg(true, "sw-brand-dark-only")}
    </>
  );
}
