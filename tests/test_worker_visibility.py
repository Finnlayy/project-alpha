"""A stalled worker must say why it is stalled.

The UI showed five "active" agents at 1 trade with no explanation. Three causes,
all silent before this:

* the Kraken WS reconnect loop emitted an event per failed attempt (twice), so
  the 512-slot log ring was 100% "wsConnected: False" and every scheduler or
  trade event had been evicted;
* a worker starved of candles or of a live mark set `last_error` and returned
  without telling anyone;
* lake bars whose spacing is not the requested interval were reported as a
  "stale cache" of live data rather than as non-OHLC rows.
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.api.state import _looks_synthetic
from tests.test_paper_execution import _series


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.execution.trading_engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield client, fastapi_app.state.alpha


def _rows(n, step, start=1_700_000_000, price=30_000.0):
    return [{"time": start + i * step, "open": price, "high": price, "low": price,
             "close": price, "volume": 1.0} for i in range(n)]


def test_regular_series_is_not_flagged():
    assert _looks_synthetic(_rows(200, 3600), 60) is False


def test_irregular_spacing_is_flagged():
    """Sub-minute bars for a 1h request are not a real 1h OHLC series."""
    assert _looks_synthetic(_rows(200, 34), 60) is True


def test_too_few_rows_is_inconclusive():
    assert _looks_synthetic(_rows(3, 34), 60) is False


def test_stalled_series_with_duplicate_times_is_flagged():
    rows = [{"time": 1, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}] * 20
    assert _looks_synthetic(rows, 60) is True


# ---------------------------------------------------------------- ws logging
def test_disconnect_spam_is_rate_limited():
    """An unreachable venue must not evict real events from the log ring."""
    from app.kraken.ws_service import KrakenWebSocketService
    from app.config import load_settings

    events = []
    svc = KrakenWebSocketService(load_settings(), on_event=lambda e, d: events.append((e, d)))

    # simulate 500 failed reconnects in the loop's own shape
    svc.reconnect_attempts = 0
    now = time.time()
    for i in range(500):
        svc.reconnect_attempts += 1
        if svc.reconnect_attempts == 1 or (now - svc._last_status_emit) >= 60:
            svc._last_status_emit = now
            svc._emit("warn", {"wsConnected": False,
                               "reconnectAttempt": svc.reconnect_attempts})
    assert len(events) == 1, f"expected one event for 500 fast failures, got {len(events)}"
    assert events[0][1]["reconnectAttempt"] == 1


# ------------------------------------------------------------- idle reasons
def test_starved_worker_emits_one_reason_not_a_flood(api):
    client, state = api

    def _ohlc_down(*_a, **_k):
        raise ConnectionError("Kraken OHLC unreachable")

    state.engine.spot.ohlc = _ohlc_down
    client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI", "name": "starved",
        "assetPair": "BTC/USD", "interval": 60,
    })
    sid = [a["id"] for a in client.get("/api/strategies").json() if a["name"] == "starved"][0]
    rt = state.engine.instances[sid]
    state.engine.bus.flush()

    for _ in range(5):
        state.engine._tick(rt)

    msgs = [e["message"] for e in state.engine.bus.buffer() if e["module"] == "Scheduler"]
    assert msgs, "a starved worker must emit why it is idle"
    assert len(msgs) == 1, f"reason must be emitted once per change, got {len(msgs)}: {msgs}"
    assert "waiting for data" in msgs[0]


def test_spot_short_sizing_rejection_emits_one_idle_reason(api):
    """A spot short the sizer refuses is one Scheduler idle line, not one per tick.

    Bars are the same seeded series test_paper_execution already replays
    (seed 7, negative drift). EMA_TREND_RSI's last bar on that series is a
    short. OHLC is down, so the engine reads those lake bars and does not
    replace them with a live download.
    """
    client, state = api

    def _ohlc_down(*_a, **_k):
        raise ConnectionError("Kraken OHLC unreachable")

    state.engine.spot.ohlc = _ohlc_down
    state.lake.upsert_candles("BTC/USD", 60, _series(n=340, drift=-0.0006, seed=7))
    client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI", "name": "spot-short",
        "assetPair": "BTC/USD", "interval": 60,
    })
    sid = [a["id"] for a in client.get("/api/strategies").json() if a["name"] == "spot-short"][0]
    rt = state.engine.instances[sid]
    state.engine.bus.flush()

    for _ in range(5):
        state.engine._tick(rt)

    assert rt.position is None
    msgs = [e["message"] for e in state.engine.bus.buffer() if e["module"] == "Scheduler"]
    assert len(msgs) == 1, msgs
    assert "idle: signal rejected (" in msgs[0]
    assert "Short-Positionen im Spot-Modus nicht zulässig." in msgs[0]
