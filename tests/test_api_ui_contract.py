"""API → UI contract: the shapes the panels actually render.

Found by rendering every page of the real app in jsdom and switching views.
Three pages blanked themselves (and, with no error boundary, the whole app):

* Overview  — `/api/logs` returned raw ledger trades, so `order.price` was
  undefined and `${undefined.toLocaleString()}` threw in MarketPanel.
* Queues    — `/api/queue-matrices` did the same for `allTimeTrades`.
* Data Lake — the API sends epoch SECONDS, the panel called `.substring()` on
  them.

Each test below pins the field the component reads, not just the status code.
"""
from __future__ import annotations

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


def _seed_trade(state, iid="ACT-UI", net=12.5, entry=25000.0, exit_=25250.0):
    state.lake.upsert_instance({
        "id": iid, "strategy_type": "EMA_TREND_RSI", "name": f"ui {iid}",
        "symbol": "BTC/USD", "interval_min": 60, "mode": "paper", "status": "active",
        "params": {}, "initial_balance": 100.0,
    })
    state.lake.add_trade({
        "id": f"t-{iid}", "instance_id": iid, "strategy_id": iid, "mode": "paper",
        "pair": "BTC/USD", "side": "long",
        "entry_time": "2026-01-01T00:00:00Z", "exit_time": "2026-01-01T01:00:00Z",
        "ts_open": 1_767_225_600_000, "ts_close": 1_767_229_200_000,
        "entry_price": entry, "exit_price": exit_, "amount": 0.01,
        "notional_usd": 252.5, "fee_usd": 0.1, "funding_usd": 0.0,
        "gross_pnl": net, "net_pnl": net, "mfe_pct": 1.0, "mae_pct": -0.1,
        "exit_reason": "TAKE_PROFIT", "r_multiple": 1.2, "zone": "CLEAN_WIN",
    })


ORDER_FIELDS = ("id", "type", "price", "total", "pair", "timestamp", "status")


def test_logs_orders_match_the_tradeorder_shape(api):
    """MarketPanel renders `${order.price.toLocaleString()}` — it must exist."""
    client, state = api
    _seed_trade(state)

    orders = client.get("/api/logs").json()["orders"]
    assert orders, "a seeded trade must surface as an order"
    for o in orders:
        for field in ORDER_FIELDS:
            assert field in o, f"order missing {field!r} — the panel will crash"
        assert isinstance(o["price"], (int, float)) and o["price"] > 0
        assert isinstance(o["total"], (int, float))
        assert o["type"] in ("buy", "sell")
        assert o["status"] == "filled"


def test_queue_matrix_trades_are_projected_too(api):
    """QueueMatrixPanel renders the same fields from allTimeTrades."""
    client, state = api
    _seed_trade(state, "ACT-QM")

    paper = client.get("/api/queue-matrices").json()["paper"]
    for t in paper["allTimeTrades"]:
        for field in ("price", "total", "type", "pair"):
            assert field in t and t[field] is not None, f"allTimeTrades missing {field}"
        assert isinstance(t["price"], (int, float))


def test_lake_summary_times_are_epoch_numbers_or_strings(api):
    """DataLakePanel used `.substring()`; the API sends epoch seconds."""
    client, state = api
    state.lake.upsert_candles("BTC/USD", 60, [
        {"time": 1_700_000_000 + i * 3600, "open": 25000.0, "high": 25100.0,
         "low": 24900.0, "close": 25050.0, "volume": 1.0} for i in range(30)
    ])
    symbols = client.get("/api/lake/summary").json()["symbols"]
    assert symbols
    for s in symbols:
        for key in ("start_time", "end_time"):
            assert isinstance(s[key], (int, float, str)), (
                f"{key} must be an epoch number or an ISO string — the panel formats both, "
                f"and calling .substring() on a number blanks the page"
            )
            if isinstance(s[key], str):
                assert len(s[key]) >= 10


def test_lake_query_rows_include_symbol_and_iso_timestamp(api):
    """The query table reads symbol and timestamp; raw epoch `time` alone left both blank."""
    client, state = api
    interval = state.settings.default_interval
    state.lake.upsert_candles("BTC/USD", interval, [
        {"time": 1_700_000_000 + i * interval * 60, "open": 25000.0, "high": 25100.0,
         "low": 24900.0, "close": 25050.0, "volume": 1.0} for i in range(5)
    ])
    payload = client.get("/api/lake/query?symbol=BTC/USD&limit=5").json()
    assert payload["empty"] is False
    assert payload["records"]
    for row in payload["records"]:
        assert row["symbol"] == "BTC/USD"
        assert isinstance(row["timestamp"], str) and row["timestamp"].endswith("Z")
        assert isinstance(row["time"], (int, float))


def test_no_endpoint_emits_a_bare_undefined_price(api):
    """Regression guard: every trade-shaped payload agrees on its price field."""
    client, state = api
    _seed_trade(state, "ACT-ALL")
    logs = client.get("/api/logs").json()["orders"]
    qm = client.get("/api/queue-matrices").json()["paper"]["allTimeTrades"]
    for payload, label in ((logs, "/api/logs"), (qm, "/api/queue-matrices")):
        for row in payload:
            assert "price" in row and row["price"] is not None, (
                f"{label} row lacks a usable price: keys={sorted(row)[:8]}"
            )
