import { useEffect, useMemo, useState } from "react";
import { Activity, CheckCircle2, CircleAlert, LoaderCircle, Play, ShieldCheck, Square } from "lucide-react";
import type { PropFirmChallengeSnapshot } from "../../lib/api";

type Template = { strategyType: string; name: string; defaultParams: Record<string, number | string | boolean> };
type Validation = { validationId: string; strategyName: string; challengeName: string; badge: string; metrics: { runs: number; oosTrades: number; passRate: number; wilsonLcb95: number; maxDrawdownP95Pct: number; dailyLossViolationProbability: number; failedGates: string[]; warnings: string[] }; rules: Rules; params: { strategyType: string; pair: string; interval: number; params: Record<string, number | string | boolean> }; createdAt: number };
type Rules = { initialBalance: number; dailyLossLimitPct: number; maxDrawdownPct: number; profitTargetPct: number; drawdownType: "static" | "trailing"; minimumTradingDays: number; worstSingleStopLossPct?: number };
type ApiError = { detail?: string };

async function readJson<T>(response: Response): Promise<T> {
  const payload: unknown = await response.json();
  if (!response.ok) {
    const message = payload && typeof payload === "object" && "detail" in payload ? String((payload as ApiError).detail || response.statusText) : response.statusText;
    throw new Error(message);
  }
  return payload as T;
}

const inputClass = "w-full rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 focus-visible:outline-emerald-400";
const labelClass = "block space-y-1.5 text-xs font-mono text-zinc-400";

