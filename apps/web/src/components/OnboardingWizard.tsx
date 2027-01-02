import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { navigate } from "../lib/router";
import { Alert, Badge, Button, Progress } from "./ui";
import { QuarkQrLoginModal } from "./QuarkQrLoginModal";
import { SeedBootstrapPanel } from "./SeedBootstrapPanel";
import { useToast } from "./Toast";

type OnboardingStep = {
  key: "quark" | "tmdb" | "emby" | "search_sources";
  title: string;
  desc: string;
  ready: boolean;
  action_path: string;
};

type OnboardingResponse = {
  steps: OnboardingStep[];
  completed: number;
  total: number;
  all_ready: boolean;
  quark_adapter_mode: string;
  seed_bootstrap?: {
    decision: string;
    cold_start_hold: boolean;
    show_onboarding_panel: boolean;
    metadata_imported: boolean;
    artwork_imported: boolean;
    needs_artwork: boolean;
    busy: boolean;
  };
};

const DISMISS_KEY = "streamweave_onboarding_dismissed_v1";
const FORCE_OPEN_KEY = "streamweave_onboarding_force_open_v1";
const REOPEN_EVENT = "streamweave:reopen-onboarding";

export function reopenOnboardingWizard() {
  try {
    window.localStorage.removeItem(DISMISS_KEY);
    window.sessionStorage.setItem(FORCE_OPEN_KEY, "1");
  } catch {
    /* ignore */
  }
  window.dispatchEvent(new Event(REOPEN_EVENT));
}

export function isOnboardingDismissed(): boolean {
  try {
    return window.localStorage.getItem(DISMISS_KEY) === "1";
  } catch {
    return false;
  }
}

function isOnboardingForceOpen(): boolean {
  try {
    return window.sessionStorage.getItem(FORCE_OPEN_KEY) === "1";
  } catch {
    return false;
  }
}

