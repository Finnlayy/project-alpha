import { Activity, BarChart3, Bot, Code2, Database, Dna, FileSpreadsheet, Layers,
  LayoutDashboard, Radio, ShieldAlert, ShieldCheck, Trophy } from "lucide-react";
import type { AlphaPage } from "../types";

const ICONS: Record<string, any> = {
  Trophy, LayoutDashboard, Radio, Activity, ShieldCheck, ShieldAlert,
  Code2, Bot, BarChart3, Dna, Layers, FileSpreadsheet, Database,
};

export interface NavTab {
  /** DOM id — stable so the UI walk tests can address each view directly. */
  id: string;
  page: AlphaPage;
  label: string;
  badge?: string;
  icon: keyof typeof ICONS;
  /** Tailwind classes for the active state, one accent per section. */
  activeClass: string;
  iconClass: string;
  badgeClass: string;
}

export const NAV_TABS: NavTab[] = [
  {
    id: "arena",
    page: "arena",
    label: "Battle Arena",
    badge: "LIVE",
    icon: "Trophy",
    activeClass: "bg-rose-950/80 text-rose-200 shadow-sm border border-rose-700/70 font-bold",
    iconClass: "text-rose-400",
    badgeClass: "bg-rose-900/60 text-rose-300",
  },
  {
    id: "overview",
    page: "overview",
    label: "Overview",
    
    icon: "LayoutDashboard",
    activeClass: "bg-zinc-800 text-white shadow-sm border border-zinc-700/60",
    iconClass: "text-emerald-400",
    badgeClass: "bg-zinc-800 text-zinc-300",
  },
  {
    id: "health",
    page: "health",
    label: "System Health",
    badge: "SSE M00-17",
    icon: "Radio",
    activeClass: "bg-emerald-950/70 text-emerald-300 shadow-sm border border-emerald-700/80 font-bold",
    iconClass: "text-emerald-400",
    badgeClass: "bg-emerald-950/80 text-emerald-300",
  },
  {
    id: "regime",
    page: "regime",
    label: "Regimes & DFA",
    badge: "M03/10/14",
    icon: "Activity",
    activeClass: "bg-sky-950/70 text-sky-300 shadow-sm border border-sky-700/80 font-bold",
    iconClass: "text-sky-400",
    badgeClass: "bg-sky-950/80 text-sky-300",
  },
  {
    id: "execution",
    page: "execution",
    label: "M8 Execution & Risk",
    badge: "Kelly",
    icon: "ShieldCheck",
    activeClass: "bg-amber-950/70 text-amber-300 shadow-sm border border-amber-700/80 font-bold",
    iconClass: "text-amber-400",
    badgeClass: "bg-amber-950/80 text-amber-300",
  },
  {
    id: "show", page: "show", label: "Live Trading Show", badge: "PAPER", icon: "Activity",
    activeClass: "bg-cyan-950 text-cyan-200 border border-cyan-700", iconClass: "text-cyan-400", badgeClass: "text-cyan-200",
  },
  {
    id: "academy",
    page: "academy",
    label: "Academy & Drills",
    badge: "85/100",
    icon: "ShieldAlert",
    activeClass: "bg-indigo-950/70 text-indigo-300 shadow-sm border border-indigo-700/80 font-bold",
    iconClass: "text-indigo-400",
    badgeClass: "bg-indigo-950/80 text-indigo-300",
  },
  {
    id: "orchestrator",
    page: "orchestrator",
    label: "Orchestrator",
    
    icon: "Code2",
    activeClass: "bg-violet-950/70 text-violet-300 shadow-sm border border-violet-700/80 font-bold",
    iconClass: "text-violet-400",
    badgeClass: "bg-violet-950/80 text-violet-300",
  },
  {
    id: "swarm",
    page: "swarm",
    label: "The Swarm (Worker Bots)",
    
    icon: "Bot",
    activeClass: "bg-teal-950/70 text-teal-300 shadow-sm border border-teal-700/80 font-bold",
    iconClass: "text-teal-400",
    badgeClass: "bg-teal-950/80 text-teal-300",
  },
  {
    id: "backtesting",
    page: "backtesting",
    label: "Strategy Backtesting",
    badge: "OHLC",
    icon: "BarChart3",
    activeClass: "bg-orange-950/70 text-orange-300 shadow-sm border border-orange-700/80 font-bold",
    iconClass: "text-orange-400",
    badgeClass: "bg-orange-950/80 text-orange-300",
  },
  {
    id: "genetic-optimizer",
    page: "genetic",
    label: "Genetic Optimizer",
    badge: "WFO-30/50",
    icon: "Dna",
    activeClass: "bg-purple-950/60 text-purple-300 shadow-sm border border-purple-700/80 font-bold",
    iconClass: "text-purple-400",
    badgeClass: "bg-purple-900/70 text-purple-300",
  },
  {
    id: "queue-matrices",
    page: "queues",
    label: "Queue Matrices",
    badge: "L2 & L4",
    icon: "Layers",
    activeClass: "bg-zinc-800 text-white shadow-sm border border-zinc-700/60",
    iconClass: "text-amber-400",
    badgeClass: "bg-zinc-800 text-zinc-300",
  },
  {
    id: "ledgers",
    page: "ledgers",
    label: "Position Ledgers",
    badge: "Spot & Pro",
    icon: "FileSpreadsheet",
    activeClass: "bg-lime-950/70 text-lime-300 shadow-sm border border-lime-700/80 font-bold",
    iconClass: "text-lime-400",
    badgeClass: "bg-lime-950/80 text-lime-300",
  },
  {
    id: "datalake",
    page: "datalake",
    label: "OHLCV Data Lake",
    badge: "Parquet & DuckDB",
    icon: "Database",
    activeClass: "bg-cyan-950/70 text-cyan-300 shadow-sm border border-cyan-700/80 font-bold",
    iconClass: "text-cyan-400",
    badgeClass: "bg-cyan-950/80 text-cyan-300",
  },
  {
    id: "propfirm",
    page: "propfirm",
    label: "Prop-Firm Autotest",
    badge: "OOS / MC",
    icon: "ShieldCheck",
    activeClass: "bg-amber-950/70 text-amber-300 shadow-sm border border-amber-700/80 font-bold",
    iconClass: "text-amber-400",
    badgeClass: "bg-amber-950/80 text-amber-300",
  },
];

