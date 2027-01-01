"""Academy learning loop: persisted findings, paper-only challengers, holdout gates."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.academy.learning import AcademyLearner, compare_holdout, execution_market, normalized_params, strategy_version
from app.strategies.registry import get_strategy
from app.storage.lake import DataLake


def _candles(n: int = 800, start: float = 100.0) -> list[dict]:
    rows = []
    price = start
    ts = 1_700_000_000
    for i in range(n):
        price = price * (1.001 if i % 7 else 0.999)
        rows.append({
            "time": ts + i * 300,
            "open": price,
            "high": price * 1.002,
            "low": price * 0.998,
            "close": price,
            "volume": 10.0,
        })
    return rows


class _FakeOptimizer:
    def __init__(self, genes, gate_passed: bool):
        self.genes = genes
        self.gate_passed = gate_passed

    def run(self, *args, **kwargs):
        return {
            "ok": True,
            "bestIndividual": {
                "genes": self.genes,
                "inSampleSummary": {"totalTrades": 40, "deflatedSharpeRatio": 0.99, "totalReturnPercent": 4.0},
                "outOfSampleSummary": {"totalTrades": 12, "deflatedSharpeRatio": 0.98, "totalReturnPercent": 2.0, "sharpeRatio": 1.1},
                "wfoGate": {"passed": self.gate_passed, "reasons": [] if self.gate_passed else ["forced reject"]},
            },
        }


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    monkeypatch.setenv("ALPHA_ACADEMY_LEARN_ENABLED", "false")
    from app.execution.trading_engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield client, fastapi_app.state.alpha


def test_holdout_gate_requires_sample_and_better_challenger():
    thin = compare_holdout(
        {"totalTrades": 2, "totalReturnPercent": 1.0, "maxDrawdownPercent": 1.0},
        {"totalTrades": 8, "totalReturnPercent": 3.0, "maxDrawdownPercent": 0.5},
    )
    assert thin["passed"] is False
    worse = compare_holdout(
        {"totalTrades": 8, "totalReturnPercent": 2.0, "maxDrawdownPercent": 1.0},
        {"totalTrades": 8, "totalReturnPercent": 1.5, "maxDrawdownPercent": 0.4},
    )
    assert worse["passed"] is False
    better = compare_holdout(
        {"totalTrades": 8, "totalReturnPercent": 1.0, "maxDrawdownPercent": 2.0},
        {"totalTrades": 9, "totalReturnPercent": 2.5, "maxDrawdownPercent": 1.5},
    )
    assert better["passed"] is True


def test_finding_survives_lake_reopen(tmp_path):
    path = str(tmp_path / "academy.duckdb")
    lake = DataLake(path)
    lake.save_academy_finding({
        "id": "find-1",
        "instance_id": "ema-1",
        "strategy_version": "abc",
        "strategy_type": "EMA_TREND_RSI",
        "params": {"ema_fast": 12},
        "trade_ids": ["tr-1"],
        "created_at": 10,
        "validation_status": "gate_rejected",
        "limitations": "gate",
        "evidence": {"finding": "challenger failed WFO/DSR gate"},
    })
    lake.close()
    again = DataLake(path)
    rows = again.academy_findings(instance_id="ema-1")
    again.close()
    assert len(rows) == 1
    assert rows[0]["tradeIds"] == ["tr-1"]
    assert rows[0]["params"]["ema_fast"] == 12
    assert rows[0]["validationStatus"] == "gate_rejected"


def test_short_history_blocks_and_does_not_change_champion(api):
    client, alpha = api
    started = alpha.engine.start_instance(
        "EMA_TREND_RSI", "champ", "BTC/USD", 5, {"ema_fast": 12, "ema_slow": 72}, mode="paper", initial_balance=100.0,
    )
    before = dict(alpha.lake.get_instance(started["id"])["params"])
    learner = AcademyLearner(alpha)
    result = learner.run_pass(started["id"], candles=_candles(40))
    finding = result["findings"][0]
    assert finding["validationStatus"] == "blocked"
    assert alpha.lake.get_instance(started["id"])["params"] == before
    assert alpha.lake.academy_findings(instance_id=started["id"])[0]["strategyVersion"] == strategy_version(
        started["id"], normalized_params("EMA_TREND_RSI", before),
    )
    stored = client.get("/api/academy/findings", params={"instanceId": started["id"]}).json()["findings"]
    assert stored[0]["validationStatus"] == "blocked"


def test_starved_optimizer_is_recorded_as_gate_rejection(api):
    client, alpha = api
    started = alpha.engine.start_instance(
        "EMA_TREND_RSI", "champ", "BTC/USD", 5,
        {"ema_fast": 12, "ema_slow": 72, "rsi_period": 14, "rsi_entry_max": 66, "rsi_exit": 35, "atr_period": 18, "atr_stop_mult": 3.5, "atr_tp_mult": 6.75, "risk_fraction": 0.6},
        mode="paper", initial_balance=100.0,
    )

    class _Starved:
        def run(self, *args, **kwargs):
            return {
                "ok": True,
                "bestIndividual": None,
                "populationNote": "Every genome scored fitness 0 because each in-sample backtest had fewer than 30 trades.",
                "population": [{
                    "genes": {"ema_fast": 10, "ema_slow": 69, "rsi_period": 15, "rsi_entry_max": 69, "rsi_exit": 35, "atr_period": 21, "atr_stop_mult": 4.8, "atr_tp_mult": 5.2, "risk_fraction": 0.4},
                    "inSampleSummary": {"totalTrades": 11, "deflatedSharpeRatio": 0.0, "totalReturnPercent": -1.3},
                    "outOfSampleSummary": {"totalTrades": 0, "deflatedSharpeRatio": 0.0, "totalReturnPercent": 0.0, "sharpeRatio": 0.0},
                    "wfoGate": {"passed": False, "reasons": ["in-sample trades 11 < 30"]},
                }],
            }

    learner = AcademyLearner(alpha, optimizer_factory=lambda strategy, seed=42: _Starved())
    finding = learner.run_pass(started["id"], candles=_candles(800))["findings"][0]
    assert finding["validationStatus"] == "gate_rejected"
    assert finding["proposedParams"]["ema_fast"] == 10
    assert finding["challengerId"] is None
    assert alpha.lake.get_instance(started["id"])["params"]["ema_fast"] == 12


def test_failed_gate_keeps_champion_and_starts_no_challenger(api, monkeypatch):
    client, alpha = api
    started = alpha.engine.start_instance(
        "EMA_TREND_RSI", "champ", "BTC/USD", 5,
        {"ema_fast": 12, "ema_slow": 72, "rsi_period": 14, "rsi_entry_max": 66, "rsi_exit": 35, "atr_period": 18, "atr_stop_mult": 3.5, "atr_tp_mult": 6.75, "risk_fraction": 0.6},
        mode="paper", initial_balance=100.0,
    )
    genes = {"ema_fast": 8, "ema_slow": 40, "rsi_period": 10, "rsi_entry_max": 60, "rsi_exit": 30, "atr_period": 12, "atr_stop_mult": 2.0, "atr_tp_mult": 4.0, "risk_fraction": 0.4}
    learner = AcademyLearner(alpha, optimizer_factory=lambda strategy, seed=42: _FakeOptimizer(genes, False))
    result = learner.run_pass(started["id"], candles=_candles(800))
    finding = result["findings"][0]
    assert finding["validationStatus"] == "gate_rejected"
    assert finding["challengerId"] is None
    assert alpha.lake.get_instance(started["id"])["params"]["ema_fast"] == 12
    assert started["id"] in alpha.engine.instances
    assert all(not str(rt.spec.get("genome_source") or "").startswith("academy-challenger:") for rt in alpha.engine.instances.values())


def test_failed_holdout_rolls_challenger_back(api, monkeypatch):
    client, alpha = api
    started = alpha.engine.start_instance(
        "EMA_TREND_RSI", "champ", "BTC/USD", 5,
        {"ema_fast": 12, "ema_slow": 72, "rsi_period": 14, "rsi_entry_max": 66, "rsi_exit": 35, "atr_period": 18, "atr_stop_mult": 3.5, "atr_tp_mult": 6.75, "risk_fraction": 0.6},
        mode="paper", initial_balance=100.0,
    )
    genes = {"ema_fast": 8, "ema_slow": 40, "rsi_period": 10, "rsi_entry_max": 60, "rsi_exit": 30, "atr_period": 12, "atr_stop_mult": 2.0, "atr_tp_mult": 4.0, "risk_fraction": 0.4}

    class _Result:
        def __init__(self, summary):
            self.ok = True
            self.error = None
            self.summary = summary

    def fake_backtest(strategy, params, candles, config, pair="", n_trials=1):
        if int(params.get("ema_fast") or 0) == 8:
            return _Result({"totalTrades": 8, "totalReturnPercent": 0.2, "maxDrawdownPercent": 3.0})
        return _Result({"totalTrades": 8, "totalReturnPercent": 1.5, "maxDrawdownPercent": 1.0})

    monkeypatch.setattr("app.academy.learning.run_backtest", fake_backtest)
    learner = AcademyLearner(alpha, optimizer_factory=lambda strategy, seed=42: _FakeOptimizer(genes, True))
    result = learner.run_pass(started["id"], candles=_candles(800))
    finding = result["findings"][0]
    assert finding["validationStatus"] == "challenger_rejected"
    challenger_id = finding["challengerId"]
    assert challenger_id
    assert alpha.lake.get_instance(challenger_id)["status"] == "stopped"
    assert alpha.lake.get_instance(started["id"])["params"]["ema_fast"] == 12
    assert alpha.lake.get_instance(started["id"])["status"] == "active"


def test_passing_holdout_promotes_paper_challenger_without_mutating_champion(api, monkeypatch):
    client, alpha = api
    started = alpha.engine.start_instance(
        "EMA_TREND_RSI", "champ", "BTC/USD", 5,
        {"ema_fast": 12, "ema_slow": 72, "rsi_period": 14, "rsi_entry_max": 66, "rsi_exit": 35, "atr_period": 18, "atr_stop_mult": 3.5, "atr_tp_mult": 6.75, "risk_fraction": 0.6},
        mode="paper", initial_balance=100.0,
    )
    genes = {"ema_fast": 8, "ema_slow": 40, "rsi_period": 10, "rsi_entry_max": 60, "rsi_exit": 30, "atr_period": 12, "atr_stop_mult": 2.0, "atr_tp_mult": 4.0, "risk_fraction": 0.4}

    class _Result:
        def __init__(self, summary):
            self.ok = True
            self.error = None
            self.summary = summary

    def fake_backtest(strategy, params, candles, config, pair="", n_trials=1):
        if int(params.get("ema_fast") or 0) == 8:
            return _Result({"totalTrades": 9, "totalReturnPercent": 3.0, "maxDrawdownPercent": 1.0})
        return _Result({"totalTrades": 8, "totalReturnPercent": 1.0, "maxDrawdownPercent": 2.0})

    monkeypatch.setattr("app.academy.learning.run_backtest", fake_backtest)
    learner = AcademyLearner(alpha, optimizer_factory=lambda strategy, seed=42: _FakeOptimizer(genes, True))
    result = learner.run_pass(started["id"], candles=_candles(800))
    finding = result["findings"][0]
    assert finding["validationStatus"] == "promoted"
    challenger = alpha.lake.get_instance(finding["challengerId"])
    assert challenger["mode"] == "paper"
    assert challenger["status"] == "active"
    assert challenger["params"]["ema_fast"] == 8
    assert alpha.lake.get_instance(started["id"])["params"]["ema_fast"] == 12
    assert alpha.settings.execution_mode == "paper"


def test_drill_id_is_required_and_missing_data_cannot_pass(api, monkeypatch):
    client, alpha = api
    missing = client.post("/api/academy/drills/run", json={})
    assert missing.status_code == 422
    unknown = client.post("/api/academy/drills/run", json={"drillId": "drill-99"})
    assert unknown.status_code == 404

    monkeypatch.setattr(alpha, "candle_cache", lambda *args, **kwargs: ([], "unavailable"))
    blocked = client.post("/api/academy/drills/run", json={"drillId": "drill-01"})
    assert blocked.status_code == 200
    body = blocked.json()
    assert body["status"] == "blocked"
    assert body["score"] == 0
    runs = alpha.lake.academy_drill_runs(drill_id="drill-01")
    assert runs and runs[0]["status"] == "blocked"


def test_perp_market_type_and_clamped_version_match_runtime():
    assert execution_market({}, {"market_type": "PERP"}) == "PERP"
    assert execution_market({}, {"marketType": "perp"}) == "PERP"
    partial = {"ema_fast": 12}
    clamped = get_strategy("EMA_TREND_RSI").clamp_genes(partial)
    assert strategy_version("ema-1", normalized_params("EMA_TREND_RSI", partial)) == strategy_version("ema-1", clamped)
    assert strategy_version("ema-1", partial) != strategy_version("ema-1", clamped)


def test_perp_champion_keeps_market_type_on_search_and_challenger(api, monkeypatch):
    client, alpha = api
    started = alpha.engine.start_instance(
        "EMA_TREND_RSI", "champ", "BTC/USD", 5,
        {"ema_fast": 12, "ema_slow": 72, "rsi_period": 14, "rsi_entry_max": 66, "rsi_exit": 35,
         "atr_period": 18, "atr_stop_mult": 3.5, "atr_tp_mult": 6.75, "risk_fraction": 0.6,
         "market_type": "PERP"},
        mode="paper", initial_balance=100.0,
    )
    genes = {"ema_fast": 8, "ema_slow": 40, "rsi_period": 10, "rsi_entry_max": 60, "rsi_exit": 30,
             "atr_period": 12, "atr_stop_mult": 2.0, "atr_tp_mult": 4.0, "risk_fraction": 0.4}
    seen = {}

    class _Capture(_FakeOptimizer):
        def run(self, candles, config, *args, **kwargs):
            seen["market"] = config.market_type
            return super().run(candles, config, *args, **kwargs)

    class _Result:
        def __init__(self, summary):
            self.ok = True
            self.error = None
            self.summary = summary

    def fake_backtest(strategy, params, candles, config, pair="", n_trials=1):
        seen.setdefault("holdout", []).append(config.market_type)
        if int(params.get("ema_fast") or 0) == 8:
            return _Result({"totalTrades": 9, "totalReturnPercent": 3.0, "maxDrawdownPercent": 1.0})
        return _Result({"totalTrades": 8, "totalReturnPercent": 1.0, "maxDrawdownPercent": 2.0})

    monkeypatch.setattr("app.academy.learning.run_backtest", fake_backtest)
    learner = AcademyLearner(alpha, optimizer_factory=lambda strategy, seed=42: _Capture(genes, True))
    finding = learner.run_pass(started["id"], candles=_candles(800))["findings"][0]
    assert seen["market"] == "PERP"
    assert seen["holdout"] == ["PERP", "PERP"]
    assert finding["validationStatus"] == "promoted"
    challenger = alpha.lake.get_instance(finding["challengerId"])
    assert challenger["params"].get("marketType") == "PERP" or challenger["params"].get("market_type") == "PERP"
    runtime = alpha.engine.instances[finding["challengerId"]]
    assert runtime.spec.get("market_type") == "PERP"
    stored = alpha.lake.get_instance(started["id"])
    assert finding["strategyVersion"] == strategy_version(
        started["id"], normalized_params("EMA_TREND_RSI", stored["params"]),
    )


def test_academy_registry_lists_contestants_not_fake_scores(api):
    client, alpha = api
    started = alpha.engine.start_instance("EMA_TREND_RSI", "champ", "BTC/USD", 5, {"ema_fast": 12}, mode="paper")
    rows = client.get("/api/academy/strategies").json()
    assert any(row["id"] == started["id"] for row in rows)
    career = client.get(f"/api/academy/strategies/{started['id']}/career").json()
    assert career["career_entries"] == []
