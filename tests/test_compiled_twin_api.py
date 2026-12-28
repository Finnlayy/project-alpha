"""API-level tests for compiled twins: create, deploy, backtest, immutability.

These drive the real FastAPI app against a temporary DuckDB lake, so the claims
they make are about the actual endpoints the UI calls — not just the compiler.

Candle fixtures here are deterministic synthetic bars *as test fixtures* (the
same convention the rest of the suite uses): the engine under test never
fabricates data, it can only consume the bars it is given.
"""
from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.agents.rules import compile_rules
from tests.test_compiled_twins import BANDTASTIC, MULTI_TARGET


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    # the running dev backend may hold ./data/lake.duckdb; tests get their own file
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield client, fastapi_app.state.alpha


def _program(src=BANDTASTIC):
    return compile_rules({"strategies/x.py": src}, "acme/bot", "main").program


def _seed_candles(lake, pair="BTC/USD", interval=60, n=260):
    rng = np.random.default_rng(3)
    price = 30000 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    rows = []
    for i in range(n):
        o = price[i]
        c = price[i] * (1 + rng.normal(0, 0.002))
        rows.append({
            "time": 1700000000 + i * 3600,
            "open": float(o),
            "high": float(max(o, c) * 1.002),
            "low": float(min(o, c) * 0.998),
            "close": float(c),
            "volume": 120.0,
        })
    lake.upsert_candles(pair, interval, rows)


def _create(client, agent_id="compiled-twin", program=None):
    program = program or _program()
    return client.post("/api/agents", json={
        "id": agent_id,
        "name": "Compiled Twin",
        "title": "from acme/bot",
        "avatarLabel": "CT",
        "sourceKind": "repo",
        "sourceRef": "acme/bot",
        "sourceCommit": "main",
        "program": program,
    })


def test_create_compiled_twin_marks_it_as_compiled(api):
    client, _ = api
    res = _create(client)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["strategy_type"] == "COMPILED_TWIN"
    assert body["programType"] == "compiled_twin"
    assert body["program"]["rules"]["entry_long"]["text"].startswith("(close < bb_lowerband1")
    # the param value came from the source's shipped default
    assert body["program"]["param_values"]["sell_mfi"] == 46


def test_invalid_program_is_rejected_with_the_reason(api):
    client, _ = api
    res = _create(client, program={"version": 1, "rules": {}})
    assert res.status_code == 422
    assert "program" in res.json()["detail"]


def test_deploy_runs_the_compiled_program(api):
    client, state = api
    assert _create(client).status_code == 200
    _seed_candles(state.lake)

    res = client.post("/api/agents/compiled-twin/deploy", json={"pair": "BTC/USD", "interval": 60})
    assert res.status_code == 200, res.text
    instance = res.json()["instance"]
    assert instance["strategyType"] == "COMPILED_TWIN"
    assert instance["programType"] == "compiled_twin"
    # the listing is generated from the AST that executes
    assert "compiled_twin" in instance["code"]
    assert "bollinger_lower(20" in instance["code"]

    # the running engine holds a CompiledTwin, not a registry strategy
    row = state.lake.get_instance(instance["id"])
    assert row["program"]["rules"]["entry_long"]["text"]
    from app.agents.compiled import CompiledTwin

    runtime = state.engine.instances[instance["id"]]
    assert isinstance(runtime.strategy, CompiledTwin)
    assert runtime.params == {"sell_mfi": 46}


def test_deploy_refuses_a_program_that_cannot_evaluate(api):
    client, state = api
    good = _program()
    # break the program AFTER validation by referencing an unknown series
    good["rules"]["entry_long"]["ast"] = {"op": ">", "lhs": {"var": "ghost_series"}, "rhs": {"num": 1}}
    _create(client, program=good)
    _seed_candles(state.lake)
    res = client.post("/api/agents/compiled-twin/deploy", json={"pair": "BTC/USD", "interval": 60})
    assert res.status_code == 422
    assert "ghost_series" in res.json()["detail"]


