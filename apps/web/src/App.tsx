import { lazy, Suspense, useEffect } from "react";
import { getToken } from "./lib/api";
import { navigate, useLocationSearch, usePathname } from "./lib/router";
import { ErrorBoundary } from "./components/ErrorBoundary";
import Layout from "./components/Layout";
import { ToastProvider } from "./components/Toast";
import { LoadingState } from "./components/ui";

/* 页面按路由懒加载：整合型工作台兼容全部既有路由与外部书签。 */
const LoginPage = lazy(() => import("./pages/LoginPage"));
const DashboardPage = lazy(() => import("./pages/DashboardPage"));
const MediaHubPage = lazy(() => import("./pages/MediaHubPage"));
const AutomationHubPage = lazy(() => import("./pages/AutomationHubPage"));
const MessagesHubPage = lazy(() => import("./pages/MessagesHubPage"));
const SettingsPage = lazy(() => import("./pages/SettingsPage"));

function Redirect({ to }: { to: string }) {
  useEffect(() => navigate(to, true), [to]);
  return null;
}

function PageFallback({ fullscreen = false }: { fullscreen?: boolean }) {
  if (fullscreen) {
    return (
      <div className="grid min-h-screen place-items-center bg-canvas">
        <LoadingState label="正在载入页面…" />
      </div>
    );
  }
  return <LoadingState label="正在载入页面…" />;
}

function AppRoutes() {
  const pathname = usePathname().replace(/\/+$/, "") || "/";
  const search = useLocationSearch();

  if (pathname === "/login") {
    return (
      <Suspense fallback={<PageFallback fullscreen />}>
        <LoginPage />
      </Suspense>
    );
  }
  if (!getToken()) {
    const current = `${pathname}${search}`;
    const target =
      current && current !== "/"
        ? `/login?redirect=${encodeURIComponent(current)}`
        : "/login";
    return <Redirect to={target} />;
  }

  let page: React.ReactNode;
  switch (pathname) {
    case "/":
      page = <DashboardPage />;
      break;
    case "/media":
    case "/directed-search":
    case "/watchlist":
    case "/douban-wish":
    case "/douban-collections":
      page = <MediaHubPage />;
      break;
    case "/automation":
    case "/search-sources":
      page = <AutomationHubPage />;
      break;
    case "/incidents":
    case "/logs":
    case "/audit":
      page = <MessagesHubPage />;
      break;
    case "/settings":
      page = <SettingsPage />;
      break;
    case "/transfers":
      return <Redirect to="/" />;
    default:
      return <Redirect to="/" />;
  }

  return (
    <Layout>
      <ErrorBoundary>
        <Suspense fallback={<PageFallback />}>{page}</Suspense>
      </ErrorBoundary>
    </Layout>
  );
}

export default function App() {
  return (
    <ErrorBoundary>
      <ToastProvider>
        <AppRoutes />
      </ToastProvider>
    </ErrorBoundary>
  );
}
