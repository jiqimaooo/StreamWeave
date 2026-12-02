import { FormEvent, useState } from "react";
import { api, setToken } from "../lib/api";
import { isSafeInternalPath } from "../lib/format";
import { navigate } from "../lib/router";
import { resolveTheme, useTheme } from "../lib/theme";
import { Alert, Button, Field, fieldClassLg, IconButton } from "../components/ui";
import {
  BrandMark,
  CheckIcon,
  EyeIcon,
  FilmIcon,
  MoonIcon,
  RadarIcon,
  ShieldIcon,
  SunIcon,
} from "../components/icons";

const REMEMBERED_USERNAME_KEY = "streamweave_remembered_username";
const LEGACY_REMEMBERED_LOGIN_KEY = "streamweave_remembered_login";

function readRememberedUsername(): string {
  try {
    // 清理旧版明文保存在 localStorage 中的密码记录，仅保留用户名。
    const legacy = localStorage.getItem(LEGACY_REMEMBERED_LOGIN_KEY);
    if (legacy) {
      localStorage.removeItem(LEGACY_REMEMBERED_LOGIN_KEY);
      try {
        const parsed = JSON.parse(legacy) as { username?: unknown };
        if (typeof parsed.username === "string" && parsed.username) {
          localStorage.setItem(REMEMBERED_USERNAME_KEY, parsed.username);
          return parsed.username;
        }
      } catch {
        /* ignore malformed legacy entry */
      }
    }
    return localStorage.getItem(REMEMBERED_USERNAME_KEY) || "";
  } catch {
    return "";
  }
}

function saveRememberedUsername(username: string | null) {
  try {
    localStorage.removeItem(LEGACY_REMEMBERED_LOGIN_KEY);
    if (username) localStorage.setItem(REMEMBERED_USERNAME_KEY, username);
    else localStorage.removeItem(REMEMBERED_USERNAME_KEY);
  } catch {
    /* 浏览器禁用本地存储时仍允许正常登录 */
  }
}

const highlights = [
  {
    icon: RadarIcon,
    title: "自动寻片与追更",
    desc: "热门榜单与想看清单自动找源，持续补齐缺集",
  },
  {
    icon: FilmIcon,
    title: "直连影院与自愈",
    desc: "海报墙与 Emby 无缝同步，遇到失效片源后台自动换源",
  },
  {
    icon: ShieldIcon,
    title: "私有加密部署",
    desc: "数据与网盘凭据均加密留存本地服务器，只属于你",
  },
];

