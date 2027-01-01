"""Paper-only Academy learning loop.

A pass reads real candles and the champion's closed paper trades, searches a
challenger genome on the prefix, and keeps the final holdout untouched until
the champion and challenger are compared. The champion's parameters are never
rewritten. A challenger starts only after the WFO/DSR gate passes, stays in
paper mode, and is stopped again when the holdout comparison fails.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from app.backtest.engine import BacktestConfig, run_backtest
from app.optimizer.genetic import GeneticOptimizer, evaluate_wfo_dsr_gate
from app.strategies.registry import REGISTRY, get_strategy

MIN_CANDLES = 600
HOLDOUT_FRACTION = 0.20
MIN_HOLDOUT_TRADES = 5
SEARCH_CANDLES = 2400
POPULATION = 8
GENERATIONS = 3
CHALLENGER_PREFIX = "academy-challenger:"


def strategy_version(instance_id: str, params: Dict[str, Any]) -> str:
    payload = json.dumps({"id": instance_id, "params": params or {}}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def execution_market(row: Dict[str, Any], params: Dict[str, Any]) -> str:
    """Same precedence as InstanceRuntime: snake_case, then camelCase, then SPOT."""
    raw = params.get("market_type") or params.get("marketType") or row.get("market_type") or ""
    return "PERP" if str(raw).upper() == "PERP" else "SPOT"


def normalized_params(strategy_type: Optional[str], params: Dict[str, Any]) -> Dict[str, Any]:
    if strategy_type in REGISTRY:
        return get_strategy(strategy_type).clamp_genes(dict(params or {}))
    return dict(params or {})


def _candle_time(row: Dict[str, Any]) -> Optional[int]:
    raw = row.get("time", row.get("ts"))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _summary_metric(summary: Optional[Dict[str, Any]], key: str) -> Optional[float]:
    if not isinstance(summary, dict) or key not in summary:
        return None
    value = summary[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def compare_holdout(champion: Optional[Dict[str, Any]], challenger: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Promote only when both holdout samples are large enough and the challenger is better on return and drawdown."""
    reasons: List[str] = []
    c_trades = int((champion or {}).get("totalTrades") or 0)
    h_trades = int((challenger or {}).get("totalTrades") or 0)
    c_ret = _summary_metric(champion, "totalReturnPercent")
    h_ret = _summary_metric(challenger, "totalReturnPercent")
    c_dd = _summary_metric(champion, "maxDrawdownPercent")
    h_dd = _summary_metric(challenger, "maxDrawdownPercent")
    if champion is None or challenger is None:
        reasons.append("holdout summary missing")
    if c_trades < MIN_HOLDOUT_TRADES:
        reasons.append(f"champion holdout trades {c_trades} < {MIN_HOLDOUT_TRADES}")
    if h_trades < MIN_HOLDOUT_TRADES:
        reasons.append(f"challenger holdout trades {h_trades} < {MIN_HOLDOUT_TRADES}")
    if c_ret is None or h_ret is None:
        reasons.append("holdout return missing")
    elif h_ret <= c_ret:
        reasons.append(f"challenger holdout return {h_ret:.4f}% <= champion {c_ret:.4f}%")
    if c_dd is None or h_dd is None:
        reasons.append("holdout drawdown missing")
    elif h_dd > c_dd:
        reasons.append(f"challenger holdout drawdown {h_dd:.4f}% > champion {c_dd:.4f}%")
    return {
        "passed": len(reasons) == 0,
        "reasons": reasons,
        "championTrades": c_trades,
        "challengerTrades": h_trades,
        "championReturnPercent": c_ret,
        "challengerReturnPercent": h_ret,
        "championDrawdownPercent": c_dd,
        "challengerDrawdownPercent": h_dd,
        "minHoldoutTrades": MIN_HOLDOUT_TRADES,
    }


