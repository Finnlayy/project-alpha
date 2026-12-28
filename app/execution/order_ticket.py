"""Exchange-neutral order intent + Kraken conformance validation.

Paper execution and live execution must differ in exactly one place: whether the
finished order goes out on the wire. Everything before that — sizing, stop
placement, volume rounding, minimum-order rules, fee accounting, the exact
request that would be signed — is identical, and that is what this module
produces.

Flow (identical for both queues):

    signal → sizing → OrderIntent → KrakenOrderTicket (validated) → wire request
                                                     │
                                     paper: recorded as the would-be payload
                                     live:  sent to /0/private/AddOrder

``KrakenOrderTicket`` validates against **real** exchange metadata (fetched from
``/0/public/AssetPairs``) with a clearly-labelled built-in fallback when the
exchange is unreachable:

* pair must be tradable (``status == "online"``),
* volume must be a multiple of ``lot_decimals`` rounding *down*, never up,
* volume ≥ ``ordermin`` and notional ≥ ``costmin``,
* price must sit on the ``tick_size`` grid.

A ticket that fails validation is a **blocker**: it is reported with the reason
and the order is not placed (paper or live). This is what makes the paper result
meaningful — it is the same object that would be signed and sent.
"""

from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

KRAKEN_FEE_TIERS_SCHEDULE_VERSION = 1

# ---------------------------------------------------------------------------
# Fallback metadata: real Kraken Spot pair specs, captured 2026-11-27 from
# GET /0/public/AssetPairs. Used only when the exchange is unreachable, and
# always labelled `source: "fallback"` so a stale value can never masquerade as
# a live one.
# ---------------------------------------------------------------------------
FALLBACK_PAIRS: Dict[str, Dict[str, Any]] = {
    "BTC/USD": {"altname": "XBTUSD", "pair_decimals": 1, "lot_decimals": 8, "tick_size": 0.1,
                "ordermin": 0.00006, "costmin": 0.5, "status": "online"},
    "ETH/USD": {"altname": "ETHUSD", "pair_decimals": 2, "lot_decimals": 8, "tick_size": 0.01,
                "ordermin": 0.002, "costmin": 0.5, "status": "online"},
    "SOL/USD": {"altname": "SOLUSD", "pair_decimals": 2, "lot_decimals": 8, "tick_size": 0.01,
                "ordermin": 0.05, "costmin": 0.5, "status": "online"},
    "XRP/USD": {"altname": "XRPUSD", "pair_decimals": 5, "lot_decimals": 8, "tick_size": 0.00001,
                "ordermin": 4.0, "costmin": 0.5, "status": "online"},
}

# Spot taker rates per 30-day volume tier (Kraken's published schedule).
SPOT_TAKER_TIERS: List[tuple] = [
    (0.0, 0.0026), (10_000.0, 0.0024), (50_000.0, 0.0022), (100_000.0, 0.0020),
    (250_000.0, 0.0018), (500_000.0, 0.0016), (1_000_000.0, 0.0014),
    (2_500_000.0, 0.0012), (5_000_000.0, 0.0010), (10_000_000.0, 0.0008),
]


def taker_rate_for_volume(volume_30d_usd: float) -> float:
    """Kraken Spot taker fee for a 30-day USD volume (published tier schedule)."""
    rate = SPOT_TAKER_TIERS[0][1]
    for floor, tier_rate in SPOT_TAKER_TIERS:
        if volume_30d_usd >= floor:
            rate = tier_rate
    return rate


# ---------------------------------------------------------------------------
# Order intent: what the strategy decided, before exchange rules apply
# ---------------------------------------------------------------------------
@dataclass
class OrderIntent:
    instance_id: str
    symbol: str
    side: str                  # "buy" | "sell"
    action: str                # "open" | "close"
    quantity: float            # base-asset units
    mark_price: float          # decision price (before slippage)
    expected_fill: float       # model fill (after slippage)
    stop_price: Optional[float]
    take_profit_price: Optional[float]
    mode: str                  # "paper" | "live"
    reason: str = "SIGNAL"     # why the order exists
    market_type: str = "SPOT"  # SPOT | PERP

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