/**
 * The app's primary view switcher.
 *
 * This used to live inline in App.tsx behind `{activePage !== 'arena' && ...}`,
 * so the Battle Arena — a full-bleed overlay — had no header at all and the only
 * way out was a `<select>` in its footer. That is a trap: a full-screen view
 * with no visible exit. The bar is now rendered on every page, including the
 * Arena, which is also what the UI blueprint shows (a persistent global nav).
 */
export default function NavBar({
  activePage,
  onNavigate,
}: {
  activePage: AlphaPage;
  onNavigate: (page: AlphaPage) => void;
}) {
  return (
    <nav
      aria-label="Alpha views"
      className="flex items-center bg-zinc-950 p-1 rounded-lg border border-zinc-800/80 shadow-inner flex-wrap gap-1"
    >
      {NAV_TABS.map((tab) => {
        const Icon = ICONS[tab.icon];
        const isActive = activePage === tab.page;
        return (
          <button
            key={tab.id}
            id={`nav-tab-${tab.id}`}
            type="button"
            aria-current={isActive ? "page" : undefined}
            onClick={() => onNavigate(tab.page)}
            className={`flex items-center space-x-2 px-3.5 py-1.5 rounded-md text-xs font-mono font-medium transition-all ${
              isActive
                ? tab.activeClass
                : "text-zinc-400 hover:text-zinc-200 hover:bg-zinc-900/60"
            }`}
          >
            <Icon className={`w-3.5 h-3.5 ${tab.iconClass}`} />
            <span>{tab.label}</span>
            {tab.badge && (
              <span className={`${tab.badgeClass} text-[9px] px-1.5 py-0.2 rounded font-bold uppercase tracking-wider`}>
                {tab.badge}
              </span>
            )}
          </button>
        );
      })}
    </nav>
  );
}
