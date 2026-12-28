from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import _require_live_execution
from app.config import load_settings
from app.mcp.KrakenMCPBridge import KrakenMCPBridge
from app.propfirm.validator import run_autotest, wilson_lower_bound
from app.storage.lake import DataLake


def _trade(i, pnl=2.0, mae=0.0):
    return {
        "exit_time": "2025-01-01T12:00:00+00:00",
        "notional_usd": 100.0,
        "gross_pnl_usd": pnl,
        "fee_usd": 0.0,
        "funding_usd": 0.0,
        "mae_pct": mae,
    }


def _rules():
    return {"initialBalance": 1000, "dailyLossLimitPct": 5, "maxDrawdownPct": 10,
            "profitTargetPct": 1, "drawdownType": "static", "minimumTradingDays": 0}


def _costs():
    return {"spreadBps": 0, "slippageBps": 0, "commissionBps": 0}


def test_wilson_lower_bound_known_case():
    assert 0.65 < wilson_lower_bound(25, 30) < 0.70


def test_robust_requires_minimum_outer_runs_and_oos_trades():
    result = run_autotest([_trade(i) for i in range(100)], _rules(), 30, _costs())
    assert result["badge"] == "Validiert / Robust"
    assert result["oosTrades"] == 100
    assert result["gates"]["sampleSize"]


def test_multi_set_validation_requires_computed_dsr_and_pbo():
    result = run_autotest([_trade(i) for i in range(100)], _rules(), 30, _costs(), None, 2)
    assert not result["gates"]["overfit"]
    assert result["badge"] != "Validiert / Robust"


def test_multi_set_validation_computes_deflated_sharpe_and_pbo_on_server_matrix():
    matrix = [[0.001 + ((i % 5) - 2) * 0.0001, 0.0005 - ((i % 7) - 3) * 0.0001] for i in range(32)]
    result = run_autotest([_trade(i) for i in range(100)], _rules(), 30, _costs(), matrix, 2)
    assert result["dsr"] is not None
    assert result["pbo"] is not None
    assert 0 <= result["pbo"] <= 1


def test_small_oos_set_never_gets_robust_badge():
    result = run_autotest([_trade(i) for i in range(99)], _rules(), 100, _costs())
    assert result["badge"] != "Validiert / Robust"
    assert not result["gates"]["sampleSize"]


def test_adverse_excursion_is_checked_trade_by_trade():
    trades = [_trade(i, pnl=0, mae=0) for i in range(99)] + [_trade(99, pnl=0, mae=60)]
    result = run_autotest(trades, _rules(), 30, _costs())
    assert result["dailyLossViolationProbability"] == 1
    assert result["badge"] == "Nicht bestanden"


def test_costs_reduce_trade_outcome():
    costs = {"spreadBps": 10, "slippageBps": 10, "commissionBps": 10}
    result = run_autotest([_trade(i, pnl=0.1) for i in range(100)], _rules(), 30, costs)
    assert result["passRate"] == 0


def test_environment_cannot_auto_arm_live_mode(monkeypatch):
    monkeypatch.setenv("ALPHA_EXECUTION_MODE", "live")
    monkeypatch.setenv("ALPHA_LIVE_TRADING_ENABLED", "true")
    monkeypatch.setenv("KRAKEN_SPOT_API_KEY", "spot-key")
    monkeypatch.setenv("KRAKEN_SPOT_PRIVATE_KEY", "spot-secret")
    monkeypatch.setenv("KRAKEN_FUTURES_API_KEY", "futures-key")
    monkeypatch.setenv("KRAKEN_FUTURES_PRIVATE_KEY", "futures-secret")
    settings = load_settings()
    assert settings.execution_mode == "paper"
    assert settings.live_credentials_verified is False


def test_live_order_guard_rejects_unverified_server_mode():
    settings = SimpleNamespace(live_trading_enabled=True, execution_mode="live", live_credentials_verified=False,
                               spot=SimpleNamespace(configured=True), futures=SimpleNamespace(configured=True))
    state = SimpleNamespace(settings=settings, sessions=SimpleNamespace(verify=lambda token: {"user": "test"}))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(alpha=state)),
                              headers={}, query_params={})
    with pytest.raises(HTTPException) as error:
        _require_live_execution(request, "spot")
    assert error.value.status_code == 423


def test_mcp_order_tools_are_blocked_when_server_is_paper():
    bridge = KrakenMCPBridge.__new__(KrakenMCPBridge)
    bridge.settings = SimpleNamespace(live_trading_enabled=False, execution_mode="paper", live_credentials_verified=False,
                                      spot=SimpleNamespace(configured=True, key_preview="s•••"),
                                      futures=SimpleNamespace(configured=True, key_preview="f•••"))
    result = bridge.execute_tool("place_spot_order", {"pair": "BTC/USD", "side": "buy", "volume": 1})
    assert result["status"] == "blocked"


def test_challenge_and_validation_survive_lake_reopen(tmp_path):
    path = str(tmp_path / "paper_challenge.duckdb")
    lake = DataLake(path)
    lake.save_prop_validation({"validation_id": "v-1", "strategy_name": "Strategy", "challenge_name": "Challenge",
                               "badge": "Validiert / Robust", "metrics": {"wilsonLcb95": 0.7}, "rules": {"maxDrawdownPct": 8},
                               "params": {"strategyType": "EMA_TREND_RSI"}, "trades": [], "created_at": 1})
    lake.save_prop_paper_challenge("c-1", "v-1", {"status": "running", "balance": 1000, "openPositionDetails": {"amount": 0.1}})
    lake.close()
    reopened = DataLake(path)
    assert reopened.get_latest_prop_challenge()["state"]["openPositionDetails"]["amount"] == 0.1
    assert reopened.get_active_prop_challenge()["validationId"] == "v-1"
    assert reopened.list_prop_validations()[0]["badge"] == "Validiert / Robust"
    reopened.close()