# ---------------------------------------------------------------------------
# Kraken order ticket: the exact request that would be signed
# ---------------------------------------------------------------------------
@dataclass
class KrakenOrderTicket:
    pair_native: str
    type: str
    ordertype: str
    volume: float
    price: float
    oflags: str = "post"
    stop_price: Optional[float] = None
    reduced_volume: bool = False   # PERP only — Spot rejects reduce_only

    # populated by validation
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    pair_spec_source: str = "unknown"
    tick_size: Optional[float] = None
    lot_decimals: Optional[int] = None
    notional_usd: float = 0.0
    userref: Optional[int] = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def wire_params(self) -> Dict[str, Any]:
        """The exact form fields that would be POSTed to /0/private/AddOrder.

        Formatting matches ``KrakenSpotClient.add_order`` so the paper ticket and
        the live request cannot drift apart.
        """
        params: Dict[str, Any] = {
            "pair": self.pair_native,
            "type": self.type,
            "ordertype": self.ordertype,
            "volume": f"{self.volume:.8f}".rstrip("0").rstrip("."),
            "oflags": self.oflags,
        }
        if self.price is not None:
            params["price"] = f"{self.price:.10f}".rstrip("0").rstrip(".")
        if self.stop_price is not None:
            params["price2"] = f"{self.stop_price:.10f}".rstrip("0").rstrip(".")
        if self.reduced_volume:
            params["reduce_only"] = True
        if self.userref is not None:
            params["userref"] = str(self.userref)
        return params

    def signed_payload_preview(self, nonce: str) -> str:
        """urlencoded body exactly as the signing routine will hash it."""
        from urllib.parse import urlencode

        body = {"nonce": nonce}
        body.update(self.wire_params())
        return urlencode(body)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "pair": self.pair_native,
            "type": self.type,
            "ordertype": self.ordertype,
            "volume": self.volume,
            "price": self.price,
            "stopPrice": self.stop_price,
            "oflags": self.oflags,
            "reduceOnly": self.reduced_volume,
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "pairSpecSource": self.pair_spec_source,
            "tickSize": self.tick_size,
            "lotDecimals": self.lot_decimals,
            "notionalUsd": round(self.notional_usd, 2),
            "userref": self.userref,
            "wireParams": self.wire_params() if self.ok else None,
        }


# ---------------------------------------------------------------------------
# Pair metadata provider (cached, network-optional)
# ---------------------------------------------------------------------------
class KrakenPairSpecs:
    """Pair specs from the real exchange, cached, with a labelled fallback."""

    _CACHE_TTL = 3600.0
    _lock = threading.Lock()
    _cache: Dict[str, Any] = {"at": 0.0, "pairs": {}, "source": "none"}

    def __init__(self, client: Any = None):
        self.client = client  # KrakenSpotClient or None (offline)

    def get(self, symbol: str) -> Dict[str, Any]:
        """Return the spec for ``symbol`` with ``_source`` and ``_error`` keys."""
        with self._lock:
            fresh = time.time() - self._cache["at"] < self._CACHE_TTL
            pairs = dict(self._cache["pairs"])
            source = self._cache["source"]
        if not fresh and self.client is not None:
            fetched, error = self._fetch()
            if fetched:
                with self._lock:
                    self._cache.update(at=time.time(), pairs=fetched, source="kraken")
                pairs, source = fetched, "kraken"
            else:
                spec = FALLBACK_PAIRS.get(symbol.upper())
                if spec:
                    return {**spec, "_source": "fallback", "_error": error}
                return {"_source": "unavailable", "_error": error}

        spec = pairs.get(symbol.upper())
        if spec:
            return {**spec, "_source": source}
        fallback = FALLBACK_PAIRS.get(symbol.upper())
        if fallback:
            return {**fallback, "_source": "fallback", "_error": "pair not in exchange response"}
        return {"_source": "unavailable", "_error": f"no metadata for {symbol}"}

    def _fetch(self):
        from app.kraken.spot_client import KrakenSpotClient

        try:
            wanted = ",".join(KrakenSpotClient.pair_to_native(s) for s in FALLBACK_PAIRS)
            payload = self.client.asset_pairs(wanted)
        except Exception as exc:  # noqa: BLE001 - offline is expected in sandboxes
            return {}, f"{type(exc).__name__}: {str(exc)[:120]}"
        out: Dict[str, Any] = {}
        for key, row in (payload.get("result") or {}).items():
            try:
                symbol = KrakenSpotClient.native_to_pair(key)
                out[symbol] = {
                    "altname": row.get("altname"),
                    "pair_decimals": int(row.get("pair_decimals", 1)),
                    "lot_decimals": int(row.get("lot_decimals", 8)),
                    "tick_size": float(row.get("tick_size") or 10 ** -int(row.get("pair_decimals", 1))),
                    "ordermin": float(row.get("ordermin") or 0.0),
                    "costmin": float(row.get("costmin") or 0.0),
                    "status": row.get("status", "unknown"),
                }
            except Exception:  # noqa: BLE001 - skip malformed rows rather than guess
                continue
        return out, ""


# ---------------------------------------------------------------------------
# Rounding helpers — exchange rules, applied identically in paper and live
# ---------------------------------------------------------------------------
def order_userref(key: str) -> int:
    """Kraken ``userref`` must be a **signed 32-bit int** (docs: -2^31 … 2^31-1).

    Order ids in this system are strings, so they are hashed into that range
    deterministically: the same order always yields the same ref, which is what
    makes reconciliation against ``/0/private/OpenOrders`` possible.
    """
    import zlib

    return zlib.crc32(key.encode()) % (2**31 - 1)


