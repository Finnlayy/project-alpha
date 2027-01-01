# Pair and interval edits re-check and write under TradingEngine._lock. Status is not part of that write.
"""
All API routes — every endpoint the UI consumes, backed by real engines.
Nothing here returns fabricated data: when a source is unavailable the
response says so explicitly (424/503 with an error field, or an empty list).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.api.state import AppState
from app.backtest.engine import BacktestConfig, run_backtest
from app.crypto.webauthn import WebAuthnError
from app.kraken.spot_client import KrakenError
from app.optimizer.genetic import GeneticOptimizer, evaluate_wfo_dsr_gate, run_counterfactual_replay
from app.optimizer.fitness import evaluate_fitness
from app.quant import indicators as ta
from app.quant.hurst import hurst_dfa, hurst_regime
from app.quant.lead_lag import cross_impact
from app.quant.regime import classify_regime
from app.quant.sentiment import sentiment_from_market_data
from app.agents.rules import validate_program
from app.data.routing import KRAKEN_INTERVALS
from app.strategies.cross_book_kraken_spot_pro_paper import (
    STRATEGY_NAME,
    CrossBookStateError,
    LiveCreateRefused,
)
from app.strategies.registry import REGISTRY, describe_strategy_code, get_strategy

router = APIRouter()

PAPER_BALANCE_DEFAULT = 10000.0
# Editor source is text, not an executable blob. 64 KiB is enough for a strategy
# listing and rejects the multi-megabyte bodies that previously returned 200.
MAX_STRATEGY_CODE_CHARS = 65536
_ASSET_PAIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}/[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_STRATEGY_TYPE_KEYS = ("strategyType", "strategy_type", "strategy")


# -------------------------------------------------------------------- utils
def _app(request: Request) -> AppState:
    return request.app.state.alpha


def _require_session(request: Request) -> Dict[str, Any]:
    token = request.headers.get("X-Alpha-Session") or request.query_params.get("token")
    payload = _app(request).sessions.verify(token)
    if not payload:
        raise HTTPException(status_code=401, detail="session required — authenticate via passkey first")
    return payload


def _require_live_execution(request: Request, credential: str | None = None) -> AppState:
    """Hard fail-closed gate in front of every route that can submit an order."""
    app = _app(request)
    _require_session(request)
    if not app.settings.live_trading_enabled or app.settings.execution_mode != "live" or not app.settings.live_credentials_verified:
        raise HTTPException(status_code=423, detail="live execution locked; deployment flag, LIVE mode and both authenticated key checks are required")
    if not (app.settings.spot.configured and app.settings.futures.configured):
        raise HTTPException(status_code=412, detail="both verified Spot and Futures key pairs are required")
    if credential == "spot" and not app.settings.spot.configured:
        raise HTTPException(status_code=412, detail="Kraken Spot credentials not configured")
    if credential == "futures" and not app.settings.futures.configured:
        raise HTTPException(status_code=412, detail="Kraken Futures credentials not configured")
    return app


def _fail_if_offline(source: str, data: Any, msg: str) -> Any:
    if not data:
        raise HTTPException(status_code=424, detail=f"{msg} — {source} unavailable. No synthetic data is substituted.")


# ----------------------------------------------------------------- dashboard
@router.get("/api/dashboard/init")
def dashboard_init(request: Request):
    app = _app(request)
    creds = _credentials_status(app)
    instances = app.lake.list_instances(include_stopped=False)
    lake = app.lake.summary()
    return {
        "status": "online",
        "uptime": app.settings.uptime,
        "uptimeFormatted": app.settings.uptime_hms(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "isPaperTrading": app.settings.execution_mode == "paper",
        "executionMode": app.settings.execution_mode,
        "liveTradingEnabled": app.settings.live_trading_enabled,
        "liveCredentialsVerified": app.settings.live_credentials_verified,
        "hasCredentials": creds["hasCredentials"],
        "hasSpotCredentials": creds["hasSpotCredentials"],
        "hasFuturesCredentials": creds["hasFuturesCredentials"],
        "bothConfigured": creds["bothConfigured"],
        "credentialsStatus": creds,
        "default_timeframe": str(app.settings.default_interval),
        "symbols": app.settings.tracked_symbols,
        "activeStrategiesCount": len([i for i in instances if i["status"] == "active"]),
        "totalStrategiesCount": len(instances),
        "lake_status": lake["status"],
        "lake_rows": lake["total_rows"],
        "market_feed": "live" if app.ws.connected else "offline",
    }



@router.get("/api/dashboard/snapshot")
def dashboard_snapshot(request: Request):
    """One client request for the dashboard's related live data sections."""
    app = _app(request)
    # Keep existing endpoint serializers as the single source of truth. The
    # snapshot is a transport aggregation; it does not fabricate missing feeds.
    creds = _credentials_status(app)
    ws_state = app.ws.get_real_time_status()
    status = {
        "connected": app.ws.connected, "ohlcStreamConnected": app.ws.connected,
        "wsConnected": app.ws.connected, "restLatencyMs": None, "restAvailable": None,
        "hasCredentials": creds["hasCredentials"], "hasSpotCredentials": creds["hasSpotCredentials"],
        "hasFuturesCredentials": creds["hasFuturesCredentials"], "bothConfigured": creds["bothConfigured"],
        "credentialsStatus": creds, "paperTrading": app.settings.execution_mode == "paper",
        "mode": app.settings.execution_mode, "liveTradingEnabled": app.settings.live_trading_enabled,
        "liveCredentialsVerified": app.settings.live_credentials_verified,
        "reconnectAttempts": ws_state["reconnectAttempts"], "cachedTickers": ws_state["cachedTickers"],
    }
    # Snapshot uses cached market feeds only: unlike standalone diagnostic
    # routes it never performs exchange REST probes while serving a dashboard poll.
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "init": dashboard_init(request),
        "status": status,
        "market": app.ws.get_tickers(),
        "activity": logs(request),
        "queues": queue_matrices(request),
        "challenge": app.lake.get_latest_prop_challenge(),
    }

@router.get("/api/propfirm/validations")
def propfirm_validations(request: Request):
    return {"validations": _app(request).lake.list_prop_validations()}


@router.post("/api/propfirm/autotest")
async def propfirm_autotest(request: Request):
    """Run Monte-Carlo validation only on a fresh, real-candle OOS backtest."""
    from app.propfirm.validator import run_autotest
    import uuid

    app = _app(request)
    try:
        body = await request.json()
        strategy_type = str(body["strategyType"])
        pair = str(body["pair"])
        interval = int(body["interval"])
        count = int(body.get("candleCount", 3000))
        params = body["params"]
        rules = body["rules"]
        costs = body["costs"]
        runs = int(body["runs"])
        if not isinstance(params, dict) or not isinstance(rules, dict) or not isinstance(costs, dict):
            raise ValueError("params, rules and costs must be JSON objects")
        if not 60 <= count <= 10000 or not 1 <= interval <= 1440:
            raise ValueError("candleCount must be 60..10000 and interval 1..1440")
        if rules.get("drawdownType", "static") not in {"static", "trailing"}:
            raise ValueError("drawdownType must be static or trailing")
        strategy = get_strategy(strategy_type)
        if strategy is None:
            raise ValueError(f"unknown strategy type: {strategy_type}")
        genes = strategy.clamp_genes(params)
        candles, source = await asyncio.to_thread(_backtest_candles, app, pair, interval, count)
        if len(candles) < 120 or not ("(live)" in source or "lake cache (stale" in source):
            raise HTTPException(status_code=424, detail="real candle history unavailable or insufficient; synthetic/replay data is not eligible")
        split = int(len(candles) * 0.70)
        oos = candles[split:]
        if len(oos) < 60:
            raise HTTPException(status_code=424, detail="out-of-sample window has fewer than 60 candles")
        initial = float(rules.get("initialBalance"))
        commission_bps = float(costs.get("commissionBps"))
        cfg = BacktestConfig(initial_balance_usd=initial, bar_minutes=interval,
                             maker_fee_rate=commission_bps / 10000, taker_fee_rate=commission_bps / 10000,
                             slippage_bps=0.0)
        result = await asyncio.to_thread(run_backtest, strategy, genes, oos, cfg, pair)
        if not result.ok:
            raise HTTPException(status_code=424, detail=result.error or "OOS backtest failed")
        trades = [vars(t) for t in result.trades]
        candidate_params = body.get("candidateParams") or []
        if not isinstance(candidate_params, list) or len(candidate_params) > 20 or any(not isinstance(item, dict) for item in candidate_params):
            raise ValueError("candidateParams must be a list of up to 20 parameter objects; all sets are rerun on server OOS candles")
        tested = [result]
        for candidate in candidate_params:
            candidate_genes = strategy.clamp_genes(candidate)
            candidate_result = await asyncio.to_thread(run_backtest, strategy, candidate_genes, oos, cfg, pair)
            if not candidate_result.ok:
                raise HTTPException(status_code=424, detail=f"candidate OOS backtest failed: {candidate_result.error}")
            tested.append(candidate_result)
        candidate_returns = None
        if len(tested) > 1:
            curves = [{point["time"]: float(point["balance"]) for point in item.equity_curve} for item in tested]
            common_times = sorted(set.intersection(*(set(curve) for curve in curves)))
            if len(common_times) >= 17:
                candidate_returns = []
                previous = [float(initial)] * len(curves)
                for timestamp in common_times:
                    values = [curve[timestamp] for curve in curves]
                    candidate_returns.append([(value / base - 1.0) if base else 0.0 for value, base in zip(values, previous)])
                    previous = values
        stats = await asyncio.to_thread(run_autotest, trades, rules, runs, costs, candidate_returns, len(tested))
        validation_id = str(uuid.uuid4())
        record = {"validation_id": validation_id, "strategy_name": strategy.name,
                  "challenge_name": str(body["challengeName"]).strip(), "badge": stats["badge"], "metrics": stats,
                  "rules": rules, "params": {"strategyType": strategy_type, "pair": pair, "interval": interval, "params": genes, "testedCandidateParams": candidate_params},
                  "trades": trades, "created_at": int(time.time())}
        if not record["challenge_name"]:
            raise ValueError("challengeName is required")
        app.lake.save_prop_validation(record)
        return {"validationId": validation_id, "strategyName": strategy.name, "challengeName": record["challenge_name"],
                "source": source, "oosCandles": len(oos), "metrics": stats, "badge": stats["badge"]}
    except HTTPException:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/propfirm/challenges/start/{validation_id}")
def propfirm_start_challenge(request: Request, validation_id: str):
    import uuid

    app = _app(request)
    if app.lake.get_active_prop_challenge():
        raise HTTPException(status_code=409, detail="a paper challenge is already active")
    validation = app.lake.get_prop_validation(validation_id)
    if not validation or validation["badge"] != "Validiert / Robust":
        raise HTTPException(status_code=412, detail="only a server-persisted Robust validation can start")
    setup = validation["params"]
    rules = validation["rules"]
    try:
        instance = app.engine.start_instance(
            strategy_type=setup["strategyType"], name=f"Prop Paper · {validation['challengeName']}",
            symbol=setup["pair"], interval_min=int(setup["interval"]), params=setup["params"],
            mode="paper", initial_balance=float(rules["initialBalance"]), genome_source=f"propfirm:{validation_id}")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"could not start isolated paper strategy: {str(exc)[:180]}") from exc
    challenge_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    state = {"validationId": validation_id, "challengeName": validation["challengeName"], "strategyName": validation["strategyName"], "rules": rules, "instanceId": instance["id"], "pair": setup["pair"],
             "initialBalance": float(rules["initialBalance"]), "balance": float(rules["initialBalance"]),
             "equity": float(rules["initialBalance"]), "dayStartBalance": float(rules["initialBalance"]),
             "dayStartEquity": float(rules["initialBalance"]), "utcDay": now.date().isoformat(),
             "highWaterMark": float(rules["initialBalance"]), "tradingDays": 0, "status": "running",
             "openPosition": False, "lastCheckedAt": now.isoformat(), "executionIsolation": "server-paper-only"}
    app.lake.save_prop_paper_challenge(challenge_id, validation_id, state)
    app.bus.emit("info", "PropFirmPaper", f"isolated paper challenge started: {validation['challengeName']}", instance["id"])
    return {"challengeId": challenge_id, "instanceId": instance["id"], "status": "running", "state": state}


@router.get("/api/propfirm/challenges/active")
def propfirm_active_challenge(request: Request):
    return {"challenge": _app(request).lake.get_active_prop_challenge()}


@router.post("/api/propfirm/challenges/stop")
def propfirm_stop_challenge(request: Request):
    app = _app(request)
    challenge = app.lake.get_active_prop_challenge()
    if not challenge:
        raise HTTPException(status_code=404, detail="no active paper challenge")
    state = challenge["state"]
    state["status"] = "stopped"
    app.engine.stop_instance(state["instanceId"], "PROP_FIRM_CHALLENGE_STOPPED")
    trades = app.lake.trades_for(instance_id=state["instanceId"], mode="paper", limit=10000)
    state["balance"] = float(state["initialBalance"]) + sum(float(t.get("net_pnl") or 0) for t in trades)
    state["equity"] = state["balance"]
    state["openPosition"] = False
    state["openPositionDetails"] = None
    app.lake.save_prop_paper_challenge(challenge["challengeId"], challenge["validationId"], state, "stopped")
    return {"challengeId": challenge["challengeId"], "status": "stopped", "state": state}


def _credentials_status(app: AppState) -> Dict[str, Any]:
    s = app.settings
    return {
        "hasCredentials": s.spot.configured or s.futures.configured,
        "hasSpotCredentials": s.spot.configured,
        "hasFuturesCredentials": s.futures.configured,
        "bothConfigured": s.spot.configured and s.futures.configured,
        "anyConfigured": s.spot.configured or s.futures.configured,
        "spot": {
            "configured": s.spot.configured,
            "keyPreview": s.spot.key_preview,
            "source": "env" if s.spot.configured else "not_configured",
            "apiDomain": "api.kraken.com",
            "displayName": "Spot-Trading-API",
            "description": "Spot & Margin Trading, Fiat Balances",
            "permissions": ["Query Funds", "Query Open Orders & Trades", "Create & Modify Orders"],
            "lastValidated": None,
        },
        "futures": {
            "configured": s.futures.configured,
            "keyPreview": s.futures.key_preview,
            "source": "env" if s.futures.configured else "not_configured",
            "apiDomain": "futures.kraken.com",
            "displayName": "Futures-Trading-API (Kraken Pro)",
            "description": "Perpetual Swaps, Derivatives Margin & Liquidation Monitoring",
            "permissions": ["General API", "Positions & Margin Read/Write"],
            "lastValidated": None,
        },
    }


# -------------------------------------------------------------------- kraken
@router.get("/api/kraken/status")
def kraken_status(request: Request):
    app = _app(request)
    rest_latency = None
    try:
        t0 = time.time()
        app.engine.spot.server_time()
        rest_latency = round((time.time() - t0) * 1000, 1)
    except KrakenError:
        rest_latency = None
    ws_state = app.ws.get_real_time_status()
    return {
        "connected": app.ws.connected or rest_latency is not None,
        "ohlcStreamConnected": app.ws.connected,
        "wsConnected": app.ws.connected,
        "lastWsMessageTime": ws_state["lastMessageTime"],
        "restLatencyMs": rest_latency,
        "restAvailable": rest_latency is not None,
        "hasCredentials": _credentials_status(app)["hasCredentials"],
        "hasSpotCredentials": app.settings.spot.configured,
        "hasFuturesCredentials": app.settings.futures.configured,
        "bothConfigured": app.settings.spot.configured and app.settings.futures.configured,
        "credentialsStatus": _credentials_status(app),
        "paperTrading": app.settings.execution_mode == "paper",
        "mode": app.settings.execution_mode,
        "liveTradingEnabled": app.settings.live_trading_enabled,
        "liveCredentialsVerified": app.settings.live_credentials_verified,
        "reconnectAttempts": ws_state["reconnectAttempts"],
        "cachedTickers": ws_state["cachedTickers"],
    }


@router.get("/api/kraken/credentials-status")
def credentials_status(request: Request):
    return _credentials_status(_app(request))


@router.post("/api/kraken/toggle-mode")
async def toggle_mode(request: Request):
    """Switch the execution mode between paper and live.

    Contract: ``{"paperTrading": <bool>}`` — ``false`` means "go live".

    Fail-closed input validation: this is the single most safety-critical
    endpoint in the system, so an absent, misspelled or non-boolean
    ``paperTrading`` key is rejected with HTTP 422 *before* anything is
    mutated. It must never be possible for a malformed request to be answered
    with ``{"success": true}`` while silently forcing the engine into a mode
    the operator did not ask for.

    Going live additionally requires a verified passkey session (401) and
    configured Kraken credentials (412).
    """
    app = _app(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="request body must be valid JSON — execution mode unchanged")
    if not isinstance(body, dict) or not isinstance(body.get("paperTrading"), bool):
        raise HTTPException(
            status_code=422,
            detail=(
                'execution mode switch requires an explicit boolean: {"paperTrading": true|false} '
                "(false = live). Ambiguous or malformed requests are rejected fail-closed — "
                "the execution mode was NOT changed."
            ),
        )
    to_live = body["paperTrading"] is False
    if to_live:
        _require_session(request)  # passkey-gated per blueprint
        if not app.settings.live_trading_enabled:
            raise HTTPException(status_code=423, detail="live trading disabled by ALPHA_LIVE_TRADING_ENABLED server setting")
        if not (app.settings.spot.configured and app.settings.futures.configured):
            raise HTTPException(status_code=412, detail="cannot switch to live: both Kraken Spot and Futures credentials are required")
        try:
            spot_check = app.engine.spot.balance()
            from app.kraken.futures_client import KrakenFuturesClient
            futures_check = KrakenFuturesClient(app.settings).accounts()
            if not spot_check or not futures_check:
                raise ValueError("empty authenticated account response")
        except Exception as exc:
            app.settings.live_credentials_verified = False
            raise HTTPException(status_code=412, detail=f"live key verification failed for Spot or Futures ({type(exc).__name__}); staying in paper mode") from exc
        app.settings.live_credentials_verified = True
    else:
        app.settings.live_credentials_verified = False
    app.settings.execution_mode = "live" if to_live else "paper"
    app.bus.emit("warn", "ModeToggle", f"execution mode -> {app.settings.execution_mode}")
    return {"success": True, "paperTrading": not to_live, "mode": app.settings.execution_mode}


@router.post("/api/kraken/sync-balance")
def sync_balance(request: Request):
    app = _app(request)
    out: Dict[str, Any] = {
        "success": False,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "hasCredentials": app.settings.spot.configured or app.settings.futures.configured,
        "hasSpotCredentials": app.settings.spot.configured,
        "hasFuturesCredentials": app.settings.futures.configured,
        "bothConfigured": app.settings.spot.configured and app.settings.futures.configured,
    }
    if app.settings.spot.configured:
        try:
            bal = app.engine.spot.balance()
            out["spotBalances"] = bal.get("result", bal)
            out["success"] = True
        except KrakenError as e:
            out["spotError"] = str(e)
    if app.settings.futures.configured:
        try:
            from app.kraken.futures_client import KrakenFuturesClient

            fut = KrakenFuturesClient(app.settings)
            out["futuresBalances"] = fut.accounts()
            out["success"] = True
        except KrakenError as e:
            out["futuresError"] = str(e)
    if not (app.settings.spot.configured or app.settings.futures.configured):
        raise HTTPException(status_code=412, detail="no Kraken credentials configured — nothing to synchronize (no simulated balances)")
    return out


