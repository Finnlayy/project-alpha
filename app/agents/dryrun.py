"""Dry-run a compiled twin program against real candles before it trades.

A compiled program is validated structurally at create time, but structural
validity is not the same as "it evaluates". This module runs the program over the
candles the instance will actually see, counts how many bars it can evaluate and
how many entry signals it produces, and reports failures precisely.

If the lake has no candles for the pair yet (fresh install), the dry run reports
``ok`` with ``bars: 0`` and an explicit note — it never claims the program was
proven when there was no data to prove it on.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.agents.evaluator import EvalError, build_env, min_bars, truth


def dry_run_program(
    lake,
    program: Dict[str, Any],
    symbol: str,
    interval_min: int,
    max_bars: int = 400,
) -> Dict[str, Any]:
    """Evaluate a program over cached real candles. Returns a structured report."""
    candles = lake.fetch_candles(symbol, interval_min, limit=max_bars) or []
    report: Dict[str, Any] = {
        "ok": True,
        "error": None,
        "bars": len(candles),
        "evaluatedBars": 0,
        "entrySignals": 0,
        "exitSignals": 0,
        "warmupBars": min_bars(program),
        "signals": [],
    }
    if not candles:
        report["note"] = (
            f"no cached candles for {symbol} @ {interval_min}m — the program was validated "
            "structurally but not exercised on data yet"
        )
        return report
    if len(candles) <= min_bars(program):
        report["note"] = (
            f"only {len(candles)} candles cached, the program needs {min_bars(program)} to warm up"
        )
        return report

    env = build_env(
        program,
        [c["open"] for c in candles],
        [c["high"] for c in candles],
        [c["low"] for c in candles],
        [c["close"] for c in candles],
        [c.get("volume", 0.0) for c in candles],
    )
    rules = program.get("rules") or {}
    try:
        for i in range(min_bars(program), len(candles)):
            report["evaluatedBars"] += 1
            for side in ("entry_long", "entry_short", "exit_long", "exit_short"):
                if side not in rules:
                    continue
                hit = truth(rules[side]["ast"], env, i)
                if not hit:
                    continue
                if side.startswith("entry"):
                    report["entrySignals"] += 1
                else:
                    report["exitSignals"] += 1
                if len(report["signals"]) < 12:
                    report["signals"].append(
                        {
                            "bar": i,
                            "time": candles[i].get("time"),
                            "close": candles[i].get("close"),
                            "side": side,
                        }
                    )
    except EvalError as exc:
        report["ok"] = False
        report["error"] = str(exc)
        return report

    if report["evaluatedBars"] and report["entrySignals"] == 0:
        report["note"] = (
            f"program evaluated {report['evaluatedBars']} bars and produced no entry signal — "
            "the conditions are real but currently never fire on this pair/timeframe"
        )
    return report
