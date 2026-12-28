"""Tests for the multi-source market data cascade + OHLC import.

The key property under test: this layer must NEVER invent candles. Architect's
reference implementation fills a provider slot with a seeded statistical series
anchored to one live ticker and labels it SUCCESS; Projekt:Alpha must instead
report the provider as failed and return nothing.
"""
import json

import httpx
import pytest

from app.config import Settings
from app.data.routing import CandleResult, _clean, fetch_candles_cascade, fetch_kraken
from app.tools.import_ohlc import parse_payload, validate


def _row(t, o=100.0, h=101.0, l=99.0, c=100.5, v=1.0):
    return {"time": t, "open": o, "high": h, "low": l, "close": c, "volume": v}


def test_cascade_returns_nothing_when_all_providers_fail(monkeypatch):
    """All providers offline -> empty result, no synthetic fallback."""

    def boom(*a, **k):
        raise httpx.ConnectError("offline (test)")

    providers = [("KRAKEN", boom, "https://example.invalid/1"), ("BINANCE", boom, "https://example.invalid/2")]
    res = fetch_candles_cascade(Settings(), "BTC/USD", 60, 120, providers=providers)

    assert isinstance(res, CandleResult)
    assert res.candles == []
    assert res.provider is None
    assert [t.status for t in res.trace] == ["OFFLINE", "OFFLINE"]
    # explicitly: nothing was fabricated to fill the gap
    assert all(t.candles == 0 for t in res.trace)


def test_cascade_uses_first_provider_with_real_bars():
    def empty(*a, **k):
        return []

    def good(*a, **k):
        return [_row(1000 + i * 3600) for i in range(5)]

    providers = [("KRAKEN", empty, "e1"), ("MEXC", good, "e2")]
    called = []
    providers[1] = ("MEXC", lambda *a, **k: (called.append("mexc"), good())[1], "e2")

    res = fetch_candles_cascade(Settings(), "BTC/USD", 60, 120, providers=providers)
    assert res.provider == "MEXC"
    assert len(res.candles) == 5
    assert [t.status for t in res.trace] == ["EMPTY", "SUCCESS"]
    assert "mexc" in called


def test_cascade_records_provider_errors_without_raising():
    def broken(*a, **k):
        raise RuntimeError("HTTP 429")

    res = fetch_candles_cascade(Settings(), "BTC/USD", 60, 5, providers=[("PIONEX", broken, "e")])
    assert res.candles == []
    assert res.trace[0].status == "ERROR"
    assert "429" in res.trace[0].message


def test_clean_rejects_malformed_bars_and_sorts():
    rows = [
        _row(2000),
        _row(1000),
        {"time": 3000, "open": 0, "high": 1, "low": 1, "close": 1},        # open <= 0
        {"time": 4000, "open": 1, "high": 5, "low": 9, "close": 1},        # high < low
        {"time": "bad", "open": 1, "high": 2, "low": 1, "close": 1},       # bad time
    ]
    out = _clean(rows, 60)
    assert [r["time"] for r in out] == [1000, 2000]


def test_clean_deduplicates_repeated_timestamps():
    out = _clean([_row(1000, c=100.0), _row(1000, c=200.0)], 60)
    assert len(out) == 1
    assert out[0]["close"] == 200.0


def test_parse_payload_kraken_envelope():
    raw = json.dumps({"error": [], "result": {"XXBTZUSD": [[1795136400, "62062.3", "62550.0", "61230.8", "61516.7", "1", "307.4", 8093]], "last": 1}})
    rows = validate(parse_payload(raw))
    assert len(rows) == 1
    assert rows[0]["time"] == 1795136400
    assert rows[0]["close"] == 61516.7


def test_parse_payload_pionex_klines():
    raw = json.dumps({"data": {"klines": [{"time": 1795136400000, "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "10"}]}})
    rows = validate(parse_payload(raw))
    assert len(rows) == 1
    assert rows[0]["time"] == 1795136400  # ms -> s


def test_parse_payload_csv():
    raw = "time,open,high,low,close,volume\n1000,1,2,0.5,1.5,10\n"
    rows = validate(parse_payload(raw))
    assert len(rows) == 1 and rows[0]["close"] == 1.5


def test_parse_payload_rejects_empty_input():
    assert validate(parse_payload("")) == []
    assert validate(parse_payload("garbage")) == []


def test_kraken_ohlc_uses_the_spot_pair_name():
    """BTC/USD must be requested as XBTUSD. XBTCZUSD is rejected by Kraken."""
    seen = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"error": [], "result": {"XXBTZUSD": [[1700000000, "1", "2", "0.5", "1.5", "1.4", "3", 4]], "last": 1700000000}}

    class _Client:
        def get(self, url):
            seen["url"] = url
            return _Resp()

    rows = fetch_kraken(_Client(), "BTC/USD", 5, 10)
    assert "pair=XBTUSD" in seen["url"]
    assert "XBTCZUSD" not in seen["url"]
    assert rows and rows[0]["close"] == 1.5


def test_kraken_ohlc_error_payload_is_a_provider_failure():
    class _Resp:
        status_code = 200

        def json(self):
            return {"error": ["EQuery:Unknown asset pair"], "result": {}}

    class _Client:
        def get(self, url):
            return _Resp()

    with pytest.raises(RuntimeError, match="Unknown asset pair"):
        fetch_kraken(_Client(), "BTC/USD", 5, 10)