def test_backtest_uses_the_twin_rules_not_a_registry_strategy(api):
    client, state = api
    _create(client)
    _seed_candles(state.lake, n=320)
    res = client.post("/api/backtest/run", json={
        "agentId": "compiled-twin", "assetPair": "BTC/USD", "interval": 60, "candleCount": 300,
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["strategyName"] == "COMPILED_TWIN"
    assert body["params"] == {"sell_mfi": 46}
    reasons = {t["reason"] for t in body["trades"]}
    assert reasons <= {"RULE_EXIT", "STOP_LOSS", "TAKE_PROFIT", "SIGNAL_EXIT", "END_OF_DATA"}
    if body["trades"]:
        # the compiled exit rule is what closes trades in this program
        assert "RULE_EXIT" in reasons or "STOP_LOSS" in reasons or "TAKE_PROFIT" in reasons


def test_twin_logic_is_immutable_after_creation(api):
    client, _ = api
    _create(client)
    res = client.put("/api/agents/compiled-twin", json={
        "name": "Renamed Twin",
        "program": _program(MULTI_TARGET),
    })
    assert res.status_code == 200
    body = res.json()
    assert body["name"] == "Renamed Twin"
    assert body["ignoredFields"]["fields"] == ["program"]
    # the stored logic is unchanged
    assert body["program"]["rules"]["entry_long"]["text"] == "(close < bb_lowerband1 and volume > 0)"


def test_live_engine_loop_evaluates_the_compiled_program(api):
    """The running engine — not just the backtester — executes the twin's rules.

    We tick the real InstanceRuntime against seeded candles and inspect the
    decision it produced. The rule is Bandtastic's own: enter long when close is
    below the 1-sigma lower band while volume > 0.
    """
    client, state = api
    _create(client)
    _seed_candles(state.lake, n=300)
    instance_id = client.post(
        "/api/agents/compiled-twin/deploy", json={"pair": "BTC/USD", "interval": 60}
    ).json()["instance"]["id"]

    runtime = state.engine.instances[instance_id]
    from app.agents.compiled import CompiledTwin

    assert isinstance(runtime.strategy, CompiledTwin)

    candles = state.lake.fetch_candles("BTC/USD", 60, limit=400)
    ctx = state.engine._context(runtime, candles, len(candles) - 1)
    decision = runtime.strategy.on_bar(ctx, runtime.params)
    assert "rule" in decision or decision.get("target") == 0.0
    if decision.get("rule") == "entry_long":
        # the stop distance must be the source's 34.5%, not the 3% engine default
        price = candles[-1]["close"]
        assert decision["stop"] < price
        assert abs(price - decision["stop"]) / price == pytest.approx(0.345, abs=0.01)

    # and the engine's own tick path produces a decision record (no fabrication
    # if data is short — but here there is enough)
    state.engine._tick(runtime)
    assert runtime.last_signal is not None
    assert "mark" in runtime.last_signal


def test_compiled_runtime_survives_a_restart(api):
    """The program is persisted, so a restored instance keeps its own logic."""
    client, state = api
    _create(client)
    _seed_candles(state.lake)
    instance_id = client.post(
        "/api/agents/compiled-twin/deploy", json={"pair": "BTC/USD", "interval": 60}
    ).json()["instance"]["id"]

    from app.agents.compiled import CompiledTwin
    from app.execution.trading_engine import InstanceRuntime

    row = state.lake.get_instance(instance_id)
    restored = InstanceRuntime(row)  # what _restore_instance does on boot
    assert isinstance(restored.strategy, CompiledTwin)
    assert restored.strategy.program["rules"]["exit_long"]["text"]


def test_paused_compiled_twin_can_switch_execution_mode(api):
    client, state = api
    _create(client)
    _seed_candles(state.lake)
    instance_id = client.post(
        "/api/agents/compiled-twin/deploy", json={"pair": "BTC/USD", "interval": 60}
    ).json()["instance"]["id"]

    paused = client.post(f"/api/strategies/{instance_id}/restore")
    assert paused.status_code == 200, paused.text
    assert state.lake.get_instance(instance_id)["status"] == "paused"

    switched = client.put(f"/api/strategies/{instance_id}", json={"executionMode": "live"})
    assert switched.status_code == 200, switched.text
    assert switched.json()["executionMode"] == "live"
    assert state.lake.get_instance(instance_id)["mode"] == "live"