def _trade_evidence(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    zones: Dict[str, int] = {}
    net = 0.0
    for trade in trades:
        zone = str(trade.get("zone") or "UNKNOWN")
        zones[zone] = zones.get(zone, 0) + 1
        net += float(trade.get("net_pnl") or 0.0)
    return {
        "closedTrades": len(trades),
        "netPnl": round(net, 6),
        "zones": zones,
        "tradeIds": [t.get("id") for t in trades if t.get("id")],
    }


class AcademyLearner:
    def __init__(self, state: Any, optimizer_factory: Optional[Callable[..., Any]] = None):
        self.state = state
        self.optimizer_factory = optimizer_factory or (lambda strategy, seed=42: GeneticOptimizer(strategy, seed=seed))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.running = False
        self.last_pass: Dict[str, Any] = {"status": "not_run", "findings": []}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="academy-learner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        import os

        enabled = os.environ.get("ALPHA_ACADEMY_LEARN_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
        if not enabled:
            return
        try:
            delay = float(os.environ.get("ALPHA_ACADEMY_LEARN_DELAY", "90"))
        except ValueError:
            delay = 90.0
        try:
            interval = float(os.environ.get("ALPHA_ACADEMY_LEARN_SECONDS", "21600"))
        except ValueError:
            interval = 21600.0
        if self._stop.wait(max(0.0, delay)):
            return
        while not self._stop.is_set():
            try:
                self.run_pass()
            except Exception as exc:
                self.state.bus.emit("error", "AcademyLearn", f"learning pass failed: {type(exc).__name__}: {exc}")
            if self._stop.wait(max(60.0, interval)):
                return

    def run_pass(self, instance_id: Optional[str] = None, candles: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        with self._lock:
            if self.running:
                return {"status": "running", "findings": list(self.last_pass.get("findings") or [])}
            self.running = True
        try:
            findings = []
            rows = self.state.lake.list_instances(include_stopped=False)
            for row in rows:
                if instance_id and row["id"] != instance_id:
                    continue
                if row.get("status") != "active":
                    continue
                findings.append(self._learn_one(row, candles=candles))
            result = {
                "status": "completed",
                "finishedAt": int(time.time()),
                "findings": findings,
                "mode": self.state.settings.execution_mode,
            }
            self.last_pass = result
            return result
        finally:
            with self._lock:
                self.running = False

    def _load_candles(self, symbol: str, interval_min: int) -> tuple[List[Dict[str, Any]], str]:
        live, source = self.state.candle_cache(symbol, interval_min, limit=SEARCH_CANDLES)
        cached = self.state.lake.fetch_candles(symbol, interval_min, limit=SEARCH_CANDLES)
        if len(cached) > len(live):
            return cached, f"lake history ({len(cached)} bars) after live refresh from {source}"
        return live, source

    def _learn_one(self, row: Dict[str, Any], candles: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        instance_id = row["id"]
        params = dict(row.get("params") or {})
        version = strategy_version(instance_id, normalized_params(row.get("strategy_type"), params))
        trades = self.state.lake.trades_for(instance_id=instance_id, mode="paper", limit=10_000)
        evidence = _trade_evidence(trades)
        base = {
            "id": "find-" + uuid.uuid4().hex[:16],
            "instance_id": instance_id,
            "strategy_version": version,
            "strategy_type": row.get("strategy_type"),
            "params": params,
            "trade_ids": evidence["tradeIds"],
            "drill_ids": [],
            "created_at": int(time.time()),
            "data_source": None,
            "candle_from": None,
            "candle_to": None,
            "candle_count": 0,
            "evidence": evidence,
            "proposed_params": {},
            "confidence": "none",
            "limitations": "",
            "validation_status": "blocked",
            "challenger_id": None,
            "comparison": {},
        }

        if self.state.settings.execution_mode != "paper" or row.get("mode") != "paper":
            base["limitations"] = "learning stays paper-only; live instances are not recalibrated"
            base["validation_status"] = "blocked"
            return self._store(base)

        source_name = str(row.get("genome_source") or "")
        if source_name.startswith(CHALLENGER_PREFIX):
            base["limitations"] = "challenger instances are evaluated by their champion finding, not searched again"
            base["validation_status"] = "skipped"
            return self._store(base)

        strategy_type = row.get("strategy_type")
        if strategy_type not in REGISTRY:
            base["limitations"] = f"no registry gene space for {strategy_type}"
            base["validation_status"] = "skipped"
            return self._store(base)
        strategy = get_strategy(strategy_type)
        if not strategy.param_space:
            base["limitations"] = f"{strategy_type} has no gene space; academy search skipped"
            base["validation_status"] = "skipped"
            return self._store(base)

        if candles is None:
            loaded, source = self._load_candles(row["symbol"], int(row["interval_min"]))
        else:
            loaded, source = list(candles), "injected test candles"
        base["data_source"] = source
        base["candle_count"] = len(loaded)
        if loaded:
            base["candle_from"] = _candle_time(loaded[0])
            base["candle_to"] = _candle_time(loaded[-1])
        if len(loaded) < MIN_CANDLES or "unavailable" in str(source) or "NOT a real OHLC" in str(source):
            base["limitations"] = f"need {MIN_CANDLES} real candles, got {len(loaded)} from {source}"
            base["validation_status"] = "blocked"
            base["evidence"]["finding"] = "no actionable finding"
            return self._store(base)

        holdout_n = max(MIN_HOLDOUT_TRADES * 8, int(len(loaded) * HOLDOUT_FRACTION))
        if holdout_n >= len(loaded) - 300:
            base["limitations"] = "not enough candles to keep an untouched holdout"
            base["validation_status"] = "blocked"
            return self._store(base)
        search = loaded[:-holdout_n]
        holdout = loaded[-holdout_n:]
        market = execution_market(row, params)
        config = BacktestConfig(
            initial_balance_usd=float(row.get("initial_balance") or self.state.settings.base_budget_usd or 100.0),
            bar_minutes=int(row["interval_min"]),
            market_type=market,
            maker_fee_rate=float(self.state.settings.fee_rate),
            taker_fee_rate=float(self.state.settings.fee_rate),
            max_leverage=1.0,
        )
        optimizer = self.optimizer_factory(strategy, seed=42)
        result = optimizer.run(
            search,
            config,
            population_size=POPULATION,
            generations=GENERATIONS,
            n_trials=max(2, POPULATION * GENERATIONS),
            survivors=3,
            baseline_genes=params or strategy.default_params(),
            baseline_trades=trades,
        )
        if not result.get("ok"):
            base["limitations"] = str(result.get("error") or "optimizer refused the search window")
            base["validation_status"] = "blocked"
            base["evidence"]["finding"] = "no actionable finding"
            return self._store(base)

        best = result.get("bestIndividual") or {}
        if not best:
            population = result.get("population") or []
            best = population[0] if population else {}
        proposed = dict(best.get("genes") or {})
        base["proposed_params"] = proposed
        gate = best.get("wfoGate") or evaluate_wfo_dsr_gate(best.get("inSampleSummary"), best.get("outOfSampleSummary"))
        if result.get("populationNote"):
            base["evidence"]["populationNote"] = result.get("populationNote")
        base["evidence"]["wfoGate"] = gate
        base["evidence"]["searchCandles"] = len(search)
        base["evidence"]["holdoutCandles"] = len(holdout)
        base["evidence"]["paperTrades"] = evidence["closedTrades"]
        if evidence["closedTrades"] < 1:
            base["limitations"] = "no closed paper trades yet; search used candles only"
        else:
            base["limitations"] = "paper ledger is evidence; promotion uses the untouched holdout, not the paper PnL alone"

        champion_params = strategy.clamp_genes(params or strategy.default_params())
        proposed = strategy.clamp_genes(proposed) if proposed else {}
        gene_keys = tuple(strategy.param_space)
        same_genes = bool(proposed) and all(proposed.get(k) == champion_params.get(k) for k in gene_keys)
        if not proposed:
            base["validation_status"] = "gate_rejected"
            base["confidence"] = "low"
            base["limitations"] = result.get("populationNote") or "optimizer returned no challenger genome"
            base["evidence"]["finding"] = "no actionable finding"
            return self._store(base)
        if same_genes:
            base["validation_status"] = "no_change" if gate.get("passed") else "gate_rejected"
            base["confidence"] = "low"
            base["limitations"] = (
                "best genome matches the champion"
                if gate.get("passed")
                else "; ".join(gate.get("reasons") or ["champion genome failed the WFO/DSR gate"])
            )
            base["evidence"]["finding"] = "no actionable finding"
            return self._store(base)
        if not gate.get("passed"):
            base["validation_status"] = "gate_rejected"
            base["confidence"] = "low"
            base["evidence"]["finding"] = "challenger failed WFO/DSR gate"
            return self._store(base)

        challenger_params = dict(proposed)
        if market == "PERP":
            challenger_params["marketType"] = "PERP"
            if "market_type" in params:
                challenger_params["market_type"] = "PERP"
        challenger = self.state.engine.start_instance(
            strategy_type=strategy_type,
            name=f"Challenger {row.get('name') or instance_id}",
            symbol=row["symbol"],
            interval_min=int(row["interval_min"]),
            params=challenger_params,
            mode="paper",
            genome_source=f"{CHALLENGER_PREFIX}{base['id']}",
            initial_balance=float(row.get("initial_balance") or self.state.settings.base_budget_usd),
        )
        base["challenger_id"] = challenger["id"]
        champ_bt = run_backtest(strategy, champion_params, holdout, config, pair=row["symbol"], n_trials=1)
        chall_bt = run_backtest(strategy, strategy.clamp_genes(proposed), holdout, config, pair=row["symbol"], n_trials=1)
        comparison = compare_holdout(
            champ_bt.summary if champ_bt.ok else None,
            chall_bt.summary if chall_bt.ok else None,
        )
        comparison["championError"] = None if champ_bt.ok else champ_bt.error
        comparison["challengerError"] = None if chall_bt.ok else chall_bt.error
        comparison["holdoutFrom"] = _candle_time(holdout[0])
        comparison["holdoutTo"] = _candle_time(holdout[-1])
        base["comparison"] = comparison
        if not comparison["passed"]:
            self.state.engine.stop_instance(challenger["id"], "ACADEMY_CHALLENGER_REJECTED")
            base["validation_status"] = "challenger_rejected"
            base["confidence"] = "low"
            base["evidence"]["finding"] = "holdout comparison refused promotion"
            return self._store(base)

        try:
            recal = self.state.engine.m8.record_ga_recalibration(instance_id)
            self.state.lake.upsert_state(
                instance_id,
                recal.status,
                recal.base_budget_usd,
                recal.current_budget_usd,
                recal.consecutive_losses,
                recal.budget_multiplier,
                consecutive_low_pf_days=recal.consecutive_low_pf_days,
                shadow_trades_count=recal.shadow_trades_count,
                shadow_wins=recal.shadow_wins,
                last_eod_date=recal.last_eod_date,
                quarantined_at=recal.quarantined_at,
                last_recalibrated_at=recal.last_recalibrated_at,
                retired_at=recal.retired_at,
            )
        except Exception as exc:
            self.state.bus.emit("warn", "AcademyLearn", f"recalibration stamp failed: {exc}", instance_id)
        base["validation_status"] = "promoted"
        base["confidence"] = "holdout"
        base["evidence"]["finding"] = "challenger beat champion on the untouched holdout"
        self.state.bus.emit(
            "info",
            "AcademyLearn",
            f"promoted paper challenger {challenger['id']} for {instance_id}; champion params unchanged",
            instance_id,
        )
        return self._store(base)

    def _store(self, record: Dict[str, Any]) -> Dict[str, Any]:
        self.state.lake.save_academy_finding(record)
        return {
            "id": record["id"],
            "instanceId": record["instance_id"],
            "strategyVersion": record["strategy_version"],
            "validationStatus": record["validation_status"],
            "challengerId": record.get("challenger_id"),
            "limitations": record.get("limitations"),
            "proposedParams": record.get("proposed_params") or {},
            "comparison": record.get("comparison") or {},
            "evidence": record.get("evidence") or {},
            "dataSource": record.get("data_source"),
            "candleCount": record.get("candle_count"),
        }
