import { ShieldCheck, ShieldAlert, PauseCircle, Archive, Coins, Clock, Flame } from "lucide-react";

export interface StrategyBudgetItem {
  strategy_id: string;
  status: string;
  base_budget_usd: number;
  current_budget_usd: number;
  budget_multiplier: number;
  consecutive_losses: number;
  consecutive_low_pf_days: number;
  total_swept_usd: number;
  last_eod_date?: string | null;
  quarantined_at?: number | null;
  last_recalibrated_at?: number | null;
  retired_at?: number | null;
  retireCountdownHours?: number | null;
  updated_at?: number | null;
}

interface StrategyCardProps {
  budget: StrategyBudgetItem;
  zoneCounts?: Record<string, number>;
  onSelect?: (strategyId: string) => void;
  selected?: boolean;
}

const STATUS_STYLE: Record<string, { badge: string; bar: string; icon: any }> = {
  ACTIVE: {
    badge: "bg-emerald-950/80 text-emerald-300 border-emerald-500/40",
    bar: "bg-emerald-500",
    icon: ShieldCheck,
  },
  THROTTLED: {
    badge: "bg-amber-950/80 text-amber-300 border-amber-500/40",
    bar: "bg-amber-500",
    icon: PauseCircle,
  },
  QUARANTINED: {
    badge: "bg-rose-950/80 text-rose-300 border-rose-500/40",
    bar: "bg-rose-500",
    icon: ShieldAlert,
  },
  RETIRED: {
    badge: "bg-zinc-900 text-zinc-400 border-zinc-600/60",
    bar: "bg-zinc-600",
    icon: Archive,
  },
};

export function StrategyCard({ budget, zoneCounts, onSelect, selected }: StrategyCardProps) {
  const status = (budget.status || "ACTIVE").toUpperCase();
  const style = STATUS_STYLE[status] || STATUS_STYLE.ACTIVE;
  const Icon = style.icon;

  const base = Number(budget.base_budget_usd || 0);
  const curr = Number(budget.current_budget_usd || 0);
  const pct = base > 0 ? Math.max(0, Math.min(100, (curr / base) * 100)) : 0;
  const lowPfDays = Number(budget.consecutive_low_pf_days || 0);
  const swept = Number(budget.total_swept_usd || 0);

  return (
    <div
      onClick={() => onSelect?.(budget.strategy_id)}
      className={`p-4 rounded-xl border transition-all ${
        onSelect ? "cursor-pointer" : ""
      } ${
        selected
          ? "bg-slate-900/95 border-cyan-500/70 shadow-lg shadow-cyan-950/20"
          : "bg-slate-950/70 border-slate-800 hover:border-slate-700"
      }`}
    >
      {/* Header */}
      <div className="flex items-start justify-between gap-2 mb-3">
        <div className="min-w-0">
          <div className="text-xs font-mono font-bold text-slate-100 truncate" title={budget.strategy_id}>
            {budget.strategy_id}
          </div>
          <div className="text-[10px] font-mono text-slate-400 mt-0.5">
            Multiplier: <strong className="text-slate-200">{Number(budget.budget_multiplier ?? 0).toFixed(1)}x</strong>
            {budget.last_eod_date ? ` · EOD ${budget.last_eod_date}` : ""}
          </div>
        </div>
        <span className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold border flex items-center gap-1 shrink-0 ${style.badge}`}>
          <Icon className="w-3 h-3" />
          {status}
        </span>
      </div>

      {/* Budget Progress Bar */}
      <div className="mb-3">
        <div className="flex justify-between text-[11px] font-mono mb-1">
          <span className="text-slate-400">Isolated Budget</span>
          <span className="text-slate-200 font-semibold">
            ${curr.toFixed(2)} / ${base.toFixed(2)} ({pct.toFixed(0)}%)
          </span>
        </div>
        <div className="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden">
          <div className={`h-full rounded-full transition-all ${style.bar}`} style={{ width: `${pct}%` }} />
        </div>
      </div>

      {/* Key M8 Counters */}
      <div className="grid grid-cols-3 gap-2 text-[10px] font-mono">
        <div className="p-2 rounded-lg bg-slate-900/90 border border-slate-800/80">
          <span className="text-slate-400 block">Vault Swept</span>
          <span className="text-emerald-400 font-bold flex items-center gap-1 mt-0.5">
            <Coins className="w-3 h-3" />${swept.toFixed(2)}
          </span>
        </div>
        <div className="p-2 rounded-lg bg-slate-900/90 border border-slate-800/80">
          <span className="text-slate-400 block">Low-PF EOD</span>
          <span className={`font-bold flex items-center gap-1 mt-0.5 ${lowPfDays >= 3 ? "text-amber-400" : "text-slate-200"}`}>
            <Flame className="w-3 h-3" />
            {lowPfDays}/7 d
          </span>
        </div>
        <div className="p-2 rounded-lg bg-slate-900/90 border border-slate-800/80">
          <span className="text-slate-400 block">Loss Streak</span>
          <span className={`font-bold mt-0.5 block ${Number(budget.consecutive_losses || 0) >= 3 ? "text-rose-400" : "text-slate-200"}`}>
            {Number(budget.consecutive_losses || 0)}
          </span>
        </div>
      </div>

      {/* Quarantine 4-week RETIRED countdown or Terminal badge */}
      {status === "QUARANTINED" && budget.retireCountdownHours != null && (
        <div className="mt-2.5 px-2.5 py-1.5 rounded-lg bg-rose-950/40 border border-rose-800/50 text-[10px] font-mono text-rose-300 flex items-center justify-between">
          <span className="flex items-center gap-1">
            <Clock className="w-3 h-3" />
            Shadow window until RETIRED:
          </span>
          <strong>{Math.ceil(budget.retireCountdownHours / 24)}d ({budget.retireCountdownHours.toFixed(0)}h)</strong>
        </div>
      )}
      {status === "RETIRED" && (
        <div className="mt-2.5 px-2.5 py-1.5 rounded-lg bg-zinc-900 border border-zinc-700 text-[10px] font-mono text-zinc-400">
          Terminal state — 4w shadow elapsed without GA recalibration.
        </div>
      )}

      {/* Autopsy Zones (if supplied) */}
      {zoneCounts && Object.keys(zoneCounts).length > 0 && (
        <div className="mt-2.5 pt-2.5 border-t border-slate-800/80 flex flex-wrap gap-1.5">
          {(["GOOD", "WATCH", "CLEAN_LOSS", "BAD", "NEUTRAL_LOSS"] as const).map((z) =>
            zoneCounts[z] ? (
              <span
                key={z}
                className="px-1.5 py-0.5 rounded text-[9px] font-mono bg-slate-900 border border-slate-800 text-slate-300"
              >
                {z}: <strong>{zoneCounts[z]}</strong>
              </span>
            ) : null
          )}
        </div>
      )}
    </div>
  );
}
