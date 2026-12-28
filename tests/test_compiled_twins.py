"""Tests for real logic compilation: source conditions -> executable program.

These tests are the contract for "the twin runs the source's logic, not a
vocabulary guess":
  * conditions are parsed from real strategy idioms,
  * guards that the shipped defaults switch off are not executed,
  * the compiled program actually trades in the real backtester,
  * its behaviour differs from the registry strategies (it is not a re-skin),
  * anything unsupported is reported instead of silently dropped.
"""
from __future__ import annotations

import numpy as np
import pytest

from app.agents.compiled import CompiledTwin
from app.agents.evaluator import EvalError, build_env, truth
from app.agents.expr import ExprError, ast_to_text, parse_condition
from app.agents.rules import compile_rules, program_to_python, validate_program
from app.backtest.engine import BacktestConfig, run_backtest
from app.strategies.registry import get_strategy

BANDTASTIC = '''
from freqtrade.strategy import IStrategy, CategoricalParameter, IntParameter
import talib.abstract as ta
import freqtrade.vendor.qtpylib.indicators as qtpylib

class Bandtastic(IStrategy):
    minimal_roi = {"0": 0.162, "69": 0.097, "566": 0}
    stoploss = -0.345
    trailing_stop = True

    buy_rsi = IntParameter(low=15, high=70, default=52, space='buy')
    buy_rsi_enabled = CategoricalParameter([True, False], space='buy', default=False)
    sell_mfi = IntParameter(low=30, high=100, default=46, space='sell')
    sell_mfi_enabled = CategoricalParameter([True, False], space='sell', default=True)
    buy_trigger = CategoricalParameter(["bb_lower1", "bb_lower2"], default="bb_lower1", space="buy")
    sell_trigger = CategoricalParameter(["bb_upper1", "bb_upper2"], default="bb_upper2", space="sell")

    def populate_indicators(self, dataframe, metadata):
        dataframe['rsi'] = ta.RSI(dataframe)
        dataframe['mfi'] = ta.MFI(dataframe)
        bollinger1 = qtpylib.bollinger_bands(qtpylib.typical_price(dataframe), window=20, stds=1)
        dataframe['bb_lowerband1'] = bollinger1['lower']
        dataframe['bb_upperband1'] = bollinger1['upper']
        bollinger2 = qtpylib.bollinger_bands(qtpylib.typical_price(dataframe), window=20, stds=2)
        dataframe['bb_lowerband2'] = bollinger2['lower']
        dataframe['bb_upperband2'] = bollinger2['upper']
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        conditions = []
        if self.buy_rsi_enabled.value:
            conditions.append(dataframe['rsi'] < self.buy_rsi.value)
        if self.buy_trigger.value == 'bb_lower1':
            conditions.append(dataframe["close"] < dataframe['bb_lowerband1'])
        if self.buy_trigger.value == 'bb_lower2':
            conditions.append(dataframe["close"] < dataframe['bb_lowerband2'])
        conditions.append(dataframe['volume'] > 0)
        if conditions:
            dataframe.loc[reduce(lambda x, y: x & y, conditions), 'enter_long'] = 1
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        conditions = []
        if self.sell_mfi_enabled.value:
            conditions.append(dataframe['mfi'] > self.sell_mfi.value)
        if self.sell_trigger.value == 'bb_upper1':
            conditions.append(dataframe["close"] > dataframe['bb_upperband1'])
        if self.sell_trigger.value == 'bb_upper2':
            conditions.append(dataframe["close"] > dataframe['bb_upperband2'])
        conditions.append(dataframe['volume'] > 0)
        if conditions:
            dataframe.loc[reduce(lambda x, y: x & y, conditions), 'exit_long'] = 1
        return dataframe
'''

MULTI_TARGET = '''
def populate_entry_trend(self, dataframe, metadata):
    dataframe.loc[
        (dataframe["rsi"] < 45) & (dataframe["volume"] > 0),
        "enter_long",
    ] = 1
    dataframe.loc[
        (dataframe["rsi"] > 55) & (dataframe["volume"] > 0),
        "enter_short",
    ] = 1
    return dataframe
'''

CROSS_STRATEGY = '''
def populate_indicators(self, dataframe, metadata):
    dataframe['ema_fast'] = ta.EMA(dataframe, timeperiod=9)
    dataframe['ema_slow'] = ta.EMA(dataframe, timeperiod=21)
    return dataframe

def populate_entry_trend(self, dataframe, metadata):
    conditions = []
    conditions.append(qtpylib.crossed_above(dataframe["ema_fast"], dataframe["ema_slow"]))
    dataframe.loc[reduce(lambda x, y: x & y, conditions), 'enter_long'] = 1
    dataframe.loc[reduce(lambda x, y: x & y, conditions), 'enter_short'] = 1
    return dataframe

def populate_exit_trend(self, dataframe, metadata):
    conditions = []
    conditions.append(qtpylib.crossed_below(dataframe["ema_fast"], dataframe["ema_slow"]))
    dataframe.loc[reduce(lambda x, y: x & y, conditions), 'exit_long'] = 1
    return dataframe
'''


