"""Blueprint v1.2.0 & RUN-REPORT §4.2 verification tests.

Covers:
1. M8 lifecycle: 7-day low-PF QUARANTINED, 28-day terminal RETIRED, GA recalibration
2. Idempotent EOD Profit Factor evaluation grouped by UTC day
3. Vault sweep accounting (net - retained) & strategy_budgets DuckDB sync
4. WFO / DSR promotion gate (DSR >= 0.95) & counterfactual replay
5. Persisted LogBus events -> /api/events + /api/quant/watchdog/buffered-events
6. Leaderboard snapshot history -> /api/leaderboard/history
7. HTTP 200 empty /api/lake/query & MFE/MAE scatter on /api/quant/postmortem/analyze
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.execution.trading_engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield client, fastapi_app.state.alpha


def test_m8_four_week_retirement_and_ga_recalibration():
    from app.execution.M8StateEngine import M8StateEngine, StrategyState, RETIRED_SHADOW_WINDOW_MS

    eng = M8StateEngine()
    eng.states["s1"] = StrategyState(
        strategy_id="s1", status="ACTIVE", base_budget_usd=250.0, current_budget_usd=250.0
    )
    t0 = 1_700_000_000_000
    for day in range(7):
        asyncio.run(
            eng.update_eod_profit_factor(
                "s1",
                daily_pf=0.6,
                daily_trades_count=3,
                eod_date=f"2026-11-0{day + 1}",
                now_ms=t0 + day * 86_400_000,
            )
        )

    st = eng.get_strategy_state("s1")
    assert st is not None
    assert st.status == "QUARANTINED"
    assert st.budget_multiplier == 0.0
    assert st.quarantined_at is not None

    # After 28 days without GA recalibration -> terminal RETIRED
    res = eng.evaluate_retirement("s1", now_ms=st.quarantined_at + RETIRED_SHADOW_WINDOW_MS + 1000)
    assert res.status == "RETIRED"
    with pytest.raises(ValueError):
        eng.repromote_from_quarantine("s1")

    # If GA recalibration occurs before 28 days, repromotion succeeds
    eng2 = M8StateEngine()
    eng2.states["s2"] = StrategyState(
        strategy_id="s2", status="ACTIVE", base_budget_usd=250.0, current_budget_usd=250.0
    )
    for day in range(7):
        asyncio.run(
            eng2.update_eod_profit_factor(
                "s2",
                daily_pf=0.5,
                daily_trades_count=2,
                eod_date=f"2026-11-0{day + 1}",
                now_ms=t0 + day * 86_400_000,
            )
        )
    q_at = eng2.get_strategy_state("s2").quarantined_at
    assert q_at is not None
    eng2.record_ga_recalibration("s2", now_ms=q_at + 3 * 86_400_000)
    assert eng2.evaluate_retirement("s2", now_ms=q_at + RETIRED_SHADOW_WINDOW_MS + 1000).status == "QUARANTINED"
    assert eng2.repromote_from_quarantine("s2").status == "ACTIVE"


def test_eod_profit_factor_idempotent_and_retired_guard(api):
    client, alpha = api
    from app.execution.eod import run_eod_evaluation

    res = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "eod-probe",
        "assetPair": "BTC/USD",
        "interval": 60,
        "initialBudget": 100.0,
    })
    assert res.status_code == 200
    sid = res.json()["id"]

    # Insert losing trades across 3 distinct UTC days in DuckDB ledger
    for day_idx, day in enumerate(["2026-11-01", "2026-11-02", "2026-11-03"]):
        ts_open = int(datetime.fromisoformat(f"{day}T01:00:00+00:00").timestamp() * 1000)
        ts_close = int(datetime.fromisoformat(f"{day}T02:00:00+00:00").timestamp() * 1000)
        alpha.lake.add_trade({
            "id": f"loss-{day_idx}",
            "instance_id": sid,
            "strategy_id": "eod-probe",
            "mode": "paper",
            "pair": "BTC/USD",
            "side": "long",
            "entry_price": 50000.0,
            "exit_price": 49500.0,
            "amount": 0.1,
            "notional_usd": 4950.0,
            "gross_pnl": -50.0,
            "net_pnl": -25.0,
            "fee_usd": 1.0,
            "exit_reason": "stop_loss",
            "entry_time": f"{day}T01:00:00+00:00",
            "exit_time": f"{day}T02:00:00+00:00",
            "ts_open": ts_open,
            "ts_close": ts_close,
            "mfe_pct": 0.2,
            "mae_pct": 1.0,
            "r_multiple": -1.0,
            "zone": "CLEAN_LOSS",
        })

    # First run evaluates 2026-11-01..03 -> 3 low-PF days -> THROTTLED
    eod1 = run_eod_evaluation(alpha.engine.m8, alpha.lake, bus=alpha.bus, engine=alpha.engine, as_of_date="2026-11-03")
    inst_res = [r for r in eod1["instances"] if r["instanceId"] == sid]
    assert len(inst_res) == 1
    assert [d["date"] for d in inst_res[0]["evaluatedDays"]] == ["2026-11-01", "2026-11-02", "2026-11-03"]
    assert alpha.engine.m8.states[sid].status == "THROTTLED"
    assert alpha.engine.m8.states[sid].consecutive_low_pf_days == 3

    # Second run for same date must be idempotent
    eod2 = run_eod_evaluation(alpha.engine.m8, alpha.lake, bus=alpha.bus, engine=alpha.engine, as_of_date="2026-11-03")
    inst_res2 = [r for r in eod2["instances"] if r["instanceId"] == sid]
    assert inst_res2[0]["evaluatedDays"] == []
    assert alpha.engine.m8.states[sid].consecutive_low_pf_days == 3

    # Verify M8 EOD API endpoints
    st_resp = client.get("/api/quant/m8/eod-status")
    assert st_resp.status_code == 200
    budgets = {b["strategy_id"]: b for b in st_resp.json()["budgets"]}
    assert sid in budgets
    assert budgets[sid]["consecutive_low_pf_days"] == 3

    # Verify terminal RETIRED guard via API set-state
    st = alpha.engine.m8.states[sid]
    st.status = "RETIRED"
    st.budget_multiplier = 0.0
    alpha.lake.upsert_state(sid, "RETIRED", st.base_budget_usd, st.current_budget_usd, st.consecutive_losses, 0.0)
    token = alpha.sessions.mint("operator@alpha.internal")
    set_resp = client.post(
        "/api/quant/state-machine/set-state",
        json={"instanceId": sid, "state": "ACTIVE"},
        headers={"X-Alpha-Session": token},
    )
    assert set_resp.status_code == 409


def test_vault_sweep_retained_vs_swept_and_ledger_endpoint(api):
    client, alpha = api
    res = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "vault-probe",
        "assetPair": "BTC/USD",
        "interval": 60,
        "initialBudget": 100.0,
    })
    sid = res.json()["id"]
    rt = alpha.engine.instances[sid]
    # Simulate partial drawdown followed by large win exceeding base_budget_usd (100)
    alpha.engine.m8.states[sid].current_budget_usd = 85.0
    rt.position = {
        "id": "pos-vault-1",
        "side": "long",
        "entry_price": 50000.0,
        "entry_mark": 50000.0,
        "amount": 0.01,
        "entry_time": datetime.now(timezone.utc).isoformat(),
        "entry_epoch": 1_700_000_000.0,
        "stop_price": 49000.0,
        "take_profit": 55000.0,
        "mfe": 10.0,
        "mae": 0.0,
        "funding_usd": 0.0,
    }
    alpha.engine._close_position(rt, "take_profit", mark=55000.0)

    # Previous budget = 85.0 -> 15.0 retained to reach 100.0, remainder swept to vault
    st = alpha.engine.m8.states[sid]
    assert st.current_budget_usd == pytest.approx(100.0, abs=1e-6)
    ledger_resp = client.get(f"/api/vault/ledger?strategyId={sid}")
    assert ledger_resp.status_code == 200
    payload = ledger_resp.json()
    assert len(payload["entries"]) == 1
    entry = payload["entries"][0]
    assert entry["amount_usd"] > 0.0
    assert payload["vaultTotal"] == pytest.approx(entry["amount_usd"], abs=1e-4)
    # Verify retained + swept == trade net_pnl
    trades = alpha.lake.trades_for(instance_id=sid)
    assert len(trades) == 1
    assert entry["amount_usd"] == pytest.approx(trades[0]["net_pnl"] - 15.0, abs=1e-4)


def test_wfo_dsr_gate_and_counterfactual_replay(api):
    client, alpha = api
    from app.optimizer.genetic import evaluate_wfo_dsr_gate

    bad_gate = evaluate_wfo_dsr_gate(
        {"deflatedSharpeRatio": 0.4, "totalTrades": 10, "sharpeRatio": 0.5, "totalReturnPercent": 1.0},
        {"deflatedSharpeRatio": 0.2, "totalTrades": 4, "totalReturnPercent": -1.5, "sharpeRatio": -0.2},
    )
    assert bad_gate["passed"] is False
    assert len(bad_gate["reasons"]) >= 3

    good_gate = evaluate_wfo_dsr_gate(
        {"deflatedSharpeRatio": 0.97, "totalTrades": 42, "sharpeRatio": 2.2, "totalReturnPercent": 8.0},
        {"deflatedSharpeRatio": 0.96, "totalTrades": 15, "totalReturnPercent": 4.2, "sharpeRatio": 1.4},
    )
    assert good_gate["passed"] is True

    # Deploy blocked when individual fails WFO/DSR gate
    blocked = client.post("/api/genetic/deploy-to-orchestrator", json={
        "assetPair": "BTC/USD",
        "interval": 60,
        "strategyName": "overfit-candidate",
        "individual": {
            "genes": {"emaFast": 9, "emaSlow": 21},
            "inSampleSummary": {"deflatedSharpeRatio": 0.5, "totalTrades": 12, "sharpeRatio": 0.8, "totalReturnPercent": 2.0},
            "outOfSampleSummary": {"deflatedSharpeRatio": 0.2, "totalTrades": 3, "totalReturnPercent": -2.0, "sharpeRatio": -0.3},
        },
        "nTrials": 30,
    })
    assert blocked.status_code == 422

    # Deploy allowed when passing WFO/DSR gate
    allowed = client.post("/api/genetic/deploy-to-orchestrator", json={
        "assetPair": "BTC/USD",
        "interval": 60,
        "strategyName": "verified-candidate",
        "individual": {
            "genes": {"emaFast": 9, "emaSlow": 21},
            "inSampleSummary": {"deflatedSharpeRatio": 0.97, "totalTrades": 45, "sharpeRatio": 2.3, "totalReturnPercent": 9.0},
            "outOfSampleSummary": {"deflatedSharpeRatio": 0.96, "totalTrades": 18, "totalReturnPercent": 6.5, "sharpeRatio": 1.6},
        },
        "nTrials": 30,
    })
    assert allowed.status_code == 200
    assert allowed.json()["wfoGate"]["passed"] is True

    # Seed DuckDB candles so counterfactual replay runs on deterministic historical bars (>= 300)
    base_ts = 1_700_000_000
    candles = []
    for i in range(360):
        px = 40000.0 + i * 25.0 + 300.0 * math.sin(i / 6.0)
        candles.append({
            "time": base_ts + i * 3600,
            "open": px - 20.0,
            "high": px + 80.0,
            "low": px - 80.0,
            "close": px,
            "volume": 100.0,
        })
    alpha.lake.upsert_candles("BTC/USD", 60, candles)

    replay = client.post("/api/genetic/counterfactual-replay", json={
        "assetPair": "BTC/USD",
        "interval": 60,
        "candleCount": 360,
        "genes": {"emaFast": 8, "emaSlow": 21, "atrStopMultiplier": 1.5, "atrTakeProfitMultiplier": 3.0},
        "baselineGenes": {"emaFast": 14, "emaSlow": 42, "atrStopMultiplier": 2.0, "atrTakeProfitMultiplier": 2.5},
    })
    assert replay.status_code == 200
    rj = replay.json()
    assert "baselineSummary" in rj and "candidateSummary" in rj and "deltas" in rj
    assert rj["candlesUsed"] == 360


def test_persisted_events_leaderboard_snapshots_lake_empty_and_postmortem_scatter(api):
    client, alpha = api
    from app.logbus import LogBus

    # 1. LogBus persists to DuckDB events and reloads into a fresh LogBus
    alpha.bus.emit("info", "TestMod", "Persisted event probe", "")
    ev_resp = client.get("/api/events?module=TestMod&limit=10")
    assert ev_resp.status_code == 200
    assert any(e["message"] == "Persisted event probe" for e in ev_resp.json()["events"])

    reloaded = LogBus(capacity=512)
    reloaded.preload(alpha.lake.recent_events(limit=50))
    assert any(e["message"] == "Persisted event probe" for e in reloaded.buffer())

    wd = client.get("/api/quant/watchdog/buffered-events")
    assert wd.status_code == 200
    assert wd.json()["persistedCount"] >= 1

    # 2. HTTP 200 empty lake query
    lq = client.get("/api/lake/query?symbol=XRP/USD")
    assert lq.status_code == 200
    assert lq.json()["empty"] is True
    assert lq.json()["rows"] == []

    # 3. Leaderboard snapshot history (only traded active agents earn a rank & snapshot)
    res = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "lb-snapshot-probe",
        "assetPair": "BTC/USD",
        "interval": 60,
    })
    sid = res.json()["id"]
    alpha.lake.add_trade({
        "id": "pm-trade-1",
        "instance_id": sid,
        "strategy_id": "lb-snapshot-probe",
        "mode": "paper",
        "pair": "BTC/USD",
        "side": "long",
        "entry_price": 50000.0,
        "exit_price": 51000.0,
        "amount": 0.1,
        "notional_usd": 5100.0,
        "gross_pnl": 100.0,
        "net_pnl": 95.0,
        "fee_usd": 5.0,
        "exit_reason": "take_profit",
        "entry_time": "2026-11-10T01:00:00+00:00",
        "exit_time": "2026-11-10T02:00:00+00:00",
        "ts_open": 1_700_000_000_000,
        "ts_close": 1_700_003_600_000,
        "mfe_pct": 2.4,
        "mae_pct": 0.4,
        "r_multiple": 1.8,
        "zone": "GOOD",
    })
    lb = client.get("/api/leaderboard")
    assert lb.status_code == 200
    hist = client.get("/api/leaderboard/history?limit=20")
    assert hist.status_code == 200
    assert any(h["instance_id"] == sid for h in hist.json()["snapshots"])

    # 4. Postmortem GET & POST return scatter trades
    pm_get = client.get("/api/quant/postmortem/analyze")
    assert pm_get.status_code == 200
    assert len(pm_get.json()["trades"]) == 1
    assert pm_get.json()["trades"][0]["mfePct"] == 2.4
    pm_post = client.post("/api/quant/postmortem/analyze", json={})
    assert pm_post.status_code == 200
    assert len(pm_post.json()["trades"]) == 1
