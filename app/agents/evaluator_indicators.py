"""Indicator series construction for compiled twin programs.

Every series is computed by the real indicator library (or a standard formula
implemented here with the same causal guarantees). Nothing here is a
placeholder: if a program asks for an indicator this module cannot build, the
strategy raises at load time instead of silently returning zeros.
"""
from __future__ import annotations

from typing import Any, Dict

import numpy as np

SUPPORTED = (
    "rsi", "ema", "sma", "atr", "adx", "mfi", "zscore", "bollinger",
    "bollinger_upper", "bollinger_lower", "stochastic", "macd", "vwap",
)


def _price_series(price: str, opens, highs, lows, closes) -> np.ndarray:
    price = (price or "close").lower()
    if price in ("typical", "hlc3"):
        return (np.asarray(highs, float) + np.asarray(lows, float) + np.asarray(closes, float)) / 3.0
    if price == "hl2":
        return (np.asarray(highs, float) + np.asarray(lows, float)) / 2.0
    if price == "open":
        return np.asarray(opens, float)
    if price == "high":
        return np.asarray(highs, float)
    if price == "low":
        return np.asarray(lows, float)
    return np.asarray(closes, float)


def indicator_series(spec: Dict[str, Any], opens, highs, lows, closes, volumes, ta) -> np.ndarray:
    fn = str(spec.get("fn", "")).lower()
    period = int(spec.get("period", 14) or 14)
    price = _price_series(str(spec.get("price", "close")), opens, highs, lows, closes)
    closes = np.asarray(closes, float)
    highs = np.asarray(highs, float)
    lows = np.asarray(lows, float)
    volumes = np.asarray(volumes, float)

    if fn == "rsi":
        return ta.rsi(price, max(2, period))
    if fn == "ema":
        return ta.ema(price, max(2, period))
    if fn == "sma":
        return ta.sma(price, max(2, period))
    if fn == "atr":
        return ta.atr(highs, lows, closes, max(2, period))
    if fn == "adx":
        return ta.adx(highs, lows, closes, max(2, period))
    if fn == "mfi":
        return _mfi(highs, lows, closes, volumes, max(2, period))
    if fn == "zscore":
        return _zscore(price, max(2, period))
    if fn == "bollinger":
        return ta.bollinger(price, max(2, period), 2.0)[1]
    if fn == "bollinger_upper":
        return ta.bollinger(price, max(2, period), float(spec.get("mult", 2.0)))[0]
    if fn == "bollinger_lower":
        return ta.bollinger(price, max(2, period), float(spec.get("mult", 2.0)))[2]
    if fn == "stochastic":
        return _stochastic(highs, lows, closes, max(2, period))
    if fn == "macd":
        fast = ta.ema(price, max(2, period))
        slow = ta.ema(price, max(3, period * 2))
        return fast - slow
    if fn == "vwap":
        return _vwap(highs, lows, closes, volumes, max(2, period))
    raise ValueError(f"unsupported indicator fn '{fn}' — supported: {', '.join(SUPPORTED)}")


def _mfi(highs, lows, closes, volumes, period: int) -> np.ndarray:
    n = len(closes)
    out = np.full(n, np.nan)
    if n < period + 1:
        return out
    typical = (highs + lows + closes) / 3.0
    flow = typical * volumes
    for i in range(period, n):
        pos = neg = 0.0
        for j in range(i - period + 1, i + 1):
            if typical[j] > typical[j - 1]:
                pos += flow[j]
            elif typical[j] < typical[j - 1]:
                neg += flow[j]
        out[i] = 100.0 if neg == 0 else 100.0 - 100.0 / (1.0 + pos / neg)
    return out


def _zscore(values, period: int) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan)
    for i in range(period - 1, n):
        window = values[i - period + 1 : i + 1]
        sd = float(np.std(window, ddof=0))
        out[i] = 0.0 if sd == 0 else float((values[i] - np.mean(window)) / sd)
    return out


def _stochastic(highs, lows, closes, period: int) -> np.ndarray:
    n = len(closes)
    out = np.full(n, np.nan)
    for i in range(period - 1, n):
        hh = float(np.max(highs[i - period + 1 : i + 1]))
        ll = float(np.min(lows[i - period + 1 : i + 1]))
        out[i] = 50.0 if hh == ll else 100.0 * (closes[i] - ll) / (hh - ll)
    return out


def _vwap(highs, lows, closes, volumes, period: int) -> np.ndarray:
    n = len(closes)
    out = np.full(n, np.nan)
    typical = (highs + lows + closes) / 3.0
    for i in range(period - 1, n):
        vol = volumes[i - period + 1 : i + 1]
        total = float(np.sum(vol))
        if total <= 0:
            out[i] = float(np.mean(typical[i - period + 1 : i + 1]))
        else:
            out[i] = float(np.sum(typical[i - period + 1 : i + 1] * vol) / total)
    return out