# ------------------------------------------------------------------- parser
def test_parser_handles_real_idioms():
    assert ast_to_text(parse_condition("(rsi < 45) and (volume > 0)")) == "(rsi < 45 and volume > 0)"
    assert ast_to_text(parse_condition("close.shift(1) > ema_20")) == "close.shift(1) > ema_20"
    assert ast_to_text(parse_condition("x.between(2, 5)")) == "between(x, 2, 5)"
    assert "**" in ast_to_text(parse_condition("a ** 2 > 3"))


def test_parser_rejects_what_it_cannot_run():
    with pytest.raises(ExprError):
        parse_condition("dataframe['rsi'] < 45")  # not normalised
    with pytest.raises(ExprError):
        parse_condition("close.ewm(span=9).mean() > 1")  # unsupported method
    with pytest.raises(ExprError):
        parse_condition("close.shift(window) > 1")  # non-constant shift


# ----------------------------------------------------------------- compiler
def test_compiles_bandtastic_guards_and_conditions():
    res = compile_rules({"strat.py": BANDTASTIC}, "freqtrade/freqtrade-strategies", "main")
    assert res.program is not None
    rules = {r.side: r.text for r in res.rules}
    # buy_rsi_enabled defaults to False → that guard's condition must NOT execute
    assert "rsi" not in rules["entry_long"]
    assert rules["entry_long"] == "(close < bb_lowerband1 and volume > 0)"
    # sell_mfi_enabled defaults to True → mfi condition must execute
    assert "mfi > sell_mfi" in rules["exit_long"]
    assert res.program["param_values"]["sell_mfi"] == 46

    # real risk numbers from the source, with provenance
    risk = res.program["risk"]
    assert risk["stop"] == {"kind": "pct", "value": 0.345, "source": "stoploss attribute",
                            "path": "strat.py", "line": risk["stop"]["line"]}
    assert risk["take_profit"]["value"] == pytest.approx(0.162)

    # indicator windows and multipliers come from the source, not defaults
    inds = res.program["indicators"]
    assert inds["bb_lowerband1"]["mult"] == 1.0
    assert inds["bb_upperband2"]["mult"] == 2.0
    assert inds["bb_lowerband1"]["price"] == "typical"
    assert inds["mfi"]["period"] == 14


def test_guard_that_cannot_be_resolved_is_reported_not_guessed():
    src = '''
def populate_entry_trend(self, dataframe, metadata):
    if OPR == ">":
        conditions.append(dataframe["rsi"] > 50)
    dataframe.loc[reduce(lambda x, y: x & y, conditions), 'enter_long'] = 1
'''
    res = compile_rules({"x.py": src})
    assert res.program is None
    assert any("guard" in u["reason"] for u in res.unsupported)


def test_shared_condition_compiles_to_both_sides():
    res = compile_rules({"x.py": MULTI_TARGET})
    assert res.program is not None
    sides = set(res.program["rules"])
    assert sides == {"entry_long", "entry_short"}
    assert res.program["direction"] == "both"


def test_crossover_is_compiled_with_history_not_approximated():
    res = compile_rules({"x.py": CROSS_STRATEGY})
    assert res.program is not None
    ast = res.program["rules"]["entry_long"]["ast"]
    assert ast.get("call") == "crossed_above"
    assert res.program["indicators"]["ema_fast"]["period"] == 9
    assert res.program["indicators"]["ema_slow"]["period"] == 21


def test_unresolved_series_are_reported():
    res = compile_rules({"x.py": '''
def populate_entry_trend(self, dataframe, metadata):
    conditions.append(dataframe["totally_custom_thing"] > 1)
    dataframe.loc[reduce(lambda x, y: x & y, conditions), 'enter_long'] = 1
'''})
    assert res.program is None
    assert any("unresolved series" in u["reason"] for u in res.unsupported)


def test_validate_program_rejects_broken_programs():
    ok = compile_rules({"x.py": MULTI_TARGET}).program
    validate_program(ok)
    for bad in (
        {},
        {"version": 99, "rules": {}},
        {"version": 1, "rules": {}},
        {"version": 1, "rules": {"entry_long": {"ast": {}}, "nope": {}}},
        {"version": 1, "rules": {"entry_long": {"ast": {"num": 1}}}, "indicators": {"x": {"fn": "rsi"}}},
    ):
        with pytest.raises(ValueError):
            validate_program(bad)


def test_program_rendering_matches_the_executed_rules():
    program = compile_rules({"x.py": BANDTASTIC}).program
    text = program_to_python(program)
    assert "compiled_twin" in text
    for rule in program["rules"].values():
        assert rule["text"] in text


def test_repository_selection_never_merges_strategies():
    """Two different strategies in one repo must not be fused into one program."""
    other = MULTI_TARGET.replace("populate_entry_trend", "populate_entry_trend")
    res = compile_rules({
        "strategies/Bandtastic.py": BANDTASTIC,
        "strategies/Almgren.py": other,
    })
    assert res.program is not None
    chosen = res.program["source"]["files"]
    assert len(chosen) == 1, chosen
    # every rule must come from the chosen file only
    for rule in res.program["rules"].values():
        assert rule["path"] == chosen[0]
    assert len(res.program["source"]["candidates"]) == 2


