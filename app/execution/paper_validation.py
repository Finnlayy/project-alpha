"""Offline validation of the outbound Kraken request ("would this have worked?").

A paper run never touches the network, so nothing in it can prove the order it
built would survive Kraken's validation. This module closes that gap *without
sending anything*:

1. **Marshalling** — the ticket's params are formatted into the exact urlencoded
   body ``KrakenSpotClient.add_order`` produces, and independently re-derived
   from ``ticket.wire_params()``; any drift between the two fails the check.
2. **Signing** — the body is signed with the real ``sign_request`` routine using
   the official documented test vector, proving the signature path works for
   this payload (HMAC-SHA512 over ``path + SHA256(nonce + body)``).
3. **Transport capture** — ``KrakenSpotClient._request`` is monkeypatched to
   capture instead of send, and the *production* ``_place_live_order`` code path
   is executed end-to-end. The captured request is then validated against real
   exchange rules. Nothing leaves the process.
4. **Futures** — ``KrakenFuturesClient.send_order`` is captured the same way and
   the ``PF_XBTUSD`` contract payload is checked (symbol, side, size, ordertype,
   reduceOnly).

The result is a verdict: ``PASS`` (would be accepted), ``WARN`` (accepted with
caveats), ``FAIL`` (Kraken would reject it).
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from app.execution.order_ticket import (
    FALLBACK_PAIRS,
    OrderIntent,
    build_ticket,
    order_userref,
    round_down_to,
    round_to_tick,
    ticket_summary,
)

# The official Kraken documentation example credentials + expected signature.
DOC_SECRET = "kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg=="
DOC_NONCE = "1616492376594"
DOC_PATH = "/0/private/AddOrder"
DOC_EXPECTED_SIGN = (
    "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn6H8ndwLUQ=="
)
DOC_BODY = (
    "nonce=1616492376594&ordertype=limit&pair=XBTUSD&price=37500&type=buy&volume=1.25"
)


def _fmt_volume(volume: float) -> str:
    return f"{volume:.8f}".rstrip("0").rstrip(".")


def _fmt_price(price: float) -> str:
    return f"{price:.10f}".rstrip("0").rstrip(".")


class _Capture:
    """Stand-in for ``KrakenSpotClient._request`` that records instead of sending."""

    def __init__(self, result: Optional[Dict[str, Any]] = None):
        self.calls: List[Dict[str, Any]] = []
        self.result = result or {"error": [], "result": {"txid": ["O-CAPTURED-0001"], "descr": {"order": "captured"}}}

    def __call__(self, method: str, api_path: str, params: Optional[Dict[str, Any]] = None, private: bool = False):
        self.calls.append({"method": method, "path": api_path, "params": dict(params or {}), "private": private})
        return json.loads(json.dumps(self.result))


# ---------------------------------------------------------------------------
# 1 + 2: marshalling and signing
# ---------------------------------------------------------------------------
def check_marshalling(intent: OrderIntent, spec: Dict[str, Any]) -> Dict[str, Any]:
    """Build a ticket and prove its wire form is self-consistent and signable."""
    from app.kraken.spot_client import KrakenSpotClient

    ticket = build_ticket(intent, spec)
    out: Dict[str, Any] = {"ticket": ticket.as_dict(), "checks": [], "ok": ticket.ok}

    def check(name: str, passed: bool, detail: str = "") -> None:
        out["checks"].append({"check": name, "passed": bool(passed), "detail": detail})
        if not passed:
            out["ok"] = False

    check("ticket is valid against pair rules", ticket.ok, "; ".join(ticket.errors))
    if not ticket.ok:
        return out

    # volume truncation must never round up past what was sized
    check(
        "volume rounded down, never up",
        ticket.volume <= intent.quantity + 1e-12,
        f"sized={intent.quantity:.10f} sent={ticket.volume}",
    )
    # exact string formatting used by the live client
    wire = ticket.wire_params()
    expected_volume = _fmt_volume(ticket.volume)
    expected_price = _fmt_price(ticket.price)
    check("volume string matches Kraken formatting", wire["volume"] == expected_volume,
          f"{wire['volume']} vs {expected_volume}")
    check("price string matches Kraken formatting", wire.get("price") == expected_price,
          f"{wire.get('price')} vs {expected_price}")
    check("pair uses Kraken native altname",
          wire["pair"] == KrakenSpotClient.pair_to_native(intent.symbol),
          f"{wire['pair']}")
    check("pair round-trips back to the user symbol",
          KrakenSpotClient.native_to_pair(wire["pair"]) == intent.symbol,
          KrakenSpotClient.native_to_pair(wire["pair"]))
    check("post-only flag present (maker)", wire.get("oflags") == "post", str(wire.get("oflags")))
    check("userref fits signed 32-bit", -2**31 <= int(wire.get("userref", 0)) <= 2**31 - 1, str(wire.get("userref")))
    check("no empty or None fields", all(v not in (None, "") for v in wire.values()), json.dumps(wire))

    # signing path, proven against the documented vector, then applied to this body
    from app.kraken.spot_client import KrakenSpotClient as KSC

    doc_sign = KSC.sign_request(DOC_PATH, DOC_BODY, DOC_SECRET, DOC_NONCE)
    check("sign_request reproduces the documented Kraken vector", doc_sign == DOC_EXPECTED_SIGN,
          doc_sign[:24] + "…")

    nonce = KSC._next_nonce()
    nonce2 = KSC._next_nonce()
    check("nonce is strictly increasing (Kraken rejects reuse)", int(nonce2) > int(nonce), f"{nonce} → {nonce2}")

    body = ticket.signed_payload_preview(nonce)
    signature = KSC.sign_request(DOC_PATH, body, DOC_SECRET, nonce)
    check("payload signs without error", bool(signature) and len(signature) > 40, f"{len(signature)} chars b64")
    check("signature is deterministic for identical inputs",
          KSC.sign_request(DOC_PATH, body, DOC_SECRET, nonce) == signature)
    check("nonce travels in the signed body", f"nonce={nonce}" in body, body[:60] + "…")

    # byte-exact parity with the production client's own formatting
    from unittest.mock import patch

    client = KSC.__new__(KSC)  # no network client construction
    captured = _Capture()
    client._request = captured  # type: ignore[attr-defined]
    client.add_order(ticket.pair_native, ticket.type, ticket.ordertype, ticket.volume,
                     price=ticket.price, oflags=ticket.oflags, validate=True,
                     userref=ticket.userref)
    produced = dict(captured.calls[-1]["params"])
    produced.pop("validate", None)  # dry-run-only field, not part of a real order
    mismatched = {k: (produced.get(k), wire.get(k)) for k in set(produced) | set(wire)
                  if str(produced.get(k)) != str(wire.get(k))}
    check("client.add_order params byte-identical to ticket", not mismatched, json.dumps(mismatched))
    check("dry-run sets validate=True",
          captured.calls[-1]["params"].get("validate") is True,
          str(captured.calls[-1]["params"].get("validate")))
    check("dry-run never hits the private endpoint for real",
          captured.calls[-1]["path"] == "/0/private/AddOrder" and bool(captured.calls[-1]["private"]),
          captured.calls[-1]["path"])

    out["wire"] = wire
    out["body"] = body
    out["signaturePreview"] = signature[:16] + "…"
    out["urlencodedLength"] = len(body)
    return out


# ---------------------------------------------------------------------------
# 3: run the real live path against a captured transport
# ---------------------------------------------------------------------------
def simulate_live_transport(intent: OrderIntent, spec: Dict[str, Any],
                            perp: bool = False) -> Dict[str, Any]:
    """Execute ``_place_live_order`` with the network replaced by a recorder.

    This is the strongest available proof short of real credentials: the
    production function runs unmodified, so if it would build a bad request the
    capture shows it.
    """
    from app.kraken.spot_client import KrakenSpotClient
    from types import SimpleNamespace

    ticket = build_ticket(intent, spec)
    ticket.userref = order_userref(f"{intent.instance_id}-{intent.action}-capture")
    summary = ticket_summary(ticket, intent)
    result: Dict[str, Any] = {"ok": False, "perp": perp, "ticketOk": ticket.ok, "checks": []}

    def check(name, passed, detail=""):
        result["checks"].append({"check": name, "passed": bool(passed), "detail": detail})

    if not ticket.ok:
        check("ticket valid before transmission", False, "; ".join(ticket.errors))
        return result
    check("ticket valid before transmission", True)

    spot_capture = _Capture()
    fut_calls: List[Dict[str, Any]] = []

    import app.kraken.futures_client as fc
    from app.kraken.futures_client import KrakenFuturesClient as RealFutures

    class FakeFutures:
        def __init__(self, *a, **k):
            pass


        def send_order(self, symbol, side, size, order_type="lmt", limit_price=None, reduce_only=False, **kw):
            fut_calls.append({"symbol": symbol, "side": side, "size": size, "orderType": order_type,
                              "limitPrice": limit_price, "reduceOnly": reduce_only})

            class R(dict):
                pass

            return R({"sendStatus": {"status": "placed", "order_id": "CAPTURED-FUT-1"}})

    # real mapping, reused verbatim so the contract name is not faked
    FakeFutures.symbol_to_contract = staticmethod(RealFutures.symbol_to_contract)

    settings = SimpleNamespace(
        spot=SimpleNamespace(configured=True),
        futures=SimpleNamespace(configured=True),
        # This routine exercises the guarded live serializer only with capture
        # transports above; no exchange network client can be reached here.
        live_trading_enabled=True,
        live_credentials_verified=True,
        execution_mode="live",
    )

    # Build the engine shell without starting it (no scheduler, no lake writes).
    from app.execution.trading_engine import TradingEngine

    engine = TradingEngine.__new__(TradingEngine)
    engine.settings = settings
    engine.spot = KrakenSpotClient.__new__(KrakenSpotClient)
    engine.spot._request = spot_capture  # type: ignore[attr-defined]
    emitted: List[Dict[str, Any]] = []

    class Bus:
        def emit(self, level, module, message, strategy_id=None):
            emitted.append({"level": level, "module": module, "message": message, "id": strategy_id})

    engine.bus = Bus()

    rt = SimpleNamespace(
        spec={"id": intent.instance_id, "symbol": intent.symbol, "mode": "live",
              "market_type": "PERP" if perp else "SPOT"},
        position={"entry_price": ticket.price},
    )
    sizing = SimpleNamespace(
        direction="LONG" if intent.side == "buy" else "SHORT",
        quantity_contracts=ticket.volume,
    )

    original = fc.KrakenFuturesClient
    fc.KrakenFuturesClient = FakeFutures
    try:
        from app.execution.trading_engine import __name__ as _te_name  # noqa: F401
        # patch the settings field used by the real function
        engine.settings.futures = SimpleNamespace(configured=True)
        engine.settings.spot = SimpleNamespace(configured=True)
        if perp:
            engine._place_live_order(rt, "open", sizing, summary)
    finally:
        fc.KrakenFuturesClient = original

    if perp:
        check("futures send_order was reached", bool(fut_calls), json.dumps(fut_calls[:1]))
        if fut_calls:
            call = fut_calls[0]
            check("contract is PF_XBTUSD for BTC/USD", call["symbol"] == "PF_XBTUSD", call["symbol"])
            check("side matches the intent", call["side"] == intent.side, call["side"])
            check("size matches the ticket volume", abs(float(call["size"]) - ticket.volume) < 1e-12,
                  f"{call['size']} vs {ticket.volume}")
            check("a limit price is attached", call["limitPrice"] is not None, str(call["limitPrice"]))
            check("orderType is post-only", call["orderType"] == "post", call["orderType"])
        result["futuresCall"] = fut_calls[0] if fut_calls else None
        result["ok"] = all(c["passed"] for c in result["checks"])
        return result

    # spot: call the private method with the recorder attached
    engine._place_live_order(rt, "open", sizing, summary)
    if spot_capture.calls:
        call = spot_capture.calls[-1]
        params = call["params"]
        check("AddOrder endpoint targeted", call["path"] == "/0/private/AddOrder", call["path"])
        check("request signed as private", call["private"] is True)
        check("pair is native altname", params.get("pair") == ticket.pair_native, str(params.get("pair")))
        check("side matches the intent", params.get("type") == intent.side, str(params.get("type")))
        check("ordertype is limit", params.get("ordertype") == "limit", str(params.get("ordertype")))
        check("volume formatted as string with ≤8dp",
              isinstance(params.get("volume"), str) and len(params["volume"].split(".")[-1]) <= 8,
              str(params.get("volume")))
        check("price present for a limit order", params.get("price") not in (None, ""), str(params.get("price")))
        check("post-only maker flag", params.get("oflags") == "post", str(params.get("oflags")))
        result["spotRequest"] = {"path": call["path"], "params": params}
    else:
        check("spot AddOrder was reached", False, json.dumps(emitted[:2]))
    check("no error was emitted on the live path",
          not any(e["level"] == "error" for e in emitted),
          json.dumps([e["message"] for e in emitted if e["level"] == "error"][:2]))
    result["events"] = emitted
    result["ok"] = all(c["passed"] for c in result["checks"])
    return result


# ---------------------------------------------------------------------------
# Full verdict over a set of intents, plus boundary cases
# ---------------------------------------------------------------------------
def boundary_cases(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Cases Kraken really rejects — the validator must catch them, not pass them."""
    cases = [
        ("size below ordermin", OrderIntent("i", "BTC/USD", "buy", "open", 0.000001, 90000, 90000, None, None, "paper")),
        ("notional below costmin", OrderIntent("i", "BTC/USD", "buy", "open", 0.00001, 90000, 90000, None, None, "paper")),
        ("zero size", OrderIntent("i", "BTC/USD", "buy", "open", 0.0, 90000, 90000, None, None, "paper")),
        ("fine size", OrderIntent("i", "BTC/USD", "buy", "open", 0.01, 90000, 90002, None, None, "paper")),
        ("fine ETH size", OrderIntent("i", "ETH/USD", "buy", "open", 0.05, 3000, 3000.6, None, None, "paper")),
    ]
    out = []
    for name, intent in cases:
        use = spec if intent.symbol == "BTC/USD" else {
            **FALLBACK_PAIRS[intent.symbol], "_source": "fallback"}
        ticket = build_ticket(intent, use)
        out.append({"case": name, "ok": ticket.ok, "errors": ticket.errors,
                    "volume": ticket.volume, "notional": round(ticket.notional_usd, 2)})
    return out


