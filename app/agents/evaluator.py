"""Evaluate a compiled twin program bar by bar.

The evaluator is deliberately small and total: it handles exactly the operators
the compiler emits and raises on anything else. There is no ``eval``, no
``exec``, and no way for a compiled program to touch the filesystem or network.

Series are addressed by index so the operators that need history — crossovers
(``crossed_above``) and shifted series (``.shift(k)``) — are evaluated honestly
against the previous bar instead of being approximated.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Mapping, Optional

import numpy as np


class EvalError(ValueError):
    pass


Series = Mapping[str, np.ndarray]


def _value(node: Any, env: Series, i: int) -> float:
    """Evaluate one node at bar ``i``. Missing/NaN data yields NaN (fails closed)."""
    if not isinstance(node, dict):
        raise EvalError(f"node must be an object, got {type(node).__name__}")

    if "num" in node:
        return float(node["num"])
    if "const" in node:
        return 1.0 if node["const"] else 0.0
    if "var" in node:
        name = node["var"]
        if name not in env:
            raise EvalError(f"unknown series '{name}'")
        arr = env[name]
        if i < 0 or i >= len(arr):
            return math.nan
        return float(arr[i])
    if "shift" in node:
        k = int(node["shift"])
        if i - k < 0:
            return math.nan
        return _value(node["arg"], env, i - k)

    if "call" in node:
        name = node["call"]
        args = node.get("args", [])
        if name in ("crossed_above", "cross_above", "crossover"):
            return 1.0 if _cross(args, env, i, above=True) else 0.0
        if name in ("crossed_below", "cross_below", "crossunder"):
            return 1.0 if _cross(args, env, i, above=False) else 0.0
        if name == "between" and len(args) == 3:
            v = _value(args[0], env, i)
            lo = _value(args[1], env, i)
            hi = _value(args[2], env, i)
            if any(math.isnan(x) for x in (v, lo, hi)):
                return 0.0
            return 1.0 if lo <= v <= hi else 0.0
        if name in ("abs", "fabs") and len(args) == 1:
            return abs(_value(args[0], env, i))
        if name in ("min", "max") and len(args) == 2:
            a = _value(args[0], env, i)
            b = _value(args[1], env, i)
            if math.isnan(a) or math.isnan(b):
                return math.nan
            return min(a, b) if name == "min" else max(a, b)
        raise EvalError(f"function '{name}' is not executable in a compiled program")

    op = node.get("op")
    if op in ("and", "or"):
        # not short-circuiting on NaN: both sides are evaluated so a broken
        # series surfaces as a compile/validation problem, not a silent skip
        vals = [_value(a, env, i) for a in node["args"]]
        vals = [0.0 if math.isnan(v) else v for v in vals]
        return (1.0 if all(v != 0 for v in vals) else 0.0) if op == "and" else (1.0 if any(v != 0 for v in vals) else 0.0)
    if op == "not":
        v = _value(node["arg"], env, i)
        return 0.0 if (math.isnan(v) or v != 0) else 1.0
    if op == "neg":
        return -_value(node["arg"], env, i)
    if op in ("+", "-", "*", "/", "**"):
        a = _value(node["args"][0], env, i)
        b = _value(node["args"][1], env, i)
        if math.isnan(a) or math.isnan(b):
            return math.nan
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0:
                return math.nan
            return a / b
        return a ** b
    if op in (">", "<", ">=", "<=", "==", "!="):
        a = _value(node["lhs"], env, i)
        b = _value(node["rhs"], env, i)
        if math.isnan(a) or math.isnan(b):
            return 0.0
        if op == ">":
            return 1.0 if a > b else 0.0
        if op == "<":
            return 1.0 if a < b else 0.0
        if op == ">=":
            return 1.0 if a >= b else 0.0
        if op == "<=":
            return 1.0 if a <= b else 0.0
        if op == "==":
            return 1.0 if a == b else 0.0
        return 1.0 if a != b else 0.0
    raise EvalError(f"unsupported operator {op!r}")


def _cross(args, env: Series, i: int, above: bool) -> bool:
    if len(args) != 2 or i < 1:
        return False
    a_now = _value(args[0], env, i)
    b_now = _value(args[1], env, i)
    a_prev = _value(args[0], env, i - 1)
    b_prev = _value(args[1], env, i - 1)
    if any(math.isnan(x) for x in (a_now, b_now, a_prev, b_prev)):
        return False
    if above:
        return a_now > b_now and a_prev <= b_prev
    return a_now < b_now and a_prev >= b_prev


def truth(node: Any, env: Series, i: int) -> bool:
    v = _value(node, env, i)
    return (not math.isnan(v)) and v != 0.0


# ------------------------------------------------------------- build series
def build_env(
    program: Dict[str, Any],
    opens, highs, lows, closes, volumes,
    extra: Optional[Dict[str, float]] = None,
) -> Dict[str, np.ndarray]:
    """Materialise every series a program references, using the real indicator lib."""
    from app.quant import indicators as ta

    from app.agents.evaluator_indicators import indicator_series

    env: Dict[str, np.ndarray] = {
        "close": np.asarray(closes, dtype=float),
        "open": np.asarray(opens, dtype=float),
        "high": np.asarray(highs, dtype=float),
        "low": np.asarray(lows, dtype=float),
        "volume": np.asarray(volumes, dtype=float),
    }
    n = len(env["close"])
    env["hl2"] = (env["high"] + env["low"]) / 2.0
    env["hlc3"] = (env["high"] + env["low"] + env["close"]) / 3.0
    env["typical"] = env["hlc3"]

    for var, spec in (program.get("indicators") or {}).items():
        env[var] = indicator_series(spec, opens, highs, lows, closes, volumes, ta)

    for name, value in (program.get("param_values") or {}).items():
        env[name] = np.full(n, float(value))
    for name, value in (extra or {}).items():
        env[name] = np.full(n, float(value))
    return env


def min_bars(program: Dict[str, Any]) -> int:
    """Bars needed before the program can be evaluated without NaN warm-up."""
    worst = 0
    for spec in (program.get("indicators") or {}).values():
        worst = max(worst, int(spec.get("period", 0)))
    return max(60, worst + 10)


def describe(program: Dict[str, Any]) -> str:
    """One-line summary of what a compiled program does."""
    rules = program.get("rules") or {}
    bits = [f"{side}: {rule['text']}" for side, rule in rules.items()]
    return " · ".join(bits)