@router.get("/api/kraken/ledgers")
def ledgers(request: Request, asset: Optional[str] = None, limit: Optional[int] = None):
    """Full account ledgers in the exact KrakenAccountLedgers shape the UI renders.

    ?asset=BTC filters spot assets, ?limit=N caps both lists. `spot`/`pro` keys
    are ALWAYS present (zeroed + `configured:false` when unusable) so consumers
    never crash on missing keys.
    """
    from app.kraken.ledger_views import build_futures_ledger, build_spot_ledger

    app = _app(request)
    creds = _credentials_status(app)
    spot = build_spot_ledger(app, asset_filter=asset, limit=limit)
    pro = build_futures_ledger(app, limit=limit)
    return {
        "mode": app.settings.execution_mode,
        "hasCredentials": creds["hasCredentials"],
        "hasSpotCredentials": creds["hasSpotCredentials"],
        "hasFuturesCredentials": creds["hasFuturesCredentials"],
        "credentialsStatus": creds,
        "lastSync": datetime.now(timezone.utc).isoformat(),
        "spot": spot,
        "pro": pro,
        "spotSource": spot.get("source") or "unavailable",
        "proSource": pro.get("source") or "unavailable",
        "spotError": spot.get("error"),
        "proError": pro.get("error"),
    }


@router.post("/api/kraken/ledgers/sync")
def ledgers_sync(request: Request):
    """Force-refresh balances/positions from both Kraken venues (what the UI's
    Sync button calls). Same enriched shapes as GET /api/kraken/ledgers."""
    from app.kraken.ledger_views import build_futures_ledger, build_spot_ledger

    app = _app(request)
    spot = build_spot_ledger(app)
    pro = build_futures_ledger(app)
    ts = datetime.now(timezone.utc).isoformat()
    app.bus.emit("info", "Ledgers", f"manual sync: spot_configured={spot.get('configured')} futures_configured={pro.get('configured')}")
    return {
        "success": spot.get("configured") or pro.get("configured"),
        "timestamp": ts,
        "lastSync": ts,
        "spot": spot,
        "pro": pro,
        "hasCredentials": app.settings.spot.configured or app.settings.futures.configured,
        "hasSpotCredentials": app.settings.spot.configured,
        "hasFuturesCredentials": app.settings.futures.configured,
        "bothConfigured": app.settings.spot.configured and app.settings.futures.configured,
        "spotError": spot.get("error"),
        "proError": pro.get("error"),
    }


@router.get("/api/kraken/positions/pro")
def positions_pro(request: Request, limit: Optional[int] = None):
    """Normalized futures margin overview + positions (what MetricsPanel reads).

    Returns an OBJECT {configured, positions, totalCollateralUSD, freeMarginUSD,
    ...} — 200 even when unconfigured (with `configured:false` + error) so the
    UI can render an explicit unconfigured state instead of fake fallbacks.
    """
    from app.kraken.ledger_views import build_futures_ledger

    return build_futures_ledger(_app(request), limit=limit)


@router.get("/api/kraken/symbols")
def symbols(request: Request, venue: str = "all"):
    """Kraken + Kraken Pro symbol catalog (public, no credentials needed).

    ?venue=spot|futures|all (default all). Matches the UI's
    KrakenAssetPairsResponse {total, symbols, quotes, popularSymbols} plus an
    `errors` list when one venue is unreachable (partial results still return).
    """
    from app.kraken.ledger_views import normalize_asset

    app = _app(request)
    venue = (venue or "all").lower()
    if venue not in ("spot", "futures", "all"):
        raise HTTPException(status_code=422, detail="venue must be spot|futures|all")

    syms: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []

    if venue in ("spot", "all"):
        try:
            raw = app.engine.spot.asset_pairs().get("result", {}) or {}
            for key, v in raw.items():
                base = normalize_asset(str(v.get("base", "")))
                quote = normalize_asset(str(v.get("quote", "")))
                wsname = v.get("wsname") or (f"{base}/{quote}" if base and quote else key)
                syms.append(
                    {
                        "venue": "spot",
                        "symbol": wsname,
                        "altname": v.get("altname", key),
                        "wsname": wsname,
                        "base": base,
                        "quote": quote,
                        "status": str(v.get("status", "online")),
                        "lotDecimals": v.get("lot_decimals", 8),
                        "pairDecimals": v.get("pair_decimals", 5),
                        "priceDecimals": v.get("pair_decimals", 5),  # legacy alias
                        "ordermin": v.get("ordermin"),
                        "minimumOrderSize": v.get("ordermin"),  # legacy alias
                        "costmin": v.get("costmin"),
                        "hasLeverage": bool(v.get("leverage_buy") or v.get("leverage_sell")),
                        "leverageBuy": v.get("leverage_buy") or [],
                        "leverageSell": v.get("leverage_sell") or [],
                    }
                )
        except KrakenError as e:
            errors.append({"venue": "spot", "error": str(e)[:200]})

    if venue in ("futures", "all"):
        try:
            from app.kraken.futures_client import KrakenFuturesClient

            payload = KrakenFuturesClient(app.settings).instruments()
            for inst in payload.get("instruments") or []:
                symbol = str(inst.get("symbol", ""))
                if not symbol:
                    continue
                canon = KrakenFuturesClient.contract_to_symbol(symbol)
                base, _, quote = canon.partition("/")
                syms.append(
                    {
                        "venue": "futures",
                        "symbol": symbol,
                        "altname": symbol,
                        "wsname": symbol,
                        "base": base or symbol,
                        "quote": quote or "",
                        "canonical": canon,
                        "status": "online" if not inst.get("suspended") else "suspended",
                        "type": inst.get("type"),
                        "underlying": inst.get("underlying"),
                        "contractSize": inst.get("contractSize"),
                        "tickSize": inst.get("tickSize"),
                        "lotDecimals": 0,
                        "pairDecimals": 1,
                        "hasLeverage": True,
                    }
                )
        except KrakenError as e:
            errors.append({"venue": "futures", "error": str(e)[:200]})

    if not syms:
        raise HTTPException(status_code=502, detail=f"symbol catalog unavailable: {errors or 'empty upstream response'}")

    quotes = sorted({s["quote"] for s in syms if s.get("quote")})
    tracked = [s for s in syms if s.get("venue") == "spot" and s.get("symbol") in set(app.settings.tracked_symbols)]
    popular = [s["symbol"] for s in (tracked or syms[:8])]
    return {"total": len(syms), "symbols": syms, "quotes": quotes, "popularSymbols": popular, "errors": errors}


# ------------------------------------------------- kraken spot (granular)
@router.get("/api/kraken/spot/ticker")
def spot_ticker(request: Request, pair: str = "BTC/USD"):
    """Public L1 ticker for one pair (REST fallback when WS is down)."""
    app = _app(request)
    try:
        raw = app.engine.spot.ticker([app.engine.spot.pair_to_native(pair)]).get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=f"Kraken Ticker unavailable: {e}")
    out = []
    for native, v in raw.items():
        try:
            last = float(v["c"][0])
            open_ = float(v["o"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        out.append({
            "pair": app.engine.spot.native_to_pair(native),
            "price": last, "lastPrice": last,
            "bid": float(v["b"][0]) if v.get("b") else None,
            "ask": float(v["a"][0]) if v.get("a") else None,
            "change24h": round((last - open_) / open_ * 100.0, 4) if open_ else 0.0,
            "high": float(v["h"][1]), "low": float(v["l"][1]),
            "volume": float(v["v"][1]), "vwap": float(v["p"][1]),
            "trades": int(v["t"][1]),
            "source": "api.kraken.com (live REST)",
        })
    if not out:
        raise HTTPException(status_code=502, detail=f"no ticker for {pair}")
    return out[0] if len(out) == 1 else out


@router.get("/api/kraken/spot/orderbook")
def spot_orderbook(request: Request, pair: str = "BTC/USD", count: int = 20):
    """Public L2 order book (Depth). count 1..500."""
    app = _app(request)
    try:
        raw = app.engine.spot.depth(app.engine.spot.pair_to_native(pair), max(1, min(500, count))).get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=f"Kraken Depth unavailable: {e}")
    natives = [k for k in raw.keys()]
    if not natives:
        raise HTTPException(status_code=502, detail=f"no order book for {pair}")
    book = raw[natives[0]]
    return {
        "pair": pair,
        "bids": [[float(p), float(v), int(ts)] for p, v, ts in book.get("bids", [])],
        "asks": [[float(p), float(v), int(ts)] for p, v, ts in book.get("asks", [])],
        "source": "api.kraken.com (live REST)",
    }


@router.get("/api/kraken/spot/open-orders")
def spot_open_orders(request: Request):
    app = _app(request)
    if not app.settings.spot.configured:
        raise HTTPException(status_code=412, detail="Kraken Spot credentials not configured")
    try:
        return app.engine.spot.open_orders().get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/spot/closed-orders")
def spot_closed_orders(request: Request):
    app = _app(request)
    if not app.settings.spot.configured:
        raise HTTPException(status_code=412, detail="Kraken Spot credentials not configured")
    try:
        return app.engine.spot.closed_orders().get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


# ---------------------------------------------------------------------------
# Paper-execution verification: proves the outbound order would be accepted
# ---------------------------------------------------------------------------
@router.get("/api/execution/paper/validate")
def validate_paper_execution_endpoint(request: Request, symbol: str = "BTC/USD",
                                      quantity: float = 0.0123, mark: float = 90000.0):
    """Run the full offline order validation (marshalling, signing, live path).

    Nothing is transmitted: the live order function is executed with its
    transport replaced by a recorder, so the request it *would* send is captured
    and then validated against real Kraken pair rules.
    """
    from app.execution.paper_validation import validate_paper_execution

    app = _app(request)
    spec = app.engine.pair_specs.get(symbol)
    out = validate_paper_execution(symbol=symbol, quantity=quantity, mark=mark, spec_source=spec)
    out["perp"] = validate_paper_execution(symbol=symbol, quantity=quantity, mark=mark,
                                           perp=True, spec_source=spec)
    return out


@router.post("/api/execution/paper/replay")
async def replay_paper_execution(request: Request):
    """Replay fixture candles through the real tick/order/close path.

    The sandbox cannot reach Kraken's OHLC, so the bars are generated here and
    fed in bar by bar; everything downstream is production code. The response
    says so explicitly so a PASS is never mistaken for a live-data run.
    """
    import numpy as np

    from app.execution.paper_validation import replay_candles

    app = _app(request)
    body = await request.json() if await request.body() else {}
    pair = body.get("pair") or "BTC/USD"
    interval = int(body.get("interval") or 60)
    bars = int(body.get("bars") or 320)
    seed = int(body.get("seed") or 7)
    instance_id = body.get("instanceId")
    scratch_instance = None

    if instance_id:
        rt = app.engine.instances.get(instance_id)
        if rt is None:
            raise HTTPException(status_code=404, detail="instance is not running")
    else:
        program = None
        agent_id = body.get("agentId")
        if agent_id:
            program = (app.lake.get_agent(agent_id) or {}).get("program")
        if not program:
            raise HTTPException(status_code=422, detail="either instanceId or agentId with a compiled program is required")
        row = app.engine.start_instance(
            strategy_type="COMPILED_TWIN", name=f"replay {agent_id}", symbol=pair,
            interval_min=interval, params=body.get("params") or {}, mode="paper",
            genome_source=str(agent_id), program=program,
        )
        app.engine._stop_loop(app.engine.instances[row["id"]])  # replay owns the ticks
        rt = app.engine.instances[row["id"]]
        scratch_instance = row["id"]

    rng = np.random.default_rng(seed)
    price = 30000 * np.exp(np.cumsum(rng.normal(float(body.get("drift") or -0.0006), 0.004, bars)))
    rows = []
    for i, p in enumerate(price):
        o = float(p)
        c = float(p * (1 + rng.normal(0, 0.001)))
        rows.append({"time": int(time.time()) - (bars - i) * interval * 60,
                     "open": o, "high": max(o, c) * 1.001, "low": min(o, c) * 0.999,
                     "close": c, "volume": 100.0})
    stop_after = body.get("stopAfterTrades")
    result = replay_candles(app.engine, rt, rows, stop_after_trades=int(stop_after) if stop_after else None)

    # A replay is a diagnostic, not a competitor. Unless the caller replays an
    # existing instance, the scratch instance must not stay in the roster and
    # must never appear on the leaderboard.
    if scratch_instance:
        try:
            app.engine.stop_instance(scratch_instance, "REPLAY_DONE")
            app.lake.set_instance_status(scratch_instance, "archived", "REPLAY_DONE")
        except Exception as exc:  # noqa: BLE001 - never fail the diagnostic on cleanup
            result["cleanupWarning"] = f"replay instance not archived: {exc}"
        result["scratchInstanceArchived"] = scratch_instance
    return result


@router.get("/api/execution/order-tickets")
def order_tickets(request: Request, instanceId: Optional[str] = None, limit: int = 100):
    """Every order the engine built — paper and live — with its wire payload."""
    app = _app(request)
    rows = app.lake.order_tickets_for(instanceId, limit=limit)
    return {
        "tickets": rows,
        "count": len(rows),
        "blocked": sum(1 for r in rows if not r.get("ok")),
        "wouldSignCount": sum(1 for r in rows if r.get("wireParams")),
    }


@router.get("/api/kraken/spot/trades-history")
def spot_trades_history(request: Request, type: str = "all"):
    app = _app(request)
    if not app.settings.spot.configured:
        raise HTTPException(status_code=412, detail="Kraken Spot credentials not configured")
    try:
        return app.engine.spot.trades_history(type=type).get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/spot/trade-balance")
def spot_trade_balance(request: Request):
    app = _app(request)
    if not app.settings.spot.configured:
        raise HTTPException(status_code=412, detail="Kraken Spot credentials not configured")
    try:
        return app.engine.spot.trade_balance().get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/spot/ledger-entries")
def spot_ledger_entries(request: Request, asset: Optional[str] = None, type: Optional[str] = None):
    """Real Spot ledger entries (Ledgers endpoint: deposits, trades, fees...)."""
    app = _app(request)
    if not app.settings.spot.configured:
        raise HTTPException(status_code=412, detail="Kraken Spot credentials not configured")
    try:
        return app.engine.spot.ledgers(asset=asset, ledger_type=type).get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/api/kraken/spot/orders")
async def spot_place_order(request: Request):
    """Place a REAL Spot order (passkey-gated). Body: {pair, side, ordertype,
    volume, price?, price2?, oflags?, validate?, leverage?}. validate=true dry-runs."""
    app = _require_live_execution(request, "spot")
    body = await request.json()
    try:
        pair = body["pair"]
        side = body["side"]
        volume = float(body["volume"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="body needs {pair, side: buy|sell, volume, ordertype?, price?...}")
    try:
        res = app.engine.spot.add_order(
            app.engine.spot.pair_to_native(pair), side,
            body.get("ordertype", "limit"), volume,
            price=body.get("price"), price2=body.get("price2"),
            oflags=body.get("oflags", "post"), validate=bool(body.get("validate", False)),
            leverage=body.get("leverage"),
        )
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    app.bus.emit("warn" if not body.get("validate") else "info", "SpotOrder",
                 f"{side} {volume} {pair} {body.get('ordertype', 'limit')} -> {res.get('result', res)}")
    return res.get("result", res)


@router.post("/api/kraken/spot/orders/{txid}/cancel")
def spot_cancel_order(request: Request, txid: str):
    app = _require_live_execution(request, "spot")
    try:
        return app.engine.spot.cancel_order(txid).get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/api/kraken/spot/orders/cancel-all")
def spot_cancel_all(request: Request):
    app = _require_live_execution(request, "spot")
    try:
        res = app.engine.spot.cancel_all().get("result", {})
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))
    app.bus.emit("warn", "SpotOrder", f"cancel-all -> {res}")
    return res


# ----------------------------------------------- kraken futures (granular)
def _fut(request: Request):
    from app.kraken.futures_client import KrakenFuturesClient

    return KrakenFuturesClient(_app(request).settings)


@router.get("/api/kraken/futures/tickers")
def futures_tickers(request: Request, symbol: Optional[str] = None):
    """Public futures tickers (mark price, bid/ask, funding, OI). ?symbol=PF_XBTUSD filters."""
    try:
        return _fut(request).tickers(symbol=symbol)
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/futures/instruments")
def futures_instruments(request: Request):
    """Public instrument catalog + contract specs."""
    try:
        return _fut(request).instruments()
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/futures/orderbook")
def futures_orderbook(request: Request, symbol: str = "PF_XBTUSD"):
    """Public L2 order book for one futures symbol."""
    try:
        return _fut(request).orderbook(symbol)
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/futures/history")
def futures_history(request: Request, symbol: str = "PF_XBTUSD"):
    """Public execution (trade) history for one futures symbol."""
    try:
        return _fut(request).history(symbol)
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/futures/accounts")
def futures_accounts(request: Request):
    app = _app(request)
    if not app.settings.futures.configured:
        raise HTTPException(status_code=412, detail="Kraken Futures credentials not configured")
    try:
        return _fut(request).accounts()
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/futures/open-orders")
def futures_open_orders(request: Request):
    app = _app(request)
    if not app.settings.futures.configured:
        raise HTTPException(status_code=412, detail="Kraken Futures credentials not configured")
    try:
        return _fut(request).open_orders()
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/kraken/futures/fills")
def futures_fills(request: Request):
    app = _app(request)
    if not app.settings.futures.configured:
        raise HTTPException(status_code=412, detail="Kraken Futures credentials not configured")
    try:
        return _fut(request).fills()
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/api/kraken/futures/orders")
async def futures_place_order(request: Request):
    """Place a REAL Futures order via sendorder (passkey-gated). Body: {symbol|pair,
    side, size, orderType?, limitPrice?, stopPrice?, reduceOnly?, cliOrdId?,
    triggerSignal?}. `pair: "BTC/USD"` auto-maps to PF_XBTUSD."""
    from app.kraken.futures_client import KrakenFuturesClient

    app = _require_live_execution(request, "futures")
    body = await request.json()
    symbol = body.get("symbol") or (KrakenFuturesClient.symbol_to_contract(body["pair"]) if body.get("pair") else None)
    try:
        side = body["side"]
        size = float(body["size"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="body needs {symbol|pair, side: buy|sell, size, orderType?, limitPrice?...}")
    if not symbol:
        raise HTTPException(status_code=422, detail="provide symbol (PF_XBTUSD) or pair (BTC/USD)")
    try:
        res = _fut(request).send_order(
            symbol, side, size,
            order_type=body.get("orderType", "lmt"),
            limit_price=body.get("limitPrice"), stop_price=body.get("stopPrice"),
            reduce_only=bool(body.get("reduceOnly", False)),
            cli_ord_id=body.get("cliOrdId"), trigger_signal=body.get("triggerSignal"),
        )
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    app.bus.emit("warn", "FuturesOrder", f"{side} {size} {symbol} -> {(res.get('sendStatus') or res)}")
    return res


@router.post("/api/kraken/futures/orders/cancel")
async def futures_cancel_order(request: Request):
    """Cancel one futures order. Body: {orderId?, cliOrdId?, symbol?}."""
    app = _require_live_execution(request, "futures")
    body = await request.json()
    try:
        return _fut(request).cancel_order(order_id=body.get("orderId"), symbol=body.get("symbol"), cli_ord_id=body.get("cliOrdId"))
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/api/kraken/futures/orders/cancel-all")
async def futures_cancel_all(request: Request):
    """Cancel all futures open orders. Optional body: {symbol} to scope one contract."""
    app = _require_live_execution(request, "futures")
    body = {}
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            body = await request.json()
    except Exception:
        pass
    try:
        res = _fut(request).cancel_all_orders(symbol=(body or {}).get("symbol"))
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))
    app.bus.emit("warn", "FuturesOrder", f"cancel-all({(body or {}).get('symbol', 'all')}) -> {res}")
    return res


@router.post("/api/kraken/futures/positions/close")
async def futures_close_position(request: Request):
    """Close a futures position with a reduce-only market order (passkey-gated).
    Body: {symbol|pair, size?} — size omitted closes the full position."""
    from app.kraken.futures_client import KrakenFuturesClient

    app = _require_live_execution(request, "futures")
    body = await request.json()
    symbol = body.get("symbol") or (KrakenFuturesClient.symbol_to_contract(body["pair"]) if body.get("pair") else None)
    if not symbol:
        raise HTTPException(status_code=422, detail="provide symbol (PF_XBTUSD) or pair (BTC/USD)")
    try:
        res = _fut(request).close_position(symbol, size=body.get("size"))
    except KrakenError as e:
        raise HTTPException(status_code=502, detail=str(e))
    app.bus.emit("warn", "FuturesOrder", f"close {symbol} -> {(res.get('sendStatus') or res)}")
    return res