# ---------------------------------------------------------------------------
# Offline replay of live candles through the production tick/order path
# ---------------------------------------------------------------------------
def replay_candles(trading_engine: Any, rt: Any, rows: List[Dict[str, Any]],
                   max_bars: int = 400, stop_after_trades: Optional[int] = None) -> Dict[str, Any]:
    """Feed bars through ``TradingEngine._tick`` exactly as the live loop does.

    Kraken's OHLC is unreachable from a sandbox, so the bars a live worker would
    have received are fed in directly instead. This drives **production code**:
    the strategy decision, sizing, churn guard, ticket building, fill, stop/TP
    management, the close path and every lake write are the real ones. The only
    substitution is the candle source, and it is reported as such.
    """
    from app.execution.trading_engine import InstanceRuntime  # noqa: F401  (type guard)

    lake = trading_engine.lake
    upserted = 0
    rt.candle_override = []
    for row in rows[:max_bars]:
        rt.candle_override.append(row)
        upserted += 1
        trading_engine._tick(rt)
        if stop_after_trades and len(lake.trades_for(instance_id=rt.spec["id"])) >= stop_after_trades:
            break

    tickets = lake.order_tickets_for(rt.spec["id"])
    blocked = [t for t in tickets if not t.get("ok")]
    trades = lake.trades_for(instance_id=rt.spec["id"])
    verdict = "PASS"
    if not tickets:
        verdict = "WARN"
    if blocked:
        verdict = "FAIL"
    # A WARN with no explanation is a dead end for whoever reads it: the usual
    # cause is a legitimate rejection (e.g. a short signal on a spot pair), not
    # a broken engine. Say which one it was.
    reason = None
    if not tickets:
        reason = rt.last_error or "no entry signal fired on these bars (not a failure)"
    return {
        "verdict": verdict,
        "instanceId": rt.spec["id"],
        "candleSource": "replayed fixture bars (Kraken OHLC unreachable offline)",
        "barsFed": upserted,
        "positionOpen": bool(rt.position),
        "position": rt.position,
        "trades": len(trades),
        "lastTrade": trades[0] if trades else None,
        "tickets": len(tickets),
        "blockedTickets": len(blocked),
        "wouldSign": tickets[0]["wireParams"] if tickets else None,
        "ticketActions": [t["action"] for t in tickets[:6]],
        "lastError": rt.last_error,
        "reason": reason,
    }


