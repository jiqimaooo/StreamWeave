import { lazy, Suspense, useEffect } from "react";
import { getToken } from "./lib/api";
import { navigate, useLocationSearch, usePathname } from "./lib/router";
import { ErrorBoundary } from "./components/ErrorBoundary";
import Layout from "./components/Layout";
import { ToastProvider } from "./components/Toast";
import { LoadingState } from "./components/ui";

/* 页面按路由懒加载：首屏只拉外壳与当前页，其余页面在访问时再取。 */
const LoginPage = lazy(() => import("./pages/LoginPage"));
const DashboardPage = lazy(() => import("./pages/DashboardPage"));
const SettingsPage = lazy(() => import("./pages/SettingsPage"));
const LogsPage = lazy(() => import("./pages/LogsPage"));
const SearchSourcesPage = lazy(() => import("./pages/SearchSourcesPage"));
const DirectedSearchPage = lazy(() => import("./pages/DirectedSearchPage"));
const MediaPage = lazy(() => import("./pages/MediaPage"));
const WatchlistPage = lazy(() => import("./pages/WatchlistPage"));
const IncidentsPage = lazy(() => import("./pages/IncidentsPage"));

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
    case "/settings":
      page = <SettingsPage />;
      break;
    case "/search-sources":
      page = <SearchSourcesPage />;
      break;
    case "/directed-search":
      page = <DirectedSearchPage />;
      break;
    case "/logs":
      page = <LogsPage />;
      break;
    case "/media":
      page = <MediaPage />;
      break;
    case "/watchlist":
      page = <WatchlistPage />;
      break;
    case "/incidents":
      page = <IncidentsPage />;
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
