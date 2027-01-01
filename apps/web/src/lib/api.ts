import { navigate } from "./router";

const TOKEN_KEY = "sw_token";
const LEGACY_TOKEN_KEY = "qm_token";
const DEFAULT_TIMEOUT_MS = 30_000;

export function getToken(): string | null {
  try {
    const current = localStorage.getItem(TOKEN_KEY);
    if (current) return current;
    const legacy = localStorage.getItem(LEGACY_TOKEN_KEY);
    if (legacy) {
      localStorage.setItem(TOKEN_KEY, legacy);
      localStorage.removeItem(LEGACY_TOKEN_KEY);
      return legacy;
    }
    return null;
  } catch {
    return null;
  }
}

export function setToken(token: string | null) {
  try {
    localStorage.removeItem(LEGACY_TOKEN_KEY);
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* ignore storage failures */
  }
}

export type ApiRequestInit = RequestInit & {
  timeoutMs?: number;
};

export async function api<T = unknown>(
  path: string,
  options: ApiRequestInit = {},
): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, signal: externalSignal, ...fetchOptions } = options;
  const headers = new Headers(fetchOptions.headers || {});
  if (
    !headers.has("Content-Type") &&
    fetchOptions.body &&
    !(fetchOptions.body instanceof FormData)
  ) {
    headers.set("Content-Type", "application/json");
  }
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);

  const controller = new AbortController();
  let timedOut = false;
  const timer =
    timeoutMs > 0
      ? window.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) {
      if (timer !== null) window.clearTimeout(timer);
      controller.abort();
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  let res: Response;
  try {
    res = await fetch(path, { ...fetchOptions, headers, signal: controller.signal });
  } catch (err) {
    if (timedOut) {
      throw new Error("请求超时，请检查后端服务状态或稍后重试");
    }
    throw err;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
    if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
  }

  if (res.status === 401) {
    setToken(null);
    if (!path.includes("/auth/login") && !window.location.pathname.startsWith("/login")) {
      const current = `${window.location.pathname}${window.location.search}`;
      const target =
        current && current !== "/login" && current !== "/"
          ? `/login?redirect=${encodeURIComponent(current)}`
          : "/login";
      navigate(target, true);
    }
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = j.detail || JSON.stringify(j);
    } catch {
      /* ignore */
    }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  const refreshedToken = res.headers.get("X-Refreshed-Token");
  if (
    refreshedToken &&
    !path.includes("/auth/logout") &&
    !path.includes("/auth/change-password")
  ) {
    setToken(refreshedToken);
  }
  if (res.status === 204) return undefined as T;
  return res.json();
}

export async function logoutSession(): Promise<void> {
  const token = getToken();
  if (token) {
    try {
      await fetch("/api/v1/auth/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
    } catch {
      /* 后端不可达时仍清理本地凭证 */
    }
  }
  setToken(null);
}