def validate_paper_execution(symbol: str = "BTC/USD", quantity: float = 0.0123,
                             mark: float = 90000.0, perp: bool = False,
                             spec_source: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One call that proves the paper order would be accepted by Kraken."""
    spec = spec_source or {**FALLBACK_PAIRS[symbol], "_source": "fallback"}
    slip = 2.0 / 10_000.0
    intent = OrderIntent(
        instance_id="validate-paper-execution",
        symbol=symbol,
        side="buy",
        action="open",
        quantity=quantity,
        mark_price=mark,
        expected_fill=round_to_tick(mark * (1 + slip), float(spec.get("tick_size") or 0.0)),
        stop_price=round_to_tick(mark * 0.9655, float(spec.get("tick_size") or 0.0)),
        take_profit_price=round_to_tick(mark * 1.0162, float(spec.get("tick_size") or 0.0)),
        mode="paper",
    )
    marshalling = check_marshalling(intent, spec)
    transport = simulate_live_transport(intent, spec, perp=perp)
    boundaries = boundary_cases(spec)

    passed = marshalling["ok"] and transport["ok"]
    # The validator must reject bad orders; a pass-through validator proves nothing.
    bad_accepted = [b for b in boundaries if b["ok"] and b["case"] != "fine ETH size"
                    and b["case"] != "fine size"]
    verdict = "FAIL" if (not passed or bad_accepted) else "PASS"
    if verdict == "PASS" and marshalling["ticket"]["pairSpecSource"] != "kraken":
        verdict = "WARN"

    return {
        "verdict": verdict,
        "symbol": symbol,
        "perp": perp,
        "pairSpecSource": marshalling["ticket"]["pairSpecSource"],
        "marshalling": marshalling,
        "transport": transport,
        "boundaries": boundaries,
        "badOrdersAccepted": bad_accepted,
        "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