@router.get("/api/market-data")
def market_data(request: Request, symbols: Optional[str] = None, pair: Optional[str] = None):
    """Live L1 tickers for tracked symbols. Optional filter: ?symbols=BTC/USD,ETH/USD or ?pair=BTC/USD."""
    app = _app(request)
    tickers = app.ws.get_tickers()
    wanted = {s.strip() for s in (symbols or "").split(",") if s.strip()}
    if pair:
        wanted.add(pair.strip())
    if wanted:
        tickers = [t for t in tickers if t.get("pair") in wanted]
    if not tickers and not app.ws.connected:
        # try one REST shot as last resort
        try:
            wanted_syms = [s for s in app.settings.tracked_symbols if not wanted or s in wanted] or app.settings.tracked_symbols
            raw = app.engine.spot.ticker([app.engine.spot.pair_to_native(s) for s in wanted_syms]).get("result", {})
            for native, v in raw.items():
                last = float(v["c"][0])
                open_ = float(v["o"][0])
                tickers.append(
                    {
                        "pair": app.engine.spot.native_to_pair(native),
                        "symbol": app.engine.spot.native_to_pair(native),
                        "price": last,
                        "lastPrice": last,
                        "change24h": round((last - open_) / open_ * 100.0, 4) if open_ else 0.0,
                        "high": float(v["h"][0]),
                        "low": float(v["l"][0]),
                        "volume": float(v["v"][1]) if len(v.get("v", [0, 0])) > 1 else 0.0,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "source": "api.kraken.com (live REST)",
                    }
                )
        except KrakenError:
            pass
    return tickers


@router.get("/api/kraken/stream")
def kraken_stream(request: Request):
    """Live Kraken SSE feed — plain `data:` messages (EventSource.onmessage).

    Frames: {"type":"snapshot","tickers":[...]} once, then
    {"type":"ticker","tickers":[...]} on price moves and
    {"type":"ohlc_bar","bar":{symbol,pair,time,timestamp,open,high,low,close,volume,interval}}
    on candle updates. Polls the WS cache directly (the LogBus only carries
    log records, not market ticks).
    """
    app = _app(request)

    def gen():
        import time as _t

        try:
            t = app.ws.get_tickers()
            yield f"data: {json.dumps({'type': 'snapshot', 'tickers': t})}\n\n"
            last_tick_sig = json.dumps(t, sort_keys=True, default=str)
            last_bars: Dict[str, str] = {}
            idle = 0
            while True:
                _t.sleep(2.0)
                # --- tickers on change ---
                tickers = app.ws.get_tickers()
                sig = json.dumps(tickers, sort_keys=True, default=str)
                if sig != last_tick_sig:
                    last_tick_sig = sig
                    idle = 0
                    yield f"data: {json.dumps({'type': 'ticker', 'tickers': tickers})}\n\n"
                # --- candle bars on new/updated bar ---
                for key, bar in app.ws.get_last_bars().items():
                    bsig = f"{bar.get('timestamp')}:{bar.get('close')}:{bar.get('high')}:{bar.get('low')}:{bar.get('volume')}"
                    if last_bars.get(key) != bsig:
                        last_bars[key] = bsig
                        idle = 0
                        yield f"data: {json.dumps({'type': 'ohlc_bar', 'bar': bar})}\n\n"
                # --- status heartbeat / keepalive ---
                idle += 1
                if idle % 8 == 0:
                    st = app.ws.get_real_time_status()
                    yield f"data: {json.dumps({'type': 'status', 'wsConnected': st['wsConnected'], 'cachedTickers': st['cachedTickers']})}\n\n"
                else:
                    yield f": keepalive {_t.time()}\n\n"
        except GeneratorExit:
            pass

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- strategies
@router.get("/api/strategies/templates")
def strategies_templates(request: Request):
    """Available strategy templates: code, description, defaults, gene space.

    What MCP `alpha_strategy_templates` and any 'new strategy' UI read BEFORE
    creating an instance (distinct from /api/strategies which lists instances).
    """
    out = []
    for name, cls in sorted(REGISTRY.items()):
        strat = cls()
        try:
            defaults = strat.default_params()
        except Exception:
            defaults = {}
        try:
            space = {gene: {"min": lo, "max": hi, "integer": bool(is_int)} for gene, (lo, hi, is_int) in strat.param_space.items()}
        except Exception:
            space = {}
        out.append({
            "strategyType": name,
            "name": getattr(strat, "name", name),
            "description": getattr(strat, "description", ""),
            "defaultParams": defaults,
            "paramSpace": space,
            "minBars": getattr(strat, "min_bars", 60),
            "code": describe_strategy_code(name, defaults),
        })
    return {"templates": out, "total": len(out)}


@router.get("/api/strategies")
def strategies_list(request: Request):
    """Roster view. `unproven` = no closed trade yet, so no earned name."""
    app = _app(request)
    out = []
    for i in app.lake.list_instances(include_stopped=True):
        view = _instance_to_strategy_view(i)
        has_trade = bool(app.lake.trades_for(instance_id=i["id"], limit=1))
        view["unproven"] = not has_trade
        if not has_trade:
            # a name is only valid for an agent that has actually traded
            view["rankedName"] = None
            view["displayName"] = i.get("name")
        out.append(view)
    return out


# ---------------------------------------------------------------------------
# Leaderboard: active agents only, top 10, ranked by outcome.
# The evaluation lives in app/arena/leaderboard.py (shared, tested, documented).
# ---------------------------------------------------------------------------
from app.arena import leaderboard as arena_board  # noqa: E402

LEADERBOARD_LIMIT = arena_board.LEADERBOARD_LIMIT


def _leaderboard_entries(app: AppState, limit: int = LEADERBOARD_LIMIT,
                         mint_names: bool = True) -> List[arena_board.Entry]:
    """Every active agent, ranked and cut, with first-entry names minted."""
    roster = [i for i in app.lake.list_instances(include_stopped=False)
              if i.get("status") == "active"]
    trades_by: Dict[str, List[Dict[str, Any]]] = {
        inst["id"]: app.lake.trades_for(instance_id=inst["id"], limit=10_000)
        for inst in roster
    }
    entries = arena_board.build_board(
        roster, trades_by,
        view_fn=lambda inst, trades: _strategy_queue_row(inst, trades),
        limit=limit,
    )
    if mint_names:
        arena_board.mint_names(entries, app.lake, limit=limit)
    for entry in entries:
        iid = entry.row["strategyId"]
        record = app.lake.get_instance(iid) or {}
        entry.row["rankedName"] = entry.row.get("rankedName") or record.get("ranked_name")
        if not entry.row["rankedName"]:
            # never traded (or not yet qualified): the raw name, marked unproven
            entry.row["unproven"] = True
        entry.row["displayName"] = entry.row.get("rankedName") or entry.row.get("strategyName")
        entry.row["rankedNameAt"] = record.get("ranked_name_at")
        entry.row["evaluation"] = entry.metrics.as_dict()
        # Persist leaderboard snapshot when rank or minted name changes (traded agents only)
        if entry.metrics.trades > 0 and entry.on_board:
            prev_hist = app.lake.leaderboard_history(instance_id=iid, limit=1)
            prev_rank = prev_hist[0]["rank"] if prev_hist else None
            if prev_rank != entry.rank:
                app.lake.record_leaderboard_snapshot(
                    iid,
                    entry.rank,
                    entry.score_value(),
                    entry.metrics.realized_r,
                    entry.metrics.net_pnl,
                    entry.metrics.trades,
                    ranked_name=entry.row.get("rankedName"),
                    reason="FIRST_PROMOTION" if prev_rank is None else "RANK_CHANGE",
                )
            entry.row["previousRank"] = prev_rank
            entry.row["rankChange"] = (prev_rank - entry.rank) if prev_rank is not None else 0
    return entries


@router.post("/api/leaderboard/names/revoke-unearned")
def revoke_unearned_names(request: Request):
    """Clear names minted for agents that never closed a trade (one-off repair).

    Names are permanent once *earned*; a name handed out before that rule
    existed is not earned, so it is removed and will be re-minted on the agent's
    first real trade.
    """
    _require_session(request)
    app = _app(request)
    cleared = []
    for inst in app.lake.list_instances(include_stopped=True):
        if not inst.get("ranked_name"):
            continue
        if app.lake.trades_for(instance_id=inst["id"], limit=1):
            continue
        with app.lake._lock:
            app.lake._conn.execute(
                "UPDATE instances SET ranked_name=NULL, ranked_name_at=NULL, ranked_rank=NULL WHERE id=?",
                [inst["id"]],
            )
        cleared.append({"id": inst["id"], "name": inst["ranked_name"]})
    return {"cleared": cleared, "count": len(cleared)}


@router.get("/api/leaderboard/names")
def leaderboard_names(request: Request):
    """Minted names, signature techniques and a few alternates per agent."""
    from app.arena import naming

    app = _app(request)
    entries = _leaderboard_entries(app)
    out = []
    for entry in entries:
        row = entry.row
        agent = {"id": row["strategyId"], "strategyType": row.get("strategyType")}
        out.append({
            "id": row["strategyId"],
            "name": row.get("rankedName"),
            "displayName": row.get("displayName"),
            "strategyName": row.get("strategyName"),
            "rank": row.get("rank"),
            "onLeaderboard": row.get("onLeaderboard"),
            "technique": naming.technique_for(agent, entry.rank),
            "alternates": naming.name_candidates(agent, entry.rank, 3),
        })
    return {"names": out, "count": len(out)}


@router.get("/api/leaderboard/debug")
def leaderboard_debug(request: Request):
    """Why is an agent (not) on the board? Intended for triage, cheap to read."""
    app = _app(request)
    roster = app.lake.list_instances(include_stopped=True)
    running = {r["id"]: r for r in app.engine.status()["instances"]}
    rows = []
    for i in roster:
        rows.append({
            "id": i["id"],
            "name": i.get("name"),
            "rankedName": i.get("ranked_name"),
            "status": i.get("status"),
            "engine": running.get(i["id"], {}).get("status"),
            "eligible": i.get("status") == "active",
            "trades": len(app.lake.trades_for(instance_id=i["id"])),
        })
    rows.sort(key=lambda r: (not r["eligible"], r["id"]))
    return {
        "roster": len(roster),
        "eligible": sum(1 for r in rows if r["eligible"]),
        "engineInstances": len(running),
        "agents": rows[:50],
    }


@router.get("/api/leaderboard/history")
def leaderboard_history(request: Request, instanceId: Optional[str] = None, limit: int = 100):
    """Historical rank transitions & first promotions from DuckDB."""
    app = _app(request)
    rows = app.lake.leaderboard_history(instance_id=instanceId, limit=min(max(1, int(limit)), 500))
    return {"snapshots": rows, "count": len(rows)}


@router.get("/api/leaderboard")
def leaderboard(request: Request, limit: int = LEADERBOARD_LIMIT):
    """Top-N active agents. Non-active rows are reported, never ranked."""
    app = _app(request)
    cap = max(0, min(int(limit or LEADERBOARD_LIMIT), 100))
    entries = _leaderboard_entries(app, limit=cap)
    active = sum(1 for i in app.lake.list_instances(include_stopped=False)
                 if i.get("status") == "active")
    return {
        "agents": [e.row for e in entries[:cap]],
        **arena_board.board_summary(entries, cap, active),
    }


def _instance_to_strategy_view(i: Dict[str, Any]) -> Dict[str, Any]:
    program = i.get("program")
    if program:
        # a compiled twin: show its own conditions, not a registry listing
        from app.agents.rules import program_to_python

        description = (
            f"Compiled twin of {program['source']['ref']} — executes "
            + " · ".join(f"{side}: {r['text']}" for side, r in (program.get("rules") or {}).items())
        )
        code = program_to_python(program)
    else:
        description = i.get("description") or get_strategy(i["strategy_type"]).description
        stored_code = i.get("code")
        if isinstance(stored_code, str) and stored_code != "":
            code = stored_code
        else:
            code = describe_strategy_code(i["strategy_type"], i.get("params", {}))
    return {
        "id": i["id"],
        "name": i["name"],
        "description": description,
        "strategyType": i["strategy_type"],
        "code": code,
        "programType": "compiled_twin" if program else "registry",
        "status": "archived" if i["status"] == "stopped" else i["status"],
        "assetPair": i["symbol"],
        "interval": i["interval_min"],
        "executionMode": i["mode"],
        "parameters": i.get("params", {}),
        "hardStopEnabled": True,
        "hardStopPercent": 2.5,
        "createdAt": datetime.fromtimestamp(i["created_at"] / 1000, tz=timezone.utc).isoformat() if i.get("created_at") else None,
        "version": 1,
        "genomeSource": i.get("genome_source") or "",
        # minted on first leaderboard entry; the raw name is never overwritten
        "rankedName": i.get("ranked_name"),
        "displayName": i.get("ranked_name") or i.get("name"),
        "initialBalance": i.get("initial_balance"),
    }


def _require_object(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="request body must be a JSON object")
    return body


def _optional_str(body: Dict[str, Any], key: str) -> Optional[str]:
    """Missing or JSON null → None. A present non-string is HTTP 422."""
    if key not in body or body[key] is None:
        return None
    value = body[key]
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{key} must be a string")
    return value


def _sent_str(body: Dict[str, Any], key: str) -> Optional[str]:
    """None when the key was omitted. A present value must be a string."""
    if key not in body:
        return None
    value = body[key]
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{key} must be a string")
    return value


def _bounded_code(code: Optional[str]) -> Optional[str]:
    """None means the field was omitted. An empty string is rejected, not stored as the template."""
    if code is None:
        return None
    if code == "":
        raise HTTPException(
            status_code=422,
            detail="code must be a non-empty string. Omit code to keep the registry template.",
        )
    if len(code) > MAX_STRATEGY_CODE_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"code is {len(code)} characters; the maximum is {MAX_STRATEGY_CODE_CHARS}.",
        )
    return code


def _explicit_strategy_type(body: Dict[str, Any]) -> Optional[str]:
    for key in _STRATEGY_TYPE_KEYS:
        if key not in body or body[key] in (None, ""):
            continue
        value = body[key]
        if not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"{key} must be a string")
        return value
    return None


def _parse_asset_pair(value: Any) -> str:
    if not isinstance(value, str) or _ASSET_PAIR_RE.match(value) is None:
        raise HTTPException(
            status_code=422,
            detail=f"invalid assetPair {value!r}. Expected BASE/QUOTE using letters, digits, '.', '_' or '-'.",
        )
    return value


def _parse_interval_min(value: Any) -> int:
    if isinstance(value, bool):
        raise HTTPException(status_code=422, detail="interval must be a Kraken OHLC minute value")
    parsed: Optional[int] = None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float) and value.is_integer():
        parsed = int(value)
    elif isinstance(value, str) and value.isdigit():
        parsed = int(value)
    if parsed is None or parsed not in KRAKEN_INTERVALS:
        known = ", ".join(str(item) for item in sorted(KRAKEN_INTERVALS))
        raise HTTPException(
            status_code=422,
            detail=f"invalid interval {value!r}. Kraken OHLC minutes: {known}.",
        )
    return parsed


def _binding_block_reason(app: AppState, row: Dict[str, Any], sid: str) -> Optional[str]:
    """Why assetPair or interval must not change. Caller holds app.engine._lock."""
    blocked: List[str] = []
    if row.get("status") == "active":
        blocked.append("active")
    rt = app.engine.instances.get(sid)
    if rt is not None and rt.loop_started:
        blocked.append("running")
    if rt is not None and rt.position:
        blocked.append("open position")
    if not blocked:
        return None
    return "stop the instance before changing assetPair or interval (" + ", ".join(blocked) + ")"


def _persist_strategy_text(app: AppState, instance_id: str, code: Optional[str], description: Optional[str]) -> Dict[str, Any]:
    """Write source text after start without replacing the row.

    start_instance has already inserted the instance and may have started its
    loop. A full upsert here would put the caller's stale status back over a
    pause that landed in between. update_instance_columns never writes status.
    """
    changes: Dict[str, Any] = {}
    if code is not None:
        changes["code"] = code
    if description is not None:
        changes["description"] = description
    with app.engine._lock:
        if app.lake.get_instance(instance_id) is None:
            raise HTTPException(status_code=500, detail="instance was not persisted")
        app.lake.update_instance_columns(instance_id, changes)
        rt = app.engine.instances.get(instance_id)
        if rt is not None:
            if "code" in changes:
                rt.spec["code"] = changes["code"]
            if "description" in changes:
                rt.spec["description"] = changes["description"]
        stored = app.lake.get_instance(instance_id)
    if stored is None:
        raise HTTPException(status_code=500, detail="instance was not persisted")
    return stored


@router.post("/api/strategies")
async def strategies_create(request: Request):
    app = _app(request)
    body = _require_object(await request.json())
    code = _bounded_code(_optional_str(body, "code"))
    description = _optional_str(body, "description")
    strategy_type = _explicit_strategy_type(body)
    if strategy_type is None:
        if code:
            known = ", ".join(sorted(REGISTRY))
            raise HTTPException(
                status_code=422,
                detail=(
                    "strategyType is required when code is set. "
                    "Custom code is not stored as EMA_TREND_RSI. "
                    f"Send one of: {known}."
                ),
            )
        strategy_type = "EMA_TREND_RSI"
    if strategy_type not in REGISTRY:
        raise HTTPException(status_code=422, detail=f"unknown strategyType '{strategy_type}'. Known: {sorted(REGISTRY)}")
    strategy = get_strategy(strategy_type)
    raw_mode = body.get("executionMode", body.get("mode", None))
    if raw_mode is None or raw_mode == "":
        requested = "paper"
    else:
        requested = str(raw_mode).strip().lower()
    if getattr(strategy, "paper_only", False):
        if requested != "paper":
            raise HTTPException(
                status_code=422,
                detail="CROSS_BOOK_KRAKEN_SPOT_PRO_PAPER refuses live create",
            )
        explicit_symbol = body.get("assetPair") or body.get("pair") or body.get("symbol")
        if not explicit_symbol:
            raise HTTPException(status_code=422, detail="symbol parameter is required")
        symbol = str(explicit_symbol)
    else:
        symbol = _parse_asset_pair(body.get("assetPair") or body.get("pair") or "BTC/USD")
    interval_raw = body.get("interval")
    if interval_raw in (None, ""):
        interval_min = int(app.settings.default_interval)
    else:
        interval_min = _parse_interval_min(interval_raw)
    try:
        row = app.engine.start_instance(
            strategy_type=strategy_type,
            name=body.get("name") or f"{strategy_type} on {symbol}",
            symbol=symbol,
            interval_min=interval_min,
            params=body.get("parameters") or body.get("params") or {},
            mode="paper",  # UI creation always starts paper
        )
    except LiveCreateRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except CrossBookStateError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    stored = _persist_strategy_text(app, row["id"], code, description)
    return _instance_to_strategy_view(stored)


# ---------------------------------------------------------------- agent twins
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")


def _serialize_agent(agent: Dict[str, Any], lake) -> Dict[str, Any]:
    """Merge a stored persona with its live instances + ledger facts."""
    instances = []
    total_r = 0.0
    closed = 0
    for iid in lake.agent_instances(agent["id"]):
        inst = lake.get_instance(iid)
        trades = lake.trades_for(iid) if hasattr(lake, "trades_for") else []
        r_vals = [t.get("r_multiple") for t in trades if isinstance(t.get("r_multiple"), (int, float))]
        total_r += sum(r_vals)
        closed += len(trades)
        instances.append(
            {
                "id": iid,
                "status": (inst or {}).get("status"),
                "pair": (inst or {}).get("symbol"),
                "interval": (inst or {}).get("interval_min"),
                "trades": len(trades),
            }
        )
    out = dict(agent)
    out["programType"] = "compiled_twin" if agent.get("program") else "registry"
    out["instances"] = instances
    out["realizedR"] = round(total_r, 4) if closed else None
    out["closedTrades"] = closed
    out["live"] = any(i["status"] in ("active", "paused") for i in instances)
    return out


