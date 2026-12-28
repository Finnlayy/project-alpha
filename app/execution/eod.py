"""
End-of-Day (EOD) Profit-Factor Engine (Blueprint v1.2.0).

Reads closed trades from the DuckDB ledger, groups them by (instance_id, UTC date),
computes real daily Profit Factor, and drives M8StateEngine transitions:
  - 3 consecutive EOD days with PF < 1.0 -> THROTTLED (0.5x)
  - 7 consecutive EOD days with PF < 1.0 -> QUARANTINED (0.0x)
  - 4 weeks (28d) QUARANTINED without GA recalibration -> RETIRED (terminal)

Idempotent: tracks `last_eod_date` per instance so re-running never double-counts a day.
"""
from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.execution.M8StateEngine import M8StateEngine, RETIRED_SHADOW_WINDOW_MS


def _trade_utc_date(trade: Dict[str, Any]) -> Optional[str]:
    ts_close = trade.get("ts_close")
    if isinstance(ts_close, (int, float)) and ts_close > 0:
        return datetime.fromtimestamp(float(ts_close) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    exit_time = trade.get("exit_time")
    if isinstance(exit_time, str) and len(exit_time) >= 10:
        return exit_time[:10]
    return None


def compute_daily_profit_factor(day_trades: List[Dict[str, Any]]) -> Tuple[Optional[float], int]:
    """Return (profit_factor, trade_count) for a single day's closed trades.

    - 0 trades -> (None, 0)
    - wins > 0, losses == 0 -> (inf, n)  (winning day, resets low-PF streak)
    - losses > 0, wins == 0 -> (0.0, n)  (losing day, PF < 1.0)
    - wins > 0, losses > 0 -> (wins / abs(losses), n)
    - all exact 0.0 -> (1.0, n)
    """
    n = len(day_trades)
    if n == 0:
        return None, 0
    nets = [float(t.get("net_pnl") or 0.0) for t in day_trades]
    gross_wins = sum(x for x in nets if x > 0.0)
    gross_losses = abs(sum(x for x in nets if x < 0.0))
    if gross_losses > 0.0:
        return gross_wins / gross_losses, n
    if gross_wins > 0.0:
        return float("inf"), n
    return 1.0, n


def _run_coro(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def run_eod_evaluation(
    m8: M8StateEngine,
    lake,
    bus=None,
    engine=None,
    as_of_date: Optional[str] = None,
    now_ms: Optional[int] = None,
    shadow_window_ms: int = RETIRED_SHADOW_WINDOW_MS,
) -> Dict[str, Any]:
    """Evaluate all un-processed completed UTC days + RETIRED transitions.

    `as_of_date` defaults to today's UTC date *exclusive* (`< today`) when not provided,
    so an in-progress day is not prematurely judged unless the caller explicitly
    passes `as_of_date="YYYY-MM-DD"` (inclusive).
    """
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    today_utc = datetime.fromtimestamp(now / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

    all_trades = lake.trades_for(limit=100_000)
    by_instance_day: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for t in all_trades:
        iid = t.get("instance_id")
        day = _trade_utc_date(t)
        if not iid or not day:
            continue
        if as_of_date is not None:
            if day > as_of_date:
                continue
        else:
            if day >= today_utc:
                continue
        by_instance_day.setdefault(iid, {}).setdefault(day, []).append(t)

    results: List[Dict[str, Any]] = []
    transitions: List[Dict[str, Any]] = []

    for iid, st in list(m8.states.items()):
        prev_status = st.status
        days_map = by_instance_day.get(iid, {})
        evaluated_days = []

        for day in sorted(days_map.keys()):
            if st.last_eod_date and day <= st.last_eod_date:
                continue
            day_trades = days_map[day]
            pf, cnt = compute_daily_profit_factor(day_trades)
            before = st.status
            _run_coro(m8.update_eod_profit_factor(iid, pf, cnt, eod_date=day, now_ms=now))
            evaluated_days.append({
                "date": day,
                "trades": cnt,
                "profitFactor": None if (pf is None or math.isinf(pf)) else round(pf, 4),
                "infinitePf": bool(pf is not None and math.isinf(pf)),
                "statusAfter": st.status,
                "consecutiveLowPfDays": st.consecutive_low_pf_days,
            })
            if st.status != before:
                transitions.append({"instanceId": iid, "from": before, "to": st.status, "reason": f"EOD PF={pf} on {day}"})
                if bus:
                    bus.emit("warn", "M8EOD", f"{iid}: {before} -> {st.status} (consecutive_low_pf_days={st.consecutive_low_pf_days} on {day})", iid)

        before_retire = st.status
        m8.evaluate_retirement(iid, now_ms=now, shadow_window_ms=shadow_window_ms)
        if st.status == "RETIRED" and before_retire != "RETIRED":
            transitions.append({"instanceId": iid, "from": before_retire, "to": "RETIRED", "reason": "4w shadow without GA recalibration"})
            if bus:
                bus.emit("warn", "M8Retired", f"{iid}: transitioned to terminal RETIRED after shadow window without GA recalibration", iid)
            if engine is not None:
                engine.stop_instance(iid, "M8_RETIRED")

        lake.upsert_state(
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

        results.append({
            "instanceId": iid,
            "previousStatus": prev_status,
            "status": st.status,
            "consecutiveLowPfDays": st.consecutive_low_pf_days,
            "lastEodDate": st.last_eod_date,
            "quarantinedAt": st.quarantined_at,
            "lastRecalibratedAt": st.last_recalibrated_at,
            "retiredAt": st.retired_at,
            "evaluatedDays": evaluated_days,
        })

    return {
        "ok": True,
        "asOfDate": as_of_date or f"<{today_utc}",
        "evaluatedInstances": len(results),
        "transitions": transitions,
        "instances": results,
    }