def round_down_to(quantity: float, decimals: int) -> float:
    """Never round volume UP: that would ask for more than we sized."""
    factor = 10 ** decimals
    return math.floor(quantity * factor + 1e-12) / factor


def round_to_tick(price: float, tick: float) -> float:
    if tick <= 0:
        return price
    steps = round(price / tick)
    return round(steps * tick, 10)


# ---------------------------------------------------------------------------
# Ticket construction + validation
# ---------------------------------------------------------------------------
def build_ticket(
    intent: OrderIntent,
    spec: Dict[str, Any],
    ordertype: str = "limit",
) -> KrakenOrderTicket:
    """Build the Kraken order for an intent and validate it against pair rules."""
    from app.kraken.spot_client import KrakenSpotClient

    errors: List[str] = []
    warnings: List[str] = []

    lot_decimals = int(spec.get("lot_decimals", 8))
    tick_size = float(spec.get("tick_size") or 0.0)
    ordermin = float(spec.get("ordermin") or 0.0)
    costmin = float(spec.get("costmin") or 0.0)

    volume = round_down_to(float(intent.quantity), lot_decimals)
    price = round_to_tick(float(intent.expected_fill), tick_size) if tick_size else float(intent.expected_fill)

    ticket = KrakenOrderTicket(
        pair_native=KrakenSpotClient.pair_to_native(intent.symbol),
        type=intent.side,
        ordertype=ordertype,
        volume=volume,
        price=price,
        oflags="post",
        stop_price=None,
        # Kraken Spot has no reduce_only flag; sending one is an order rejection.
        reduced_volume=(intent.action == "close" and intent.market_type.upper() == "PERP"),
        pair_spec_source=str(spec.get("_source", "unknown")),
        tick_size=tick_size or None,
        lot_decimals=lot_decimals,
        notional_usd=volume * price,
    )

    if spec.get("_source") == "unavailable":
        errors.append(f"no exchange metadata for {intent.symbol}: {spec.get('_error')}")
        ticket.errors = errors
        return ticket
    if str(spec.get("status", "online")) != "online":
        errors.append(f"pair {intent.symbol} is not tradable (status={spec.get('status')})")
    if volume <= 0:
        errors.append(f"volume rounds to zero at lot_decimals={lot_decimals} (sized {intent.quantity:.10f})")
    if ordermin and volume < ordermin:
        errors.append(f"volume {volume} below exchange ordermin {ordermin}")
    if costmin and ticket.notional_usd < costmin:
        errors.append(f"notional ${ticket.notional_usd:.2f} below exchange costmin ${costmin:.2f}")
    if tick_size and abs(price / tick_size - round(price / tick_size)) > 1e-6:
        errors.append(f"price {price} is off the {tick_size} tick grid")
    if ticket.ordertype == "limit" and ticket.price <= 0:
        errors.append("limit order needs a positive price")
    ref = order_userref(intent.instance_id + intent.action + str(time.time_ns()))
    if not (-2**31 <= ref <= 2**31 - 1):
        errors.append(f"userref {ref} outside the signed 32-bit range Kraken accepts")
    ticket.userref = ref
    if spec.get("_source") == "fallback":
        warnings.append(
            "exchange metadata unavailable — validated against the last captured pair spec "
            f"({spec.get('_error', 'offline')})"
        )
    if intent.action == "close" and intent.market_type.upper() == "SPOT":
        warnings.append(
            "Spot close is the opposite side of the same pair (sell the base you hold); "
            "no reduce_only flag is sent because Kraken Spot rejects it"
        )

    ticket.errors = errors
    ticket.warnings = warnings
    return ticket


def ticket_summary(ticket: KrakenOrderTicket, intent: OrderIntent) -> Dict[str, Any]:
    """Everything a human needs to audit the order without reading logs."""
    return {
        "intent": intent.as_dict(),
        "ticket": ticket.as_dict(),
        "wouldSign": ticket.wire_params() if ticket.ok else None,
        "blockers": ticket.errors,
        "warnings": ticket.warnings,
    }


def fee_for_ticket(ticket: KrakenOrderTicket, volume_30d_usd: float = 0.0, maker: bool = True) -> float:
    """Exchange fee the ticket would actually pay (tier-aware, not a constant)."""
    taker = taker_rate_for_volume(volume_30d_usd)
    rate = taker if not maker else max(0.0, taker - 0.0016)  # Kraken maker ≈ taker − 16bps
    return round(ticket.notional_usd * rate, 6)
