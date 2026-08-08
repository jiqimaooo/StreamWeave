import { useEffect } from "react";
import { getToken } from "./lib/api";
import { navigate, usePathname } from "./lib/router";
import Layout from "./components/Layout";
import LoginPage from "./pages/LoginPage";
import DashboardPage from "./pages/DashboardPage";
import SettingsPage from "./pages/SettingsPage";
import LogsPage from "./pages/LogsPage";
import SearchSourcesPage from "./pages/SearchSourcesPage";
import DirectedSearchPage from "./pages/DirectedSearchPage";

function Redirect({ to }: { to: string }) {
  useEffect(() => navigate(to, true), [to]);
  return null;
}

export default function App() {
  const pathname = usePathname().replace(/\/+$/, "") || "/";

  if (pathname === "/login") return <LoginPage />;
  if (!getToken()) return <Redirect to="/login" />;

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
    case "/transfers":
      return <Redirect to="/" />;
    default:
      return <Redirect to="/" />;
  }

  return <Layout>{page}</Layout>;
}
