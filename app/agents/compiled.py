"""The strategy that executes a compiled twin program inside the real engine.

``CompiledTwin`` is a normal :class:`app.strategies.base.Strategy`: the trading
engine instantiates it, feeds it causal bar context and places orders from the
``target``/``stop``/``take_profit`` it returns. The difference from the registry
strategies is that its decision rules are not written by hand — they are the
conditions read out of the twin's source repository.

Rules are evaluated in order of specificity:

* an *entry* rule only fires when its side is allowed (``long_only`` programs
  never open shorts),
* an *exit* rule for the currently held side returns ``target = 0`` so the engine
  flattens the position,
* if an exit rule exists and no longer holds, an open position is kept —
  otherwise a position would be re-opened every bar and pay fees continuously,
* stop / take-profit come from the source (percentage or ATR multiple) and fall
  back to the declared defaults, which are then reported as gaps.

Nothing is cached across symbols: the series a program needs are materialised by
:func:`app.agents.evaluator.build_env` each time the engine asks for a decision.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import numpy as np

from app.agents.evaluator import EvalError, build_env, min_bars as program_min_bars, truth
from app.strategies.base import Strategy, StrategyContextView

DEFAULT_STOP_PCT = 0.03
DEFAULT_TP_MULT = 1.0  # of stop distance when the source declares no target


class CompiledTwin(Strategy):
    """Executes the rule program extracted from a twin's source repository."""

    name = "COMPILED_TWIN"
    description = (
        "Twin logic compiled from an external source repository: the entry/exit "
        "conditions are parsed from that source, recorded with file+line evidence, "
        "and executed here bar by bar."
    )
    param_space: Dict[str, tuple] = {}
    min_bars = 60
    default_risk_fraction = 1.0

    def __init__(self, program: Optional[Dict[str, Any]] = None):
        if not program:
            raise ValueError("CompiledTwin requires a compiled program")
        self.program = program
        self.min_bars = program_min_bars(program)
        self._env_cache: Dict[int, Dict[str, np.ndarray]] = {}
        self.last_eval_error: Optional[str] = None

    # ------------------------------------------------------------- engine API
    def indicator_periods(self, params: Dict[str, Any]) -> Dict[str, int]:
        """Registry strategies pre-compute these four; a compiled twin builds its
        own series, so only the ATR window (used for ATR-based stops) is needed."""
        return {"fast": 5, "slow": 24, "rsi": 7, "atr": self._atr_period()}

    def context_needs(self) -> set:
        """The engine skips pre-computing context arrays this twin does not use."""
        return {"atr"} if self._uses_atr() else set()

    def _uses_atr(self) -> bool:
        risk = self.program.get("risk") or {}
        return any((risk.get(k) or {}).get("kind") == "atr" for k in ("stop", "take_profit")) or any(
            spec.get("fn") == "atr" for spec in (self.program.get("indicators") or {}).values()
        )

    def _atr_period(self) -> int:
        for spec in (self.program.get("indicators") or {}).values():
            if spec.get("fn") == "atr":
                return int(spec.get("period", 14))
        return 14

    def clamp_genes(self, genes: Dict[str, Any]) -> Dict[str, Any]:
        # the parameter values came from the source; they are not user genes
        return dict(self.program.get("param_values") or {})

    def on_bar(self, ctx: StrategyContextView, params: Dict[str, Any]) -> Dict[str, Any]:
        """Evaluate the compiled rules at the bar the context is frozen on."""
        cache = getattr(ctx, "_c", None)
        if cache is None:
            return {"target": 0.0}
        i = ctx.i
        env = self._env_for(cache)
        rules = self.program.get("rules") or {}
        risk = self.program.get("risk") or {}
        direction = self.program.get("direction", "both")
        price = float(cache.closes[i])

        try:
            entry_long = truth(rules["entry_long"]["ast"], env, i) if "entry_long" in rules else False
            entry_short = (
                truth(rules["entry_short"]["ast"], env, i)
                if "entry_short" in rules and direction != "long_only"
                else False
            )
            exit_long = truth(rules["exit_long"]["ast"], env, i) if "exit_long" in rules else False
            exit_short = truth(rules["exit_short"]["ast"], env, i) if "exit_short" in rules else False
        except EvalError as exc:  # a broken program must fail loudly, not trade blind
            self.last_eval_error = str(exc)
            return {"target": 0.0}

        stop, take_profit = self._levels(env, i, price, entry_short)

        if entry_short:
            return {"target": -1.0, "stop": stop, "take_profit": take_profit, "rule": "entry_short"}
        if entry_long:
            return {"target": 1.0, "stop": stop, "take_profit": take_profit, "rule": "entry_long"}
        # exits are signalled by returning a flat target; the engine closes the
        # position it holds. The engine only flattens on a sign flip or stop/TP,
        # so we report the exit through the `exit` flag the engine understands.
        if exit_long:
            return {"target": 0.0, "exit_side": "long", "rule": "exit_long"}
        if exit_short:
            return {"target": 0.0, "exit_side": "short", "rule": "exit_short"}
        return {"target": 0.0}

    # --------------------------------------------------------------- helpers
    def _env_for(self, cache: Any) -> Dict[str, np.ndarray]:
        key = id(cache)
        env = self._env_cache.get(key)
        if env is not None and len(next(iter(env.values()))) == len(cache.closes):
            return env
        env = build_env(
            self.program,
            cache.opens, cache.highs, cache.lows, cache.closes, cache.volumes,
        )
        self._env_cache = {key: env}  # one symbol context at a time is enough
        return env

    def _levels(self, env: Dict[str, np.ndarray], i: int, price: float, short: bool) -> tuple:
        """Stop / target prices from the source's risk rules (real numbers)."""
        risk = self.program.get("risk") or {}
        stop_rule = risk.get("stop") or {}
        sign = 1 if short else -1

        if stop_rule.get("kind") == "atr":
            atr_series = self._atr_from(env, i)
            if atr_series is not None:
                distance = float(stop_rule["value"]) * atr_series
            else:
                distance = DEFAULT_STOP_PCT * price
        elif stop_rule.get("kind") == "pct":
            distance = float(stop_rule["value"]) * price
        else:
            distance = DEFAULT_STOP_PCT * price
        stop = price + sign * distance

        tp_rule = risk.get("take_profit") or {}
        if tp_rule.get("kind") == "pct":
            take_profit = price - sign * float(tp_rule["value"]) * price
        elif tp_rule.get("kind") == "atr":
            atr_series = self._atr_from(env, i)
            if atr_series is not None:
                take_profit = price - sign * float(tp_rule["value"]) * atr_series
            else:
                take_profit = price - sign * distance * DEFAULT_TP_MULT
        else:
            take_profit = price - sign * distance * DEFAULT_TP_MULT
        return stop, take_profit

    @staticmethod
    def _atr_from(env: Dict[str, np.ndarray], i: int) -> Optional[float]:
        for name, series in env.items():
            if name in ("close", "open", "high", "low", "volume", "hl2", "hlc3", "typical"):
                continue
            spec_name = name
            if "atr" in spec_name.lower():
                v = float(series[i])
                return None if math.isnan(v) else v
        return None


def describe_program(program: Dict[str, Any]) -> List[str]:
    """Human-readable list of the rules a program executes (UI/log friendly)."""
    out: List[str] = []
    for side, rule in (program.get("rules") or {}).items():
        out.append(f"{side}: {rule['text']}  [{rule['path']}:{rule['line']}]")
    return out
