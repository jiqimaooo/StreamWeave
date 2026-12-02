import { useQuery } from "@tanstack/react-query";
import { ClockIcon, CrosshairIcon, FilmIcon } from "../components/icons";
import type { GlobalSummary } from "../components/Layout";
import { PageHeader, Tabs } from "../components/ui";
import { api } from "../lib/api";
import { navigate, usePathname } from "../lib/router";
import DirectedSearchPage from "./DirectedSearchPage";
import MediaPage from "./MediaPage";
import WatchlistPage from "./WatchlistPage";

type MediaTab = "library" | "search" | "watchlist";

export default function MediaHubPage() {
  const pathname = usePathname().replace(/\/+$/, "") || "/media";
  const tab: MediaTab =
    pathname === "/directed-search"
      ? "search"
      : pathname === "/watchlist"
        ? "watchlist"
        : "library";

  const summary = useQuery<GlobalSummary>({
    queryKey: ["global-summary"],
    queryFn: () => api<GlobalSummary>("/api/v1/dashboard/summary"),
    staleTime: 10_000,
  });

  const handleTab = (next: MediaTab) => {
    if (next === "library") navigate("/media");
    else if (next === "search") navigate("/directed-search");
    else navigate("/watchlist");
  };

  return (
    <div>
      <PageHeader
        title="影视中心"
        desc="以海报墙浏览片库、精准查找与升级 4K 片源，以及管理待补齐影片的追更清单。"
      />
      <Tabs
        value={tab}
        label="影视中心视图"
        onChange={handleTab}
        options={[
          { value: "library", label: "我的片库", icon: <FilmIcon className="size-4" /> },
          { value: "search", label: "搜片与换源", icon: <CrosshairIcon className="size-4" /> },
          {
            value: "watchlist",
            label: "追更清单",
            icon: <ClockIcon className="size-4" />,
            badge: summary.data?.watchlist_waiting_count || 0,
          },
        ]}
      />

      {tab === "library" && <MediaPage embedded />}
      {tab === "search" && <DirectedSearchPage embedded />}
      {tab === "watchlist" && <WatchlistPage embedded />}
    </div>
  );
}
