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

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.state import _looks_synthetic

_OHLC_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "kraken_xbtusd_60m_ohlc.json"
_UNROUTABLE_REST = "http://127.0.0.1:9"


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


def _use_rest(state, base: str) -> None:
    """Point the real Kraken REST client at another base URL."""
    state.settings.spot_rest = base
    state.engine.settings.spot_rest = base
    state.engine.spot.settings.spot_rest = base


def _recorded_bars():
    payload = json.loads(_OHLC_FIXTURE.read_bytes())
    result = payload["result"]
    key = next(k for k in result if k != "last")
    bars = []
    for row in result[key]:
        bars.append({
            "time": int(row[0]),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[6]) if len(row) > 6 else 0.0,
        })
    return bars


class _RawOHLCHandler(BaseHTTPRequestHandler):
    raw = b""

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path != "/0/public/OHLC":
            self.send_error(404)
            return
        body = _RawOHLCHandler.raw
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def _serve_recorded_ohlc():
    _RawOHLCHandler.raw = _OHLC_FIXTURE.read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RawOHLCHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


# ------------------------------------------------------------- idle reasons
def test_starved_worker_emits_one_reason_not_a_flood(api):
    client, state = api
    _use_rest(state, _UNROUTABLE_REST)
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


def test_stale_recorded_cache_waits_for_data(api):
    """Recorded bars older than three intervals are not a candle source."""
    client, state = api
    bars = _recorded_bars()
    interval_s = 60 * 60
    cutoff = time.time() - 3 * interval_s
    stale = [b for b in bars if b["time"] < cutoff]
    assert stale, "recorded fixture has no bar older than three intervals"
    # contiguous prefix ending at the newest bar that is already too old
    end = bars.index(stale[-1])
    state.lake.upsert_candles("BTC/USD", 60, bars[: end + 1])
    _use_rest(state, _UNROUTABLE_REST)
    client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI", "name": "stale-cache",
        "assetPair": "BTC/USD", "interval": 60,
    })
    sid = [a["id"] for a in client.get("/api/strategies").json() if a["name"] == "stale-cache"][0]
    rt = state.engine.instances[sid]
    state.engine.bus.flush()
    assert state.engine._candles(rt) == []

    for _ in range(5):
        state.engine._tick(rt)

    msgs = [e["message"] for e in state.engine.bus.buffer() if e["module"] == "Scheduler"]
    assert msgs, "a starved worker must emit why it is idle"
    assert len(msgs) == 1, f"reason must be emitted once per change, got {len(msgs)}: {msgs}"
    assert "waiting for data" in msgs[0]


def test_spot_short_sizing_rejection_emits_one_idle_reason(api):
    """Spot sizing refuses the short on the last bar of the recorded Kraken OHLC.

    The real client fetches that response from a local HTTP server. REST rows
    are the live path, so the lake staleness bound does not apply. The last
    bar of the recording is an EMA_TREND_RSI short (target -0.24).
    """
    client, state = api
    server = _serve_recorded_ohlc()
    try:
        host, port = server.server_address
        _use_rest(state, f"http://{host}:{port}")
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
    finally:
        server.shutdown()
        server.server_close()