export default function LoginPage() {
  const { mode, setMode } = useTheme();
  const isDark = resolveTheme(mode) === "dark";
  const [rememberedUsername] = useState(readRememberedUsername);
  const [username, setUsername] = useState(rememberedUsername);
  const [password, setPassword] = useState("");
  const [rememberUsername, setRememberUsername] = useState(Boolean(rememberedUsername));
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [revealed, setRevealed] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError("");
    try {
      const res = await api<{ access_token: string }>("/api/v1/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      setToken(res.access_token);
      saveRememberedUsername(rememberUsername ? username : null);
      const redirect = new URLSearchParams(window.location.search).get("redirect");
      navigate(isSafeInternalPath(redirect) && redirect !== "/login" ? redirect : "/", true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="grid min-h-screen bg-canvas lg:grid-cols-[minmax(0,1fr)_minmax(0,0.85fr)]">
      {/* 品牌面：小屏折叠为顶部条 */}
      <section className="relative hidden overflow-hidden bg-brand px-12 py-14 text-brand-ink lg:flex lg:flex-col lg:justify-between">
        <div className="sw-grid-pattern absolute inset-0 opacity-60" aria-hidden="true" />
        <div
          className="absolute -left-24 top-1/3 size-[26rem] rounded-full bg-accent/25 blur-[110px]"
          aria-hidden="true"
        />
        <div
          className="absolute -bottom-32 right-0 size-[22rem] rounded-full bg-accent/15 blur-[120px]"
          aria-hidden="true"
        />

        <div className="relative flex items-center gap-3">
          <BrandMark variant="auto" className="size-10 shrink-0" />
          <div>
            <div className="text-sm font-semibold tracking-[-0.01em]">StreamWeave</div>
            <div className="text-3xs uppercase tracking-eyebrow opacity-55">私人云端影库</div>
          </div>
        </div>

        <div className="relative max-w-md">
          <h2 className="text-[1.75rem] font-semibold leading-[1.3] tracking-[-0.02em]">
            汇云端好片，
            <br />
            织私人影院。
          </h2>
          <ul className="mt-9 space-y-5">
            {highlights.map((item) => {
              const Icon = item.icon;
              return (
                <li key={item.title} className="flex gap-3.5">
                  <span className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-field bg-brand-ink/10 ring-1 ring-inset ring-brand-ink/15">
                    <Icon className="size-4" />
                  </span>
                  <div>
                    <div className="text-sm font-medium">{item.title}</div>
                    <div className="mt-0.5 text-xs leading-5 opacity-60">{item.desc}</div>
                  </div>
                </li>
              );
            })}
          </ul>
        </div>

        <p className="relative text-2xs tracking-[0.04em] opacity-40">
          StreamWeave · Self-Hosted
        </p>
      </section>

      {/* 表单面 */}
      <section className="relative flex items-center justify-center px-5 py-12 sm:px-10">
        <div className="absolute right-5 top-5 sm:right-8 sm:top-8">
          <IconButton
            label={isDark ? "切换浅色模式" : "切换深色模式"}
            onClick={() => setMode(isDark ? "light" : "dark")}
            size="sm"
          >
            {isDark ? <SunIcon className="size-4" /> : <MoonIcon className="size-4" />}
          </IconButton>
        </div>

        <div className="w-full max-w-sm">
          <div className="mb-8 flex flex-col items-center text-center lg:hidden">
            <BrandMark variant="auto" className="size-12 text-ink" />
            <div className="mt-3 text-base font-semibold tracking-[-0.01em] text-ink">StreamWeave</div>
            <div className="mt-0.5 text-2xs uppercase tracking-eyebrow text-ink-faint">
              私人云端影库
            </div>
          </div>

          <div className="hidden lg:block">
            <h1 className="text-display font-semibold text-ink">欢迎回来</h1>
            <p className="mt-1.5 text-sm text-ink-soft">登录以管理你的私人云端影库</p>
          </div>

          <form onSubmit={onSubmit} className="mt-7 [&>*+*]:mt-4">
            <Field label="用户名" htmlFor="login-username">
              <input
                id="login-username"
                className={fieldClassLg}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                autoComplete="username"
                autoFocus
                required
              />
            </Field>

            <Field label="密码" htmlFor="login-password">
              <div className="relative">
                <input
                  id="login-password"
                  type={revealed ? "text" : "password"}
                  className={`${fieldClassLg} pr-11`}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="current-password"
                  required
                />
                <span className="absolute inset-y-0 right-1 grid place-items-center">
                  <IconButton
                    label={revealed ? "隐藏密码" : "显示密码"}
                    onClick={() => setRevealed((value) => !value)}
                    size="sm"
                  >
                    <EyeIcon off={!revealed} className="size-4" />
                  </IconButton>
                </span>
              </div>
            </Field>

            <label className="sw-focus inline-flex cursor-pointer items-center gap-2 rounded-field text-xs text-ink-soft">
              <input
                type="checkbox"
                className="sr-only"
                checked={rememberUsername}
                onChange={(event) => {
                  const checked = event.target.checked;
                  setRememberUsername(checked);
                  if (!checked) saveRememberedUsername(null);
                }}
              />
              <span
                className={`grid size-4 place-items-center rounded-[0.3rem] border transition-colors ${
                  rememberUsername
                    ? "border-solid bg-solid text-solid-ink"
                    : "border-line-strong bg-surface"
                }`}
                aria-hidden="true"
              >
                {rememberUsername && <CheckIcon className="size-3" />}
              </span>
              <span>记住用户名</span>
            </label>

            {error && <Alert tone="danger">{error}</Alert>}

            <Button type="submit" disabled={loading} loading={loading} className="w-full">
              {loading ? "登录中…" : "登录"}
            </Button>
          </form>
        </div>
      </section>
    </div>
  );
}
