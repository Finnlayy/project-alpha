from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any


class PropFirmWatchdog:
    """Server-side rule monitor for persisted paper-only challenge instances."""

    def __init__(self, lake: Any, engine: Any, bus: Any, market_data: Any, interval: float = 2.0):
        self.lake, self.engine, self.bus, self.market_data = lake, engine, bus, market_data
        self.interval = max(0.5, interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="propfirm-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception as exc:
                self.bus.emit("error", "PropFirmWatchdog", f"challenge monitor failed: {str(exc)[:180]}")

    def tick(self) -> None:
        challenge = self.lake.get_active_prop_challenge()
        if not challenge:
            return
        state = challenge["state"]
        now = datetime.now(timezone.utc)
        day = now.date().isoformat()
        rules = state["rules"]
        instance_id = state["instanceId"]
        trades = self.lake.trades_for(instance_id=instance_id, mode="paper", limit=10000)
        balance = float(state["initialBalance"]) + sum(float(t.get("net_pnl") or 0) for t in trades)
        rt = self.engine.instances.get(instance_id)
        tickers = self.market_data()
        ticker = next((t for t in tickers if t.get("pair") == state["pair"]), None)
        mark = float((ticker or {}).get("price") or 0)
        feed_available = mark > 0
        unrealized = 0.0
        if rt and rt.position:
            pos = rt.position
            entry = float(pos.get("entry_price") or 0)
            if not feed_available:
                try:
                    from app.kraken.spot_client import KrakenSpotClient
                    native = KrakenSpotClient.pair_to_native(state["pair"])
                    raw = self.engine.spot.ticker([native]).get("result", {})
                    quote = next(iter(raw.values()), {})
                    mark = float((quote.get("c") or [0])[0])
                    feed_available = mark > 0
                except Exception:
                    mark = float(state.get("lastMarkPrice") or entry)
            qty = float(pos.get("amount") or 0)
            side = str(pos.get("side", "long")).lower()
            if mark > 0 and entry > 0:
                unrealized = (mark - entry) * qty * (-1 if side in {"short", "sell"} else 1)
        equity = balance + unrealized
        day_start_balance = float(state.get("dayStartBalance", balance))
        day_start_equity = float(state.get("dayStartEquity", equity))
        if state.get("utcDay") != day:
            day_start_balance, day_start_equity = balance, equity
            state["utcDay"] = day
        daily_reference = max(day_start_balance, day_start_equity)
        hwm = max(float(state.get("highWaterMark", state["initialBalance"])), equity)
        dd_reference = hwm if rules.get("drawdownType") == "trailing" else float(state["initialBalance"])
        daily_limit = float(rules["initialBalance"]) * float(rules["dailyLossLimitPct"]) / 100
        dd_limit = float(rules["initialBalance"]) * float(rules["maxDrawdownPct"]) / 100
        reason = None
        if daily_reference - equity >= daily_limit:
            reason = "daily_loss_limit"
        elif dd_reference - equity >= dd_limit:
            reason = "max_drawdown"
        if reason:
            state.update({"status": "failed", "failureReason": reason, "balance": balance, "equity": equity,
                          "dayStartBalance": day_start_balance, "dayStartEquity": day_start_equity, "highWaterMark": hwm})
            if rt:
                self.engine.stop_instance(instance_id, f"PROP_FIRM_{reason.upper()}")
                trades = self.lake.trades_for(instance_id=instance_id, mode="paper", limit=10000)
                state["balance"] = float(state["initialBalance"]) + sum(float(t.get("net_pnl") or 0) for t in trades)
                state["equity"] = state["balance"]
                state["openPosition"] = False
                state["openPositionDetails"] = None
            self.lake.save_prop_paper_challenge(challenge["challengeId"], challenge["validationId"], state, "failed")
            self.bus.emit("error", "PropFirmWatchdog", f"challenge {challenge['challengeId']} failed: {reason}", instance_id)
            return
        traded_days = {str(t.get("exit_time", ""))[:10] for t in trades if t.get("exit_time")}
        min_days = int(rules.get("minimumTradingDays", 0))
        target_value = float(state["initialBalance"]) * (1 + float(rules["profitTargetPct"]) / 100)
        if balance >= target_value and len(traded_days) >= min_days:
            state["status"] = "passed"
            if rt:
                self.engine.stop_instance(instance_id, "PROP_FIRM_TARGET_REACHED")
                trades = self.lake.trades_for(instance_id=instance_id, mode="paper", limit=10000)
                state["balance"] = float(state["initialBalance"]) + sum(float(t.get("net_pnl") or 0) for t in trades)
                state["equity"] = state["balance"]
                state["openPosition"] = False
                state["openPositionDetails"] = None
            self.lake.save_prop_paper_challenge(challenge["challengeId"], challenge["validationId"], state, "passed")
            self.bus.emit("info", "PropFirmWatchdog", f"challenge {challenge['challengeId']} passed", instance_id)
            return
        open_position = dict(rt.position) if rt and rt.position else None
        state.update({"balance": balance, "equity": equity, "unrealizedPnl": unrealized,
                      "dayStartBalance": day_start_balance, "dayStartEquity": day_start_equity,
                      "highWaterMark": hwm, "dailyDrawdown": max(0.0, daily_reference-equity),
                      "maxDrawdown": max(0.0, dd_reference-equity), "tradingDays": len(traded_days),
                      "openPosition": open_position is not None, "openPositionDetails": open_position,
                      "marketFeedAvailable": feed_available, "lastMarkPrice": mark or state.get("lastMarkPrice"),
                      "lastCheckedAt": now.isoformat()})
        self.lake.save_prop_paper_challenge(challenge["challengeId"], challenge["validationId"], state)