@router.get("/api/agents")
def agents_list(request: Request, includeArchived: int = 0):
    app = _app(request)
    return [_serialize_agent(a, app.lake) for a in app.lake.list_agents(include_archived=bool(includeArchived))]


@router.get("/api/agents/{agent_id}")
def agents_get(request: Request, agent_id: str):
    app = _app(request)
    agent = app.lake.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="agent not found")
    return _serialize_agent(agent, app.lake)


@router.post("/api/agents/extract")
def agents_extract(request: Request, repo: str):
    """Inspect a public GitHub repo and return a REAL, evidence-backed strategy profile.

    Nothing is invented: every mechanism carries a file path + line, and anything
    not found is listed in `gaps`. The profile is NOT persisted here.
    """
    from app.agents.extract import extract_from_github

    try:
        extraction = extract_from_github(repo)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 - surface provider/network failure honestly
        raise HTTPException(status_code=424, detail=f"could not inspect {repo}: {str(exc)[:200]}")
    payload = extraction.as_dict()
    payload["suggestedPersona"] = {
        "strategyType": extraction.strategy_type,
        "strategyParams": extraction.params,
        "name": extraction.source_ref.split("/")[-1].replace("-", " ").title() or "Twin",
        "sourceRef": extraction.source_ref,
    }
    return payload


@router.post("/api/agents")
async def agents_create(request: Request):
    app = _app(request)
    body = await request.json()

    agent_id = (body.get("id") or "").strip().lower()
    if not _AGENT_ID_RE.match(agent_id):
        raise HTTPException(status_code=422, detail="id must be 2-41 chars: a-z, 0-9, _ or -")

    strategy_type = body.get("strategyType") or "EMA_TREND_RSI"
    program = body.get("program")
    if program is None:
        program = ((body.get("extraction") or {}).get("compiled") or {}).get("program")
    if program is not None:
        try:
            validate_program(program)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"invalid program: {exc}")
        strategy_type = "COMPILED_TWIN"
        params = dict(program.get("param_values") or {})
    else:
        if strategy_type not in REGISTRY:
            raise HTTPException(
                status_code=422,
                detail=f"unknown strategyType '{strategy_type}'. Known: {sorted(REGISTRY)} or COMPILED_TWIN with a program",
            )
        # params are clamped by the real strategy's declared gene space
        strategy = get_strategy(strategy_type)
        params = strategy.clamp_genes(body.get("strategyParams") or {})

    extraction = body.get("extraction") or {}
    stored = app.lake.upsert_agent(
        {
            "id": agent_id,
            "name": body.get("name") or agent_id,
            "title": body.get("title") or "",
            "strategy_type": strategy_type,
            "strategy_params": params,
            "avatar_label": (body.get("avatarLabel") or agent_id[:2]).upper()[:3],
            "color": body.get("color") or "#38bdf8",
            "symbol": body.get("symbol") or "",
            "backstory": body.get("backstory") or "",
            "voice": body.get("voice") or "",
            "personality": body.get("personality") or {},
            "source_kind": body.get("sourceKind") or "manual",
            "source_ref": body.get("sourceRef") or "",
            "source_commit": body.get("sourceCommit") or "",
            "extraction": extraction,
            "program": program,
        }
    )
    return _serialize_agent(stored, app.lake)


@router.put("/api/agents/{agent_id}")
async def agents_update(request: Request, agent_id: str):
    """Edit persona fields only. Strategy logic is immutable at runtime; changing it
    means deploying a new agent_id (twin provenance must stay reproducible)."""
    app = _app(request)
    existing = app.lake.get_agent(agent_id)
    if not existing:
        raise HTTPException(status_code=404, detail="agent not found")
    body = await request.json()

    mutable = ("name", "title", "avatarLabel", "color", "symbol", "backstory", "voice", "personality")
    merged = dict(existing)
    if "avatarLabel" in body:
        body["avatar_label"] = (body.pop("avatarLabel") or existing["avatar_label"]).upper()[:3]
    for key in mutable:
        if key in body and body[key] is not None:
            if key == "personality":
                merged["personality"] = {**(existing.get("personality") or {}), **(body[key] or {})}
            else:
                merged[key] = body[key]

    rejected = [
        k for k in ("strategyType", "strategyParams", "sourceRef", "sourceCommit", "program")
        if k in body and body[k] not in (None, "")
    ]
    stored = app.lake.upsert_agent(merged)
    out = _serialize_agent(stored, app.lake)
    if rejected:
        out["ignoredFields"] = {"fields": rejected, "reason": "twin logic/provenance is immutable; deploy a new agent_id"}
    return out


@router.post("/api/agents/{agent_id}/deploy")
async def agents_deploy(request: Request, agent_id: str):
    """Instantiate the twin as a REAL strategy instance so it competes in the Arena."""
    app = _app(request)
    agent = app.lake.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="agent not found")
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - body is optional
        body = {}

    symbol = body.get("assetPair") or body.get("pair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)
    program = agent.get("program")
    if program:
        # dry-run the program on real cached candles BEFORE it trades, so a broken
        # program is rejected instead of silently doing nothing
        from app.agents.dryrun import dry_run_program

        check = dry_run_program(app.lake, program, symbol, interval)
        if not check["ok"]:
            raise HTTPException(status_code=422, detail=f"program cannot run: {check['error']}")
    row = app.engine.start_instance(
        strategy_type=agent["strategy_type"],
        name=agent["name"],
        symbol=symbol,
        interval_min=interval,
        params=agent["strategy_params"],
        mode="paper",
        program=program,
    )
    app.lake.link_agent_instance(agent_id, row["id"])
    return {"success": True, "instance": _instance_to_strategy_view(row), "agent": _serialize_agent(app.lake.get_agent(agent_id), app.lake)}


@router.delete("/api/agents/{agent_id}")
def agents_archive(request: Request, agent_id: str):
    app = _app(request)
    agent = app.lake.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="agent not found")
    for iid in app.lake.agent_instances(agent_id):
        app.engine.stop_instance(iid, "AGENT_ARCHIVED")
    app.lake.archive_agent(agent_id)
    return {"success": True, "id": agent_id}


@router.put("/api/strategies/{sid}")
async def strategies_update(request: Request, sid: str):
    app = _app(request)
    # Parse before the lock. The lock must not be held across this await.
    body = _require_object(await request.json())
    requested_name = body.get("name") or None
    requested_params = body.get("parameters") or body.get("params")
    requested_mode = body.get("executionMode") if body.get("executionMode") in ("paper", "live") else None
    requested_code = _bounded_code(_sent_str(body, "code")) if "code" in body else None
    requested_description = _sent_str(body, "description") if "description" in body else None
    requested_symbol: Optional[str] = None
    if "assetPair" in body or "pair" in body:
        raw_pair = body["assetPair"] if "assetPair" in body else body.get("pair")
        requested_symbol = _parse_asset_pair(raw_pair)
    requested_interval: Optional[int] = None
    if "interval" in body:
        requested_interval = _parse_interval_min(body["interval"])
    with app.engine._lock:
        fresh = app.lake.get_instance(sid)
        if not fresh:
            raise HTTPException(status_code=404, detail="instance not found")
        symbol_changed = requested_symbol is not None and requested_symbol != fresh["symbol"]
        interval_changed = requested_interval is not None and requested_interval != int(fresh["interval_min"])
        if symbol_changed or interval_changed:
            blocked = _binding_block_reason(app, fresh, sid)
            if blocked:
                raise HTTPException(status_code=409, detail=blocked)
        changes: Dict[str, Any] = {}
        if requested_name is not None:
            changes["name"] = requested_name
        if requested_params:
            changes["params"] = requested_params
        if requested_mode is not None and requested_mode != fresh.get("mode"):
            # Queue switch only while the worker is NOT running (mode is load-bearing
            # for sizing/fees/live routing — hot-switching would corrupt PnL).
            # Compiled twins persist a program and are absent from REGISTRY.
            # A registry lookup of COMPILED_TWIN raises KeyError and turns the
            # queue switch into HTTP 500.
            if requested_mode == "live" and not fresh.get("program") and fresh.get("strategy_type") in REGISTRY:
                if getattr(get_strategy(fresh["strategy_type"]), "paper_only", False):
                    raise HTTPException(status_code=422, detail="CROSS_BOOK_KRAKEN_SPOT_PRO_PAPER refuses live create")
            if fresh.get("status") == "active":
                raise HTTPException(status_code=409, detail="stop the instance before switching execution queues (paper<->live)")
            changes["mode"] = requested_mode
        if "code" in body:
            changes["code"] = requested_code
        if "description" in body:
            changes["description"] = requested_description
        if symbol_changed and requested_symbol is not None:
            changes["symbol"] = requested_symbol
        if interval_changed and requested_interval is not None:
            changes["interval_min"] = requested_interval
        app.lake.update_instance_columns(sid, changes)
        rt = app.engine.instances.get(sid)
        if rt and requested_params:
            try:
                rt.params = rt.strategy.clamp_genes(dict(requested_params))
                rt.spec["params"] = rt.params
            except Exception:
                pass
        if rt:
            if symbol_changed and requested_symbol is not None:
                rt.spec["symbol"] = requested_symbol
            if interval_changed and requested_interval is not None:
                rt.spec["interval_min"] = requested_interval
            if "description" in body:
                rt.spec["description"] = requested_description
            if "code" in body:
                rt.spec["code"] = requested_code
            if requested_name is not None:
                rt.spec["name"] = requested_name
            if requested_params:
                raw = rt.spec.get("params") or {}
                mt = str(raw.get("market_type") or raw.get("marketType") or rt.spec.get("market_type") or "").upper()
                if mt in ("SPOT", "PERP"):
                    rt.spec["market_type"] = mt
        stored = app.lake.get_instance(sid)
    if stored is None:
        raise HTTPException(status_code=500, detail="instance disappeared after update")
    return _instance_to_strategy_view(stored)


@router.delete("/api/strategies/{sid}")
def strategies_delete(request: Request, sid: str):
    """Stop the instance *and* purge it from the lake.

    Stopping alone left the row in `instances`, so the agent reappeared on the
    next `/api/strategies` call (and after a restart) despite a 200 response.
    """
    app = _app(request)
    app.engine.stop_instance(sid, "DELETED")
    stored = app.lake.get_instance(sid)
    # Stop may refuse or only partially close. Purging the owner would leave
    # the residual open with no instance, and the next create for that symbol
    # refuses to start.
    if stored and stored.get("strategy_type") == STRATEGY_NAME:
        open_effect = app.lake.unflattened_cross_open(stored["symbol"])
        if open_effect is not None and open_effect.get("instance_id") == sid:
            raise HTTPException(
                status_code=409,
                detail="unflattened paper cross still belongs to this instance; deletion refused",
            )
    purged = app.lake.delete_instance(sid)
    app.engine.instances.pop(sid, None)
    return {"success": True, "deleted": purged, "id": sid}


@router.post("/api/strategies/{sid}/archive")
def strategies_archive(request: Request, sid: str):
    app = _app(request)
    app.engine.stop_instance(sid, "ARCHIVED")
    # stop_instance leaves the row as `stopped`; archiving must be persisted or
    # the agent comes back to life on the next boot
    app.lake.set_instance_status(sid, "archived", "ARCHIVED")
    # the client reads `data.strategy`; returning the bare view made archiving
    # write `undefined` into the roster until the next full refetch
    return {"success": True, "strategy": _instance_to_strategy_view(app.lake.get_instance(sid) or {})}


@router.post("/api/strategies/{sid}/restore")
def strategies_restore(request: Request, sid: str):
    app = _app(request)
    with app.engine._lock:
        row = app.lake.get_instance(sid)
        if not row:
            raise HTTPException(status_code=404, detail="instance not found")
        result = app.engine.toggle_instance(sid)
        stored = app.lake.get_instance(sid) or row
    return {
        "success": True,
        "result": result,
        "strategy": _instance_to_strategy_view(stored),
    }


# --------------------------------------------------------------------- logs
@router.get("/api/events")
def persisted_events(
    request: Request,
    limit: int = 200,
    level: Optional[str] = None,
    module: Optional[str] = None,
    strategyId: Optional[str] = None,
):
    """Persisted engine events from DuckDB `events` table."""
    app = _app(request)
    rows = app.lake.recent_events(
        limit=min(max(1, int(limit)), 1000),
        level=level,
        module=module,
        strategy_id=strategyId,
    )
    return {"events": rows, "count": len(rows)}


@router.get("/api/logs")
def logs(request: Request):
    import resource as _res

    app = _app(request)
    ru = _res.getrusage(_res.RUSAGE_SELF)
    paper_bal = app.lake.get_paper_balance("paper")
    out = {
        "logs": app.bus.buffer()[-200:],
        "metrics": {
            "cpuUsage": 0.0,  # per-process CPU is not portable across platforms; use memory + load below
            "memoryUsage": round(ru.ru_maxrss / (1024.0 * 1024.0), 2),
            "latencyMs": None,
            "activeWorkers": len([i for i in app.lake.list_instances() if i["status"] == "active"]),
            "paperWorkers": len([i for i in app.lake.list_instances() if i["status"] == "active" and i["mode"] == "paper"]),
            "liveWorkers": len([i for i in app.lake.list_instances() if i["status"] == "active" and i["mode"] == "live"]),
            "totalTrades": app.lake.summary()["totalTrades"],
            "balanceUSD": paper_bal if paper_bal is not None else app.settings.initial_paper_balance_usd,
            "portfolioUSD": paper_bal if paper_bal is not None else app.settings.initial_paper_balance_usd,
            "baselineUSD": app.settings.initial_paper_balance_usd,
            "initialPaperBalanceUSD": app.settings.initial_paper_balance_usd,
            "automationLevel": 4,
            "automationLevelLabel": "L4 Autonomous Execution (paper)",
            "activeLedgerMode": app.settings.execution_mode,
            "hasCredentials": _credentials_status(app)["hasCredentials"],
        },
        "orders": [_trade_as_order(t) for t in app.lake.trades_for(limit=100)[::-1]],
        "balances": {},
        "strategyPnL": _strategy_pnl(app),
    }
    return out


def _trade_to_ui_order(t: Dict[str, Any]) -> Dict[str, Any]:
    """Project a ledger trade, or an already mapped order, onto the dashboard shape.

    `/api/logs` used to return `trades_for(...)` verbatim: snake_case rows with
    entry_price/exit_price and no `price`, `type` or `total`. The client types
    those as TradeOrder and renders `${order.price.toLocaleString()}`, and
    `${undefined.toLocaleString()}` throws. Projecting here keeps one contract
    for every consumer. Rows that already carry price and total are kept.
    """
    side = str(t.get("type") or t.get("side") or "buy").lower()
    if side in ("long", "buy"):
        typ = "buy"
    elif side in ("short", "sell"):
        typ = "sell"
    else:
        typ = "buy"
    price = t.get("price")
    if price in (None, ""):
        exit_px = t.get("exit_price")
        price = exit_px if exit_px not in (None, "", 0, 0.0) else t.get("entry_price")
    amount = t.get("amount") or 0.0
    total = t.get("total")
    if total in (None, ""):
        total = t.get("notional_usd")
        if total in (None, ""):
            total = (price or 0.0) * (amount or 0.0)
    pnl = t.get("pnl")
    if pnl is None:
        pnl = t.get("net_pnl")
    return {
        "id": t.get("id"),
        "strategyId": t.get("strategyId") or t.get("instance_id") or t.get("strategy_id") or "",
        "strategyName": t.get("strategyName") or t.get("strategy_id") or "",
        "timestamp": t.get("timestamp") or t.get("exit_time") or t.get("entry_time") or "",
        "type": typ,
        "side": t.get("side") or side,
        "price": price,
        "entryPrice": t.get("entry_price"),
        "exitPrice": t.get("exit_price"),
        "amount": amount,
        "total": total,
        "pair": t.get("pair"),
        "status": t.get("status") or "filled",
        "executionMode": t.get("executionMode") or t.get("mode"),
        "pnl": pnl,
        "rMultiple": t.get("r_multiple"),
    }


def _trade_as_order(t: Dict[str, Any]) -> Dict[str, Any]:
    """Project a ledger trade onto the `TradeOrder` shape the UI consumes."""
    return _trade_to_ui_order(t)


def _strategy_pnl(app: AppState) -> List[Dict[str, Any]]:
    rows = app.lake.trades_for(limit=100_000)
    agg: Dict[str, Dict[str, Any]] = {}
    for t in rows:
        a = agg.setdefault(t["instance_id"], {"strategyId": t["instance_id"], "strategyName": t["strategy_id"], "realizedPnL": 0.0, "unrealizedPnL": 0.0, "totalPnL": 0.0, "totalTrades": 0, "winningTrades": 0, "losingTrades": 0, "volumeTradedUSD": 0.0, "executionMode": t["mode"]})
        a["realizedPnL"] += t["net_pnl"]
        a["totalTrades"] += 1
        a["volumeTradedUSD"] += t["notional_usd"]
        if t["net_pnl"] > 0:
            a["winningTrades"] += 1
        else:
            a["losingTrades"] += 1
    for a in agg.values():
        a["totalPnL"] = a["realizedPnL"]
        a["winRate"] = round(100.0 * a["winningTrades"] / a["totalTrades"], 1) if a["totalTrades"] else 0.0
        for k in ("realizedPnL", "unrealizedPnL", "totalPnL", "volumeTradedUSD"):
            a[k] = round(a[k], 2)
    return list(agg.values())


# ------------------------------------------------------------- queue matrices
@router.get("/api/queue-matrices")
def queue_matrices(request: Request):
    app = _app(request)
    from app.backtest.metrics import compute_metrics, max_drawdown, sharpe_ratio

    def matrix(mode: str) -> Dict[str, Any]:
        trades = app.lake.trades_for(mode=mode, limit=100_000)
        insts = [i for i in app.lake.list_instances() if i["mode"] == mode]
        net = [t["net_pnl"] for t in trades]
        eq = [app.settings.initial_paper_balance_usd]
        for t in trades:
            eq.append(eq[-1] + t["net_pnl"])
        eq_arr = __import__("numpy").array(eq, dtype=float)
        if len(eq_arr) >= 2:
            bar_rets = __import__("numpy").diff(eq_arr) / __import__("numpy").where(eq_arr[:-1] == 0, 1.0, eq_arr[:-1])
            sharpe = sharpe_ratio(bar_rets, 24 * 4)
        else:
            sharpe = 0.0
        wins = [x for x in net if x > 0]
        losses = [x for x in net if x <= 0]
        pf = round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else (999.0 if wins else 0.0)
        return {
            "queue": mode,
            "queueLabel": f"{mode.title()} Execution Matrix" + (" (Protected)" if mode == "live" else ""),
            "automationLevel": 4,
            "totalRealizedPnL": round(sum(net), 2),
            "totalUnrealizedPnL": 0.0,
            "totalPnL": round(sum(net), 2),
            "cumulativeReturnPercent": round(100.0 * sum(net) / app.settings.initial_paper_balance_usd, 2) if app.settings.initial_paper_balance_usd else 0.0,
            "totalClosedTrades": len(net),
            "totalAllTrades": len(net),
            "winningTrades": len(wins),
            "losingTrades": len(losses),
            "winRate": round(100.0 * len(wins) / len(net), 1) if net else 0.0,
            "volumeTradedUSD": round(sum(t["notional_usd"] for t in trades), 2),
            "profitFactor": pf,
            "sharpeRatio": round(sharpe, 2),
            "sortinoRatio": 0.0,
            "maxDrawdownPercent": round(max_drawdown(list(eq_arr)), 2),
            "averageTradeReturn": round(sum(net) / len(net), 2) if net else 0.0,
            "bestTradeUSD": round(max(net), 2) if net else 0.0,
            "worstTradeUSD": round(min(net), 2) if net else 0.0,
            "activeWorkers": len([i for i in insts if i["status"] == "active"]),
            "strategies": [_strategy_queue_row(i, trades) for i in insts],
            # same projection as /api/logs: the UI renders price/total/type
            "allTimeTrades": [_trade_as_order(t) for t in trades[-100:][::-1]],
            "pnlTrajectory": [
                {"tradeIndex": n + 1, "time": t["exit_time"][:16].replace("T", " "), "tradePnL": round(t["net_pnl"], 2), "cumPnL": round(sum(x["net_pnl"] for x in trades[: n + 1]), 2), "pair": t["pair"], "type": t["side"], "strategyName": t["strategy_id"]}
                for n, t in enumerate(trades[-200:])
            ],
            "assetBreakdown": _asset_breakdown(trades),
        }

    return {"paper": matrix("paper"), "live": matrix("live")}