export default function PropFirmPanel({ pair: initialPair, activeChallenge }: { pair: string; activeChallenge: PropFirmChallengeSnapshot | null }) {
  const [templates, setTemplates] = useState<Template[]>([]);
  const [validations, setValidations] = useState<Validation[]>([]);
  const [active, setActive] = useState<PropFirmChallengeSnapshot | null>(activeChallenge);
  const [strategyType, setStrategyType] = useState("");
  const [pair, setPair] = useState(initialPair);
  const [paramsText, setParamsText] = useState("{}");
  const [challengeName, setChallengeName] = useState("");
  const [runs, setRuns] = useState("30");
  const [customRuns, setCustomRuns] = useState("");
  const [interval, setInterval] = useState("5");
  const [candleCount, setCandleCount] = useState("3000");
  const [initialBalance, setInitialBalance] = useState("");
  const [dailyLimit, setDailyLimit] = useState("");
  const [maxDrawdown, setMaxDrawdown] = useState("");
  const [profitTarget, setProfitTarget] = useState("");
  const [minimumDays, setMinimumDays] = useState("");
  const [drawdownType, setDrawdownType] = useState<"static" | "trailing">("static");
  const [spreadBps, setSpreadBps] = useState("");
  const [slippageBps, setSlippageBps] = useState("");
  const [commissionBps, setCommissionBps] = useState("");
  const [candidateText, setCandidateText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  const selectedTemplate = useMemo(() => templates.find((item) => item.strategyType === strategyType), [templates, strategyType]);
  useEffect(() => {
    let live = true;
    const refresh = async () => {
      try {
        const [catalog, saved] = await Promise.all([
          fetch("/api/strategies/templates").then((r) => readJson<{ templates: Template[] }>(r)),
          fetch("/api/propfirm/validations").then((r) => readJson<{ validations: Validation[] }>(r)),
        ]);
        if (!live) return;
        setTemplates(catalog.templates);
        setValidations(saved.validations);
        if (!strategyType && catalog.templates[0]) {
          setStrategyType(catalog.templates[0].strategyType);
          setParamsText(JSON.stringify(catalog.templates[0].defaultParams, null, 2));
        }
      } catch (err) {
        if (live) setError(err instanceof Error ? err.message : "API konnte nicht geladen werden");
      }
    };
    void refresh();
    return () => { live = false; };
  }, []);

  useEffect(() => { setPair(initialPair); }, [initialPair]);
  useEffect(() => { setActive(activeChallenge); }, [activeChallenge]);
  useEffect(() => {
    if (selectedTemplate && strategyType === selectedTemplate.strategyType && paramsText === "{}") {
      setParamsText(JSON.stringify(selectedTemplate.defaultParams, null, 2));
    }
  }, [selectedTemplate, strategyType, paramsText]);

  const setRunsChoice = (value: string) => {
    setRuns(value);
    if (value !== "custom") setCustomRuns("");
  };

  const submitTest = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true); setError(""); setMessage("");
    try {
      const params: unknown = JSON.parse(paramsText);
      const candidateParams: unknown = candidateText.trim() ? JSON.parse(candidateText) : undefined;
      const numericRuns = runs === "custom" ? Number(customRuns) : Number(runs);
      const rules: Rules = {
        initialBalance: Number(initialBalance), dailyLossLimitPct: Number(dailyLimit), maxDrawdownPct: Number(maxDrawdown),
        profitTargetPct: Number(profitTarget), drawdownType, minimumTradingDays: Number(minimumDays),
      };
      const response = await fetch("/api/propfirm/autotest", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ strategyType, pair, interval: Number(interval), candleCount: Number(candleCount), params,
          challengeName, runs: numericRuns, rules,
          costs: { spreadBps: Number(spreadBps), slippageBps: Number(slippageBps), commissionBps: Number(commissionBps) },
          ...(candidateParams === undefined ? {} : { candidateParams }),
        }),
      });
      const result = await readJson<{ validationId: string; badge: string; metrics: Validation["metrics"] }>(response);
      setMessage(`Test gespeichert: ${result.badge} · LCB95 ${(100 * result.metrics.wilsonLcb95).toFixed(1)}%`);
      const listing = await fetch("/api/propfirm/validations").then((r) => readJson<{ validations: Validation[] }>(r));
      setValidations(listing.validations);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Autotest fehlgeschlagen");
    } finally { setBusy(false); }
  };

  const startChallenge = async (validationId: string) => {
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await fetch(`/api/propfirm/challenges/start/${encodeURIComponent(validationId)}`, { method: "POST" }).then((r) => readJson<{ challengeId: string; status: string }>(r));
      setMessage(`Serverinterne Paper-Challenge gestartet: ${result.challengeId}`);
      const current = await fetch("/api/propfirm/challenges/active").then((r) => readJson<{ challenge: PropFirmChallengeSnapshot | null }>(r));
      setActive(current.challenge);
    } catch (err) { setError(err instanceof Error ? err.message : "Challenge konnte nicht gestartet werden"); }
    finally { setBusy(false); }
  };

  const stopChallenge = async () => {
    setBusy(true); setError("");
    try {
      await fetch("/api/propfirm/challenges/stop", { method: "POST" }).then((r) => readJson<{ status: string }>(r));
      setActive(null); setMessage("Paper-Challenge gestoppt.");
    } catch (err) { setError(err instanceof Error ? err.message : "Challenge konnte nicht gestoppt werden"); }
    finally { setBusy(false); }
  };

  return <section className="mx-auto max-w-7xl space-y-5 text-zinc-100">
    <header className="flex flex-wrap items-start justify-between gap-4 rounded-xl border border-amber-800/50 bg-gradient-to-r from-amber-950/40 to-zinc-900 p-5">
      <div><div className="flex items-center gap-2 text-amber-300"><ShieldCheck className="h-5 w-5"/><h2 className="text-lg font-semibold">Prop-Firm Challenge Lab</h2></div>
        <p className="mt-2 max-w-3xl text-sm text-zinc-300">Realer Candle-Backtest mit zeitlich getrenntem OOS-Fenster, Kostenmodell und bootstrap-basiertem Monte-Carlo. Live-Paper-Challenges werden serverseitig und unabhängig vom Kraken-Live-Modus ausgeführt.</p></div>
      <span className="rounded border border-emerald-800 bg-emerald-950/50 px-3 py-1 text-xs font-mono text-emerald-300">SERVER PAPER · EXCHANGE ORDERS GESPERRT</span>
    </header>
    {error && <div role="alert" className="rounded-lg border border-rose-800 bg-rose-950/40 p-3 text-sm text-rose-200">{error}</div>}
    {message && <div role="status" aria-live="polite" className="rounded-lg border border-emerald-800 bg-emerald-950/40 p-3 text-sm text-emerald-200">{message}</div>}

    <form onSubmit={submitTest} className="grid gap-5 rounded-xl border border-zinc-800 bg-zinc-900/70 p-5">
      <h3 className="text-sm font-semibold uppercase tracking-wider text-zinc-200">1 · Out-of-sample-Validierung</h3>
      <div className="grid gap-4 md:grid-cols-3">
        <label className={labelClass}>Strategie
          <select className={inputClass} required value={strategyType} onChange={(event) => { const value = event.target.value; setStrategyType(value); const template = templates.find((item) => item.strategyType === value); if (template) setParamsText(JSON.stringify(template.defaultParams, null, 2)); }}>
            {templates.map((item) => <option key={item.strategyType} value={item.strategyType}>{item.name} ({item.strategyType})</option>)}
          </select>
        </label>
        <label className={labelClass}>Challenge-Name<input className={inputClass} required value={challengeName} onChange={(e) => setChallengeName(e.target.value)} maxLength={100} placeholder="z. B. 10k Evaluation" /></label>
        <label className={labelClass}>Marktpaar<input className={inputClass} required value={pair} onChange={(e) => setPair(e.target.value.toUpperCase())} /></label>
        <label className={labelClass}>Durchläufe N<select className={inputClass} value={runs} onChange={(e) => setRunsChoice(e.target.value)}><option value="30">30x</option><option value="100">100x</option><option value="500">500x</option><option value="1000">1.000x</option><option value="custom">Custom</option></select></label>
        {runs === "custom" && <label className={labelClass}>Custom N<input type="number" min="1" max="1000" required className={inputClass} value={customRuns} onChange={(e) => setCustomRuns(e.target.value)} /></label>}
        <label className={labelClass}>Intervall (Minuten)<input type="number" min="1" max="1440" required className={inputClass} value={interval} onChange={(e) => setInterval(e.target.value)} /></label>
        <label className={labelClass}>Reale Candles<input type="number" min="120" max="10000" required className={inputClass} value={candleCount} onChange={(e) => setCandleCount(e.target.value)} /></label>
      </div>
      <label className={labelClass}>Strategieparameter (JSON)<textarea className={`${inputClass} min-h-24 font-mono`} required value={paramsText} onChange={(e) => setParamsText(e.target.value)} spellCheck={false} /></label>
      <div className="grid gap-4 rounded-lg border border-zinc-800 p-4 md:grid-cols-4">
        <label className={labelClass}>Startkapital<input type="number" min="1" step="any" required className={inputClass} value={initialBalance} onChange={(e) => setInitialBalance(e.target.value)} /></label>
        <label className={labelClass}>Daily-Loss-Limit (%)<input type="number" min="0.01" step="any" required className={inputClass} value={dailyLimit} onChange={(e) => setDailyLimit(e.target.value)} /></label>
        <label className={labelClass}>Max Drawdown (%)<input type="number" min="0.01" step="any" required className={inputClass} value={maxDrawdown} onChange={(e) => setMaxDrawdown(e.target.value)} /></label>
        <label className={labelClass}>Profit Target (%)<input type="number" min="0.01" step="any" required className={inputClass} value={profitTarget} onChange={(e) => setProfitTarget(e.target.value)} /></label>
        <label className={labelClass}>Drawdown-Modus<select className={inputClass} value={drawdownType} onChange={(e) => setDrawdownType(e.target.value as "static" | "trailing")}><option value="static">Statisch</option><option value="trailing">Equity-Trailing</option></select></label>
        <label className={labelClass}>Mindest-Handelstage<input type="number" min="0" max="365" required className={inputClass} value={minimumDays} onChange={(e) => setMinimumDays(e.target.value)} /></label>
        <label className={labelClass}>Spread (bps/Seite)<input type="number" min="0" step="any" required className={inputClass} value={spreadBps} onChange={(e) => setSpreadBps(e.target.value)} /></label>
        <label className={labelClass}>Slippage (bps/Seite)<input type="number" min="0" step="any" required className={inputClass} value={slippageBps} onChange={(e) => setSlippageBps(e.target.value)} /></label>
        <label className={labelClass}>Kommission (bps/Seite)<input type="number" min="0" step="any" required className={inputClass} value={commissionBps} onChange={(e) => setCommissionBps(e.target.value)} /></label>
      </div>
      <details className="rounded-lg border border-zinc-800 p-3"><summary className="cursor-pointer text-xs text-zinc-300">Overfitting-Check für mehrere Parametersets (werden erneut serverseitig auf denselben OOS-Candles ausgeführt)</summary>
        <label className={`${labelClass} mt-3`}>Zusätzliche getestete Parameter-Sets JSON (Array)<textarea className={`${inputClass} min-h-24 font-mono`} value={candidateText} onChange={(e) => setCandidateText(e.target.value)} placeholder="Array mit den zusätzlichen, konkret getesteten Parameter-Objekten" /></label>
      </details>
      {busy && <div role="status" aria-live="polite" className="space-y-2"><div className="flex items-center gap-2 text-sm text-emerald-300"><LoaderCircle className="h-4 w-4 animate-spin"/>Monte-Carlo läuft auf dem Server; UI bleibt bedienbar.</div><div className="h-2 overflow-hidden rounded bg-zinc-800"><div className="h-full w-1/3 animate-pulse rounded bg-emerald-400"/><span className="sr-only">Validierung wird berechnet</span></div></div>}
      <button disabled={busy || templates.length === 0} className="inline-flex w-fit items-center gap-2 rounded-lg bg-amber-500 px-4 py-2 text-sm font-semibold text-zinc-950 disabled:opacity-50"><Activity className="h-4 w-4"/>Monte-Carlo-Autotest ausführen</button>
    </form>

    <section className="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/70 p-5">
      <div className="flex items-center justify-between"><h3 className="text-sm font-semibold uppercase tracking-wider">2 · Persistierte Validierungen & Challenge-Matching</h3>{active?.state.status === "running" && <button type="button" disabled={busy} onClick={() => void stopChallenge()} className="inline-flex items-center gap-2 rounded border border-rose-800 px-3 py-1.5 text-xs text-rose-200"><Square className="h-3.5 w-3.5"/>Paper-Challenge stoppen</button>}</div>
      {active && <div role="status" className="rounded-lg border border-emerald-700 bg-emerald-950/40 p-3 text-sm text-emerald-200">Aktive Challenge: <strong>{String(active.state.challengeName || active.validationId)}</strong> · Status {String(active.state.status)} · Equity {Number(active.state.equity || 0).toLocaleString()} · Tages-DD {Number(active.state.dailyDrawdown || 0).toFixed(2)} · Feed {active.state.marketFeedAvailable === true ? "online" : "nicht verfügbar"}</div>}
      {validations.length === 0 ? <p className="text-sm text-zinc-500">Noch keine Autotest-Ergebnisse gespeichert.</p> : <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-left text-xs"><thead className="text-zinc-500"><tr><th className="p-2">Strategie / Challenge</th><th className="p-2">Badge</th><th className="p-2">Runs / OOS</th><th className="p-2">Pass-Rate</th><th className="p-2">Wilson LCB₉₅</th><th className="p-2">DD₉₅</th><th className="p-2">Aktion</th></tr></thead><tbody>{validations.map((item) => <tr key={item.validationId} className="border-t border-zinc-800"><td className="p-2"><strong>{item.strategyName}</strong><div className="text-zinc-500">Challenge: {item.challengeName}</div></td><td className="p-2"><span className={`inline-flex items-center gap-1 ${item.badge === "Validiert / Robust" ? "text-emerald-300" : "text-amber-300"}`}>{item.badge === "Validiert / Robust" ? <CheckCircle2 className="h-3.5 w-3.5"/> : <CircleAlert className="h-3.5 w-3.5"/>}{item.badge}</span></td><td className="p-2">{item.metrics.runs} / {item.metrics.oosTrades}</td><td className="p-2">{(item.metrics.passRate * 100).toFixed(1)}%</td><td className="p-2">{(item.metrics.wilsonLcb95 * 100).toFixed(1)}%</td><td className="p-2">{item.metrics.maxDrawdownP95Pct.toFixed(2)}%</td><td className="p-2">{item.badge === "Validiert / Robust" && active?.state.status !== "running" ? <button type="button" disabled={busy} onClick={() => void startChallenge(item.validationId)} className="inline-flex items-center gap-1 rounded bg-emerald-700 px-2.5 py-1.5 font-semibold text-white disabled:opacity-50"><Play className="h-3 w-3"/>Im Live-Paper-Modus starten</button> : <span className="text-zinc-600">{item.metrics.failedGates.join(", ") || "—"}</span>}</td></tr>)}</tbody></table></div>}
    </section>
    <p className="text-xs leading-relaxed text-zinc-500">Robust setzt mindestens 30 Durchläufe und mindestens 100 echte OOS-Trades voraus; alle Bootstrap-Pfade werden tradeweise mit Kosten, MAE, UTC-Tageswechsel und Drawdown-Regeln geprüft. Tests auf weniger als 100 OOS-Trades bleiben sichtbar, können das Robust-Badge aber nicht erhalten.</p>
  </section>;
}
