import { useEffect, useState } from "react";
import { Award, BookOpen, Play, RefreshCw, Search, ShieldAlert } from "lucide-react";
import { safeFetchJson } from "../../lib/api";
import { MfeMaeScatter } from "./MfeMaeScatter";

type Drill = {
  id: string;
  name: string;
  status: string;
  score: number;
  detail: string;
  dataSource?: string | null;
};

type Contestant = {
  id: string;
  name: string;
  status: string;
  mode: string;
  lifecycle_status: string;
  strategyType?: string;
};

type Finding = {
  id: string;
  instanceId: string;
  validationStatus: string;
  limitations?: string;
  challengerId?: string | null;
  dataSource?: string | null;
  candleCount?: number;
  comparison?: Record<string, unknown>;
  proposedParams?: Record<string, unknown>;
  createdAt?: number;
};

type CareerBook = {
  career_entries?: Array<{ action: string; timestamp: number; details: string; findingId?: string; dataSource?: string }>;
};

function statusTone(status: string): string {
  if (status === "passed" || status === "promoted") return "text-emerald-400";
  if (status === "failed" || status === "gate_rejected" || status === "challenger_rejected") return "text-rose-400";
  if (status === "blocked") return "text-amber-400";
  return "text-slate-300";
}

export function AcademyRegistryPanel() {
  const [activeSubTab, setActiveSubTab] = useState<"learning" | "drills" | "registry" | "shadow" | "postmortem" | "health">("learning");
  const [drills, setDrills] = useState<Drill[]>([]);
  const [drillError, setDrillError] = useState<string | null>(null);
  const [contestants, setContestants] = useState<Contestant[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [career, setCareer] = useState<CareerBook | null>(null);
  const [findings, setFindings] = useState<Finding[]>([]);
  const [learningStatus, setLearningStatus] = useState<string>("not_run");
  const [learningBusy, setLearningBusy] = useState(false);
  const [health, setHealth] = useState<Record<string, unknown> | null>(null);
  const [postmortem, setPostmortem] = useState<any>(null);

  const loadFindings = async () => {
    const data = await safeFetchJson<{ findings: Finding[]; lastPass?: { status?: string } }>("/api/academy/learning/status", undefined, 8000);
    if (!data) return;
    setFindings(data.findings || []);
    setLearningStatus(data.lastPass?.status || "not_run");
  };

  const loadContestants = async () => {
    const data = await safeFetchJson<Contestant[]>("/api/academy/strategies", undefined, 8000);
    if (!data) return;
    setContestants(data);
    if (data.length && !selectedId) {
      setSelectedId(data[0].id);
      void loadCareer(data[0].id);
    }
  };

  const loadCareer = async (id: string) => {
    const data = await safeFetchJson<CareerBook>(`/api/academy/strategies/${id}/career`, undefined, 8000);
    setCareer(data);
  };

  useEffect(() => {
    void loadFindings();
    void loadContestants();
  }, []);

  const runDrills = async () => {
    setDrillError(null);
    const catalog = await safeFetchJson<Drill[]>("/api/academy/drills", undefined, 15000);
    if (!catalog) {
      setDrills([]);
      setDrillError("Drill catalog unavailable");
      return;
    }
    const results: Drill[] = [];
    for (const drill of catalog) {
      const result = await safeFetchJson<Drill>("/api/academy/drills/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ drillId: drill.id, strategyId: selectedId || undefined }),
      }, 15000);
      if (!result) {
        results.push({ ...drill, status: "blocked", score: 0, detail: "drill run returned no result" });
      } else {
        results.push({
          id: result.id || drill.id,
          name: result.name || drill.name,
          status: result.status,
          score: result.score,
          detail: result.detail,
          dataSource: result.dataSource,
        });
      }
    }
    setDrills(results);
  };

  const runLearning = async () => {
    setLearningBusy(true);
    try {
      const data = await safeFetchJson<{ status?: string; findings?: Finding[] }>("/api/academy/learning/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(selectedId ? { instanceId: selectedId } : {}),
      }, 180000);
      if (data) {
        setLearningStatus(data.status || "completed");
        if (data.findings) setFindings(data.findings as Finding[]);
      }
      await loadFindings();
      await loadContestants();
      if (selectedId) await loadCareer(selectedId);
    } finally {
      setLearningBusy(false);
    }
  };

  const runHealth = async () => {
    const data = await safeFetchJson<{ report?: Record<string, unknown> }>("/api/quant/validation/bootstrap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    }, 8000);
    setHealth(data?.report || null);
  };

  const runPostmortem = async () => {
    const data = await safeFetchJson<any>("/api/quant/postmortem/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(selectedId ? { instanceId: selectedId } : {}),
    }, 8000);
    setPostmortem(data);
  };

  const latestForSelected = findings.find((f) => f.instanceId === selectedId) || findings[0];

  return (
    <div className="space-y-6" id="quant-academy-registry-panel">
      <div className="flex flex-wrap items-center gap-1.5 p-3 bg-slate-900/80 border border-slate-800 rounded-xl">
        {[
          { id: "learning", label: "Learning loop" },
          { id: "drills", label: "Drills" },
          { id: "registry", label: "Contestants" },
          { id: "shadow", label: "Champion / challenger" },
          { id: "postmortem", label: "Post-mortem" },
          { id: "health", label: "Lake health" },
        ].map((tab) => (
          <button
            key={tab.id}
            onClick={() => setActiveSubTab(tab.id as typeof activeSubTab)}
            className={`px-3 py-1.5 rounded-lg text-xs font-semibold ${activeSubTab === tab.id ? "bg-purple-600 text-white" : "bg-slate-800 text-slate-400"}`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {activeSubTab === "learning" && (
        <section className="bg-slate-900/70 border border-slate-800 rounded-xl p-5 space-y-4">
          <div className="flex items-center justify-between gap-3">
            <div>
              <h3 className="text-sm font-semibold text-slate-200 uppercase tracking-wider">Academy learning loop</h3>
              <p className="text-xs text-slate-400 mt-1">Paper only. Champion parameters stay unchanged. A challenger starts only after the WFO/DSR gate and is kept only if the untouched holdout is better.</p>
            </div>
            <button onClick={() => void runLearning()} disabled={learningBusy} className="px-4 py-2 bg-purple-600 text-white rounded-lg text-xs font-semibold flex items-center gap-2">
              <Play className={`w-3.5 h-3.5 ${learningBusy ? "animate-spin" : ""}`} />
              {learningBusy ? "Learning" : "Run learning pass"}
            </button>
          </div>
          <p className="text-xs font-mono text-slate-400">Last pass: {learningStatus}</p>
          {findings.length === 0 ? (
            <p className="text-xs text-slate-500">No findings stored yet.</p>
          ) : (
            <div className="space-y-2">
              {findings.map((finding) => (
                <div key={finding.id} className="p-3 bg-slate-950/70 rounded-lg border border-slate-800 text-xs">
                  <div className="flex justify-between gap-3">
                    <span className="font-mono text-slate-300">{finding.instanceId}</span>
                    <span className={`font-mono font-bold ${statusTone(finding.validationStatus)}`}>{finding.validationStatus}</span>
                  </div>
                  <p className="text-slate-400 mt-1">{finding.limitations || "—"}</p>
                  <p className="text-slate-500 mt-1">Source: {finding.dataSource || "—"} · candles: {finding.candleCount ?? "—"} · challenger: {finding.challengerId || "none"}</p>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {activeSubTab === "drills" && (
        <section className="bg-slate-900/70 border border-slate-800 rounded-xl p-5 space-y-4">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-sm font-semibold text-slate-200 uppercase tracking-wider flex items-center gap-2"><ShieldAlert className="w-4 h-4" /> Four executable drills</h3>
              <p className="text-xs text-slate-400 mt-1">Scores and status come from the server. A blocked feed cannot pass.</p>
            </div>
            <button onClick={() => void runDrills()} className="px-4 py-2 bg-red-600 text-white rounded-lg text-xs font-semibold">Run drills</button>
          </div>
          {drillError && <p className="text-xs text-amber-400">{drillError}</p>}
          {drills.length === 0 && !drillError && <p className="text-xs text-slate-500">No drill result yet.</p>}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {drills.map((drill) => (
              <div key={drill.id} className="p-4 bg-slate-950/60 rounded-xl border border-slate-800">
                <div className="flex justify-between text-xs font-mono">
                  <span>{drill.id}</span>
                  <span className={statusTone(drill.status)}>{drill.status} · {drill.score}</span>
                </div>
                <h5 className="text-xs text-slate-200 mt-2">{drill.name}</h5>
                <p className="text-[11px] text-slate-400 mt-1">{drill.detail}</p>
                <p className="text-[10px] text-slate-500 mt-2">{drill.dataSource || "no data source"}</p>
              </div>
            ))}
          </div>
        </section>
      )}

      {activeSubTab === "registry" && (
        <section className="bg-slate-900/70 border border-slate-800 rounded-xl p-5 grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div className="space-y-2">
            <h3 className="text-xs font-semibold text-slate-300 uppercase flex items-center gap-2"><BookOpen className="w-4 h-4" /> Contestants</h3>
            {contestants.map((row) => (
              <button
                key={row.id}
                onClick={() => { setSelectedId(row.id); void loadCareer(row.id); }}
                className={`w-full text-left p-3 rounded-lg border ${selectedId === row.id ? "border-indigo-500 bg-indigo-950/40" : "border-slate-800 bg-slate-950/50"}`}
              >
                <div className="text-xs text-slate-200">{row.name}</div>
                <div className="text-[10px] font-mono text-slate-500">{row.id} · {row.lifecycle_status}</div>
              </button>
            ))}
          </div>
          <div className="lg:col-span-2 space-y-2">
            <h3 className="text-xs font-semibold text-slate-300 uppercase">Finding history</h3>
            {(career?.career_entries || []).length === 0 && <p className="text-xs text-slate-500">No persisted findings for this contestant.</p>}
            {(career?.career_entries || []).map((entry, idx) => (
              <div key={entry.findingId || idx} className="p-3 bg-slate-950/60 rounded-lg border border-slate-800 text-xs">
                <div className="flex justify-between"><span className={statusTone(entry.action)}>{entry.action}</span><span className="text-slate-500">{entry.timestamp}</span></div>
                <p className="text-slate-400 mt-1">{entry.details}</p>
              </div>
            ))}
          </div>
        </section>
      )}

      {activeSubTab === "shadow" && (
        <section className="bg-slate-900/70 border border-slate-800 rounded-xl p-5 space-y-3">
          <h3 className="text-sm font-semibold text-slate-200 uppercase tracking-wider flex items-center gap-2"><Award className="w-4 h-4" /> Latest champion / challenger comparison</h3>
          {!latestForSelected ? (
            <p className="text-xs text-slate-500">No comparison stored. Run a learning pass first.</p>
          ) : (
            <div className="text-xs space-y-2">
              <p>Champion: <span className="font-mono">{latestForSelected.instanceId}</span></p>
              <p>Status: <span className={statusTone(latestForSelected.validationStatus)}>{latestForSelected.validationStatus}</span></p>
              <p>Challenger: <span className="font-mono">{latestForSelected.challengerId || "none"}</span></p>
              <pre className="p-3 bg-slate-950 rounded-lg border border-slate-800 overflow-auto text-[11px] text-slate-300">{JSON.stringify(latestForSelected.comparison || {}, null, 2)}</pre>
            </div>
          )}
        </section>
      )}

      {activeSubTab === "postmortem" && (
        <section className="bg-slate-900/70 border border-slate-800 rounded-xl p-5 space-y-4">
          <button onClick={() => void runPostmortem()} className="px-4 py-2 bg-indigo-600 text-white rounded-lg text-xs font-semibold flex items-center gap-2"><Search className="w-3.5 h-3.5" /> Analyze ledger</button>
          {postmortem ? (
            <div className="space-y-3 text-xs">
              <p className="text-slate-300">{postmortem.finding || "no finding text"}</p>
              <p className="font-mono text-slate-400">Trades: {postmortem.totalTrades ?? 0} · win rate: {postmortem.winRate ?? 0}%</p>
              <MfeMaeScatter trades={postmortem.trades || []} />
            </div>
          ) : (
            <p className="text-xs text-slate-500">No post-mortem loaded.</p>
          )}
        </section>
      )}

      {activeSubTab === "health" && (
        <section className="bg-slate-900/70 border border-slate-800 rounded-xl p-5 space-y-3">
          <button onClick={() => void runHealth()} className="px-4 py-2 bg-cyan-600 text-white rounded-lg text-xs font-semibold flex items-center gap-2"><RefreshCw className="w-3.5 h-3.5" /> Check lake health</button>
          {health ? (
            <pre className="p-3 bg-slate-950 rounded-lg border border-slate-800 overflow-auto text-[11px] text-slate-300">{JSON.stringify(health, null, 2)}</pre>
          ) : (
            <p className="text-xs text-slate-500">This check reports lake and feed health. It does not calculate a bootstrap or DSR.</p>
          )}
        </section>
      )}
    </div>
  );
}
