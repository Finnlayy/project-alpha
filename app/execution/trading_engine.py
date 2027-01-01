# TradingEngine._lock (RLock) is held across instance start, resume, and loop start.
"""
Live trading engine — the real loop.

For each running instance (a strategy on a symbol):
  1. refresh candles (live Kraken OHLC REST when reachable, else cached lake)
  2. evaluate the REAL strategy on the last closed bar
  3. gate: M8 state (budget multiplier) + TradeChurnGuard + fee hurdle
  4. size: LeverageEngine (paper or live queue)
  5. execute:
       PAPER -> deterministic fill at live mark price ± slippage
       LIVE  -> real Kraken Spot/Futures order (only with credentials and
                EXECUTION_MODE=live; optional Telegram 2FA challenge)
  6. persist: trades/instances/state/vault into DuckDB; emit real events
  7. on close: AutopsyProcessor zones + M8 budget update + vault profit sweep

No synthetic data anywhere: if there is no live mark, the instance idles and
reports 'waiting_for_market_data' — it never invents prices.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from app.config import Settings
from app.execution.AutopsyProcessor import build_full_trade_autopsy, classify_autopsy_zone
from app.execution.FeeEngine import FeeEngine
from app.execution.LeverageEngine import LeverageEngine
from app.execution.M8StateEngine import M8StateEngine, StrategyState
from app.execution.TradeChurnGuard import ChurnGuardConfig, TradeChurnGuard
from app.execution.order_ticket import (
    KrakenPairSpecs,
    OrderIntent,
    build_ticket,
    order_userref,
    ticket_summary,
)
from app.kraken.spot_client import KrakenError, KrakenSpotClient
from app.logbus import LogBus
from app.storage.lake import DataLake
from app.execution.cross_book_paper import flatten_cross_book, start_cross_book_paper, tick_cross_book
from app.strategies.base import Strategy
from app.strategies.cross_book_kraken_spot_pro_paper import STRATEGY_NAME, CrossBookStateError
from app.strategies.registry import get_strategy

logger = logging.getLogger("app.execution.engine")


def _strategy_version(instance_id: str, params: Dict[str, Any]) -> str:
    payload = json.dumps({"id": instance_id, "params": params or {}}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]

MARKET_TYPES = {"SPOT", "PERP"}


class InstanceRuntime:
    def __init__(self, spec: Dict[str, Any]):
        # market_type is not its own column. The existing PERP/SPOT flag lives on
        # the instance spec; params_json is the store the strategy API already writes.
        if spec.get("market_type") not in MARKET_TYPES:
            raw_params = spec.get("params") or {}
            mt = str(raw_params.get("market_type") or raw_params.get("marketType") or "").upper()
            if mt in MARKET_TYPES:
                spec["market_type"] = mt
        self.spec = spec  # full instance row from the lake
        program = None
        raw_program = spec.get("program_json") or spec.get("program")
        if raw_program:
            program = json.loads(raw_program) if isinstance(raw_program, str) else raw_program
        if program:
            # A compiled twin: the decision logic was read out of its source repo.
            from app.agents.compiled import CompiledTwin

            self.strategy: Strategy = CompiledTwin(program)
            self.params = dict(self.strategy.clamp_genes({}))
        else:
            self.strategy = get_strategy(spec["strategy_type"])
            self.params = self.strategy.clamp_genes(dict(spec.get("params", {})))
        self.state = StrategyState(
            strategy_id=spec["id"],
            status="ACTIVE",
            base_budget_usd=spec.get("base_budget_usd") or 100.0,
            current_budget_usd=spec.get("current_budget_usd") or (spec.get("base_budget_usd") or 100.0),
            budget_multiplier=1.0,
        )
        self.churn = TradeChurnGuard(ChurnGuardConfig())
        self.position: Optional[Dict[str, Any]] = None
        self.last_signal: Dict[str, Any] = {}
        self.last_tick: Optional[float] = None
        self.last_mark: Optional[float] = None
        self.last_error: Optional[str] = None
        self.waiting = False
        self.last_ticket: Optional[Dict[str, Any]] = None
        self.last_ticket_at: Optional[float] = None
        self.blocked_orders: int = 0
        self.loop_started = False
        self._first_tick_logged = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None


class TradingEngine:
    def __init__(self, settings: Settings, lake: DataLake, bus: LogBus):
        self.settings = settings
        self.lake = lake
        self.bus = bus
        self.spot = KrakenSpotClient(settings)
        self.fee_engine = FeeEngine()
        self.leverage_engine = LeverageEngine(max_allowed_leverage=10.0)
        self.m8 = M8StateEngine(redis_client=None)
        self.pair_specs = KrakenPairSpecs(self.spot)
        self.instances: Dict[str, InstanceRuntime] = {}
        # RLock: routes and these methods nest, and no holder awaits while it is held.
        self._lock = threading.RLock()
        self._ws_service = None  # injected by the app if available
        self._futures = None
        self._cross_book_contract_sizes: Dict[str, Any] = {}

    # ------------------------------------------------------------- ws inject
    def set_ws_service(self, service) -> None:
        self._ws_service = service

    # -------------------------------------------------------------- lifecycle
    def load(self) -> None:
        """Restore instances + M8 states from the lake."""
        for row in self.lake.list_instances(include_stopped=False):
            self._restore_instance(row)
        if self.m8.states:
            from app.execution.eod import run_eod_evaluation

            run_eod_evaluation(self.m8, self.lake, self.bus, engine=self)
        self.bus.emit("info", "TradingEngine", f"restored {len(self.instances)} instances from lake")

    def _restore_instance(self, row: Dict[str, Any]) -> InstanceRuntime:
        rt = InstanceRuntime(row)
        st = self.lake.fetch_state(row["id"])
        if st:
            rt.state.status = st["status"]
            rt.state.current_budget_usd = st["current_budget_usd"]
            rt.state.base_budget_usd = st["base_budget_usd"]
            rt.state.consecutive_losses = st.get("consecutive_losses") or 0
            rt.state.budget_multiplier = st["budget_multiplier"]
            rt.state.consecutive_low_pf_days = st.get("consecutive_low_pf_days") or 0
            rt.state.shadow_trades_count = st.get("shadow_trades_count") or 0
            rt.state.shadow_wins = st.get("shadow_wins") or 0
            rt.state.last_eod_date = st.get("last_eod_date")
            rt.state.quarantined_at = st.get("quarantined_at")
            rt.state.last_recalibrated_at = st.get("last_recalibrated_at")
            rt.state.retired_at = st.get("retired_at")
            if not self.lake.get_strategy_budget(row["id"]):
                self.lake.sync_strategy_budget(
                    row["id"],
                    status=rt.state.status,
                    base_budget=rt.state.base_budget_usd,
                    current_budget=rt.state.current_budget_usd,
                    multiplier=rt.state.budget_multiplier,
                    consecutive_losses=rt.state.consecutive_losses,
                    consecutive_low_pf_days=rt.state.consecutive_low_pf_days,
                    last_eod_date=rt.state.last_eod_date,
                    quarantined_at=rt.state.quarantined_at,
                    last_recalibrated_at=rt.state.last_recalibrated_at,
                    retired_at=rt.state.retired_at,
                )
        self.m8.states[row["id"]] = rt.state
        challenge = self.lake.get_active_prop_challenge()
        if challenge and challenge["state"].get("instanceId") == row["id"]:
            saved_position = challenge["state"].get("openPositionDetails")
            if isinstance(saved_position, dict):
                rt.position = saved_position
        with self._lock:
            self.instances[row["id"]] = rt
        if row["status"] == "active" and rt.state.status != "RETIRED":
            self._start_loop(rt)
        return rt

    def start_instance(
        self,
        strategy_type: str,
        name: str,
        symbol: str,
        interval_min: int,
        params: Dict[str, Any],
        mode: Optional[str] = None,
        genome_source: str = "",
        initial_balance: Optional[float] = None,
        program: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        # Compiled twins carry a program and are not a registry class.
        strategy = None if program or strategy_type == "COMPILED_TWIN" else get_strategy(strategy_type)
        if strategy is not None and getattr(strategy, "paper_only", False):
            if strategy.name != STRATEGY_NAME or not getattr(strategy, "book_worker", False):
                raise CrossBookStateError("paper-only strategy is not the cross-book paper worker")
            return start_cross_book_paper(
                self,
                name=name,
                symbol=symbol,
                interval_min=interval_min,
                params=params,
                mode=mode,
                genome_source=genome_source,
                initial_balance=initial_balance,
            )
        mode = mode or self.settings.execution_mode
        if mode not in ("paper", "live"):
            mode = "paper"
        if mode == "live" and not (self.settings.spot.configured or self.settings.futures.configured):
            raise KrakenError("live mode requires Kraken credentials")
        with self._lock:
            return self._start_instance_locked(
                strategy_type, name, symbol, interval_min, params, mode, genome_source, initial_balance, program,
            )

    def _start_instance_locked(
        self,
        strategy_type: str,
        name: str,
        symbol: str,
        interval_min: int,
        params: Dict[str, Any],
        mode: str,
        genome_source: str,
        initial_balance: Optional[float],
        program: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return self._commit_new_instance(
            strategy_type=strategy_type,
            name=name,
            symbol=symbol,
            interval_min=interval_min,
            params=params,
            mode=mode,
            genome_source=genome_source,
            initial_balance=initial_balance,
            program=program,
        )

    def _commit_new_instance(
        self,
        strategy_type: str,
        name: str,
        symbol: str,
        interval_min: int,
        params: Dict[str, Any],
        mode: str,
        genome_source: str = "",
        initial_balance: Optional[float] = None,
        program: Optional[Dict[str, Any]] = None,
        description: str = "",
    ) -> Dict[str, Any]:
        inst_id = f"{strategy_type[:4].upper()}-{symbol.replace('/', '')}-{int(time.time() * 1000) % 10**10}".lower()
        row = {
            "id": inst_id,
            "strategy_type": strategy_type,
            "name": name,
            "symbol": symbol,
            "interval_min": interval_min,
            "mode": mode,
            "status": "active",
            "params": params,
            "created_at": int(time.time() * 1000),
            "initial_balance": initial_balance or self.settings.base_budget_usd,
            "genome_source": genome_source,
            "description": description,
        }
        if program:
            # the compiled rule program runs this instance instead of a registry class
            row["strategy_type"] = row["strategy_type"] or "COMPILED_TWIN"
            row["program"] = program
        self.lake.upsert_instance(row)
        self.lake.upsert_state(inst_id, "ACTIVE", row["initial_balance"], row["initial_balance"], 0, 1.0)
        self._restore_instance(row)
        self.bus.emit("info", "TradingEngine", f"instance started: {name} ({strategy_type} on {symbol}, {mode})", inst_id)
        return row

    def stop_instance(self, instance_id: str, reason: str = "MANUAL_STOP") -> Optional[Dict[str, Any]]:
        with self._lock:
            rt = self.instances.get(instance_id)
        if not rt:
            return None
        self._stop_loop(rt)
        # close any open paper position at last mark
        self._close_position(rt, "INSTANCE_STOP", force=True)
        self.lake.set_instance_status(instance_id, "stopped", reason)
        self.bus.emit("warn", "TradingEngine", f"instance stopped: {instance_id} ({reason})", instance_id)
        return self.lake.get_instance(instance_id)

    def toggle_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._toggle_instance_locked(instance_id)

    def _toggle_instance_locked(self, instance_id: str) -> Optional[Dict[str, Any]]:
        row = self.lake.get_instance(instance_id)
        if not row:
            return None
        with self._lock:
            rt = self.instances.get(instance_id)
        if row["status"] in ("active",) :
            self.stop_instance(instance_id, "PAUSED_BY_USER")
            self.lake.set_instance_status(instance_id, "paused", "PAUSED_BY_USER")
            if rt:
                rt.state.status = "QUARANTINED" if rt.state.status == "QUARANTINED" else rt.state.status
            return self.lake.get_instance(instance_id)
        # paused/stopped -> resume (as active, unless M8 RETIRED terminal)
        if rt and rt.state.status == "RETIRED":
            self.bus.emit("warn", "M8Retired", f"refusing to reactivate RETIRED instance {instance_id}", instance_id)
            return row
        self.lake.set_instance_status(instance_id, "active")
        with self._lock:
            rt = self.instances.get(instance_id) or self._restore_instance(self.lake.get_instance(instance_id))
        if rt.state.status == "RETIRED":
            self.lake.set_instance_status(instance_id, "stopped", "M8_RETIRED")
            return self.lake.get_instance(instance_id)
        self._start_loop(rt)
        return self.lake.get_instance(instance_id)

    def resume_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        """Idempotent resume: starting an already-active instance is a no-op."""
        with self._lock:
            return self._resume_instance_locked(instance_id)

    def _resume_instance_locked(self, instance_id: str) -> Optional[Dict[str, Any]]:
        row = self.lake.get_instance(instance_id)
        if not row:
            return None
        if row["status"] == "active":
            with self._lock:
                rt = self.instances.get(instance_id)
            if rt and rt.loop_started:
                return row
            # status says active but no live loop (e.g. after a restart) -> start it
            if rt:
                self._start_loop(rt)
                return self.lake.get_instance(instance_id)
        return self.toggle_instance(instance_id)

    def pause_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        """Idempotent pause: pausing an already-paused/stopped instance is a no-op."""
        row = self.lake.get_instance(instance_id)
        if not row:
            return None
        if row["status"] != "active":
            return row
        self.stop_instance(instance_id, "PAUSED_BY_USER")
        self.lake.set_instance_status(instance_id, "paused", "PAUSED_BY_USER")
        return self.lake.get_instance(instance_id)

    def cancel_all(self) -> Dict[str, Any]:
        stopped = []
        with self._lock:
            ids = list(self.instances.keys())
        for iid in ids:
            self.stop_instance(iid, "CANCEL_ALL")
            stopped.append(iid)
        # real cancel of live orders (both venues)
        live_errors = []
        if self.settings.spot.configured:
            try:
                self.spot.cancel_all()
            except KrakenError as e:
                live_errors.append(f"spot: {e}")
        if self.settings.futures.configured:
            try:
                from app.kraken.futures_client import KrakenFuturesClient

                KrakenFuturesClient(self.settings).cancel_all_orders()
            except KrakenError as e:
                live_errors.append(f"futures: {e}")
        self.bus.emit("warn", "Emergency", f"cancel-all: {len(stopped)} instances stopped; live order cancel attempted" + (f" ({'; '.join(live_errors)})" if live_errors else ""))
        return {"ok": True, "stoppedInstances": stopped, "liveErrors": live_errors}

    def _start_loop(self, rt: InstanceRuntime) -> None:
        with self._lock:
            if rt.loop_started:
                return
            rt.loop_started = True
            rt._stop.clear()
            rt._thread = threading.Thread(target=self._loop, args=(rt,), name=f"inst-{rt.spec['id']}", daemon=True)
            rt._thread.start()

    def _stop_loop(self, rt: InstanceRuntime) -> None:
        rt._stop.set()
        rt.loop_started = False

    # ----------------------------------------------------------------- loop
    def _loop(self, rt: InstanceRuntime) -> None:
        spec = rt.spec
        interval_s = max(self.settings.min_poll_seconds, spec["interval_min"] * 60 / 4.0)
        self.bus.emit("info", "Scheduler", f"loop started for {spec['id']} (poll every {interval_s:.0f}s)", spec["id"])
        while not rt._stop.is_set():
            try:
                self._tick(rt)
                if not rt._first_tick_logged and not rt.waiting:
                    rt._first_tick_logged = True
                    self.bus.emit(
                        "info",
                        "Scheduler",
                        f"first tick completed for {spec['id']} ({spec['symbol']}, mark={rt.last_mark}, signal={rt.last_signal.get('target', 0)})",
                        spec["id"],
                    )
            except Exception as e:  # noqa: BLE001
                rt.last_error = str(e)
                self.bus.emit("error", "Scheduler", f"{spec['id']}: {str(e)[:300]}", spec["id"])
            rt._stop.wait(interval_s)
        self.bus.emit("info", "Scheduler", f"loop stopped for {spec['id']}", spec["id"])

    # ---------------------------------------------------------------- tick
    def _candles(self, rt: InstanceRuntime) -> List[Dict[str, Any]]:
        symbol = rt.spec["symbol"]
        iv = int(rt.spec["interval_min"])
        # Offline replay (candle_override) is the ONLY substitute for live data:
        # Kraken's OHLC is unreachable from a sandbox, so recorded/fixture bars
        # are served here while every downstream step stays production code.
        override = getattr(rt, "candle_override", None)
        if override:
            return override[-400:]
        # 1) live REST (authoritative)
        # Kraken envelope: {"error": [], "result": {<pair>: [[t,o,h,l,c,vwap,vol,count],...], "last": ...}}
        try:
            payload = self.spot.ohlc(KrakenSpotClient.pair_to_native(symbol), iv)
            result = (payload or {}).get("result") or {}
            natives = [k for k in result.keys() if k != "last"]
            if natives:
                native = natives[0]
                rows = [
                    {"time": int(r[0]), "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]), "volume": float(r[6]) if len(r) > 6 else 0.0}
                    for r in result[native]
                ]
                self.lake.upsert_candles(symbol, iv, rows[-400:])
                if rows:
                    return rows[-400:]
        except KrakenError as e:
            rt.last_error = f"ohlc: {str(e)[:160]}"
        # 2) fallback: cached lake candles (clearly marked stale by UI via last_mark age)
        cached = self.lake.fetch_candles(symbol, iv, limit=400)
        if cached:
            return cached
        return []

    def _mark(self, rt: InstanceRuntime, candles: List[Dict[str, Any]]) -> Optional[float]:
        """Price the fill and the stop/target are judged against.

        Live mode keeps the websocket tick, then the last bar. Paper mode uses
        that tick only while the bar the strategy just scored is still the
        current interval. Stop and take-profit are computed from that bar's
        close; filling a historical or fixture bar at today's tick puts the
        target on the wrong side of the entry.
        """
        ws_mark = self._ws_service.get_mark_price(rt.spec["symbol"]) if self._ws_service else None
        close = float(candles[-1]["close"]) if candles else None
        if rt.spec.get("mode") == "live":
            return ws_mark or close
        if close is None:
            return ws_mark
        if not ws_mark:
            return close
        interval_s = max(60, int(rt.spec.get("interval_min") or 1) * 60)
        bar_time = int(candles[-1].get("time") or 0)
        # bar open-time is current if now is within this interval or the one
        # that just closed (the last printed bar, before the next one exists)
        if bar_time > 0 and (time.time() - bar_time) <= 2 * interval_s:
            return ws_mark
        return close

    def _tick(self, rt: InstanceRuntime) -> None:
        if getattr(rt.strategy, "book_worker", False):
            tick_cross_book(self, rt)
            return
        spec = rt.spec
        candles = self._candles(rt)
        if len(candles) < max(60, rt.strategy.min_bars):
            rt.waiting = True
            rt.last_error = f"insufficient data ({len(candles)} bars)"
            # Without this the UI showed an agent sitting at "0 trades" with no
            # explanation: a worker starved of candles was indistinguishable
            # from one that was evaluating and simply finding no setup.
            self._emit_blocked(rt, f"waiting for data ({len(candles)} bars, needs {max(60, rt.strategy.min_bars)})")
            return
        rt.waiting = False

        mark = self._mark(rt, candles)
        if not mark:
            rt.waiting = True
            rt.last_error = "no live mark available"
            self._emit_blocked(rt, "no live mark available")
            return
        rt.last_mark = mark
        rt.last_tick = time.time()

        # manage open position: stop/TP checked against live mark
        if rt.position:
            self._check_position_exits(rt, mark)
            self._update_mfe_mae(rt, mark)

        if len(candles) < rt.strategy.min_bars + 1:
            return
        ctx = self._context(rt, candles, len(candles) - 1)
        decision = rt.strategy.on_bar(ctx, rt.params)
        rt.last_signal = {**decision, "mark": mark, "at": time.time()}
        target = max(-1.0, min(1.0, float(decision.get("target", 0.0))))

        if rt.position is None and abs(target) >= 0.05:
            self._open_position(rt, target, decision, mark, candles)
        elif rt.position is not None:
            is_long = rt.position["side"] == "long"
            # explicit rule exit (compiled twins signal exits with target=0 + exit_side)
            exit_side = decision.get("exit_side")
            if exit_side in ("long", "short") and ((exit_side == "long") == is_long):
                self._close_position(rt, "RULE_EXIT", mark=mark)
            elif abs(target) >= 0.05 and (target > 0) != is_long:
                self._close_position(rt, "SIGNAL_REVERSAL", force=True)
                self._open_position(rt, target, decision, mark, candles)

        # A fill, or a bar with nothing to enter, ends the idle state so the
        # next distinct rejection is announced again. A repeated rejection
        # leaves _blocked_reason set and _emit_blocked stays quiet.
        if rt.position is not None or abs(target) < 0.05:
            rt._blocked_reason = None

    def _emit_blocked(self, rt: InstanceRuntime, reason: str) -> None:
        """Say why a worker is idle — once per distinct reason, not every tick."""
        if getattr(rt, "_blocked_reason", None) == reason:
            return
        rt._blocked_reason = reason
        self.bus.emit("warn", "Scheduler", f"{rt.spec['id']} idle: {reason}", rt.spec["id"])

    # -------------------------------------------------------------- context
    def _context(self, rt: InstanceRuntime, candles: List[Dict[str, Any]], i: int):
        import numpy as np

        from app.quant import indicators as ta

        opens = np.array([c["open"] for c in candles], dtype=float)
        highs = np.array([c["high"] for c in candles], dtype=float)
        lows = np.array([c["low"] for c in candles], dtype=float)
        closes = np.array([c["close"] for c in candles], dtype=float)
        vols = np.array([c.get("volume", 0.0) for c in candles], dtype=float)
        times = np.array([c["time"] for c in candles], dtype=float)
        from app.strategies.base import StrategyContext

        p = rt.strategy.indicator_periods(rt.params)
        needs = getattr(rt.strategy, "context_needs", lambda: {"fast", "slow", "rsi", "atr"})()
        nan = np.full(len(closes), np.nan)
        cache = StrategyContext(
            opens, highs, lows, closes, vols, times,
            ema_fast=ta.ema(closes, p["fast"]) if "fast" in needs else nan,
            ema_slow=ta.ema(closes, p["slow"]) if "slow" in needs else nan,
            rsi=ta.rsi(closes, p["rsi"]) if "rsi" in needs else nan,
            atr=ta.atr(highs, lows, closes, p["atr"]) if "atr" in needs else nan,
            bar_minutes=int(rt.spec["interval_min"]),
        )
        return cache.at(i)

    # ------------------------------------------------------------- positions
    def _open_position(self, rt: InstanceRuntime, target: float, decision: Dict[str, Any], mark: float, candles: List[Dict[str, Any]]) -> None:
        spec = rt.spec
        iid = spec["id"]

        # --- M8 gate ---
        if rt.state.status in ("QUARANTINED", "RETIRED"):
            rt.last_error = f"M8 {rt.state.status} — no new entries"
            self.bus.emit("warn", "M8Gate", f"entry blocked ({rt.state.status.lower()}) for {iid}", iid)
            return
        multiplier = rt.state.budget_multiplier
        side = "long" if target > 0 else "short"

        # --- churn guard + fee hurdle (target = TP if set, else 1x stop distance) ---
        stop_price = float(decision.get("stop") or mark * (0.97 if side == "long" else 1.03))
        target_price = float(decision.get("take_profit") or mark + (mark - stop_price))
        # the hurdle is judged against the fee actually charged on this account
        entry_ok, entry_reason = rt.churn.validate_entry_signal(iid, mark, target_price, self.settings.fee_rate)
        if not entry_ok:
            rt.last_error = f"churn guard: {entry_reason}"
            self.bus.emit("warn", "ChurnGuard", f"entry rejected for {iid}: {entry_reason}", iid)
            return

        sizing = self.leverage_engine.calculate_sizing(
            market_type="PERP" if spec.get("market_type") == "PERP" else "SPOT",
            execution_queue=spec["mode"].upper(),
            direction=side.upper(),
            current_budget_usd=rt.state.current_budget_usd,
            budget_multiplier=multiplier,
            entry_price=mark,
            stop_loss_price=float(decision.get("stop") or mark * (0.97 if side == "long" else 1.03)),
            base_leverage=float(rt.params.get("leverage", 1.0)),
            risk_fraction_per_trade=abs(target),
        )
        if not sizing.is_safe:
            reason = sizing.rejection_reason or "sizing rejected"
            rt.last_error = f"sizing rejected: {reason}"
            self.bus.emit("warn", "LeverageEngine", f"{iid}: {reason}", iid)
            self._emit_blocked(rt, f"signal rejected ({reason})")
            return
        if sizing.quantity_contracts <= 0:
            rt.last_error = "sizing produced zero quantity"
            self._emit_blocked(rt, "signal rejected (sizing produced zero quantity)")
            return

        slip = 2.0 / 10_000.0
        fill = mark * (1 + slip) if side == "long" else mark * (1 - slip)

        # --- exchange conformance: identical for paper and live -------------
        # The paper run produces the exact order that WOULD be signed and sent;
        # if the ticket is not valid the order does not exist in either queue.
        ticket, intent, summary = self._build_ticket(rt, side, "open", sizing.quantity_contracts, mark, fill)
        rt.last_ticket = summary
        rt.last_ticket_at = time.time()
        self._record_ticket(rt, summary)
        if not ticket.ok:
            rt.blocked_orders += 1
            rt.last_error = "order blocked: " + "; ".join(ticket.errors)
            self.bus.emit(
                "error", "OrderTicket",
                f"{iid}: order BLOCKED before transmission — {'; '.join(ticket.errors)}",
                iid,
            )
            return
        for warning in ticket.warnings:
            self.bus.emit("warn", "OrderTicket", f"{iid}: {warning}", iid)

        # one fee model for both modes: the account's real maker tier
        fee = round(ticket.notional_usd * self.settings.fee_rate, 6)
        notional = ticket.notional_usd

        rt.position = {
            "id": f"pos-{uuid.uuid4().hex[:10]}",
            "side": side,
            "entry_mark": mark,
            "entry_price": ticket.price,
            "amount": ticket.volume,
            "notional_usd": notional,
            "fee_usd": fee,
            "funding_usd": 0.0,
            "mfe": 0.0,
            "mae": 0.0,
            "entry_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "entry_epoch": time.time(),
            "stop_price": decision.get("stop"),
            "take_profit_price": decision.get("take_profit"),
            "params": dict(rt.params),
            "order_ticket": summary,
            "order_id": None,
            "show_leverage": sizing.leverage,
            "show_signals": decision.get("trigger_indicators") or (),
        }
        self.bus.emit(
            "trade", "Execution",
            f"OPEN {side.upper()} {rt.strategy.name} {spec['symbol']} qty={ticket.volume} @ {ticket.price} "
            f"(mark {mark:.4f}, fee {fee:.4f}, {spec['mode']}, ticket={'VALID' if ticket.ok else 'BLOCKED'})",
            iid,
        )

        # LIVE mode: place the real order (best-effort; paper position stays source of truth for PnL)
        if spec["mode"] == "live":
            self._place_live_order(rt, "open", sizing, summary)

    # ------------------------------------------------------- order tickets
    def _build_ticket(self, rt: InstanceRuntime, side: str, action: str, quantity: float,
                      mark: float, fill: float) -> tuple:
        """Broker ticket for the order this decision produced (paper or live)."""
        intent = OrderIntent(
            instance_id=rt.spec["id"],
            symbol=rt.spec["symbol"],
            side="buy" if side == "long" else "sell",
            action=action,
            quantity=quantity,
            mark_price=mark,
            expected_fill=fill,
            stop_price=(rt.position or {}).get("stop_price") if action == "close" else None,
            take_profit_price=None,
            mode=rt.spec["mode"],
            reason="SIGNAL" if action == "open" else "EXIT",
        )
        intent.market_type = "PERP" if rt.spec.get("market_type") == "PERP" else "SPOT"
        pair_spec = self.pair_specs.get(rt.spec["symbol"])
        ticket = build_ticket(intent, pair_spec)
        # one userref, minted once: the ticket, the wire request and the lake row
        # must all carry the same value or reconciliation is impossible
        ticket.userref = order_userref(f"{rt.spec['id']}-{action}-{time.time_ns()}")
        return ticket, intent, ticket_summary(ticket, intent)

    def _record_ticket(self, rt: InstanceRuntime, summary: Dict[str, Any]) -> None:
        """Persist the ticket so a paper run is auditable line by line."""
        pos = rt.position
        if pos is not None:
            pos["order_ticket"] = summary
        user_id = f"{rt.spec['id']}-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        try:
            self.lake.add_order_ticket(user_id, rt.spec["id"], rt.spec["mode"], summary)
        except Exception as exc:  # noqa: BLE001 - never let bookkeeping kill the loop
            self.bus.emit("warn", "OrderTicket", f"{rt.spec['id']}: ticket not persisted ({exc})", rt.spec["id"])

    def _check_position_exits(self, rt: InstanceRuntime, mark: float) -> None:
        pos = rt.position
        if not pos:
            return
        if pos["side"] == "long":
            if pos.get("stop_price") and mark <= pos["stop_price"]:
                self._close_position(rt, "STOP_LOSS", mark=mark)
            elif pos.get("take_profit_price") and mark >= pos["take_profit_price"]:
                self._close_position(rt, "TAKE_PROFIT", mark=mark)
        else:
            if pos.get("stop_price") and mark >= pos["stop_price"]:
                self._close_position(rt, "STOP_LOSS", mark=mark)
            elif pos.get("take_profit_price") and mark <= pos["take_profit_price"]:
                self._close_position(rt, "TAKE_PROFIT", mark=mark)

    def _update_mfe_mae(self, rt: InstanceRuntime, mark: float) -> None:
        pos = rt.position
        if not pos:
            return
        if pos["side"] == "long":
            pos["mfe"] = max(pos["mfe"], (mark - pos["entry_price"]) / pos["entry_price"] * 100.0)
            pos["mae"] = min(pos["mae"], (mark - pos["entry_price"]) / pos["entry_price"] * 100.0)
        else:
            pos["mfe"] = max(pos["mfe"], (pos["entry_price"] - mark) / pos["entry_price"] * 100.0)
            pos["mae"] = min(pos["mae"], (pos["entry_price"] - mark) / pos["entry_price"] * 100.0)

    def _close_position(self, rt: InstanceRuntime, reason: str, force: bool = False, mark: Optional[float] = None) -> None:
        pos = rt.position
        if not pos:
            return
        if pos.get("kind") == "cross_book":
            flatten_cross_book(self, rt, reason)
            return
        iid = rt.spec["id"]
        exit_mark = mark or rt.last_mark or pos["entry_mark"]
        # finalize MFE/MAE against the exit mark (a tick may have moved price)
        if pos["side"] == "long":
            pos["mfe"] = max(pos["mfe"], (exit_mark - pos["entry_price"]) / pos["entry_price"] * 100.0)
            pos["mae"] = min(pos["mae"], (exit_mark - pos["entry_price"]) / pos["entry_price"] * 100.0)
        else:
            pos["mfe"] = max(pos["mfe"], (pos["entry_price"] - exit_mark) / pos["entry_price"] * 100.0)
            pos["mae"] = min(pos["mae"], (pos["entry_price"] - exit_mark) / pos["entry_price"] * 100.0)
        slip = 2.0 / 10_000.0
        exit_fill = exit_mark * (1 - slip) if pos["side"] == "long" else exit_mark * (1 + slip)

        # --- closing ticket: same conformance gate as the entry ---------------
        close_side = "sell" if pos["side"] == "long" else "buy"
        c_ticket, c_intent, c_summary = self._build_ticket(
            rt, close_side, "close", pos["amount"], exit_mark, exit_fill
        )
        rt.last_ticket = c_summary
        rt.last_ticket_at = time.time()
        self._record_ticket(rt, c_summary)
        if not c_ticket.ok:
            rt.blocked_orders += 1
            rt.last_error = "close blocked: " + "; ".join(c_ticket.errors)
            self.bus.emit(
                "error", "OrderTicket",
                f"{iid}: CLOSE {reason} BLOCKED before transmission — {'; '.join(c_ticket.errors)}",
                iid,
            )
            return
        exit_fill = c_ticket.price
        exit_amount = c_ticket.volume

        direction = 1 if pos["side"] == "long" else -1
        gross = (exit_fill - pos["entry_price"]) * exit_amount * direction
        fee = round(c_ticket.notional_usd * self.settings.fee_rate, 6)
        net = gross - fee - pos.get("funding_usd", 0.0)

        # MFE/MAE based R-multiples + autopsy zone (real math)
        stop_dist_pct = 2.0  # fallback when no stop stored
        if pos.get("stop_price"):
            stop_dist_pct = abs(pos["entry_price"] - pos["stop_price"]) / pos["entry_price"] * 100.0
        pnl_pct = (exit_fill - pos["entry_price"]) / pos["entry_price"] * 100.0 * direction
        mfe_pct = pos["mfe"]
        mae_pct = pos["mae"]
        r_multiple, capture_ratio, zone = self._autopsy(pnl_pct, mfe_pct, mae_pct, stop_dist_pct, reason)

        trade = {
            "id": pos["id"],
            "instance_id": iid,
            "strategy_id": rt.spec["name"],
            "mode": rt.spec["mode"],
            "pair": rt.spec["symbol"],
            "side": pos["side"],
            "entry_time": pos["entry_time"],
            "exit_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "ts_open": int(pos["entry_epoch"] * 1000),
            "ts_close": int(time.time() * 1000),
            "entry_price": pos["entry_price"],
            "exit_price": exit_fill,
            "amount": exit_amount,
            "notional_usd": c_ticket.notional_usd,
            "fee_usd": fee,
            "funding_usd": pos.get("funding_usd", 0.0),
            "gross_pnl": gross,
            "net_pnl": net,
            "mfe_pct": mfe_pct,
            "mae_pct": mae_pct,
            "exit_reason": reason,
            "r_multiple": r_multiple,
            "zone": zone,
            "strategy_version": _strategy_version(iid, rt.params),
        }
        self.lake.add_trade(trade)
        rt.churn.record_trade_close(iid, time.time() - pos["entry_epoch"], net)

        # M8 state update (budget recovery / throttle / quarantine)
        st = self.m8.states[iid]
        prev_status = st.status
        prev_budget = st.current_budget_usd
        new_state = self._run_async(self.m8.update_post_trade_state(iid, net, trade["id"]))
        if new_state:
            st.status = new_state.get("status", st.status)
            st.current_budget_usd = float(new_state.get("current_budget_usd", st.current_budget_usd))
            st.budget_multiplier = float(new_state.get("budget_multiplier", st.budget_multiplier))
            st.consecutive_losses = int(new_state.get("consecutive_losses", st.consecutive_losses))
            st.shadow_trades_count = int(new_state.get("shadow_trades_count", st.shadow_trades_count))
            st.shadow_wins = int(new_state.get("shadow_wins", st.shadow_wins))
            st.quarantined_at = new_state.get("quarantined_at", st.quarantined_at)
        self.lake.upsert_state(
            iid,
            st.status,
            st.base_budget_usd,
            st.current_budget_usd,
            st.consecutive_losses,
            st.budget_multiplier,
            consecutive_low_pf_days=st.consecutive_low_pf_days,
            shadow_trades_count=st.shadow_trades_count,
            shadow_wins=st.shadow_wins,
            last_eod_date=st.last_eod_date,
            quarantined_at=st.quarantined_at,
            last_recalibrated_at=st.last_recalibrated_at,
            retired_at=st.retired_at,
        )

        # vault profit sweep (blueprint v1.2.0): profit above what was retained to refill base -> vault ledger
        sweep = 0.0
        if net > 0.0 and prev_status not in ("QUARANTINED", "RETIRED"):
            retained = max(0.0, st.current_budget_usd - prev_budget)
            sweep = max(0.0, round(net - retained, 6))
            if sweep > 0.0:
                self.lake.sweep_vault(f"sweep-{trade['id']}", iid, sweep, st.current_budget_usd)

        rt.position = None
        self.bus.emit(
            "trade",
            "Execution",
            f"CLOSE {reason} {rt.strategy.name} {rt.spec['symbol']} @ {exit_fill:.4f} net={net:+.2f} USD (R={r_multiple:.2f}, zone={zone}, budget={st.current_budget_usd:.2f}/{st.base_budget_usd:.2f}, {st.status}, sweep={sweep:.2f})",
            iid,
        )

        if rt.spec["mode"] == "live":
            self._place_live_order(rt, "close", None, c_summary)

    @staticmethod
    def _autopsy(pnl_pct: float, mfe_pct: float, mae_pct: float, stop_dist_pct: float, exit_reason: str):
        if stop_dist_pct <= 0:
            stop_dist_pct = 2.0
        pnl_r = pnl_pct / stop_dist_pct
        mfe_r = mfe_pct / stop_dist_pct
        capture = pnl_r / mfe_r if (pnl_r > 0 and mfe_r > 0) else 0.0
        zone = classify_autopsy_zone(pnl_r, mfe_r, exit_reason, capture)
        return pnl_r, capture, zone

    @staticmethod
    def _run_async(coro):
        """Run an M8 coroutine from sync code, whatever context we are in.

        The engine is called both from its own scheduler thread and from sync
        paths inside async FastAPI handlers. ``new_event_loop().run_until_complete``
        raises "Cannot run the event loop while another loop is running" in the
        latter case, which used to abort a trade close halfway through (trade
        written, M8 state never updated). Running the coroutine on a throwaway
        thread with its own loop works from any context.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    # ---------------------------------------------------------------- live
    def _place_live_order(self, rt: InstanceRuntime, action: str, sizing: Optional[Any],
                          summary: Optional[Dict[str, Any]] = None) -> None:
        """Place the REAL Kraken order for live instances. Failures are logged;
        the paper shadow position keeps running as the source of truth.

        Routing: market_type == "PERP" -> Kraken Futures sendorder,
        otherwise -> Kraken Spot AddOrder (post-only limit).
        """
        from app.kraken.futures_client import KrakenFuturesClient

        spec = rt.spec
        is_perp = spec.get("market_type") == "PERP"
        if not self.settings.live_trading_enabled or self.settings.execution_mode != "live" or not self.settings.live_credentials_verified:
            self.bus.emit("warn", "LiveGuard", "external order blocked: server live flag and LIVE mode are both required", spec["id"])
            return
        if not (self.settings.spot.configured and self.settings.futures.configured):
            self.bus.emit("error", "LiveGuard", "external order blocked: both Spot and Futures key pairs must be configured", spec["id"])
            return
        try:
            if action == "open" and sizing is not None:
                side = "buy" if sizing.direction == "LONG" else "sell"
                price = rt.position["entry_price"] if rt.position else None
                if is_perp:
                    if not self.settings.futures.configured:
                        raise KrakenError("live PERP order needs KRAKEN_FUTURES_API_KEY / KRAKEN_FUTURES_PRIVATE_KEY")
                    fut = KrakenFuturesClient(self.settings)
                    contract = KrakenFuturesClient.symbol_to_contract(spec["symbol"])
                    wire = (summary or {}).get("wouldSign") or {}
                    res = fut.send_order(
                        contract, side,
                        float(wire.get("volume") or sizing.quantity_contracts),
                        order_type="post" if price else "mkt", limit_price=price,
                    )
                    self.bus.emit("info", "KrakenLive", f"futures order placed: {(res.get('sendStatus') or res)}", spec["id"])
                else:
                    if not self.settings.spot.configured:
                        raise KrakenError("live spot order needs KRAKEN_SPOT_API_KEY / KRAKEN_SPOT_PRIVATE_KEY")
                    native = KrakenSpotClient.pair_to_native(spec["symbol"])
                    wire = (summary or {}).get("wouldSign") or {}
                    res = self.spot.add_order(
                        native, side, "limit",
                        float(wire.get("volume") or sizing.quantity_contracts),
                        price=float(wire.get("price") or price),
                        oflags="post",
                        userref=int(wire["userref"]) if wire.get("userref") else None,
                    )
                    self.bus.emit("info", "KrakenLive", f"spot order placed: {res.get('result', res)}", spec["id"])
            elif action == "close":
                # A live position must be flattened the same way paper closes it,
                # otherwise paper and live PnL diverge on every single trade.
                # The volume comes from the validated closing ticket, and this
                # only ever runs for an instance that actually held the position.
                wire = (summary or {}).get("wouldSign") or {}
                if not wire.get("volume") or not wire.get("price"):
                    raise KrakenError("live close has no validated closing ticket")
                volume = float(wire["volume"])
                price = float(wire["price"])
                side = "sell" if wire["type"] == "buy" else "buy"
                if is_perp:
                    if not self.settings.futures.configured:
                        raise KrakenError("live PERP close needs KRAKEN_FUTURES_API_KEY / KRAKEN_FUTURES_PRIVATE_KEY")
                    fut = KrakenFuturesClient(self.settings)
                    contract = KrakenFuturesClient.symbol_to_contract(spec["symbol"])
                    res = fut.send_order(contract, side, volume, order_type="mkt", reduce_only=True)
                    self.bus.emit("info", "KrakenLive", f"futures flatten sent: {(res.get('sendStatus') or res)}", spec["id"])
                else:
                    if not self.settings.spot.configured:
                        raise KrakenError("live spot close needs KRAKEN_SPOT_API_KEY / KRAKEN_SPOT_PRIVATE_KEY")
                    native = KrakenSpotClient.pair_to_native(spec["symbol"])
                    res = self.spot.add_order(native, side, "limit", volume, price=price,
                                              oflags="post", userref=wire.get("userref"))
                    self.bus.emit("info", "KrakenLive", f"spot flatten sent: {res.get('result', res)}", spec["id"])
        except KrakenError as e:
            self.bus.emit("error", "KrakenLive", f"live order failed: {str(e)[:200]}", spec["id"])

    # --------------------------------------------------------------- queries
    def status(self) -> Dict[str, Any]:
        with self._lock:
            rts = list(self.instances.values())
        return {
            "instances": [
                {
                    "id": r.spec["id"],
                    "name": r.spec["name"],
                    "strategy_type": r.spec["strategy_type"],
                    "symbol": r.spec["symbol"],
                    "interval_min": r.spec["interval_min"],
                    "mode": r.spec["mode"],
                    "market_type": r.spec.get("market_type") or "SPOT",
                    "status": r.spec["status"],
                    "params": r.params,
                    "m8_state": r.state.status,
                    "budget": r.state.current_budget_usd,
                    "base_budget": r.state.base_budget_usd,
                    "open_position": bool(r.position),
                    "last_mark": r.last_mark,
                    "last_signal": r.last_signal,
                    "last_error": r.last_error,
                    "waiting": r.waiting,
                    "last_tick": r.last_tick,
                    "last_order_ticket": r.last_ticket,
                    "blocked_orders": r.blocked_orders,
                }
                for r in rts
            ]
        }

    def worker_view(self) -> List[Dict[str, Any]]:
        """UI 'worker bots' = real running instances with real PnL."""
        out = []
        now = time.time()
        for iid, rt in list(self.instances.items()):
            trades = self.lake.trades_for(instance_id=iid, limit=10_000)
            realized = sum(float(t.get("net_pnl") or 0.0) for t in trades)
            funding = sum(float(t.get("funding_usd") or 0.0) for t in trades)
            unrealized = 0.0
            if rt.position and rt.position.get("kind") == "cross_book":
                unrealized = 0.0
            elif rt.position and rt.last_mark:
                d = 1 if rt.position["side"] == "long" else -1
                unrealized = (rt.last_mark - rt.position["entry_price"]) * rt.position["amount"] * d
            investment = float(rt.spec.get("initial_balance") or rt.state.base_budget_usd or 0.0)
            total = realized + unrealized
            roi = (100.0 * total / investment) if investment else 0.0
            created_ms = float(rt.spec.get("created_at") or 0.0)
            elapsed = max(0.0, now - (created_ms / 1000.0)) if created_ms else 0.0
            apr = (roi * (365.0 * 86400.0 / elapsed)) if elapsed > 60 else 0.0
            params = rt.params or {}
            status = "active" if (rt.spec.get("status") == "active" and not rt.waiting) else "paused"
            if rt.position and rt.position.get("kind") == "cross_book":
                direction = "CROSS"
            elif rt.position:
                direction = rt.position["side"].upper()
            else:
                direction = "FLAT"
            out.append({
                "id": iid,
                "name": rt.spec["name"],
                "strategy": rt.spec["strategy_type"],
                "pair": rt.spec["symbol"],
                "exchange": "Kraken (paper)" if rt.spec["mode"] == "paper" else "Kraken (live)",
                "mode": rt.spec["mode"],
                "marketType": rt.spec.get("market_type") or "SPOT",
                "status": status,
                "direction": direction,
                "leverage": float(params.get("leverage") or 1.0),
                "unrealizedPnL": {
                    "value": round(unrealized, 2),
                    "percentage": round(100.0 * unrealized / investment, 2) if investment else 0.0,
                },
                "entryPrice": rt.position["entry_price"] if rt.position else 0.0,
                "currentPrice": rt.last_mark or 0.0,
                # Live exposure for the battle-arena overlay: the real open
                # paper position including its actual stop/target and initial
                # risk, so R-multiples can be derived instead of invented.
                "openPosition": (
                    {
                        "id": rt.position.get("id"),
                        "side": rt.position.get("side"),
                        "entryPrice": rt.position.get("entry_price"),
                        "stopPrice": rt.position.get("stop_price"),
                        "takeProfitPrice": rt.position.get("take_profit_price"),
                        "amount": rt.position.get("amount"),
                        "notionalUSD": rt.position.get("notional_usd"),
                        "entryTime": rt.position.get("entry_time"),
                        "riskUSD": (
                            abs(rt.position["entry_price"] - rt.position["stop_price"]) * rt.position["amount"]
                            if rt.position.get("stop_price") and rt.position.get("amount")
                            else None
                        ),
                    }
                    if rt.position
                    else None
                ),
                "totalProfit": round(total, 2),
                "realizedProfit": round(realized, 2),
                "roi": round(roi, 2),
                "apr": round(apr, 1),
                "openTrades": 1 if rt.position else 0,
                "closedTrades": len(trades),
                "m8State": rt.state.status,
                "lastError": rt.last_error,
                "lastUpdate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "genome": rt.params,
                "spawnedFrom": rt.spec.get("genome_source") or "",
                "metrics": {
                    "investment": round(investment, 2),
                    "currency": "USD",
                    "realizedProfit": round(realized, 2),
                    "dcaRangeMin": float(params.get("dca_range_min") or 0.0),
                    "dcaRangeMax": float(params.get("dca_range_max") or 0.0),
                    "dcaSteps": int(params.get("dca_steps") or 0),
                    "dcaOrdersTriggered": 0,
                    "fundingFees": round(funding, 2),
                    "liquidationPrice": 0.0,
                    "liquidationDistancePct": 0.0,
                },
                "runtime": {
                    "days": int(elapsed // 86400),
                    "hours": int((elapsed % 86400) // 3600),
                    "minutes": int((elapsed % 3600) // 60),
                    "cycles": len(trades),
                },
            })
        return out
