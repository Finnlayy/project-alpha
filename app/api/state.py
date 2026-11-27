"""
Application state: singletons + bootstrap for the FastAPI app.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from app.auth.session import SessionService
from app.config import Settings, get_session_secret, load_settings
from app.crypto.webauthn import WebAuthnEngine
from app.execution.trading_engine import TradingEngine
from app.kraken.ws_service import KrakenWebSocketService
from app.logbus import LogBus
from app.storage.lake import DataLake

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


class AppState:
    def __init__(self):
        self.settings: Settings = load_settings()
        self.lake: DataLake = DataLake(self.settings.db_path)
        self.bus: LogBus = LogBus(capacity=512)

        def _ws_event(event: str, data: Any) -> None:
            import json as _json

            self.bus.emit("info", "KrakenWS", f"{event}: {str(data)[:280]}")

        self.ws: KrakenWebSocketService = KrakenWebSocketService(self.settings, on_event=_ws_event)
        self.engine: TradingEngine = TradingEngine(self.settings, self.lake, self.bus)
        self.engine.set_ws_service(self.ws)
        self.webauthn: WebAuthnEngine = WebAuthnEngine(
            rp_id=self.settings.rp_id,
            rp_name="Projekt:Alpha",
            allowed_origins=self.settings.allowed_origins,
            challenge_ttl=self.settings.challenge_ttl_seconds,
        )
        self.sessions: SessionService = SessionService(get_session_secret(self.settings).encode("utf-8"), self.settings.session_ttl_seconds)
        self._ws_started = False
        self.last_candle_trace: list = []

    def start_background(self) -> None:
        if not self._ws_started:
            self.ws.start()
            self._ws_started = True
        self.engine.load()
        self.bus.emit("info", "Bootstrap", "backend ready")

    def candle_cache(self, symbol: str, interval_min: int, limit: int = 500) -> tuple[list, str]:
        """(candles, source) — lake cache first, live multi-source refresh on top.

        Live refresh walks the provider cascade ported from The Architect
        (Kraken -> MEXC -> Pionex -> Binance, see app/data/routing.py) so a
        single dead venue no longer blanks the chart. Only bars a provider
        actually served are returned; every attempt is recorded in
        ``self.last_candle_trace`` for the UI to display.
        """
        from app.data.routing import fetch_candles_cascade

        result = fetch_candles_cascade(self.settings, symbol, interval_min, limit=limit)
        self.last_candle_trace = result.as_dict()["trace"]
        if result.ok:
            self.lake.upsert_candles(symbol, interval_min, result.candles[-limit:])
            return result.candles[-limit:], f"{result.provider} (live)"
        cached = self.lake.fetch_candles(symbol, interval_min, limit=limit)
        if cached:
            return cached, "lake cache (stale — all live providers unreachable)"
        return [], "unavailable (no live provider and lake empty)"

    def market_tickers(self):
        return self.ws.get_tickers()
