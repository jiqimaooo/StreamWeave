/**
 * 主题偏好（纯展示）：只影响配色令牌，不参与任何业务状态。
 */
import { useCallback, useEffect, useState } from "react";

export type ThemeMode = "system" | "light" | "dark";

const STORAGE_KEY = "sw_theme";
const CHANGE_EVENT = "streamweave:theme";
const DARK_QUERY = "(prefers-color-scheme: dark)";

export function getThemeMode(): ThemeMode {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === "light" || stored === "dark" || stored === "system") return stored;
  } catch {
    /* localStorage 不可用时回落到跟随系统 */
  }
  return "system";
}

export function resolveTheme(mode: ThemeMode): "light" | "dark" {
  if (mode === "system") {
    return window.matchMedia(DARK_QUERY).matches ? "dark" : "light";
  }
  return mode;
}

export function applyTheme(mode: ThemeMode) {
  const resolved = resolveTheme(mode);
  document.documentElement.setAttribute("data-theme", resolved);
  const meta = document.getElementById("sw-theme-color");
  if (meta) {
    meta.setAttribute("content", resolved === "dark" ? "#0b0c0f" : "#f6f7fa");
  }
}

export function setThemeMode(mode: ThemeMode) {
  try {
    if (mode === "system") localStorage.removeItem(STORAGE_KEY);
    else localStorage.setItem(STORAGE_KEY, mode);
  } catch {
    /* 忽略存储失败，仅本次会话生效 */
  }
  applyTheme(mode);
  window.dispatchEvent(new Event(CHANGE_EVENT));
}

/** 读取并切换主题；同时响应系统配色变化与其它组件的切换。 */
export function useTheme() {
  const [mode, setMode] = useState<ThemeMode>(getThemeMode);

  useEffect(() => {
    /* 同步来源：本页切换（CHANGE_EVENT）或其它标签页切换（storage）；
       后者不会经过 setThemeMode，需要在这里补一次 applyTheme。 */
    const sync = () => {
      const current = getThemeMode();
      applyTheme(current);
      setMode(current);
    };
    const media = window.matchMedia(DARK_QUERY);
    const onSystemChange = () => {
      if (getThemeMode() === "system") applyTheme("system");
    };
    window.addEventListener(CHANGE_EVENT, sync);
    window.addEventListener("storage", sync);
    media.addEventListener("change", onSystemChange);
    return () => {
      window.removeEventListener(CHANGE_EVENT, sync);
      window.removeEventListener("storage", sync);
      media.removeEventListener("change", onSystemChange);
    };
  }, []);

  const update = useCallback((next: ThemeMode) => setThemeMode(next), []);

  return { mode, setMode: update };
}
