"""
Real genetic walk-forward optimizer + WFO/DSR gate + counterfactual replay.

- Population of gene vectors over the strategy's declared param space
- Fitness from REAL backtests (in-sample) + walk-forward OOS degradation
- Elitism, tournament selection, blend crossover, Gaussian mutation with
  cooling schedule, Pareto front (return / drawdown / Sharpe non-domination)
- WFO + DSR > 95% gate before Shadow / Orchestrator deployment (Blueprint v1.2.0)
- Counterfactual replay comparing candidate genome vs baseline/live ledger
- Deterministic: fully reproducible for a given (seed, data, config)
"""
from __future__ import annotations

import hashlib
import json
import random
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.backtest.engine import BacktestConfig, run_backtest
from app.execution.AutopsyProcessor import classify_autopsy_zone
from app.optimizer.fitness import evaluate_cadence, evaluate_fitness
from app.strategies.base import Strategy



def _genome_id(genes: Dict[str, Any]) -> str:
    payload = json.dumps(genes, sort_keys=True, separators=(",", ":"), default=str)
    return "g-" + hashlib.sha256(payload.encode()).hexdigest()[:12]


def _summary_metric(summary: Optional[Dict[str, Any]], key: str):
    """Return a computed summary number, or None when that field was not computed."""
    if not isinstance(summary, dict) or key not in summary:
        return None
    value = summary[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _population_row(
    genes: Dict[str, Any],
    result: Any,
    fitness_detail: Optional[Dict[str, Any]],
    rank: int,
    best_fitness: float,
) -> Dict[str, Any]:
    summary = result.summary if result is not None and getattr(result, "ok", False) else None
    score = None
    rejection = None
    if isinstance(fitness_detail, dict):
        if "fitnessScore" in fitness_detail:
            score = fitness_detail.get("fitnessScore")
            rejection = fitness_detail.get("rejectionReason")
    robustness = None
    if isinstance(score, (int, float)) and not isinstance(score, bool) and best_fitness > 0:
        robustness = round(100.0 * (float(score) / best_fitness), 1)
    return {
        "id": _genome_id(genes),
        "rank": rank,
        "genes": genes,
        "fitness": score,
        "inSampleSummary": summary,
        "outOfSampleSummary": None,
        "overallReturn": _summary_metric(summary, "totalReturnPercent"),
        "overallDrawdown": _summary_metric(summary, "maxDrawdownPercent"),
        "sharpeRatio": _summary_metric(summary, "sharpeRatio"),
        "winRate": _summary_metric(summary, "winRate"),
        "tradesCount": _summary_metric(summary, "totalTrades"),
        "robustnessIndex": robustness,
        "rejectionReason": rejection if isinstance(rejection, str) else None,
    }


def _population_note(rows: List[Dict[str, Any]]) -> Optional[str]:
    if not rows:
        return None
    scores = [row.get("fitness") for row in rows]
    if any(isinstance(score, (int, float)) and not isinstance(score, bool) and score > 0 for score in scores):
        return None
    if not scores or not all(score == 0 or score == 0.0 for score in scores):
        return None
    reasons = [row.get("rejectionReason") for row in rows]
    if reasons and all(isinstance(reason, str) and "TRADE STARVATION" in reason for reason in reasons):
        return "Every genome scored fitness 0 because each in-sample backtest had fewer than 30 trades."
    return None


def _non_dominated(items: List[Tuple[float, float, float]]) -> List[int]:
    """Return indices of the non-dominated set. Objective vector:
    (netReturn, -maxDD, sharpe) — all maximized."""
    n = len(items)
    dominated = [False] * n
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            a, b = items[i], items[j]
            if all(b[k] >= a[k] for k in range(3)) and any(b[k] > a[k] for k in range(3)):
                dominated[i] = True
                break
    return [i for i in range(n) if not dominated[i]]


def evaluate_wfo_dsr_gate(
    is_summary: Optional[Dict[str, Any]],
    oos_summary: Optional[Dict[str, Any]],
    *,
    dsr_threshold: float = 0.95,
    min_is_trades: int = 30,
    min_oos_trades: int = 5,
) -> Dict[str, Any]:
    """Blueprint v1.2.0 Phase 4 gate: WFO + DSR > 95% before Shadow."""
    reasons: List[str] = []
    if not is_summary:
        return {
            "passed": False,
            "dsrThreshold": dsr_threshold,
            "isDsr": 0.0,
            "oosDsr": 0.0,
            "isTrades": 0,
            "oosTrades": 0,
            "isReturnPercent": 0.0,
            "oosReturnPercent": 0.0,
            "oosSharpeRatio": 0.0,
            "reasons": ["missing in-sample summary"],
        }

    is_dsr = float(is_summary.get("deflatedSharpeRatio") or 0.0)
    is_trades = int(is_summary.get("totalTrades") or 0)
    is_ret = float(is_summary.get("totalReturnPercent") or 0.0)

    oos_dsr = float((oos_summary or {}).get("deflatedSharpeRatio") or 0.0)
    oos_trades = int((oos_summary or {}).get("totalTrades") or 0)
    oos_ret = float((oos_summary or {}).get("totalReturnPercent") or 0.0)
    oos_sharpe = float((oos_summary or {}).get("sharpeRatio") or 0.0)

    if is_trades < min_is_trades:
        reasons.append(f"in-sample trades {is_trades} < {min_is_trades}")
    if is_dsr < dsr_threshold:
        reasons.append(f"in-sample DSR {is_dsr:.3f} < {dsr_threshold:.2f}")
    if is_ret <= 0.0:
        reasons.append(f"in-sample return {is_ret:.2f}% <= 0%")

    if oos_summary is None:
        reasons.append("missing out-of-sample walk-forward evaluation")
    else:
        if oos_trades < min_oos_trades:
            reasons.append(f"out-of-sample trades {oos_trades} < {min_oos_trades}")
        if oos_ret <= 0.0:
            reasons.append(f"out-of-sample return {oos_ret:.2f}% <= 0%")
        if oos_sharpe <= 0.0:
            reasons.append(f"out-of-sample Sharpe {oos_sharpe:.2f} <= 0")
        if oos_dsr < dsr_threshold:
            reasons.append(f"out-of-sample DSR {oos_dsr:.3f} < {dsr_threshold:.2f}")

    return {
        "passed": len(reasons) == 0,
        "dsrThreshold": dsr_threshold,
        "isDsr": round(is_dsr, 4),
        "oosDsr": round(oos_dsr, 4),
        "isTrades": is_trades,
        "oosTrades": oos_trades,
        "isReturnPercent": round(is_ret, 4),
        "oosReturnPercent": round(oos_ret, 4),
        "oosSharpeRatio": round(oos_sharpe, 4),
        "reasons": reasons,
    }


def _zone_counts_for_trades(trades: List[Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {"GOOD": 0, "WATCH": 0, "CLEAN_LOSS": 0, "BAD": 0, "NEUTRAL_LOSS": 0}
    for t in trades:
        # Backtest Trade stores pnl_pct via (net_pnl / notional) or entry/exit price; default 2% stop distance
        direction = 1 if getattr(t, "side", "long") == "long" else -1
        entry = float(getattr(t, "entry_price", 0.0) or 0.0)
        exit_ = float(getattr(t, "exit_price", 0.0) or 0.0)
        pnl_pct = ((exit_ - entry) / entry * 100.0 * direction) if entry > 0 else 0.0
        mfe_pct = float(getattr(t, "mfe_pct", 0.0) or 0.0)
        stop_dist_pct = 2.0
        pnl_r = pnl_pct / stop_dist_pct
        mfe_r = mfe_pct / stop_dist_pct
        capture = (pnl_r / mfe_r) if (pnl_r > 0 and mfe_r > 0) else 0.0
        zone = classify_autopsy_zone(pnl_r, mfe_r, str(getattr(t, "exit_reason", "")), capture)
        counts[zone] = counts.get(zone, 0) + 1
    return counts


def run_counterfactual_replay(
    strategy: Strategy,
    candidate_genes: Dict[str, Any],
    baseline_genes: Dict[str, Any],
    candles: List[Dict[str, Any]],
    config: BacktestConfig,
    *,
    pair: str = "",
    n_trials: int = 1,
    baseline_trades: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Replay candidate genome vs baseline genome over the exact same real candle window."""
    cand_params = strategy.clamp_genes(dict(candidate_genes))
    base_params = strategy.clamp_genes(dict(baseline_genes))

    base_res = run_backtest(strategy, base_params, candles, config, pair=pair, n_trials=n_trials)
    cand_res = run_backtest(strategy, cand_params, candles, config, pair=pair, n_trials=n_trials)
    if not base_res.ok or not cand_res.ok:
        return {
            "ok": False,
            "error": base_res.error or cand_res.error or "counterfactual replay failed",
        }

    b_sum = base_res.summary
    c_sum = cand_res.summary
    deltas = {
        "returnDeltaPercent": round(c_sum["totalReturnPercent"] - b_sum["totalReturnPercent"], 4),
        "netPnlDeltaUSD": round(c_sum["totalReturnUSD"] - b_sum["totalReturnUSD"], 2),
        "sharpeDelta": round(c_sum["sharpeRatio"] - b_sum["sharpeRatio"], 4),
        "dsrDelta": round(c_sum["deflatedSharpeRatio"] - b_sum["deflatedSharpeRatio"], 4),
        "drawdownDeltaPercent": round(b_sum["maxDrawdownPercent"] - c_sum["maxDrawdownPercent"], 4),
        "winRateDelta": round(c_sum["winRate"] - b_sum["winRate"], 2),
        "profitFactorDelta": round(c_sum["profitFactor"] - b_sum["profitFactor"], 4),
        "tradesDelta": int(c_sum["totalTrades"] - b_sum["totalTrades"]),
    }

    ledger_comparison = None
    if baseline_trades:
        t_start = int(candles[0]["time"]) * 1000
        t_end = int(candles[-1]["time"]) * 1000
        in_window = [
            t for t in baseline_trades
            if isinstance(t.get("ts_close"), (int, float)) and t_start <= int(t["ts_close"]) <= t_end
        ]
        real_net = sum(float(t.get("net_pnl") or 0.0) for t in in_window)
        real_wins = sum(1 for t in in_window if float(t.get("net_pnl") or 0.0) > 0)
        ledger_comparison = {
            "windowStartMs": t_start,
            "windowEndMs": t_end,
            "realTradesInWindow": len(in_window),
            "realNetPnlUSD": round(real_net, 2),
            "realWinRate": round(100.0 * real_wins / len(in_window), 2) if in_window else 0.0,
            "counterfactualNetPnlUSD": round(c_sum["totalReturnUSD"], 2),
            "counterfactualVsRealDeltaUSD": round(c_sum["totalReturnUSD"] - real_net, 2),
        }

    return {
        "ok": True,
        "candlesUsed": len(candles),
        "baselineParams": base_params,
        "candidateParams": cand_params,
        "baselineSummary": b_sum,
        "candidateSummary": c_sum,
        "baselineZones": _zone_counts_for_trades(base_res.trades),
        "candidateZones": _zone_counts_for_trades(cand_res.trades),
        "deltas": deltas,
        "ledgerComparison": ledger_comparison,
    }


class GeneticOptimizer:
    def __init__(self, strategy: Strategy, seed: int = 42):
        self.strategy = strategy
        self.rng = random.Random(seed)
        self.np_rng = np.random.default_rng(seed)

    # ----------------------------------------------------------------- genes
    def _random_genes(self) -> Dict[str, Any]:
        genes = {}
        for k, (lo, hi, is_int) in self.strategy.param_space.items():
            v = self.rng.uniform(lo, hi)
            genes[k] = int(round(v)) if is_int else v
        return genes

    def _crossover(self, a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
        out = {}
        for k in self.strategy.param_space:
            alpha = self.rng.uniform(0.0, 1.0)
            out[k] = a[k] * alpha + b[k] * (1 - alpha)
        return self.strategy.clamp_genes(out)

    def _mutate(self, genes: Dict[str, Any], rate: float, scale: float) -> Dict[str, Any]:
        out = dict(genes)
        for k, (lo, hi, is_int) in self.strategy.param_space.items():
            if self.rng.random() < rate:
                width = (hi - lo) * scale
                out[k] = out[k] + self.rng.gauss(0.0, width)
        return self.strategy.clamp_genes(out)

    # ----------------------------------------------------------------- run
    def run(
        self,
        candles: List[Dict[str, Any]],
        config: BacktestConfig,
        population_size: int = 24,
        generations: int = 20,
        is_fraction: float = 0.7,
        n_trials: int = 250,
        survivors: int = 3,
        on_generation=None,
        baseline_genes: Optional[Dict[str, Any]] = None,
        baseline_trades: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if len(candles) < 300:
            return {"ok": False, "error": f"insufficient data for walk-forward ({len(candles)} candles < 300)"}

        eff_trials = max(2, int(n_trials or population_size * generations))
        split = int(len(candles) * is_fraction)
        is_candles = candles[:split]
        oos_candles = candles[split:]
        days_is = len(is_candles) * config.bar_minutes / 1440.0
        days_oos = len(oos_candles) * config.bar_minutes / 1440.0
        started = time.time()

        population = [self._random_genes() for _ in range(population_size)]
        if baseline_genes:
            population[0] = self.strategy.clamp_genes(dict(baseline_genes))
        generation_history: List[Dict[str, Any]] = []
        best_ever: Dict[str, Any] = {"fitness": -1.0}

        for gen in range(1, generations + 1):
            evaluated = []
            for genes in population:
                result = run_backtest(self.strategy, genes, is_candles, config, pair="", n_trials=eff_trials)
                if not result.ok:
                    evaluated.append((genes, None, None))
                    continue
                fit = evaluate_fitness(result.summary, self.strategy.active_rule_count, days_is)
                cad = evaluate_cadence([t.exit_epoch for t in result.trades], days_is)
                evaluated.append((genes, result, {"fitness": fit, "cadence": cad}))

            valid = [(g, r, f) for g, r, f in evaluated if r is not None and f["fitness"]["fitnessScore"] > 0]
            if valid:
                valid.sort(key=lambda x: x[2]["fitness"]["fitnessScore"], reverse=True)

            gen_best = None
            if valid:
                g, r, f = valid[0]
                gen_best = {
                    "bestFitness": f["fitness"]["fitnessScore"],
                    "avgFitness": round(float(np.mean([x[2]["fitness"]["fitnessScore"] for x in valid])), 4),
                    "bestReturn": r.summary["totalReturnPercent"],
                    "bestSharpe": r.summary["sharpeRatio"],
                    "bestDrawdown": r.summary["maxDrawdownPercent"],
                }
                if f["fitness"]["fitnessScore"] > best_ever["fitness"]:
                    best_ever = {
                        "fitness": f["fitness"]["fitnessScore"],
                        "genes": g,
                        "result": r,
                        "fitness_detail": f["fitness"],
                        "cadence": f["cadence"],
                    }
            generation_history.append({"generation": gen, **(gen_best or {"bestFitness": 0.0, "avgFitness": 0.0, "bestReturn": 0.0, "bestSharpe": 0.0, "bestDrawdown": 0.0})})
            if on_generation:
                on_generation(gen, generation_history[-1])

            # ---- build next generation ----
            next_pop: List[Dict[str, Any]] = []
            elite = valid[: min(3, len(valid))]
            next_pop.extend(g for g, _, _ in elite)

            mutation_rate = 0.35 * (0.7 ** (gen / max(1, generations))) + 0.05
            pool = [g for g, _, _ in evaluated] or [self._random_genes()]
            while len(next_pop) < population_size:
                if valid:
                    tourney = max(self.rng.sample(valid, min(3, len(valid))), key=lambda x: x[2]["fitness"]["fitnessScore"])
                    parent = tourney[0]
                else:
                    parent = self.rng.choice(pool)
                other = self.rng.choice(pool) if len(pool) > 1 else parent
                child = self._crossover(parent, other)
                child = self._mutate(child, mutation_rate, scale=0.15)
                next_pop.append(child)

            population = next_pop[:population_size]

        # ---- evaluate final population in-sample + OOS + WFO/DSR gate ----
        valid_all = []
        for genes in population:
            result = run_backtest(self.strategy, genes, is_candles, config, pair="", n_trials=eff_trials)
            if not result.ok:
                continue
            fit = evaluate_fitness(result.summary, self.strategy.active_rule_count, days_is)
            oos = run_backtest(self.strategy, genes, oos_candles, config, pair="", n_trials=eff_trials)
            oos_summary = oos.summary if oos.ok else None
            oos_fit = evaluate_fitness(oos_summary, self.strategy.active_rule_count, days_oos) if oos_summary else None
            gate = evaluate_wfo_dsr_gate(result.summary, oos_summary)
            valid_all.append((genes, result, fit, oos_summary, oos_fit, gate))
        valid_all.sort(key=lambda x: x[2]["fitnessScore"], reverse=True)

        survivors_list = []
        for rank, (genes, result, fit, oos_summary, oos_fit, gate) in enumerate(valid_all[:survivors]):
            survivors_list.append(
                {
                    "rank": rank + 1,
                    "genes": genes,
                    "inSample": result.summary,
                    "outOfSample": oos_summary,
                    "fitness": fit,
                    "oosFitness": oos_fit,
                    "wfoGate": gate,
                    "isBaselineSeed": rank == 0,
                }
            )

        # Pareto front over the final evaluated population
        pareto = []
        if valid_all:
            vectors = [(x[1].summary["totalReturnPercent"], -x[1].summary["maxDrawdownPercent"], x[1].summary["sharpeRatio"]) for x in valid_all]
            for idx in _non_dominated(vectors):
                g, r, f, _, _, gate = valid_all[idx]
                pareto.append({
                    "genes": g,
                    "return": r.summary["totalReturnPercent"],
                    "dd": r.summary["maxDrawdownPercent"],
                    "sharpe": r.summary["sharpeRatio"],
                    "wfoPassed": gate["passed"],
                })

        best_payload = None
        counterfactual = None
        if best_ever["fitness"] >= 0:
            best_oos = run_backtest(self.strategy, best_ever["genes"], oos_candles, config, pair="", n_trials=eff_trials)
            best_oos_sum = best_oos.summary if best_oos.ok else None
            best_gate = evaluate_wfo_dsr_gate(best_ever["result"].summary, best_oos_sum)
            is_sum = best_ever["result"].summary
            best_payload = {
                "id": "GEN-BEST-01",
                "rank": 1,
                "generation": generations,
                "genes": best_ever["genes"],
                "fitness": best_ever["fitness"],
                "overallReturn": is_sum["totalReturnPercent"],
                "overallDrawdown": is_sum["maxDrawdownPercent"],
                "sharpeRatio": is_sum["sharpeRatio"],
                "winRate": is_sum["winRate"],
                "tradesCount": is_sum["totalTrades"],
                "robustnessIndex": 100.0 if best_gate["passed"] else round(min(99.0, best_gate["isDsr"] * 100.0), 1),
                "inSampleSummary": is_sum,
                "outOfSampleSummary": best_oos_sum,
                "wfoGate": best_gate,
            }
            ref_genes = baseline_genes or self.strategy.default_params()
            counterfactual = run_counterfactual_replay(
                self.strategy,
                best_ever["genes"],
                ref_genes,
                candles,
                config,
                n_trials=eff_trials,
                baseline_trades=baseline_trades,
            )

        best_fit_ref = max(best_ever["fitness"], 1e-9) if best_ever["fitness"] > 0 else 1.0
        pop_payload = []
        for idx, (g, r, f, oos_summary, _, gate) in enumerate(valid_all[:population_size], start=1):
            pop_payload.append({
                "id": f"GEN-{idx:02d}",
                "rank": idx,
                "generation": generations,
                "isSurvivor": idx <= survivors,
                "genes": g,
                "fitness": f["fitnessScore"],
                "overallReturn": r.summary["totalReturnPercent"],
                "overallDrawdown": r.summary["maxDrawdownPercent"],
                "sharpeRatio": r.summary["sharpeRatio"],
                "winRate": r.summary["winRate"],
                "tradesCount": r.summary["totalTrades"],
                "inSampleSummary": r.summary,
                "outOfSampleSummary": oos_summary,
                "wfoGate": gate,
                "robustnessIndex": round(100.0 * (f["fitnessScore"] / best_fit_ref) if best_ever["fitness"] > 0 else 0.0, 1),
                "rejectionReason": f.get("rejectionReason") if isinstance(f.get("rejectionReason"), str) else None,
            })

        population_note = _population_note(pop_payload)

        return {
            "ok": True,
            "strategy": self.strategy.name,
            "populationSize": population_size,
            "generations": generations,
            "nTrials": eff_trials,
            "splitInSample": split,
            "splitOutOfSample": len(candles) - split,
            "inSampleCandles": split,
            "outOfSampleCandles": len(candles) - split,
            "durationMs": int((time.time() - started) * 1000),
            "generationHistory": generation_history,
            "history": generation_history,
            "bestIndividual": best_payload,
            "population": pop_payload,
            "populationNote": population_note,
            "survivors": survivors_list,
            "paretoFront": pareto,
            "counterfactualReplay": counterfactual,
        }
