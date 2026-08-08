import { setToken } from "../lib/api";
import { Link, usePathname } from "../lib/router";

const nav = [
  { to: "/", label: "仪表盘", icon: DashboardIcon },
  { to: "/search-sources", label: "搜索来源", icon: SearchIcon },
  { to: "/directed-search", label: "定向搜索", icon: TargetIcon },
  { to: "/settings", label: "系统设置", icon: SettingsIcon },
  { to: "/logs", label: "系统日志", icon: LogsIcon },
];

export default function Layout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname().replace(/\/+$/, "") || "/";

  return (
    <div className="min-h-screen bg-page md:flex">
      <aside className="border-b border-border bg-white md:sticky md:top-0 md:flex md:h-screen md:w-60 md:shrink-0 md:flex-col md:border-b-0 md:border-r">
        <div className="flex h-16 items-center gap-3 border-b border-border px-5">
          <div className="grid h-9 w-9 place-items-center rounded-xl bg-slate-900 text-sm font-bold text-white shadow-sm">Q</div>
          <div>
            <div className="font-semibold tracking-tight text-slate-950">StreamWeave</div>
            <div className="text-2xs text-slate-400">媒体资源控制台</div>
          </div>
        </div>
        <nav className="flex gap-1 overflow-x-auto p-2 md:block md:flex-1 md:space-y-1 md:overflow-visible md:p-3" aria-label="主菜单">
          {nav.map((item) => {
            const Icon = item.icon;
            return (
              <Link
                key={item.to}
                to={item.to}
                className={`flex min-h-10 shrink-0 items-center gap-2.5 rounded-lg px-3 py-2 text-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40 ${
                  pathname === item.to
                    ? "bg-blue-50 font-medium text-blue-700"
                    : "text-slate-600 hover:bg-slate-50 hover:text-slate-950"
                }`}
              >
                <Icon />
                {item.label}
              </Link>
            );
          })}
        </nav>
        <div className="hidden border-t border-border p-3 md:block">
          <button
            className="min-h-10 w-full rounded-lg px-3 text-left text-sm text-slate-500 transition hover:bg-slate-50 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40"
            onClick={() => { setToken(null); window.location.href = "/login"; }}
          >
            退出登录
          </button>
        </div>
      </aside>
      <main className="min-w-0 flex-1">
        <div className="mx-auto max-w-[1440px] px-4 py-5 sm:px-6 sm:py-7 lg:px-8">{children}</div>
      </main>
    </div>
  );
}

function Svg({ children }: { children: React.ReactNode }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-4 w-4" aria-hidden="true">{children}</svg>;
}
function DashboardIcon() { return <Svg><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></Svg>; }
function SearchIcon() { return <Svg><circle cx="11" cy="11" r="6"/><path d="m16 16 4 4"/><path d="M8.5 11h5M11 8.5v5"/></Svg>; }
function TargetIcon() { return <Svg><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/><path d="M12 2v3M22 12h-3M12 22v-3M2 12h3"/></Svg>; }
function SettingsIcon() { return <Svg><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.88l.06.06-2.83 2.83-.06-.06A1.7 1.7 0 0 0 15 19.4a1.7 1.7 0 0 0-1 .6 1.7 1.7 0 0 0-.4 1v.1h-4v-.1a1.7 1.7 0 0 0-1.1-1.6 1.7 1.7 0 0 0-1.88.34l-.06.06-2.83-2.83.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-.6-1 1.7 1.7 0 0 0-1-.4h-.1v-4H3A1.7 1.7 0 0 0 4.6 8.5a1.7 1.7 0 0 0-.34-1.88l-.06-.06 2.83-2.83.06.06A1.7 1.7 0 0 0 9 4.6a1.7 1.7 0 0 0 1-.6 1.7 1.7 0 0 0 .4-1v-.1h4V3A1.7 1.7 0 0 0 15.5 4.6a1.7 1.7 0 0 0 1.88-.34l.06-.06 2.83 2.83-.06.06A1.7 1.7 0 0 0 19.4 9c.13.37.34.71.6 1 .28.27.62.41 1 .4h.1v4H21a1.7 1.7 0 0 0-1.6.6Z"/></Svg>; }
function LogsIcon() { return <Svg><path d="M5 4h14v16H5z"/><path d="M8 8h8M8 12h8M8 16h5"/></Svg>; }