def test_parameter_values_come_from_the_file_that_owns_the_rules():
    """Two strategies declaring the same param name must not bleed into each other."""
    other = BANDTASTIC.replace("Bandtastic", "Other").replace(
        "sell_mfi = IntParameter(low=30, high=100, default=46, space='sell')",
        "sell_mfi = IntParameter(low=30, high=100, default=92, space='sell')",
    )
    res = compile_rules({"strategies/Bandtastic.py": BANDTASTIC, "strategies/Other.py": other})
    chosen = res.program["source"]["files"][0]
    assert res.program["param_values"]["sell_mfi"] == (46 if "Bandtastic" in chosen else 92)
    source = res.program["param_sources"]["sell_mfi"]
    assert source["path"] == chosen, f"value came from {source['path']} but rules came from {chosen}"


def test_focus_parameter_compiles_an_explicit_file():
    res = compile_rules({"a.py": BANDTASTIC, "b.py": MULTI_TARGET}, focus="b.py")
    assert res.program["source"]["files"] == ["b.py"]
    assert set(res.program["rules"]) == {"entry_long", "entry_short"}


def test_focus_unknown_file_is_rejected():
    with pytest.raises(ValueError):
        compile_rules({"a.py": BANDTASTIC}, focus="nope.py")


# --------------------------------------------------------------- evaluator
def _candles(n=400, seed=11):
    rng = np.random.default_rng(seed)
    price = 30000 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    out = []
    for i in range(n):
        o = price[i]
        c = price[i] * (1 + rng.normal(0, 0.0015))
        out.append({"time": 1700000000 + i * 3600, "open": float(o), "high": float(max(o, c) * 1.003),
                    "low": float(min(o, c) * 0.997), "close": float(c), "volume": 100.0})
    return out


def test_evaluator_is_total_and_fails_closed():
    with pytest.raises(EvalError):
        truth({"var": "nope"}, {}, 5)
    with pytest.raises(EvalError):
        truth({"call": "danger"}, {}, 5)
    env = {"a": np.array([1.0, 2.0, 3.0]), "b": np.array([2.0, 2.0, 2.0])}
    assert truth({"op": ">", "lhs": {"var": "a"}, "rhs": {"var": "b"}}, env, 2)
    assert not truth({"op": ">", "lhs": {"var": "a"}, "rhs": {"var": "b"}}, env, 0)


def test_crossover_only_fires_on_the_transition():
    env = {"a": np.array([1.0, 3.0, 4.0, 1.0]), "b": np.array([2.0, 2.0, 2.0, 2.0])}
    node = {"call": "crossed_above", "args": [{"var": "a"}, {"var": "b"}]}
    assert not truth(node, env, 0)
    assert truth(node, env, 1)
    assert not truth(node, env, 2)  # still above, but no new cross
    assert not truth(node, env, 3)


# ------------------------------------------------------- execution in engine
def test_compiled_twin_backtests_and_differs_from_registry_strategies():
    candles = _candles()
    cfg = BacktestConfig(initial_balance_usd=1000.0, bar_minutes=60)
    program = compile_rules({"x.py": BANDTASTIC}).program
    twin = CompiledTwin(program)
    res = run_backtest(twin, {}, candles, cfg, "BTC/USD")

    assert res.ok
    assert len(res.trades) > 0
    assert all(t.exit_reason in ("RULE_EXIT", "STOP_LOSS", "TAKE_PROFIT", "SIGNAL_EXIT", "END_OF_DATA") for t in res.trades)
    assert any(t.exit_reason == "RULE_EXIT" for t in res.trades), "compiled exit rule must be the thing that closes trades"

    registry_trades = {}
    for kind in ("EMA_TREND_RSI", "MEAN_REVERSION_ZSCORE", "DONCHIAN_BREAKOUT"):
        s = get_strategy(kind)
        registry_trades[kind] = len(run_backtest(s, s.default_params(), candles, cfg, "BTC/USD").trades)
    assert len(res.trades) != registry_trades["EMA_TREND_RSI"] or res.final_balance != pytest.approx(
        run_backtest(get_strategy("EMA_TREND_RSI"), get_strategy("EMA_TREND_RSI").default_params(), candles, cfg, "BTC/USD").final_balance
    )


def test_twin_respects_direction_and_risk_from_source():
    program = compile_rules({"x.py": BANDTASTIC}).program
    twin = CompiledTwin(program)
    candles = _candles()
    cfg = BacktestConfig(initial_balance_usd=1000.0, bar_minutes=60)
    res = run_backtest(twin, {}, candles, cfg, "BTC/USD")
    assert all(t.side == "long" for t in res.trades), "long_only program must never short"
    # the stop comes from the source's stoploss attribute (34.5%), not the 3% default
    for t in res.trades:
        if t.exit_reason == "STOP_LOSS":
            assert abs(t.mae_pct) >= 30.0


def test_compiled_twin_requires_a_program():
    with pytest.raises(ValueError):
        CompiledTwin(None)
