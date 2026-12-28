"""Multi-source market data cascade — ported from "The Architect" (Finnlayy/Architect).

Provider order mirrors Architect's terminalEngine.ts:
    KRAKEN -> MEXC -> PIONEX -> GAINIUM -> BINANCE -> ALPACA -> ALPHAVANTAGE

HARD RULE (see README "no synthetic data"):
    This module returns ONLY rows that a provider actually served. It never
    fabricates candles. Architect's ``buildCalibratedProviderCandles`` fills a
    provider slot with a seeded statistical series anchored to one live ticker
    and reports it as ``SUCCESS``; that behaviour is deliberately NOT ported,
    because Projekt:Alpha refuses to render invented OHLC as market data.

Each attempt is recorded in a trace so the UI can show exactly which sources
were tried, how long they took, and why they failed.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from app.config import Settings

# Kraken OHLC intervals (minutes) -> accepted by api.kraken.com/0/public/OHLC
KRAKEN_INTERVALS = {1, 5, 15, 30, 60, 240, 1440, 10080, 21600}

# Architect's PIONEX_KLINE_INTERVAL_MAP equivalent
PIONEX_INTERVALS = {1: "1M", 5: "5M", 15: "15M", 30: "30M", 60: "60M", 240: "4H", 1440: "1D"}

DEFAULT_TIMEOUT = 6.0


@dataclass
class ProviderAttempt:
    provider: str
    endpoint: str
    status: str  # SUCCESS | FORBIDDEN | OFFLINE | HTTP_ERROR | EMPTY | UNSUPPORTED | FALLBACK_NEXT
    latency_ms: int
    candles: int = 0
    message: str = ""


@dataclass
class CandleResult:
    pair: str
    interval: int
    candles: List[Dict[str, Any]] = field(default_factory=list)
    provider: Optional[str] = None
    trace: List[ProviderAttempt] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.candles)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "pair": self.pair,
            "interval": self.interval,
            "provider": self.provider,
            "count": len(self.candles),
            "trace": [
                {
                    "provider": t.provider,
                    "endpoint": t.endpoint,
                    "status": t.status,
                    "latencyMs": t.latency_ms,
                    "candles": t.candles,
                    "message": t.message,
                }
                for t in self.trace
            ],
            "candles": self.candles,
        }


def _pair_parts(pair: str) -> Tuple[str, str]:
    base, _, quote = pair.replace("-", "/").partition("/")
    return base.upper(), (quote or "USD").upper()


def _classify(exc: Exception) -> str:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "OFFLINE"
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.TimeoutException)):
        return "TIMEOUT"
    return "ERROR"


def _clean(rows: List[Dict[str, Any]], interval: int) -> List[Dict[str, Any]]:
    """Keep only structurally valid bars; sort ascending. Never fills gaps."""
    out: List[Dict[str, Any]] = []
    for r in rows:
        try:
            t = int(r["time"])
            o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (h >= l > 0 and o > 0 and c > 0):
            continue
        out.append({"time": t, "open": o, "high": h, "low": l, "close": c, "volume": float(r.get("volume") or 0.0)})
    out.sort(key=lambda r: r["time"])
    # de-duplicate by timestamp, last wins
    dedup: Dict[int, Dict[str, Any]] = {r["time"]: r for r in out}
    return list(dedup.values())


# --------------------------------------------------------------------- providers
def fetch_kraken(client: httpx.Client, pair: str, interval: int, limit: int) -> List[Dict[str, Any]]:
    from app.kraken.spot_client import KrakenSpotClient, PairUnbound

    try:
        native = KrakenSpotClient.pair_to_native(pair)
    except PairUnbound:
        return []
    if interval not in KRAKEN_INTERVALS:
        interval = 60
    url = f"https://api.kraken.com/0/public/OHLC?pair={native}&interval={interval}"
    res = client.get(url)
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code}")
    doc: Dict[str, Any] = res.json()
    errors = doc.get("error") or []
    if errors:
        raise RuntimeError("; ".join(str(item) for item in errors))
    result = doc.get("result") or {}
    keys = [k for k in result if k != "last"]
    if not keys:
        return []
    return [
        {
            "time": int(r[0]),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[6]) if len(r) > 6 else 0.0,
        }
        for r in result[keys[0]]
    ][-limit:]


def fetch_mexc(client: httpx.Client, pair: str, interval: int, limit: int) -> List[Dict[str, Any]]:
    base, quote = _pair_parts(pair)
    url = f"https://api.mexc.com/api/v3/klines?symbol={base}{quote}&interval=60m&limit={min(limit, 500)}"
    res = client.get(url)
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code}")
    rows = res.json()
    if not isinstance(rows, list):
        return []
    return [
        {
            "time": int(int(r[0]) / 1000),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5]),
        }
        for r in rows
    ]


def fetch_pionex(client: httpx.Client, pair: str, interval: int, limit: int) -> List[Dict[str, Any]]:
    base, quote = _pair_parts(pair)
    sym = f"{base}_{quote}"
    iv = PIONEX_INTERVALS.get(interval, "60M")
    rows: List[Dict[str, Any]] = []
    for candidate in (f"{sym}_PERP", sym):
        url = f"https://api.pionex.com/api/v1/market/klines?symbol={candidate}&interval={iv}&limit={min(limit, 500)}"
        res = client.get(url)
        if res.status_code != 200:
            continue
        klines = ((res.json() or {}).get("data") or {}).get("klines") or []
        if len(klines) < 2:
            continue
        rows = [
            {
                "time": int(int(k["time"]) / 1000),
                "open": float(k["open"]),
                "high": float(k["high"]),
                "low": float(k["low"]),
                "close": float(k["close"]),
                "volume": float(k.get("volume") or 0.0),
            }
            for k in klines
        ]
        break
    return rows


def fetch_binance(client: httpx.Client, pair: str, interval: int, limit: int) -> List[Dict[str, Any]]:
    base, quote = _pair_parts(pair)
    url = (
        "https://data-api.binance.vision/api/v3/klines"
        f"?symbol={base}{quote}&interval=1h&limit={min(limit, 1000)}"
    )
    res = client.get(url)
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code}")
    rows = res.json()
    if not isinstance(rows, list):
        return []
    return [
        {
            "time": int(int(r[0]) / 1000),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5]),
        }
        for r in rows
    ]


PROVIDERS: List[Tuple[str, Callable[..., List[Dict[str, Any]]], str]] = [
    ("KRAKEN", fetch_kraken, "https://api.kraken.com/0/public/OHLC"),
    ("MEXC", fetch_mexc, "https://api.mexc.com/api/v3/klines"),
    ("PIONEX", fetch_pionex, "https://api.pionex.com/api/v1/market/klines"),
    ("BINANCE", fetch_binance, "https://data-api.binance.vision/api/v3/klines"),
]


def fetch_candles_cascade(
    settings: Settings,
    pair: str,
    interval: int = 60,
    limit: int = 120,
    providers: Optional[List[Tuple[str, Callable[..., List[Dict[str, Any]]], str]]] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> CandleResult:
    """Try each provider in order until one returns real bars.

    Returns a CandleResult whose ``trace`` always records every attempt, so the
    UI can show which source served the data (or that none could).
    """
    result = CandleResult(pair=pair, interval=interval)
    chain = providers if providers is not None else PROVIDERS

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for name, fn, endpoint in chain:
            started = time.time()
            try:
                rows = fn(client, pair, interval, limit)
            except Exception as exc:  # noqa: BLE001 - provider isolation is the point
                status = _classify(exc)
                result.trace.append(
                    ProviderAttempt(
                        provider=name,
                        endpoint=endpoint,
                        status=status,
                        latency_ms=int((time.time() - started) * 1000),
                        message=str(exc)[:180],
                    )
                )
                continue

            clean = _clean(rows, interval)[-limit:]
            latency = int((time.time() - started) * 1000)
            if len(clean) >= 2:
                result.candles = clean
                result.provider = name
                result.trace.append(
                    ProviderAttempt(
                        provider=name,
                        endpoint=endpoint,
                        status="SUCCESS",
                        latency_ms=latency,
                        candles=len(clean),
                        message=f"{len(clean)} real bars",
                    )
                )
                return result
            result.trace.append(
                ProviderAttempt(
                    provider=name,
                    endpoint=endpoint,
                    status="EMPTY",
                    latency_ms=latency,
                    message="provider returned no usable bars",
                )
            )

    return result
