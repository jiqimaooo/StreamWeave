import React from "react";
import { AlertCircleIcon, RefreshIcon } from "./icons";
import { Button } from "./ui";

type Props = {
  children: React.ReactNode;
};

type State = {
  error: Error | null;
};

function isChunkLoadError(error: Error | null): boolean {
  if (!error) return false;
  const msg = `${error.name} ${error.message}`.toLowerCase();
  return (
    msg.includes("dynamically imported module") ||
    msg.includes("loading chunk") ||
    msg.includes("failed to fetch")
  );
}

export class ErrorBoundary extends React.Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo) {
    console.error("[StreamWeave UI Error]", error, info.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    const chunkError = isChunkLoadError(error);
    return (
      <div className="grid min-h-[60vh] place-items-center px-4 py-12">
        <div className="sw-card w-full max-w-md p-6 text-center">
          <span className="mx-auto grid size-12 place-items-center rounded-panel bg-critical-soft text-critical-ink">
            <AlertCircleIcon className="size-6" />
          </span>
          <h2 className="mt-4 text-base font-semibold text-ink">
            {chunkError ? "检测到页面版本已更新" : "页面渲染出现异常"}
          </h2>
          <p className="mt-2 text-xs leading-5 text-ink-soft">
            {chunkError
              ? "后台前端资源可能刚完成部署更新，重新加载即可恢复正常。"
              : error.message || "发生了未预期的界面错误，你可以尝试重新加载。"}
          </p>
          <div className="mt-5 flex justify-center gap-2">
            <Button variant="secondary" size="sm" onClick={() => this.setState({ error: null })}>
              尝试恢复
            </Button>
            <Button size="sm" onClick={() => window.location.reload()}>
              <RefreshIcon className="size-3.5" />
              刷新页面
            </Button>
          </div>
        </div>
      </div>
    );
  }
}