export function OnboardingWizard({ forceHighlightQuark = false }: { forceHighlightQuark?: boolean }) {
  const client = useQueryClient();
  const toast = useToast();
  const [dismissed, setDismissed] = useState<boolean>(isOnboardingDismissed);
  const [forcedOpen, setForcedOpen] = useState<boolean>(isOnboardingForceOpen);
  const [qrOpen, setQrOpen] = useState(false);

  useEffect(() => {
    const reopen = () => {
      setDismissed(false);
      setForcedOpen(true);
    };
    window.addEventListener(REOPEN_EVENT, reopen);
    return () => window.removeEventListener(REOPEN_EVENT, reopen);
  }, []);

  const query = useQuery({
    queryKey: ["dashboard-onboarding"],
    queryFn: () => api<OnboardingResponse>("/api/v1/dashboard/onboarding"),
    staleTime: 30000,
  });

  const runSync = useMutation({
    mutationFn: () => api("/api/v1/tasks/tmdb_sync/run", { method: "POST" }),
    onSuccess: () => {
      toast.success("已触发热门影视/综艺同步", "可在下方计划任务卡片查看实时进度。");
      client.invalidateQueries({ queryKey: ["tasks"] });
      client.invalidateQueries({ queryKey: ["global-summary"] });
    },
    onError: (error) => {
      toast.error("触发同步任务失败", (error as Error).message || "请稍后重试。");
    },
  });

  const data = query.data;
  if (!data) return null;
  const showSeedPanel = Boolean(
    data.seed_bootstrap?.show_onboarding_panel && !forceHighlightQuark,
  );
  if (data.all_ready && !showSeedPanel && !forceHighlightQuark && !forcedOpen) return null;
  if (dismissed && !forceHighlightQuark && !forcedOpen && !data.seed_bootstrap?.busy) return null;

  const handleDismiss = () => {
    setDismissed(true);
    setForcedOpen(false);
    try {
      window.localStorage.setItem(DISMISS_KEY, "1");
      window.sessionStorage.removeItem(FORCE_OPEN_KEY);
    } catch {
      /* ignore storage errors */
    }
  };

  return (
    <section
      aria-label="首次开箱配置向导"
      className="sw-card mb-6 overflow-hidden border border-accent-line bg-surface"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line bg-accent-soft/40 px-4 py-3.5 sm:px-5">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-ink">
              {forceHighlightQuark ? "夸克凭据需要重新授权" : "快速开箱引导"}
            </h2>
            <Badge tone={forceHighlightQuark ? "danger" : "info"}>
              已完成 {data.completed} / {data.total}
            </Badge>
            {data.quark_adapter_mode === "mock" && (
              <Badge tone="warning">沙盒 mock 模式</Badge>
            )}
          </div>
          <p className="mt-0.5 text-xs text-ink-faint">
            {forceHighlightQuark
              ? "检测到夸克账号 Cookie 已失效，请扫码重新登录以恢复转存与播放。"
              : "按顺序完成以下 4 步核心配置，即可自动抓取热门影视/综艺并同步至 Emby。"}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {forceHighlightQuark && (
            <Button size="sm" onClick={() => setQrOpen(true)}>
              立即扫码恢复
            </Button>
          )}
          {data.completed >= 3 && !forceHighlightQuark && (
            <Button
              size="sm"
              disabled={runSync.isPending}
              loading={runSync.isPending}
              onClick={() => runSync.mutate()}
            >
              立即同步榜单
            </Button>
          )}
          {!forceHighlightQuark && (
            <Button variant="secondary" size="sm" onClick={handleDismiss}>
              {data.all_ready ? "关闭引导" : "暂不显示"}
            </Button>
          )}
        </div>
      </div>

      <div className="px-4 py-3 sm:px-5">
        {showSeedPanel && (
          <div id="seed-bootstrap-section" className="scroll-mt-24">
            <SeedBootstrapPanel variant="wizard" />
          </div>
        )}
        <Progress
          label="开箱配置进度"
          completed={data.completed}
          total={data.total}
          tone={data.completed >= data.total ? "positive" : "accent"}
        />
        {data.quark_adapter_mode === "mock" && (
          <div className="mt-3">
            <Alert tone="info">
              当前运行在零凭据体验模式（<code className="font-mono">QUARK_ADAPTER_MODE=mock</code>），正式连接个人夸克网盘请在服务端切换为 <code className="font-mono">direct</code>。
            </Alert>
          </div>
        )}
        <ol className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
          {data.steps.map((step, index) => {
            const needAttention = !step.ready || (step.key === "quark" && forceHighlightQuark);
            return (
              <li
                key={step.key}
                className={`flex flex-col justify-between rounded-card border p-3.5 transition-colors ${
                  needAttention ? "border-accent-line/70 bg-surface" : "border-line bg-fill/40"
                }`}
              >
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-2xs font-medium text-ink-faint">步骤 {index + 1}</span>
                    <Badge tone={needAttention ? "warning" : "success"} dot>
                      {step.key === "quark" && forceHighlightQuark
                        ? "凭据过期"
                        : step.ready
                          ? "已就绪"
                          : "待配置"}
                    </Badge>
                  </div>
                  <h3 className="mt-1.5 text-sm font-semibold text-ink">{step.title}</h3>
                  <p className="mt-1 text-xs leading-5 text-ink-faint">{step.desc}</p>
                </div>
                <div className="mt-3 flex flex-wrap gap-2">
                  {step.key === "quark" && needAttention && (
                    <Button size="sm" onClick={() => setQrOpen(true)}>
                      扫码登录
                    </Button>
                  )}
                  <Button
                    variant={!needAttention || step.key === "quark" ? "secondary" : "primary"}
                    size="sm"
                    onClick={() => navigate(step.action_path)}
                  >
                    {!needAttention ? "查看配置" : "前往配置"}
                  </Button>
                </div>
              </li>
            );
          })}
        </ol>
      </div>

      {qrOpen && (
        <QuarkQrLoginModal
          adapterMode={data.quark_adapter_mode}
          onClose={() => setQrOpen(false)}
          onSuccess={(msg) => toast.success("夸克账号已连接", msg)}
        />
      )}
    </section>
  );
}
