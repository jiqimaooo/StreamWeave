/** 通用轻量 hooks（纯展示辅助，不含业务状态）。 */
import { useEffect, useState } from "react";

/** 输入防抖：延迟同步值，避免每个键入都触发请求。 */
export function useDebouncedValue<T>(value: T, delayMs = 300): T {
  const [debounced, setDebounced] = useState(value);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delayMs);
    return () => window.clearTimeout(timer);
  }, [value, delayMs]);

  return debounced;
}
