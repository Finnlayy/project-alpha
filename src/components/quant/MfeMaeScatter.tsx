import { useMemo } from "react";
import {
  ResponsiveContainer,
  ScatterChart,
  Scatter,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ReferenceLine,
  ZAxis,
} from "recharts";
import { Crosshair } from "lucide-react";

export interface AutopsyScatterTrade {
  id: string;
  instanceId?: string;
  pair?: string;
  side?: string;
  exitReason?: string;
  mfePct: number;
  maePct: number;
  rMultiple?: number | null;
  netPnl: number;
  zone: string;
  exitTime?: string | null;
}

interface MfeMaeScatterProps {
  trades: AutopsyScatterTrade[];
  title?: string;
}

const ZONE_META: Record<string, { label: string; color: string }> = {
  GOOD: { label: "GOOD (≥55% cap)", color: "#10b981" },
  WATCH: { label: "WATCH (<55% cap)", color: "#f59e0b" },
  CLEAN_LOSS: { label: "CLEAN_LOSS (SL)", color: "#38bdf8" },
  BAD: { label: "BAD (MFE≥0.5R loss)", color: "#f43f5e" },
  NEUTRAL_LOSS: { label: "NEUTRAL_LOSS", color: "#94a3b8" },
};

export function MfeMaeScatter({ trades, title = "Trade Autopsy MFE / MAE Scatter (v1.2.0)" }: MfeMaeScatterProps) {
  const grouped = useMemo(() => {
    const map: Record<string, AutopsyScatterTrade[]> = {
      GOOD: [],
      WATCH: [],
      CLEAN_LOSS: [],
      BAD: [],
      NEUTRAL_LOSS: [],
    };
    for (const t of trades) {
      const z = map[t.zone] ? t.zone : "NEUTRAL_LOSS";
      map[z].push(t);
    }
    return map;
  }, [trades]);

  return (
    <div className="bg-slate-900/70 border border-slate-800/80 rounded-xl p-5">
      <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
        <div className="flex items-center gap-2">
          <Crosshair className="w-4 h-4 text-cyan-400" />
          <div>
            <h4 className="text-xs font-semibold text-slate-200 uppercase tracking-wider">{title}</h4>
            <p className="text-[11px] text-slate-400">
              Maximum Adverse Excursion (MAE %) vs Maximum Favorable Excursion (MFE %) from closed DuckDB ledger trades
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-[10px] font-mono">
          {Object.entries(ZONE_META).map(([zone, meta]) => (
            <span key={zone} className="flex items-center gap-1 text-slate-300 bg-slate-950/70 border border-slate-800 px-2 py-0.5 rounded">
              <span className="w-2 h-2 rounded-full" style={{ backgroundColor: meta.color }} />
              {zone} ({grouped[zone]?.length || 0})
            </span>
          ))}
        </div>
      </div>

      {trades.length === 0 ? (
        <div className="h-56 rounded-xl border border-dashed border-slate-800 bg-slate-950/50 flex flex-col items-center justify-center text-center px-4">
          <p className="text-xs font-mono text-slate-400">No closed trades in DuckDB ledger yet.</p>
          <p className="text-[11px] text-slate-500 mt-1">
            MFE/MAE scatter plots only real closed trades (Zero-Dummy Guarantee).
          </p>
        </div>
      ) : (
        <div className="h-64 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <ScatterChart margin={{ top: 10, right: 16, bottom: 12, left: 4 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
              <XAxis
                type="number"
                dataKey="maePct"
                name="MAE %"
                unit="%"
                stroke="#64748b"
                tick={{ fontSize: 10, fill: "#94a3b8" }}
                label={{ value: "MAE (%)", position: "insideBottom", offset: -6, fill: "#64748b", fontSize: 10 }}
              />
              <YAxis
                type="number"
                dataKey="mfePct"
                name="MFE %"
                unit="%"
                stroke="#64748b"
                tick={{ fontSize: 10, fill: "#94a3b8" }}
                label={{ value: "MFE (%)", angle: -90, position: "insideLeft", fill: "#64748b", fontSize: 10 }}
              />
              <ZAxis type="number" dataKey="netPnl" range={[45, 160]} />
              <ReferenceLine x={0} stroke="#334155" strokeDasharray="3 3" />
              <ReferenceLine y={0} stroke="#334155" strokeDasharray="3 3" />
              <Tooltip
                cursor={{ strokeDasharray: "3 3", stroke: "#475569" }}
                content={({ active, payload }) => {
                  if (!active || !payload?.length) return null;
                  const pt = payload[0].payload as AutopsyScatterTrade;
                  return (
                    <div className="bg-slate-950/95 border border-slate-700 rounded-lg p-2.5 text-[11px] font-mono text-slate-200 shadow-xl space-y-1">
                      <div className="font-bold text-cyan-300">
                        {pt.pair || "—"} · {(pt.side || "").toUpperCase()} · {pt.zone}
                      </div>
                      <div>MAE: {pt.maePct.toFixed(2)}% | MFE: {pt.mfePct.toFixed(2)}%</div>
                      <div>
                        Net PnL:{" "}
                        <span className={pt.netPnl >= 0 ? "text-emerald-400" : "text-rose-400"}>
                          {pt.netPnl >= 0 ? "+" : ""}${pt.netPnl.toFixed(2)}
                        </span>
                        {pt.rMultiple != null ? ` (${pt.rMultiple.toFixed(2)}R)` : ""}
                      </div>
                      <div className="text-slate-400">Exit: {pt.exitReason || "—"}</div>
                    </div>
                  );
                }}
              />
              {Object.entries(ZONE_META).map(([zone, meta]) =>
                grouped[zone].length > 0 ? (
                  <Scatter key={zone} name={meta.label} data={grouped[zone]} fill={meta.color} />
                ) : null
              )}
            </ScatterChart>
          </ResponsiveContainer>
        </div>
      )}
    </div>
  );
}