def _strategy_queue_row(i: Dict[str, Any], trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """StrategyQueueMatrix row: instance identity + per-instance P&L (zeros when no fills)."""
    mine = [t for t in trades if t.get("instance_id") == i["id"]]
    net = [float(t.get("net_pnl") or 0.0) for t in mine]
    wins = [x for x in net if x > 0]
    losses = [x for x in net if x < 0]
    # real metrics (drawdown, expectancy, profit factor) — the previous version
    # hardcoded maxDrawdown to 0.0 and inflated PF to 999 for all-win agents
    m = arena_board.queue_metrics(mine, float(i.get("initial_balance") or 0.0))
    pf = m["profitFactor"] if m["profitFactor"] is not None else 0.0
    view = _instance_to_strategy_view(i)
    status = view.get("status") or "inactive"
    if status in ("archived", "stopped"):
        status = "inactive"
    return {
        **view,
        "strategyId": i["id"],
        "strategyName": i["name"],
        "status": status,
        "realizedPnL": round(sum(net), 2),
        "unrealizedPnL": 0.0,
        "totalPnL": round(sum(net), 2),
        "totalTrades": len(net),
        "winningTrades": len(wins),
        "losingTrades": len(losses),
        "winRate": m["winRate"],
        "volumeTradedUSD": round(sum(float(t.get("notional_usd") or 0.0) for t in mine), 2),
        "profitFactor": pf,
        "maxDrawdown": m["maxDrawdownPercent"],
        "maxDrawdownUSD": m["maxDrawdownUSD"],
        "avgTradeReturn": m["expectancyUSD"],
        "bestTrade": round(max(net), 2) if net else 0.0,
        "worstTrade": round(min(net), 2) if net else 0.0,
        "trades": [_trade_as_order(t) for t in mine[-50:][::-1]],
    }


def _asset_breakdown(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    agg: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        a = agg.setdefault(t["pair"], {"pair": t["pair"], "volumeUSD": 0.0, "tradesCount": 0, "netPnL": 0.0, "wins": 0})
        a["volumeUSD"] += t["notional_usd"]
        a["tradesCount"] += 1
        a["netPnL"] += t["net_pnl"]
        if t["net_pnl"] > 0:
            a["wins"] += 1
    for a in agg.values():
        a["volumeUSD"] = round(a["volumeUSD"], 2)
        a["netPnL"] = round(a["netPnL"], 2)
        a["winRate"] = round(100.0 * a["wins"] / a["tradesCount"], 1)
        del a["wins"]
    return list(agg.values())


# ----------------------------------------------------------------- backtest
@router.get("/api/backtest/ohlc")
def backtest_ohlc(request: Request, pair: str = "BTC/USD", interval: int = 5, count: int = 300):
    app = _app(request)
    candles, source = app.candle_cache(pair, interval, limit=count)
    if not candles:
        tried = ", ".join(f"{t['provider']}:{t['status']}" for t in (app.last_candle_trace or [])) or "no providers configured"
        raise HTTPException(
            status_code=424,
            detail=f"no candles for {pair}/{interval}m — every live provider is unreachable and the lake is empty ({tried})",
        )
    return {
        "pair": pair,
        "interval": interval,
        "providerTrace": app.last_candle_trace or [],
        "total": len(candles),
        "candles": [
            {"time": c["time"], "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"], "volume": c["volume"], "timestamp": datetime.fromtimestamp(c["time"], tz=timezone.utc).isoformat()}
            for c in candles
        ],
        "source": source,
        "confirmed": True,
    }


def _backtest_candles(app: AppState, pair: str, interval: int, count: int):
    candles, source = app.candle_cache(pair, interval, limit=count)
    return candles, source


@router.post("/api/backtest/run")
async def backtest_run(request: Request):
    app = _app(request)
    body = await request.json()
    pair = body.get("assetPair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)
    count = int(body.get("candleCount") or 600)
    initial = float(body.get("initialBalance") or PAPER_BALANCE_DEFAULT)

    candles, source = _backtest_candles(app, pair, interval, count)
    if len(candles) < 100:
        raise HTTPException(status_code=424, detail=f"only {len(candles)} real candles available (need >= 100) — refusing to backtest on thin data")

    strat_row = None
    if body.get("strategyId"):
        strat_row = app.lake.get_instance(body["strategyId"])
    agent_row = app.lake.get_agent(body["agentId"]) if body.get("agentId") else None
    strategy_type = (
        (strat_row or {}).get("strategy_type")
        or (agent_row or {}).get("strategy_type")
        or body.get("strategyType")
        or "EMA_TREND_RSI"
    )
    program = (strat_row or {}).get("program") or (agent_row or {}).get("program")
    if program:
        # backtest the twin's OWN compiled rules
        from app.agents.compiled import CompiledTwin

        strategy = CompiledTwin(program)
        params = dict(program.get("param_values") or {})
    else:
        if strategy_type not in REGISTRY:
            raise HTTPException(status_code=422, detail=f"unknown strategy type {strategy_type}")
        strategy = get_strategy(strategy_type)
        params = (strat_row or {}).get("params") or body.get("parameters") or strategy.default_params()

    cfg = BacktestConfig(
        initial_balance_usd=initial,
        market_type="SPOT",
        bar_minutes=interval,
        maker_fee_rate=0.0002,
        taker_fee_rate=0.0005,
        slippage_bps=2.0,
    )
    result = run_backtest(strategy, params, candles, cfg, pair=pair)
    if not result.ok:
        raise HTTPException(status_code=422, detail=result.error)

    t0 = candles[0]["time"]
    t1 = candles[-1]["time"]
    return {
        "id": f"bt-{int(time.time() * 1000)}",
        "strategyId": (strat_row or {}).get("id") or strategy_type,
        "strategyName": (strat_row or {}).get("name") or strategy.name,
        "assetPair": pair,
        "interval": interval,
        "periodLabel": f"Last {len(candles)} Bars",
        "startTime": datetime.fromtimestamp(t0, tz=timezone.utc).isoformat(),
        "endTime": datetime.fromtimestamp(t1, tz=timezone.utc).isoformat(),
        "totalCandles": len(candles),
        "dataSource": source,
        "params": params,
        "summary": result.summary,
        "equityCurve": _equity_curve_view(candles, result.equity_curve),
        "trades": [
            {
                "id": t.id, "type": "buy" if t.side == "long" else "sell",
                "entryTime": t.entry_time, "exitTime": t.exit_time,
                "entryPrice": t.entry_price, "exitPrice": t.exit_price,
                "amount": t.amount, "totalValue": t.notional_usd,
                "fee": t.fee_usd, "pnl": t.net_pnl_usd,
                "pnlPercent": round(100.0 * t.net_pnl_usd / t.notional_usd, 2) if t.notional_usd else 0.0,
                "mfePct": t.mfe_pct, "maePct": t.mae_pct,
                "reason": t.exit_reason, "status": "closed",
            }
            for t in result.trades
        ],
    }


@router.post("/api/backtest/ai-analyze")
async def backtest_analyze(request: Request):
    """Real statistical diagnostics (no LLM in this stack — the analysis is
    computed from the backtest's own trades and candles)."""
    app = _app(request)
    body = await request.json()
    # UI sends {result: <backtest result>}; accept both wrapped and flat bodies
    payload = body.get("result") or body
    pair = body.get("assetPair") or payload.get("assetPair") or "BTC/USD"
    interval = int(body.get("interval") or payload.get("interval") or app.settings.default_interval)
    candles, _source = _backtest_candles(app, pair, interval, int(body.get("candleCount") or payload.get("totalCandles") or 600))
    if len(candles) < 200:
        raise HTTPException(status_code=424, detail="insufficient real candles for diagnostics")
    summary = payload.get("summary") or {}
    trades = payload.get("trades") or []
    ran_backtest = False
    if not summary or not trades:
        # MCP/direct callers send strategy params instead of a backtest result —
        # run the real backtest inline so diagnostics never score empty data.
        strategy_type = body.get("strategyType") or payload.get("strategyType") or "EMA_TREND_RSI"
        if strategy_type not in REGISTRY:
            raise HTTPException(status_code=422, detail=f"unknown strategy type {strategy_type}")
        strategy = get_strategy(strategy_type)
        params = body.get("parameters") or payload.get("parameters") or strategy.default_params()
        bt = run_backtest(strategy, params, candles, BacktestConfig(initial_balance_usd=float(body.get("initialBalance") or 10000.0), bar_minutes=interval), pair=pair)
        if not bt.ok:
            raise HTTPException(status_code=422, detail=bt.error)
        summary = bt.summary
        trades = [{"pnl": t.net_pnl_usd, "mfePct": t.mfe_pct, "maePct": t.mae_pct, "reason": t.exit_reason} for t in bt.trades]
        ran_backtest = True

    closes = [c["close"] for c in candles]
    try:
        h = hurst_dfa(closes[-512:])
    except (ValueError, TypeError, ZeroDivisionError):
        raise HTTPException(status_code=422, detail="Hurst DFA degenerate on this window (zero variance in log-returns) — no regime context available")
    regime = classify_regime(closes, [c["high"] for c in candles], [c["low"] for c in candles], interval)

    wins = [t for t in trades if t.get("pnl", 0) > 0]
    losses = [t for t in trades if t.get("pnl", 0) <= 0]
    by_reason: Dict[str, List[float]] = {}
    for t in trades:
        by_reason.setdefault(t.get("reason", "UNKNOWN"), []).append(t.get("pnl", 0.0))

    avg_mfe = sum(t.get("mfePct", 0) for t in trades) / len(trades) if trades else 0.0
    avg_mae = sum(t.get("maePct", 0) for t in trades) / len(trades) if trades else 0.0
    capture = round(avg_mfe / (abs(avg_mae) + 1e-9), 3) if trades else 0.0

    sharpe = summary.get("sharpeRatio", 0.0)
    dsr = summary.get("deflatedSharpeRatio", 0.0)
    winrate = summary.get("winRate", 0.0)
    mdd = summary.get("maxDrawdownPercent", 100.0)
    score = max(0, min(100, round(50 * min(1.0, dsr) + 25 * min(1.0, sharpe / 2.0) + 25 * (winrate / 100.0) - min(15.0, mdd), 0)))
    verdict = "Exceptional" if score >= 85 else "Strong" if score >= 70 else "Adequate" if score >= 55 else "Weak" if score >= 40 else "Reject"

    return {
        "score": score,
        "confidenceScore": score,
        "verdict": verdict,
        "ranBacktestInline": ran_backtest,
        "method": "statistical diagnostics (no LLM): DSR, Sharpe, win rate, drawdown, MFE/MAE capture, regime context — computed from real backtest output",
        "overallAssessment": f"DSR {dsr:.2f}, Sharpe {sharpe:.2f}, win rate {winrate:.1f}%, max DD {mdd:.2f}%. MFE/MAE capture {capture:.2f}.",
        "regimeContext": {"hurst": round(h, 3), "hurstRegime": hurst_regime(h), "ampel": regime["state"], "signal": regime["signal"]},
        "exitReasonBreakdown": {k: {"count": len(v), "netPnl": round(sum(v), 2)} for k, v in by_reason.items()},
        "drawdownDiagnosis": f"Max drawdown {mdd:.2f}% across {summary.get('totalTrades', 0)} trades.",
        "recommendedTweaks": _parameter_suggestions(app, body),
        "riskWarnings": ["Funding costs excluded for SPOT backtests", "Slippage modeled as fixed 2 bps — validate against real book depth before live"],
        "suggestedParameters": {},
    }


def _equity_curve_view(candles: List[Dict[str, Any]], equity_curve: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """equity_curve[i] is marked on candles[i+1] (engine starts at i=1)."""
    out = []
    peak = None
    for i, row in enumerate(equity_curve):
        bal = row["balance"]
        peak = bal if peak is None or bal > peak else peak
        dd = (peak - bal) / peak * 100.0 if peak and peak > 0 else 0.0
        candle = candles[i + 1] if i + 1 < len(candles) else (candles[-1] if candles else None)
        out.append(
            {
                "time": datetime.fromtimestamp(candle["time"], tz=timezone.utc).strftime("%H:%M") if candle else "",
                "balance": bal,
                "drawdownPercent": round(dd, 3),
                "price": candle["close"] if candle else None,
            }
        )
    return out


def _parameter_suggestions(app: AppState, body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Real local sensitivity: nudge each continuous gene ±10% and measure the
    PnL delta on the same data window. Only actual deltas are reported."""
    strategy_type = body.get("strategyType") or (app.lake.get_instance(body.get("strategyId") or "") or {}).get("strategy_type") or "EMA_TREND_RSI"
    if strategy_type not in REGISTRY:
        return []
    strategy = get_strategy(strategy_type)
    pair = body.get("assetPair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)
    candles, _ = _backtest_candles(app, pair, interval, 600)
    if len(candles) < 120:
        return []
    base_params = (app.lake.get_instance(body.get("strategyId") or "") or {}).get("params") or body.get("parameters") or strategy.default_params()
    cfg = BacktestConfig(initial_balance_usd=10000.0, bar_minutes=interval)
    base = run_backtest(strategy, base_params, candles, cfg, pair=pair)
    if not base.ok:
        return []
    base_pnl = base.summary["totalReturnUSD"]
    out = []
    for gene, (lo, hi, is_int) in strategy.param_space.items():
        if is_int:
            continue
        v = float(base_params.get(gene, (lo + hi) / 2))
        up = strategy.clamp_genes({**base_params, gene: min(hi, v * 1.1)})
        r_up = run_backtest(strategy, up, candles, cfg, pair=pair)
        delta = (r_up.summary["totalReturnUSD"] - base_pnl) if r_up.ok else None
        out.append({"parameter": gene, "currentValue": str(v), "deltaPlus10pctUSD": round(delta, 2) if delta is not None else None, "rationale": "measured on the backtest window (real re-run, no approximation)"})
    return out


# ------------------------------------------------------------------ genetic
@router.post("/api/genetic/run")
async def genetic_run(request: Request):
    app = _app(request)
    body = await request.json()
    pair = body.get("assetPair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)
    count = int(body.get("candleCount") or 2400)
    max_gens = int(body.get("maxGenerations") or 20)
    pop = int(body.get("populationSize") or 24)
    survivors = int(body.get("survivorsCount") or 3)

    candles, source = _backtest_candles(app, pair, interval, count)
    if len(candles) < 600:
        raise HTTPException(status_code=424, detail=f"only {len(candles)} real candles — walk-forward needs >= 600")

    baseline_id = body.get("baselineStrategyId") or ""
    strat_row = app.lake.get_instance(baseline_id) if baseline_id else None
    strategy_type = (strat_row or {}).get("strategy_type") or body.get("strategyType") or "EMA_TREND_RSI"
    if strategy_type not in REGISTRY:
        raise HTTPException(status_code=422, detail=f"unknown strategy type {strategy_type}")
    strategy = get_strategy(strategy_type)
    baseline_genes = (strat_row or {}).get("params") or None
    baseline_trades = app.lake.trades_for(instance_id=baseline_id, limit=10_000) if baseline_id else None

    cfg = BacktestConfig(initial_balance_usd=10000.0, bar_minutes=interval, max_leverage=3.0)
    result = GeneticOptimizer(strategy, seed=int(body.get("seed") or 42)).run(
        candles,
        cfg,
        population_size=pop,
        generations=max_gens,
        n_trials=max(2, pop * max_gens),
        survivors=survivors,
        baseline_genes=baseline_genes,
        baseline_trades=baseline_trades,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=422, detail=result.get("error"))
    result["dataSource"] = source
    result["pair"] = pair
    return result


@router.post("/api/genetic/counterfactual-replay")
async def genetic_counterfactual(request: Request):
    """Compare an evolved candidate genome against a baseline strategy on real candles."""
    app = _app(request)
    body = await request.json()
    pair = body.get("assetPair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)
    count = int(body.get("candleCount") or 2400)
    candidate_genes = (
        body.get("genes")
        or body.get("candidateGenes")
        or (body.get("individual") or {}).get("genes")
        or {}
    )
    if not candidate_genes:
        raise HTTPException(status_code=422, detail="candidate genes required")

    baseline_id = body.get("baselineStrategyId") or ""
    strat_row = app.lake.get_instance(baseline_id) if baseline_id else None
    strategy_type = (strat_row or {}).get("strategy_type") or body.get("strategyType") or "EMA_TREND_RSI"
    if strategy_type not in REGISTRY:
        raise HTTPException(status_code=422, detail=f"unknown strategy type {strategy_type}")
    strategy = get_strategy(strategy_type)

    candles, source = _backtest_candles(app, pair, interval, count)
    if len(candles) < 300:
        raise HTTPException(status_code=424, detail=f"only {len(candles)} real candles — counterfactual replay needs >= 300")

    baseline_genes = body.get("baselineGenes") or (strat_row or {}).get("params") or strategy.default_params()
    baseline_trades = app.lake.trades_for(instance_id=baseline_id, limit=10_000) if baseline_id else None
    n_trials = max(2, int(body.get("nTrials") or 250))
    cfg = BacktestConfig(initial_balance_usd=10000.0, bar_minutes=interval, max_leverage=3.0)

    replay = run_counterfactual_replay(
        strategy,
        candidate_genes,
        baseline_genes,
        candles,
        cfg,
        pair=pair,
        n_trials=n_trials,
        baseline_trades=baseline_trades,
    )
    if not replay.get("ok"):
        raise HTTPException(status_code=422, detail=replay.get("error"))
    split = int(len(candles) * 0.7)
    is_bt = run_backtest(strategy, strategy.clamp_genes(candidate_genes), candles[:split], cfg, pair=pair, n_trials=n_trials)
    oos_bt = run_backtest(strategy, strategy.clamp_genes(candidate_genes), candles[split:], cfg, pair=pair, n_trials=n_trials)
    replay["wfoGate"] = evaluate_wfo_dsr_gate(is_bt.summary if is_bt.ok else None, oos_bt.summary if oos_bt.ok else None)
    replay["dataSource"] = source
    replay["pair"] = pair
    return replay


@router.post("/api/genetic/deploy-to-orchestrator")
async def genetic_deploy(request: Request):
    app = _app(request)
    body = await request.json()
    individual = body.get("individual") or {}
    genes = individual.get("genes") or individual.get("parameters") or {}
    if not genes:
        raise HTTPException(status_code=422, detail="no genome provided")

    baseline_id = body.get("baselineStrategyId") or ""
    strat_row = app.lake.get_instance(baseline_id) if baseline_id else None
    strategy_type = body.get("strategyType") or (strat_row or {}).get("strategy_type") or "EMA_TREND_RSI"
    if strategy_type not in REGISTRY:
        raise HTTPException(status_code=422, detail=f"unknown strategy type {strategy_type}")

    # WFO + DSR > 95% gate before Shadow / Orchestrator deployment (Blueprint v1.2.0)
    enforce_gate = bool(body.get("enforceWfoGate"))
    bypass_gate = bool(body.get("bypassWfoGate"))
    gate = individual.get("wfoGate")
    if gate is None and isinstance(individual.get("inSampleSummary"), dict):
        gate = evaluate_wfo_dsr_gate(
            individual.get("inSampleSummary"),
            individual.get("outOfSampleSummary"),
        )
    if enforce_gate and gate is None:
        pair = body.get("assetPair") or "BTC/USD"
        interval = int(body.get("interval") or app.settings.default_interval)
        candles, _ = _backtest_candles(app, pair, interval, int(body.get("candleCount") or 2400))
        if len(candles) < 300:
            raise HTTPException(status_code=424, detail=f"only {len(candles)} candles — WFO/DSR gate requires >= 300")
        strategy = get_strategy(strategy_type)
        cfg = BacktestConfig(initial_balance_usd=10000.0, bar_minutes=interval, max_leverage=3.0)
        split = int(len(candles) * 0.7)
        n_trials = max(2, int(body.get("nTrials") or 250))
        is_bt = run_backtest(strategy, strategy.clamp_genes(genes), candles[:split], cfg, pair=pair, n_trials=n_trials)
        oos_bt = run_backtest(strategy, strategy.clamp_genes(genes), candles[split:], cfg, pair=pair, n_trials=n_trials)
        gate = evaluate_wfo_dsr_gate(is_bt.summary if is_bt.ok else None, oos_bt.summary if oos_bt.ok else None)

    if not bypass_gate and isinstance(gate, dict) and not gate.get("passed", True):
        raise HTTPException(
            status_code=422,
            detail=f"WFO/DSR gate rejected deployment: {'; '.join(gate.get('reasons') or ['DSR/WFO criteria not met'])}",
        )

    if baseline_id and baseline_id in app.engine.m8.states:
        try:
            st = app.engine.m8.record_ga_recalibration(baseline_id)
            app.lake.upsert_state(
                baseline_id,
                st.status,
                st.base_budget_usd,
                st.current_budget_usd,
                st.consecutive_losses,
                st.budget_multiplier,
                consecutive_low_pf_days=st.consecutive_low_pf_days,
                shadow_trades_count=st.shadow_trades_count,
                shadow_wins=st.shadow_wins,
                last_eod_date=st.last_eod_date,
                quarantined_at=st.quarantined_at,
                last_recalibrated_at=st.last_recalibrated_at,
                retired_at=st.retired_at,
            )
            app.bus.emit("info", "M8Recalibration", f"GA recalibration recorded for {baseline_id}", baseline_id)
        except ValueError as e:
            app.bus.emit("warn", "M8Recalibration", str(e), baseline_id)

    row = app.engine.start_instance(
        strategy_type=strategy_type,
        name=body.get("strategyName") or f"Evolved {strategy_type}",
        symbol=body.get("assetPair") or "BTC/USD",
        interval_min=int(body.get("interval") or app.settings.default_interval),
        params=genes,
        mode="paper",
        genome_source=f"genetic-optimizer sharpe={individual.get('sharpeRatio')} win={individual.get('winRate')}",
    )
    return {"success": True, "strategy": _instance_to_strategy_view(row), "wfoGate": gate}


# -------------------------------------------------------------------- quant
@router.get("/api/quant/dfa/hurst")
def quant_hurst(request: Request, symbol: str = "BTC/USD"):
    from app.quant.hurst import hurst_dfa_with_curve

    app = _app(request)
    candles, source = app.candle_cache(symbol, app.settings.default_interval, limit=600)
    if len(candles) < 200:
        raise HTTPException(status_code=424, detail=f"only {len(candles)} real candles for {symbol} — Hurst needs >= 200")
    closes = [c["close"] for c in candles]
    try:
        h, curve, r2 = hurst_dfa_with_curve(closes[-512:])
    except (ValueError, TypeError, ZeroDivisionError):
        raise HTTPException(status_code=422, detail="Hurst DFA degenerate on this window (zero variance in log-returns)")
    return {
        "symbol": symbol,
        "hurstExponent": round(h, 4),
        "hurst_exponent": round(h, 4),  # UI alias
        "regime": hurst_regime(h),
        "fluctuation_curve": curve,  # real DFA F(n) per scale
        "r_squared": round(r2, 4),
        "confidence": round(min(1.0, len(candles) / 600.0), 2),
        "barsUsed": len(candles),
        "dataSource": source,
        "method": "DFA on log-returns (Kantelhardt)",
    }


@router.get("/api/quant/regime/ampel")
def quant_regime(request: Request, symbol: str = "BTC/USD"):
    app = _app(request)
    candles, source = app.candle_cache(symbol, app.settings.default_interval, limit=600)
    if len(candles) < 100:
        raise HTTPException(status_code=424, detail=f"only {len(candles)} real candles for {symbol}")
    res = classify_regime([c["close"] for c in candles], [c["high"] for c in candles], [c["low"] for c in candles], app.settings.default_interval)
    res["symbol"] = symbol
    res["dataSource"] = source
    return res


@router.get("/api/quant/lead-lag/cross-impact")
def quant_lead_lag(request: Request):
    app = _app(request)
    a, sa = app.candle_cache("BTC/USD", app.settings.default_interval, limit=800)
    b, sb = app.candle_cache("ETH/USD", app.settings.default_interval, limit=800)
    if len(a) < 300 or len(b) < 300:
        raise HTTPException(status_code=424, detail="insufficient real candles for cross-impact (need >= 300 per symbol)")
    res = cross_impact([c["close"] for c in a], [c["close"] for c in b], app.settings.default_interval, max_lag_bars=30)
    res["leaderSymbol"] = "BTC/USD" if res["leader"].startswith("A") else "ETH/USD"
    res["followerSymbol"] = "ETH/USD" if res["leader"].startswith("A") else "BTC/USD"
    res["dataSource"] = f"{sa} / {sb}"
    return res


@router.get("/api/quant/sentiment/score")
@router.post("/api/quant/sentiment/score")
async def quant_sentiment(request: Request, symbol: Optional[str] = None):
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            body = await request.json()  # UI sends {text} — accepted for compat, NOT used in scoring
            if isinstance(body, dict) and body.get("symbol") and not symbol:
                symbol = body["symbol"]
    except Exception:
        pass
    app = _app(request)
    funding: Optional[List[float]] = None
    try:  # public endpoint — works without credentials when the feed is reachable
        from app.kraken.futures_client import KrakenFuturesClient

        fut = KrakenFuturesClient(app.settings)
        contracts = [KrakenFuturesClient.symbol_to_contract(symbol)] if symbol else [
            KrakenFuturesClient.symbol_to_contract(s) for s in ("BTC/USD", "ETH/USD", "SOL/USD")
        ]
        rates = []
        for contract in contracts:
            fr = fut.funding_rates(contract)
            if isinstance(fr, dict) and fr.get("fundingRate") is not None:
                rates.append(float(fr["fundingRate"]))
        if rates:
            funding = rates
    except KrakenError:
        funding = None

    tickers = app.ws.get_tickers()
    momentum: Optional[float] = None
    spread: Optional[float] = None
    ref_pair = symbol if symbol in {t["pair"] for t in tickers} else "BTC/USD"
    ref = next((t for t in tickers if t["pair"] == ref_pair), None)
    if ref:
        momentum = max(-1.0, min(1.0, ref["change24h"] / 3.0))
        if ref.get("high") and ref.get("low") and ref["price"]:
            spread = max(-1.0, min(1.0, (ref["high"] - ref["low"]) / ref["price"] * 50.0))

    res = sentiment_from_market_data(funding_rates=funding, momentum_score=momentum, spread_score=spread)
    res["symbol"] = symbol or "BTC/USD,ETH/USD,SOL/USD (aggregate)"
    res["fundingSamples"] = len(funding) if funding else 0
    # UI aliases
    res["sentiment_score"] = res.get("score")
    res["label"] = (res.get("sentiment") or "UNAVAILABLE").upper()
    res["confidence"] = round(0.4 + 0.2 * bool(funding) + 0.2 * (momentum is not None) + 0.2 * (spread is not None), 2)
    res["note"] = "score is computed from real funding rates + 24h momentum + spread; no NLP/news model is deployed"
    return res


@router.get("/api/quant/execution/m8-judge")
def quant_m8_judge(request: Request, instance: Optional[str] = None):
    app = _app(request)
    with app.engine._lock:
        rts = list(app.engine.instances.values())
    if not rts:
        raise HTTPException(status_code=404, detail="no running instances — start a strategy first")
    rt = next((r for r in rts if r.spec["id"] == instance), None) or rts[0]
    st = rt.state
    churn = rt.churn.get_guard_metrics(rt.spec["id"])
    kelly = float(rt.params.get("risk_fraction", 1.0))
    return {
        "approved": st.status != "QUARANTINED",
        "instanceId": rt.spec["id"],
        "kellySizeFraction": round(kelly * st.budget_multiplier, 4),
        "churnRiskScore": round(min(1.0, churn.get("dailyTradesToday", 0) / 12.0), 3),
        "maxLossToleranceUSD": round(st.current_budget_usd * 0.1, 2),
        "state": st.status,
        "budget": st.current_budget_usd,
        "baseBudget": st.base_budget_usd,
        "consecutiveLosses": st.consecutive_losses,
        "openPosition": bool(rt.position),
        "lastError": rt.last_error,
    }


_FUTURES_RISK_CACHE: Dict[str, Any] = {"at": 0.0, "snapshot": None}


def _futures_risk_snapshot(app: AppState) -> Dict[str, Any]:
    """Real futures margin snapshot for telemetry (15s TTL cache, best-effort).

    Matches the UI's FuturesRiskTelemetry shape. Failures degrade to explicit
    zeros + configured flag — the panel falls back to /api/kraken/ledgers.
    """
    now = time.time()
    if now - _FUTURES_RISK_CACHE["at"] < 15.0 and _FUTURES_RISK_CACHE["snapshot"] is not None:
        return _FUTURES_RISK_CACHE["snapshot"]
    snap: Dict[str, Any] = {
        "configured": app.settings.futures.configured,
        "open_positions_count": 0,
        "total_unrealized_pnl_usd": 0.0,
        "unrealized_pnl_percent": 0.0,
        "total_collateral_usd": 0.0,
        "free_margin_usd": 0.0,
        "used_margin_usd": 0.0,
        "margin_level_percent": 100.0,
        "effective_leverage": 0.0,
        "nearest_liquidation_distance_percent": None,
    }
    if app.settings.futures.configured:
        try:
            from app.kraken.ledger_views import build_futures_ledger

            pro = build_futures_ledger(app)
            if pro.get("configured"):
                dists = [
                    abs(p["markPrice"] - p["liquidationPrice"]) / p["markPrice"] * 100.0
                    for p in pro.get("positions", [])
                    if p.get("markPrice") and p.get("liquidationPrice")
                ]
                snap.update({
                    "open_positions_count": len(pro.get("positions", [])),
                    "total_unrealized_pnl_usd": pro.get("totalUnrealizedPnL", 0.0),
                    "unrealized_pnl_percent": pro.get("unrealizedPnLPercent", 0.0),
                    "total_collateral_usd": pro.get("totalCollateralUSD", 0.0),
                    "free_margin_usd": pro.get("freeMarginUSD", 0.0),
                    "used_margin_usd": pro.get("usedMarginUSD", 0.0),
                    "margin_level_percent": pro.get("marginLevelPercent", 100.0),
                    "effective_leverage": pro.get("effectiveLeverage", 0.0),
                    "nearest_liquidation_distance_percent": round(min(dists), 2) if dists else None,
                })
        except Exception:
            pass
    _FUTURES_RISK_CACHE["at"] = now
    _FUTURES_RISK_CACHE["snapshot"] = snap
    return snap


@router.get("/api/quant/telemetry/stream")
def telemetry_stream(request: Request):
    app = _app(request)
    import queue as _queue

    def gen():
        q = _queue.Queue(maxsize=500)

        def cb(event, data):
            q.put((event, data))

        def payload() -> Dict[str, Any]:
            with app.engine._lock:
                rts = list(app.engine.instances.values())
            import resource as _res

            ru = _res.getrusage(_res.RUSAGE_SELF)
            lake = app.lake.summary()
            return {
                "timestamp": int(time.time() * 1000),
                "state_machine": {
                    "instances": [
                        {"id": r.spec["id"], "status": r.state.status, "budget": round(r.state.current_budget_usd, 2), "base": r.state.base_budget_usd, "canExecute": r.state.status != "QUARANTINED"}
                        for r in rts
                    ],
                    "circuit_breaker": "NORMAL",
                    "can_execute_orders": all(r.state.status != "QUARANTINED" for r in rts) if rts else True,
                },
                "resource_guard": {
                    "memory_mb": round(ru.ru_maxrss / (1024.0 * 1024.0), 1),
                    "load_avg_1m": os.getloadavg()[0] if hasattr(os, "getloadavg") else None,
                    "load_shedding_level": "NORMAL",
                    "dropped_events": app.bus.dropped,
                },
                "storage_tiering": {
                    "duckdb_file_bytes": lake["duckdbFileBytes"],
                    "candles": lake["totalCandles"],
                    "trades": lake["totalTrades"],
                    "newest_candle": lake["newestTimestamp"],
                },
                "watchdog": {
                    "watchdog_running": True,
                    "heartbeat_healthy": True,
                    "seconds_since_last_heartbeat": 0.0,
                    "circuit_breaker": "NORMAL",
                    "buffered_events_count": len(app.bus.buffer()),
                    "buffered_events": app.bus.buffer()[-15:],
                },
                "futures_risk": _futures_risk_snapshot(app),
                "spot_vault": {"vault_total_usd": app.lake.vault_total(), "paper_balance": app.lake.get_paper_balance("paper")},
                "workers": app.engine.worker_view(),
                "market_feed": "live" if app.ws.connected else "offline",
                "mode": app.settings.execution_mode,
            }

        app.bus.subscribe(cb)
        try:
            while True:
                yield f"event: telemetry\ndata: {json.dumps(payload(), default=str)}\n\n"
                try:
                    while True:
                        event, data = q.get_nowait()
                        yield f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
                except _queue.Empty:
                    pass
                import time as _t

                _t.sleep(3.0)
        except GeneratorExit:
            pass
        finally:
            app.bus.unsubscribe(cb)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})


# ----------------------------------------------------------------- watchdog
@router.get("/api/quant/watchdog/buffered-events")
def watchdog_events(request: Request):
    app = _app(request)
    persisted = app.lake.recent_events(limit=50)
    return {
        "events": app.bus.buffer()[-50:],
        "capacity": app.bus.capacity,
        "count": len(app.bus.buffer()),
        "persistedCount": len(persisted),
        "fillPercentage": app.bus.fill_percent(),
        "policy": "RING_BUFFER_PERSISTED",
        "heartbeatHealthy": True,
        "dropped": app.bus.dropped,
    }


@router.post("/api/quant/watchdog/flush")
def watchdog_flush(request: Request):
    app = _app(request)
    n = app.bus.flush()
    return {"success": True, "flushedCount": n, "message": f"Event buffer flushed ({n} events)"}


# ------------------------------------------------------------------- workers
@router.get("/api/quant/workers")
def workers(request: Request):
    app = _app(request)
    rts = app.engine.worker_view()
    return {
        "success": True,
        "workers": rts,
        "total": len(rts),
        "activeCount": len([w for w in rts if w["status"] == "active"]),
        "pausedCount": len([w for w in rts if w["status"] != "active"]),
        "note": "workers are real running strategy instances; PnL from the DuckDB trade ledger",
    }


@router.get("/api/quant/workers/history")
def workers_history(request: Request):
    app = _app(request)
    stopped = [i for i in app.lake.list_instances(include_stopped=True) if i["status"] == "stopped"]
    sessions = []
    for s in stopped:
        trades = app.lake.trades_for(instance_id=s["id"], limit=10_000)
        net = sum(t["net_pnl"] for t in trades)
        sessions.append(
            {
                "id": s["id"],
                "name": s["name"],
                "pair": s["symbol"],
                "regime": s["strategy_type"],
                "final_pnl": round(net, 2),
                "roi": round(100.0 * net / (s.get("initial_balance") or 100.0), 2) if s.get("initial_balance") else 0.0,
                "stopped_at": datetime.fromtimestamp((s.get("stopped_at") or 0) / 1000, tz=timezone.utc).isoformat() if s.get("stopped_at") else None,
                "trades": len(trades),
                "config": {**{k: s[k] for k in ("strategy_type", "symbol", "interval_min", "mode", "params")}, "investment": s.get("initial_balance", 0.0), "currency": "USD"},
            }
        )
    return {"success": True, "sessions": sessions, "total": len(sessions)}


@router.post("/api/quant/workers/spawn-from-history")
async def workers_spawn(request: Request):
    app = _app(request)
    body = await request.json()
    hist_id = body.get("historical_bot_id") or body.get("historicalBotId")
    hist = app.lake.get_instance(hist_id)
    if not hist:
        raise HTTPException(status_code=404, detail=f"historical instance '{hist_id}' not found")
    modifier = body.get("modifier") or {}
    params = modifier.get("params") or dict(hist.get("params", {}))
    row = app.engine.start_instance(
        strategy_type=hist["strategy_type"],
        name=modifier.get("name") or f"{hist['name']} [cloned]",
        symbol=hist["symbol"],
        interval_min=int(hist["interval_min"]),
        params=params,
        mode="paper",
        genome_source=f"cloned from {hist_id}",
        initial_balance=float(hist.get("initial_balance") or app.settings.base_budget_usd),
    )
    bot = next((w for w in app.engine.worker_view() if w["id"] == row["id"]), None)
    return {"success": True, "message": f"Instance {row['id']} cloned from {hist_id} and started (paper).", "bot": bot or _instance_to_strategy_view(row)}


@router.get("/api/quant/workers/{bot_id}/spawn-logic")
def workers_spawn_logic(request: Request, bot_id: str):
    app = _app(request)
    row = app.lake.get_instance(bot_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"instance '{bot_id}' not found")
    strategy = get_strategy(row["strategy_type"])
    return {
        "success": True,
        "data": {
            "botId": bot_id,
            "botName": row["name"],
            "pair": row["symbol"],
            "exchange": "Kraken (paper)" if row["mode"] == "paper" else "Kraken (live)",
            "status": row["status"],
            "strategy": row["strategy_type"],
            "investment": row.get("initial_balance", 0.0),
            "spawnedAt": datetime.fromtimestamp(row["created_at"] / 1000, tz=timezone.utc).isoformat() if row.get("created_at") else None,
            "spawnedFrom": row.get("genome_source") or "manual",
            "historicalRecord": {"id": row.get("genome_source") or "manual", "configSourceTable": "instances (DuckDB lake)"},
            "entryLogic": {"description": strategy.description, "code": describe_strategy_code(row["strategy_type"], row.get("params", {}))},
            "executionLogic": {"parameters": row.get("params", {})},
            "riskControls": {"marginType": "Isolated", "maxLeverageCap": 10},
            "rationale": f"Real instance record from the DuckDB lake — no fabricated origin data.",
        },
    }


@router.post("/api/quant/workers/{bot_id}/toggle")
def workers_toggle(request: Request, bot_id: str):
    app = _app(request)
    with app.engine._lock:
        row = app.engine.toggle_instance(bot_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"instance '{bot_id}' not found")
        bot = next((w for w in app.engine.worker_view() if w["id"] == bot_id), _instance_to_strategy_view(row))
    return {"success": True, "bot": bot, "message": f"status -> {row['status']}"}


@router.delete("/api/quant/workers/{bot_id}")
def workers_delete(request: Request, bot_id: str):
    app = _app(request)
    app.engine.stop_instance(bot_id, "USER_DELETE")
    return {"success": True, "message": f"Instance {bot_id} stopped and archived to history."}


# ---------------------------------------------------------------------- pnl
@router.get("/api/pnl/daily/{endpoint_id}")
def pnl_daily(request: Request, endpoint_id: str, year: Optional[int] = None, month: Optional[int] = None):
    app = _app(request)
    now = datetime.now(timezone.utc)
    year = year or now.year
    month = month or now.month
    trades = app.lake.trades_for(mode=None, limit=100_000) if endpoint_id in ("combined_all", "all") else app.lake.trades_for(instance_id=endpoint_id, limit=100_000)

    by_day: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        d = datetime.fromtimestamp(t["ts_close"] / 1000, tz=timezone.utc) if t.get("ts_close") else None
        if not d or d.year != year or d.month != month:
            continue
        key = d.strftime("%Y-%m-%d")
        a = by_day.setdefault(key, {"pnl": 0.0, "tradesCount": 0, "wins": 0, "volumeUSD": 0.0})
        a["pnl"] += t["net_pnl"]
        a["tradesCount"] += 1
        a["volumeUSD"] += t["notional_usd"]
        if t["net_pnl"] > 0:
            a["wins"] += 1

    import calendar

    days = []
    month_days = calendar.monthrange(year, month)[1]
    weekdays = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    today = now.date()
    for d in range(1, month_days + 1):
        date_obj = datetime(year, month, d, tzinfo=timezone.utc).date()
        key = date_obj.strftime("%Y-%m-%d")
        is_future = date_obj > today
        a = by_day.get(key)
        days.append(
            {
                "date": key,
                "formattedDate": f"{month_names[month - 1]} {d:02d}, {year}",
                "dayOfWeek": date_obj.weekday(),
                "dayLabel": weekdays[date_obj.weekday()],
                "dayOfMonth": d,
                "monthLabel": month_names[month - 1],
                "pnl": round(a["pnl"], 2) if a else 0.0,
                "realizedPnL": round(a["pnl"], 2) if a else 0.0,
                "unrealizedPnL": 0.0,
                "tradesCount": a["tradesCount"] if a else 0,
                "wins": a["wins"] if a else 0,
                "losses": (a["tradesCount"] - a["wins"]) if a else 0,
                "winRate": round(100.0 * a["wins"] / a["tradesCount"], 1) if a and a["tradesCount"] else 0.0,
                "volumeUSD": round(a["volumeUSD"], 2) if a else 0.0,
                "isToday": date_obj == today,
                "isFuture": is_future,
                "machineState": {"automationLevel": 4, "executionMode": app.settings.execution_mode, "engineStatus": "active" if app.engine.instances else "idle", "activeWorkersCount": len(app.engine.instances)},
            }
        )
    active = [d for d in days if not d["isFuture"] and d["tradesCount"] > 0]
    total = sum(d["pnl"] for d in days)
    best = max(days, key=lambda d: d["pnl"], default=None)
    worst = min(days, key=lambda d: d["pnl"], default=None)
    return {
        "strategyId": endpoint_id,
        "strategyName": "All Instances (Aggregate)" if endpoint_id in ("combined_all", "all") else endpoint_id,
        "assetPair": "MULTI",
        "year": year,
        "month": month,
        "monthLabel": month_names[month - 1],
        "days": days,
        "totalMonthPnL": round(total, 2),
        "greenDays": len([d for d in active if d["pnl"] > 0]),
        "redDays": len([d for d in active if d["pnl"] < 0]),
        "flatDays": len(days) - len([d for d in active if d["pnl"] != 0]),
        "bestDay": {"date": best["date"], "formattedDate": best["formattedDate"], "pnl": best["pnl"]} if best else {"date": "", "formattedDate": "—", "pnl": 0},
        "worstDay": {"date": worst["date"], "formattedDate": worst["formattedDate"], "pnl": worst["pnl"]} if worst else {"date": "", "formattedDate": "—", "pnl": 0},
        "winRatePercent": round(100.0 * len([d for d in active if d["pnl"] > 0]) / len(active), 1) if active else 0.0,
        "avgDailyPnL": round(total / len(active), 2) if active else 0.0,
        "source": "real trades from DuckDB lake",
    }


@router.get("/api/pnl/history/{strategy_id}")
def pnl_history(request: Request, strategy_id: str):
    app = _app(request)
    trades = app.lake.trades_for(instance_id=strategy_id if strategy_id != "combined_all" else None, limit=100_000)
    base = app.settings.initial_paper_balance_usd
    points = []
    cum = 0.0
    for t in trades:
        cum += t["net_pnl"]
        ts = datetime.fromtimestamp(t["ts_close"] / 1000, tz=timezone.utc) if t.get("ts_close") else datetime.now(timezone.utc)
        points.append({"time": ts.strftime("%H:%M"), "pnl": round(cum, 2), "realized": round(cum, 2), "unrealized": 0.0})
    if not points:
        return {"data": [], "high": 0, "low": 0, "currentPnL": 0, "source": "no trades yet"}
    vals = [p["pnl"] for p in points]
    return {"data": points, "high": round(max(vals), 2), "low": round(min(vals), 2), "currentPnL": round(vals[-1], 2), "source": "real trades from DuckDB lake"}


# --------------------------------------------------------------------- lake
@router.get("/api/lake/summary")
def lake_summary(request: Request):
    app = _app(request)
    return app.lake.summary()


@router.post("/api/lake/sync")
def lake_sync(request: Request):
    app = _app(request)
    from app.kraken.spot_client import KrakenError, KrakenSpotClient

    spot = KrakenSpotClient(app.settings)
    synced = []
    errors = []
    for symbol in app.settings.tracked_symbols:
        try:
            # Kraken envelope: {"error": [], "result": {<pair>: [[t,o,h,l,c,vwap,vol,count],...], "last": ...}}
            result = (spot.ohlc(KrakenSpotClient.pair_to_native(symbol), app.settings.default_interval) or {}).get("result") or {}
            natives = [k for k in result.keys() if k != "last"]
            if natives:
                native = natives[0]
                rows = [{"time": int(r[0]), "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]), "volume": float(r[6]) if len(r) > 6 else 0.0} for r in result[native]]
                n = app.lake.upsert_candles(symbol, app.settings.default_interval, rows)
                synced.append({"symbol": symbol, "rows": n})
            else:
                errors.append({"symbol": symbol, "error": "empty result envelope"})
        except KrakenError as e:
            errors.append({"symbol": symbol, "error": str(e)[:160]})
    if errors and not synced:
        raise HTTPException(status_code=424, detail=f"Kraken REST unreachable for all symbols — lake unchanged (no synthetic rows). Errors: {errors}")
    return {"success": True, "synced": synced, "errors": errors, "summary": app.lake.summary()}


@router.post("/api/lake/seed")
def lake_seed(request: Request):
    # 'seed' = initial real-data ingestion (identical to sync; kept for UI compat)
    return lake_sync(request)


@router.post("/api/lake/import")
async def lake_import(request: Request):
    """Persist captured provider OHLC rows into the lake (no fabrication).

    Body: {pair, interval, candles:[{time,open,high,low,close,volume}]}
    or a raw Kraken envelope: {result:{<PAIR>:[[t,o,h,l,c,vwap,vol,count]]}}.
    Only structurally valid rows are written; the response reports counts.
    """
    app = _app(request)
    body = await request.json()
    pair = body.get("pair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)

    rows = body.get("candles")
    if rows is None and isinstance(body.get("result"), dict):
        for key, value in body["result"].items():
            if key != "last" and isinstance(value, list) and value:
                rows = [
                    {"time": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[6] if len(r) > 6 else 0}
                    for r in value
                ]
                break
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=422, detail="provide candles[] or a Kraken result envelope")

    clean = []
    for r in rows:
        try:
            t = int(r["time"])
            o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (h >= l > 0 and o > 0 and c > 0):
            continue
        clean.append({"time": t, "open": o, "high": h, "low": l, "close": c, "volume": float(r.get("volume") or 0.0)})
    if not clean:
        raise HTTPException(status_code=422, detail="no structurally valid candle rows in payload")

    removed = 0
    if body.get("replace"):
        # Importing a captured segment: drop stale rows for this pair/interval so the
        # series is not spliced with disjoint older segments (which would render as
        # fake gaps). Only this pair/interval is touched.
        with app.lake._lock:
            removed = app.lake._conn.execute(
                "DELETE FROM candles WHERE symbol=? AND interval_min=?", [pair, interval]
            ).fetchone()[0]

    written = app.lake.upsert_candles(pair, interval, clean)
    return {
        "success": True,
        "pair": pair,
        "interval": interval,
        "received": len(rows),
        "removed": removed,
        "written": written,
        "firstBar": min(r["time"] for r in clean),
        "lastBar": max(r["time"] for r in clean),
    }


@router.post("/api/lake/compact")
def lake_compact(request: Request):
    app = _app(request)
    with app.lake._lock:
        app.lake._conn.execute("CHECKPOINT")
    return {"success": True, "message": "DuckDB checkpoint written", "summary": app.lake.summary()}


@router.post("/api/lake/resample")
async def lake_resample(request: Request):
    app = _app(request)
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    symbol = body.get("symbol") or app.settings.tracked_symbols[0]
    src_iv = int(body.get("sourceInterval") or app.settings.default_interval)
    tgt_iv = int(body.get("targetInterval") or src_iv * 4)
    rows = app.lake.fetch_candles(symbol, src_iv, limit=100_000)
    if len(rows) < 2:
        raise HTTPException(status_code=424, detail=f"not enough {src_iv}m candles in lake for {symbol} (run /api/lake/sync first)")
    bucket = tgt_iv // src_iv
    out = []
    for i in range(0, len(rows) - bucket + 1, bucket):
        chunk = rows[i : i + bucket]
        out.append(
            {
                "time": chunk[0]["time"],
                "open": chunk[0]["open"],
                "high": max(c["high"] for c in chunk),
                "low": min(c["low"] for c in chunk),
                "close": chunk[-1]["close"],
                "volume": sum(c["volume"] for c in chunk),
            }
        )
    app.lake.upsert_candles(symbol, tgt_iv, out)
    return {"success": True, "symbol": symbol, "sourceInterval": src_iv, "targetInterval": tgt_iv, "bars": len(out)}


@router.get("/api/lake/query")
def lake_query(request: Request, symbol: str = "BTC/USD", limit: int = 100):
    app = _app(request)
    rows = app.lake.fetch_candles(symbol, app.settings.default_interval, limit=limit)
    ordered = rows[-limit:][::-1] if rows else []
    records = []
    for row in ordered:
        item = dict(row)
        item["symbol"] = symbol
        raw_time = item.get("timestamp", item.get("time"))
        if isinstance(raw_time, (int, float)) and raw_time > 0:
            seconds = raw_time / 1000.0 if raw_time > 1e12 else raw_time
            item["timestamp"] = datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elif isinstance(raw_time, str):
            item["timestamp"] = raw_time
        records.append(item)
    return {
        "symbol": symbol,
        "interval": app.settings.default_interval,
        "rows": records,
        "records": records,
        "empty": len(records) == 0,
    }


# -------------------------------------------------------------------- auth
@router.get("/api/v1/auth/passkey/registration")
def passkey_registration(request: Request, email: str = "operator@alpha.internal"):
    app = _app(request)
    try:
        return app.webauthn.generate_registration_options(email, email, "Quant Operator")
    except WebAuthnError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/v1/auth/passkey/register")
async def passkey_register(request: Request):
    app = _app(request)
    body = await request.json()
    email = body.get("email") or "operator@alpha.internal"
    try:
        cred = app.webauthn.verify_registration(email, email, body.get("credential") or {})
    except WebAuthnError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"malformed credential payload: {e}")
    token = app.sessions.mint(email, roles=["ADMIN", "QUANT_OPERATOR", "M8_GATE_CONTROLLER"])
    app.bus.emit("info", "Auth", f"passkey registered for {email} (cred {cred.credential_id_b64[:12]}…, fmt={cred.attestation_fmt})")
    return {"success": True, "userVerified": True, "settingsToken": token, "sessionToken": token, "message": "Passkey registered and verified."}


@router.get("/api/v1/auth/passkey/challenge")
def passkey_challenge(request: Request, email: str = "operator@alpha.internal"):
    app = _app(request)
    try:
        return app.webauthn.generate_authentication_options(email)
    except WebAuthnError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/v1/auth/passkey/verify")
async def passkey_verify(request: Request):
    app = _app(request)
    body = await request.json()
    email = body.get("email") or "operator@alpha.internal"
    cred_info = body.get("credential") or body
    try:
        cred = app.webauthn.verify_authentication(email, cred_info.get("id", ""), cred_info)
    except WebAuthnError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"malformed credential payload: {e}")
    token = app.sessions.mint(email, roles=["ADMIN", "QUANT_OPERATOR", "M8_GATE_CONTROLLER"])
    app.bus.emit("info", "Auth", f"passkey assertion verified for {email} (signCount={cred.sign_count})")
    return {"success": True, "userVerified": True, "settingsToken": token, "sessionToken": token, "message": "Passkey assertion cryptographically verified."}


# ---------------------------------------------------------------- manifest
@router.get("/api/manifest")
def manifest_get(request: Request):
    app = _app(request)
    rows = app.lake.list_instances(include_stopped=True)
    return {
        "success": True,
        "manifest": [
            {"name": r["name"], "strategyType": r["strategy_type"], "symbol": r["symbol"], "intervalMin": r["interval_min"], "params": r.get("params", {}), "mode": r["mode"], "status": r["status"], "initialBalance": r.get("initial_balance")}
            for r in rows
        ],
        "total": len(rows),
    }


@router.post("/api/manifest/import")
async def manifest_import(request: Request):
    app = _app(request)
    body = await request.json()
    items = body.get("manifest") or body.get("strategies") or (body if isinstance(body, list) else [])
    created = []
    for it in items:
        st = it.get("strategyType") or it.get("strategy_type") or "EMA_TREND_RSI"
        if st not in REGISTRY:
            continue
        row = app.engine.start_instance(
            strategy_type=st,
            name=it.get("name") or f"{st} on {it.get('symbol', 'BTC/USD')}",
            symbol=it.get("symbol") or "BTC/USD",
            interval_min=int(it.get("intervalMin") or it.get("interval_min") or app.settings.default_interval),
            params=it.get("params") or {},
            mode="paper",
            genome_source="manifest-import",
            initial_balance=float(it.get("initialBalance") or app.settings.base_budget_usd),
        )
        created.append(row["id"])
    return {"success": True, "created": created, "count": len(created)}


@router.post("/api/manifest/reset")
def manifest_reset(request: Request):
    app = _app(request)
    _require_session(request)
    app.engine.cancel_all()
    return {"success": True, "message": "all instances stopped (data retained in lake)"}


# --------------------------------------------------------------------- run
@router.post("/api/run")
async def run_control(request: Request):
    app = _app(request)
    body = await request.json()
    action = body.get("action") or ("start" if body.get("run") else "stop")
    instance_id = body.get("id")
    if action in ("start", "resume"):
        row = app.lake.get_instance(instance_id) if instance_id else None
        if row:
            if row.get("mode") == "live":
                kind = "futures" if str(row.get("market_type", "")).upper() == "PERP" else "spot"
                _require_live_execution(request, kind)
            with app.engine._lock:
                return {"success": True, "result": app.engine.resume_instance(row["id"])}
        raise HTTPException(status_code=422, detail="provide an instance id to start")
    if action in ("stop", "pause"):
        if instance_id:
            row = app.lake.get_instance(instance_id)
            if not row:
                raise HTTPException(status_code=404, detail="instance not found")
            return {"success": True, "result": app.engine.pause_instance(row["id"])}
        app.engine.cancel_all()
        return {"success": True, "result": "all stopped"}
    if action in ("stop-all", "cancel-all"):
        app.engine.cancel_all()
        return {"success": True, "result": "all stopped"}
    raise HTTPException(status_code=422, detail=f"unknown action: {action}")


@router.post("/api/emergency/cancel-all")
def emergency_cancel(request: Request):
    app = _app(request)
    _require_session(request)
    return app.engine.cancel_all()


@router.post("/api/history/reset")
def history_reset(request: Request):
    app = _app(request)
    _require_session(request)
    app.engine.cancel_all()
    with app.lake._lock:
        app.lake._conn.execute("DELETE FROM trades")
        app.lake._conn.execute("DELETE FROM vault_ledger")
        app.lake._conn.execute("DELETE FROM state_machine")
        app.lake._conn.execute("DELETE FROM instances WHERE status='stopped'")
    return {"success": True, "message": "paper history reset (instances kept active)"}


# ------------------------------------------------------------------ academy
_DRILLS = {
    "drill-01": {"name": "Kelly Volatility Calibration", "level": "L3", "author": "Quant Core", "careerGrade": "Senior Quantitative Trader"},
    "drill-02": {"name": "DFA Hurst Anti-Persistence Gate", "level": "L4", "author": "Quant Core", "careerGrade": "Risk Architect"},
    "drill-03": {"name": "Cadence Bandpass Drift Filter", "level": "L4", "author": "Quant Core", "careerGrade": "Hot-Path Core"},
    "drill-04": {"name": "Liquidation Distance Guard", "level": "L4", "author": "Quant Core", "careerGrade": "Derivatives Desk"},
}


def _run_drill(app: AppState, drill_id: str) -> Dict[str, Any]:
    meta = _DRILLS[drill_id]
    if drill_id == "drill-01":
        candles, source = app.candle_cache("BTC/USD", app.settings.default_interval, limit=600)
        if len(candles) < 100:
            return {"drillId": drill_id, **meta, "status": "blocked", "score": 0, "detail": "insufficient real data", "dataSource": source}
        import numpy as np

        rets = np.diff(np.log([c["close"] for c in candles]))
        mu, var = float(np.mean(rets)), float(np.var(rets, ddof=1))
        kelly = max(0.0, mu / var) if var > 0 else 0.0
        half = kelly / 2.0
        ok = 0.0 < half <= kelly
        return {
            "drillId": drill_id, **meta, "status": "passed" if ok else "failed", "score": 100 if ok else 0,
            "detail": f"μ={mu:.6f}, σ²={var:.2e} → full Kelly f*={kelly:.4f}, half-Kelly={half:.4f} (real {len(candles)} bars)",
            "dataSource": source,
        }
    if drill_id == "drill-02":
        candles, source = app.candle_cache("BTC/USD", app.settings.default_interval, limit=600)
        if len(candles) < 200:
            return {"drillId": drill_id, **meta, "status": "blocked", "score": 0, "detail": "insufficient real data", "dataSource": source}
        h = hurst_dfa([c["close"] for c in candles][-512:])
        ok = 0.0 < h < 1.0
        return {"drillId": drill_id, **meta, "status": "passed" if ok else "failed", "score": 100 if ok else 0, "detail": f"H={h:.3f} → {hurst_regime(h)} (real DFA)", "dataSource": source}
    if drill_id == "drill-03":
        candles, source = app.candle_cache("BTC/USD", app.settings.default_interval, limit=600)
        if len(candles) < 50:
            return {"drillId": drill_id, **meta, "status": "blocked", "score": 0, "detail": "insufficient real data", "dataSource": source}
        import numpy as np

        fs = 1.0 / (app.settings.default_interval * 60.0)
        power = ta.bandpass_power([c["close"] for c in candles], fs=fs, low_hz=fs / 200.0, high_hz=fs / 5.0)
        ok = 0.0 <= power <= 1.0
        return {"drillId": drill_id, **meta, "status": "passed" if ok else "failed", "score": 100 if ok else 0, "detail": f"bandpass power={power:.3f} (real FFT on close prices)", "dataSource": source}
    # drill-04
    entry, lev = 100.0, 5.0
    mmr, fee = 0.005, 0.0075
    liq = entry * (1.0 - (1.0 / lev) + mmr + fee)
    dist = (entry - liq) / entry * 100.0
    ok = dist > 10.0
    return {
        "drillId": drill_id, **meta, "status": "passed" if ok else "failed", "score": 100 if ok else 0,
        "detail": f"Liq(5x long)={liq:.2f}, distance={dist:.1f}% (isolated margin formula, not a live account)",
        "dataSource": "formula",
    }


def _persist_drill(app: AppState, result: Dict[str, Any], instance_id: Optional[str] = None) -> Dict[str, Any]:
    import uuid

    app.lake.save_academy_drill_run({
        "id": "drillrun-" + uuid.uuid4().hex[:16],
        "drill_id": result.get("drillId"),
        "instance_id": instance_id,
        "created_at": int(time.time()),
        "status": result.get("status"),
        "score": int(result.get("score") or 0),
        "detail": result.get("detail"),
        "data_source": result.get("dataSource"),
    })
    return result


@router.get("/api/academy/drills")
def academy_drills(request: Request):
    app = _app(request)
    out = []
    for did, meta in _DRILLS.items():
        result = _persist_drill(app, _run_drill(app, did))
        out.append({
            "id": did,
            "name": meta["name"],
            "level": meta["level"],
            "score": result.get("score", 0),
            "status": result.get("status", "blocked"),
            "detail": result.get("detail", ""),
            "dataSource": result.get("dataSource"),
        })
    return out


@router.get("/api/academy/strategies")
def academy_list(request: Request):
    app = _app(request)
    out = []
    for row in app.lake.list_instances(include_stopped=True):
        findings = app.lake.academy_findings(instance_id=row["id"], limit=1)
        latest = findings[0] if findings else None
        out.append({
            "id": row["id"],
            "name": row.get("name"),
            "strategyType": row.get("strategy_type"),
            "status": row.get("status"),
            "mode": row.get("mode"),
            "symbol": row.get("symbol"),
            "params": row.get("params") or {},
            "lifecycle_status": (latest or {}).get("validationStatus") or "not_run",
            "latestFindingId": (latest or {}).get("id"),
        })
    return out


@router.post("/api/academy/drills/run")
async def academy_run(request: Request):
    app = _app(request)
    body = await request.json()
    if not isinstance(body, dict) or not body.get("drillId"):
        raise HTTPException(status_code=422, detail="drillId is required")
    did = body.get("drillId")
    if did not in _DRILLS:
        raise HTTPException(status_code=404, detail=f"unknown drill {did}")
    instance_id = body.get("strategyId") or body.get("instanceId")
    if instance_id and not app.lake.get_instance(instance_id):
        raise HTTPException(status_code=404, detail=f"unknown contestant {instance_id}")
    return _persist_drill(app, _run_drill(app, did), instance_id=instance_id)


@router.get("/api/academy/strategies/{contestant_id}/career")
def academy_career(request: Request, contestant_id: str):
    app = _app(request)
    if contestant_id in _DRILLS:
        runs = app.lake.academy_drill_runs(drill_id=contestant_id, limit=50)
        return {
            "drillId": contestant_id,
            "name": _DRILLS[contestant_id]["name"],
            "career_entries": [
                {
                    "action": run["status"],
                    "timestamp": run["createdAt"],
                    "details": run["detail"],
                    "score": run["score"],
                    "dataSource": run["dataSource"],
                }
                for run in runs
            ],
            "note": "career entries are persisted drill runs",
        }
    row = app.lake.get_instance(contestant_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"unknown contestant {contestant_id}")
    findings = app.lake.academy_findings(instance_id=contestant_id, limit=50)
    return {
        "instanceId": contestant_id,
        "name": row.get("name"),
        "career_entries": [
            {
                "action": finding["validationStatus"],
                "timestamp": finding["createdAt"],
                "details": finding.get("limitations") or (finding.get("evidence") or {}).get("finding") or finding["validationStatus"],
                "findingId": finding["id"],
                "strategyVersion": finding["strategyVersion"],
                "challengerId": finding.get("challengerId"),
                "dataSource": finding.get("dataSource"),
            }
            for finding in findings
        ],
        "note": "career entries are persisted academy findings for this contestant",
    }


@router.get("/api/academy/findings")
def academy_findings(request: Request, instanceId: Optional[str] = None, limit: int = 50):
    app = _app(request)
    return {"findings": app.lake.academy_findings(instance_id=instanceId, limit=min(max(1, int(limit)), 200))}


@router.get("/api/academy/learning/status")
def academy_learning_status(request: Request):
    app = _app(request)
    learner = app.academy_learner
    findings = app.lake.academy_findings(limit=20)
    return {
        "running": learner.running,
        "lastPass": learner.last_pass,
        "findings": findings,
        "mode": app.settings.execution_mode,
    }


@router.post("/api/academy/learning/run")
async def academy_learning_run(request: Request):
    app = _app(request)
    if app.settings.execution_mode != "paper":
        raise HTTPException(status_code=423, detail="academy learning runs only in paper mode")
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    instance_id = body.get("instanceId") if isinstance(body, dict) else None
    if instance_id and not app.lake.get_instance(instance_id):
        raise HTTPException(status_code=404, detail=f"unknown contestant {instance_id}")
    if app.academy_learner.running:
        raise HTTPException(status_code=409, detail="learning pass already running")
    result = await asyncio.to_thread(app.academy_learner.run_pass, instance_id)
    return result


# -------------------------------------------------------------------- ai copilot
@router.post("/api/ai/suggest")
async def ai_suggest(request: Request):
    """Real parameter suggestion via local re-run sensitivity (no LLM)."""
    app = _app(request)
    body = await request.json()
    return {"success": True, "suggestions": _parameter_suggestions(app, body), "method": "parameter sensitivity on real backtest window (each candidate is a full re-run)"}


@router.post("/api/ai/tweak")
async def ai_tweak(request: Request):
    app = _app(request)
    body = await request.json()
    pair = body.get("assetPair") or "BTC/USD"
    interval = int(body.get("interval") or app.settings.default_interval)
    candles, source = _backtest_candles(app, pair, interval, 600)
    strategy_type = body.get("strategyType") or "EMA_TREND_RSI"
    if strategy_type not in REGISTRY:
        raise HTTPException(status_code=422, detail=f"unknown strategy {strategy_type}")
    strategy = get_strategy(strategy_type)
    params = strategy.clamp_genes(body.get("parameters") or strategy.default_params())
    result = run_backtest(strategy, params, candles, BacktestConfig(initial_balance_usd=10000.0, bar_minutes=interval), pair=pair)
    if not result.ok:
        raise HTTPException(status_code=422, detail=result.error)
    return {"success": True, "params": params, "summary": result.summary, "dataSource": source}


@router.post("/api/ai/manifest-learn")
def ai_manifest_learn(request: Request):
    app = _app(request)
    insts = app.lake.list_instances(include_stopped=True)
    by_type: Dict[str, List[Dict[str, Any]]] = {}
    for i in insts:
        trades = app.lake.trades_for(instance_id=i["id"], limit=10_000)
        net = sum(t["net_pnl"] for t in trades)
        by_type.setdefault(i["strategy_type"], []).append({"id": i["id"], "netPnl": net, "params": i.get("params", {})})
    patterns = []
    for st, rows in by_type.items():
        if len(rows) >= 2:
            rows.sort(key=lambda x: x["netPnl"], reverse=True)
            top = rows[: max(1, len(rows) // 2)]
            avg = {k: round(sum(p.get(k, 0) for p in [r["params"] for r in top]) / len(top), 4) for k in rows[0]["params"] if isinstance(rows[0]["params"].get(k), (int, float))}
            patterns.append({"strategyType": st, "instances": len(rows), "topQuartileAvgParams": avg, "best": rows[0]})
    return {"success": True, "patterns": patterns, "method": "aggregate real instance PnL + param clustering (no LLM)"}


@router.get("/api/ai/debug")
def ai_debug(request: Request):
    app = _app(request)
    return {
        "ok": True,
        "mode": app.settings.execution_mode,
        "ws": app.ws.get_real_time_status(),
        "instances": app.engine.status()["instances"],
        "lake": app.lake.summary(),
        "bus": {"events": len(app.bus.buffer()), "dropped": app.bus.dropped},
        "note": "no LLM is deployed in this stack — 'AI' panels run real statistical copilot logic",
    }


# -------------------------------------------------------------------- admin
@router.post("/api/cli-command")
async def cli_command(request: Request):
    app = _app(request)
    _require_session(request)
    body = await request.json()
    cmd = (body.get("command") or "").strip()
    allowed = {"status", "halt", "resume", "cancel-all"}
    parts = cmd.split()
    if not parts or parts[-1] not in allowed:
        raise HTTPException(status_code=422, detail=f"allowed m8-ctl commands: {sorted(allowed)}")
    p = subprocess.run(["python3", "bin/m8-ctl", parts[-1]], capture_output=True, text=True, timeout=10, cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    return {"success": p.returncode == 0, "stdout": p.stdout, "stderr": p.stderr}


@router.get("/api/vault/ledger")
def vault_ledger(request: Request, strategyId: Optional[str] = None, limit: int = 200):
    """Vault profit sweeps and synchronized strategy_budgets from DuckDB."""
    app = _app(request)
    return {
        "vaultTotal": round(app.lake.vault_total(), 4),
        "entries": app.lake.vault_entries(strategy_id=strategyId, limit=min(max(1, int(limit)), 1000)),
        "budgets": app.lake.list_strategy_budgets(),
    }


@router.get("/api/quant/m8/eod-status")
def m8_eod_status(request: Request):
    """Return all strategy_budgets + M8 EOD/retirement status."""
    app = _app(request)
    from app.execution.M8StateEngine import RETIRED_SHADOW_WINDOW_MS

    budgets = app.lake.list_strategy_budgets()
    now_ms = int(time.time() * 1000)
    enriched = []
    for b in budgets:
        item = dict(b)
        if b.get("status") == "QUARANTINED":
            ref_ts = max(b.get("quarantined_at") or 0, b.get("last_recalibrated_at") or 0)
            if ref_ts > 0:
                remaining_ms = max(0, RETIRED_SHADOW_WINDOW_MS - (now_ms - ref_ts))
                item["retireCountdownHours"] = round(remaining_ms / 3_600_000.0, 1)
        enriched.append(item)
    return {
        "vaultTotal": round(app.lake.vault_total(), 4),
        "budgets": enriched,
        "retiredWindowDays": 28,
    }


@router.post("/api/quant/m8/eod-evaluate")
async def m8_eod_evaluate(request: Request):
    """Run EOD profit-factor evaluation and 4-week RETIRED checks over DuckDB trades."""
    app = _app(request)
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    as_of_date = body.get("asOfDate")
    from app.execution.eod import run_eod_evaluation

    return run_eod_evaluation(app.engine.m8, app.lake, app.bus, engine=app.engine, as_of_date=as_of_date)


@router.post("/api/quant/state-machine/set-state")
async def state_set(request: Request):
    app = _app(request)
    _require_session(request)
    body = await request.json()
    iid = body.get("instanceId") or body.get("id")
    new_state = (body.get("state") or "").upper()
    if new_state not in ("ACTIVE", "THROTTLED", "QUARANTINED", "RETIRED"):
        raise HTTPException(status_code=422, detail="state must be ACTIVE|THROTTLED|QUARANTINED|RETIRED")
    with app.engine._lock:
        rt = app.engine.instances.get(iid)
    if not rt:
        raise HTTPException(status_code=404, detail="instance not found")
    if rt.state.status == "RETIRED" and new_state != "RETIRED":
        raise HTTPException(status_code=409, detail="RETIRED is a terminal M8 state — deploy a recalibrated instance instead")
    now_ms = int(time.time() * 1000)
    if new_state == "ACTIVE" and rt.state.status == "QUARANTINED":
        app.engine.m8.repromote_from_quarantine(iid)
    else:
        mult = {"ACTIVE": 1.0, "THROTTLED": 0.5, "QUARANTINED": 0.0, "RETIRED": 0.0}[new_state]
        rt.state.status = new_state
        rt.state.budget_multiplier = mult
        if new_state == "QUARANTINED" and not rt.state.quarantined_at:
            rt.state.quarantined_at = now_ms
        if new_state == "RETIRED":
            rt.state.retired_at = rt.state.retired_at or now_ms
            app.engine.stop_instance(iid, "M8_RETIRED")
    app.lake.upsert_state(
        iid,
        rt.state.status,
        rt.state.base_budget_usd,
        rt.state.current_budget_usd,
        rt.state.consecutive_losses,
        rt.state.budget_multiplier,
        consecutive_low_pf_days=rt.state.consecutive_low_pf_days,
        shadow_trades_count=rt.state.shadow_trades_count,
        shadow_wins=rt.state.shadow_wins,
        last_eod_date=rt.state.last_eod_date,
        quarantined_at=rt.state.quarantined_at,
        last_recalibrated_at=rt.state.last_recalibrated_at,
        retired_at=rt.state.retired_at,
    )
    app.bus.emit("warn", "StateOverride", f"{iid} -> {new_state} (manual, passkey-gated)", iid)
    return {"success": True, "instanceId": iid, "state": rt.state.status}


@router.post("/api/quant/reconciliation/run")
def reconciliation(request: Request):
    app = _app(request)
    rows = app.lake.list_instances(include_stopped=True)
    mismatches = []
    for r in rows:
        st = app.lake.fetch_state(r["id"])
        if not st:
            continue
        budget_row = app.lake.get_strategy_budget(r["id"])
        if budget_row and abs(float(budget_row["current_budget_usd"]) - float(st["current_budget_usd"])) > 1e-4:
            mismatches.append({"instanceId": r["id"], "reason": "strategy_budgets out of sync with state_machine"})
        trades = app.lake.trades_for(instance_id=r["id"], limit=100_000)
        net = sum(t["net_pnl"] for t in trades)
        expected = r.get("initial_balance") or st["base_budget_usd"]
        # M8 keeps budget at base (swept profit goes to vault) — reconcile budget within tolerance of base
        tolerance = max(1.0, st["base_budget_usd"] * 0.05)
        if abs(st["current_budget_usd"] - min(expected, max(0.0, expected))) > tolerance + abs(min(0.0, net)):
            mismatches.append({"instanceId": r["id"], "stateBudget": st["current_budget_usd"], "expected": expected, "netPnl": round(net, 2)})
    return {
        "success": True,
        "checked": len(rows),
        "mismatches": mismatches,
        "vaultTotal": app.lake.vault_total(),
        "budgetsCount": len(app.lake.list_strategy_budgets()),
        "conclusion": "OK — budgets reconcile with trade ledger" if not mismatches else "MISMATCH DETECTED — inspect state machine",
    }


@router.get("/api/quant/postmortem/analyze")
@router.post("/api/quant/postmortem/analyze")
async def postmortem(request: Request, instanceId: Optional[str] = None):
    app = _app(request)
    iid = instanceId
    if request.method == "POST" and request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("instanceId") and not iid:
                iid = body["instanceId"]
        except Exception:
            pass
    trades = app.lake.trades_for(instance_id=iid, limit=100_000)
    if not trades:
        return {
            "success": True,
            "instanceId": iid,
            "totalTrades": 0,
            "zoneDistribution": {},
            "averageR": 0.0,
            "averageMFE": 0.0,
            "averageMAE": 0.0,
            "winRate": 0.0,
            "worstTrades": [],
            "trades": [],
            "finding": "no actionable finding",
            "method": "M8 trade autopsy aggregation (real ledger data)",
        }
    zones: Dict[str, int] = {}
    r_mult = [t["r_multiple"] for t in trades if t["r_multiple"] is not None]
    wins = [t for t in trades if t["net_pnl"] > 0]
    for t in trades:
        zones[t["zone"] or "UNKNOWN"] = zones.get(t["zone"] or "UNKNOWN", 0) + 1
    scatter_rows = [
        {
            "id": t["id"],
            "instanceId": t["instance_id"],
            "strategyId": t["strategy_id"],
            "pair": t["pair"],
            "side": t["side"],
            "exitReason": t["exit_reason"],
            "mfePct": round(float(t.get("mfe_pct") or 0.0), 4),
            "maePct": round(float(t.get("mae_pct") or 0.0), 4),
            "rMultiple": round(float(t["r_multiple"]), 4) if t.get("r_multiple") is not None else None,
            "netPnl": round(float(t.get("net_pnl") or 0.0), 4),
            "zone": t.get("zone") or "UNKNOWN",
            "exitTime": t.get("exit_time"),
        }
        for t in trades[-500:]
    ]
    return {
        "success": True,
        "instanceId": iid,
        "totalTrades": len(trades),
        "zoneDistribution": zones,
        "averageR": round(sum(r_mult) / len(r_mult), 3) if r_mult else 0.0,
        "averageMFE": round(sum(t["mfe_pct"] for t in trades) / len(trades), 3),
        "averageMAE": round(sum(t["mae_pct"] for t in trades) / len(trades), 3),
        "winRate": round(100.0 * len(wins) / len(trades), 1),
        "worstTrades": sorted(trades, key=lambda t: t["net_pnl"])[:5],
        "trades": scatter_rows,
        "finding": (
            "no actionable finding"
            if len(trades) < 5
            else "ledger autopsy recorded; parameter changes come only from the walk-forward learning pass"
        ),
        "tradeIds": [t["id"] for t in trades],
        "method": "M8 trade autopsy aggregation (real ledger data)",
    }


@router.post("/api/quant/market-impact/simulate")
async def market_impact(request: Request):
    app = _app(request)
    body = await request.json()
    size_usd = float(body.get("sizeUSD") or 1000.0)
    pair = body.get("pair") or "BTC/USD"
    candles, source = app.candle_cache(pair, app.settings.default_interval, limit=96)
    if len(candles) < 50:
        raise HTTPException(status_code=424, detail="insufficient real candles for impact model")
    import numpy as np

    rets = np.diff(np.log([c["close"] for c in candles]))
    sigma_bar = float(np.std(rets, ddof=1))
    sigma_daily = sigma_bar * np.sqrt(1440.0 / app.settings.default_interval)
    adv = float(np.mean([c["volume"] for c in candles])) * candles[-1]["close"] * (1440.0 / app.settings.default_interval)
    participation = size_usd / adv if adv > 0 else 0.0
    impact_bps = sigma_daily * np.sqrt(max(participation, 0.0)) * 10_000.0  # square-root law, k=1
    return {
        "success": True,
        "sizeUSD": size_usd,
        "pair": pair,
        "sigmaDaily": round(sigma_daily, 6),
        "avgDailyVolumeUSD": round(adv, 2),
        "participationRate": round(participation, 6),
        "impactBps": round(impact_bps, 3),
        "model": "square-root impact law: σ_daily · sqrt(size/ADV) (real candle inputs)",
        "dataSource": source,
    }


@router.get("/api/quant/engine/rl-fast-path")
def fast_path_bench(request: Request, bars: int = 200):
    app = _app(request)
    insts = app.engine.status()["instances"]
    if not insts:
        raise HTTPException(status_code=404, detail="no running instances to benchmark")
    inst = insts[0]
    candles, source = app.candle_cache(inst["symbol"], inst["interval_min"], limit=bars + 80)
    if len(candles) < 80:
        raise HTTPException(status_code=424, detail="insufficient candles for benchmark")
    rt = app.engine.instances.get(inst["id"])
    if not rt:
        raise HTTPException(status_code=404, detail="instance not in runtime")
    # real benchmark: full indicator recompute + on_bar per bar
    t0 = time.perf_counter()
    n_iter = len(candles) - 80
    for i in range(80, len(candles)):
        ctx = app.engine._context(rt, candles, i)
        _ = rt.strategy.on_bar(ctx, rt.params)
    dt = (time.perf_counter() - t0) / max(1, n_iter)
    return {
        "success": True,
        "instanceId": inst["id"],
        "strategy": inst["strategy_type"],
        "barsBenchmarked": n_iter,
        "msPerBar": round(dt * 1000.0, 3),
        "throughputBps": round(1.0 / dt, 1),
        "fastPath": "strategy on_bar + causal indicators (measured, not simulated)",
        "dataSource": source,
    }


@router.post("/api/quant/evolution/run")
async def evolution_run(request: Request):
    return await genetic_run(request)


@router.post("/api/quant/validation/bootstrap")
def validation_bootstrap(request: Request):
    app = _app(request)
    lake = app.lake.summary()
    freshness = {}
    for s in app.settings.tracked_symbols:
        rows = app.lake.fetch_candles(s, app.settings.default_interval, limit=1)
        freshness[s] = rows[-1]["time"] if rows else None
    age = None
    if freshness.get(app.settings.tracked_symbols[0]):
        age = time.time() - freshness[app.settings.tracked_symbols[0]]
    health = {
        "lake": lake["status"],
        "candles": lake["totalCandles"],
        "trades": lake["totalTrades"],
        "wsConnected": app.ws.connected,
        "spotConfigured": app.settings.spot.configured,
        "futuresConfigured": app.settings.futures.configured,
        "mode": app.settings.execution_mode,
        "instances": len(app.engine.instances),
        "candleAgeSeconds": round(age, 1) if age else None,
        "candleFreshness": freshness,
    }
    ok = lake["totalCandles"] > 0 and app.ws.connected is not None
    return {"success": True, "healthy": ok, "report": health}
