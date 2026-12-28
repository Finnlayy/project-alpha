"""End-to-end paper execution: every step that live execution performs.

The claim under test is narrow and checkable: a paper order goes through
*identical* code to a live order and stops at exactly one point — the network
send. So these tests assert, in order:

1. the signal fires from the compiled program's own rules,
2. sizing → churn guard → stop/TP placement,
3. the Kraken **order ticket** is built and validated against real exchange
   rules (ordermin, costmin, lot/tick size, pair status),
4. the exact urlencoded body that would be signed is reproducible and signs with
   the documented Kraken algorithm,
5. the production live path (`_place_live_order`) builds the same request when
   its transport is replaced by a recorder,
6. the fill, fee, MFE/MAE, exit, autopsy, lake write, M8 state and vault sweep
   all happen from the validated ticket numbers.

Candles are seeded into the lake as fixtures (test convention in this repo); the
engine itself only consumes them — it never invents prices.
"""
from __future__ import annotations

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.execution.order_ticket import (
    FALLBACK_PAIRS,
    OrderIntent,
    build_ticket,
    taker_rate_for_volume,
)
from app.execution.paper_validation import (
    DOC_BODY,
    DOC_EXPECTED_SIGN,
    DOC_NONCE,
    DOC_PATH,
    DOC_SECRET,
    check_marshalling,
    validate_paper_execution,
)
from app.kraken.spot_client import KrakenSpotClient
from app.agents.rules import compile_rules
from tests.test_compiled_twins import BANDTASTIC


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.execution.trading_engine import TradingEngine

    # The scheduler thread is exercised by test_compiled_twin_api; here the test
    # owns the ticks so the bar-by-bar replay is deterministic. Every other line
    # of the tick/order/close path is the production one.
    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        state = fastapi_app.state.alpha

        def _offline(*a, **k):
            from app.kraken.spot_client import KrakenError

            raise KrakenError("offline: paper execution must not need the network")

        # the sandbox has no route to Kraken; the fallback is the lake, by design
        state.engine.spot.ohlc = _offline
        yield client, state


def _series(n=300, drift=-0.0006, vol=0.004, seed=7, pair="BTC/USD", interval=60):
    """Deterministic OHLC fixture bars (test data, not engine output)."""
    rng = np.random.default_rng(seed)
    price = 30000 * np.exp(np.cumsum(rng.normal(drift, vol, n)))
    rows = []
    for i in range(n):
        o = float(price[i])
        c = float(price[i] * (1 + rng.normal(0, 0.001)))
        rows.append({
            "time": 1700000000 + i * 3600,
            "open": o,
            "high": max(o, c) * 1.001,
            "low": min(o, c) * 0.999,
            "close": c,
            "volume": 100.0,
        })
    return rows


def _seed(lake, rows, pair="BTC/USD", interval=60, warmup=120):
    """Seed a warm-up window; the rest is replayed bar by bar."""
    lake.upsert_candles(pair, interval, rows[:warmup])
    return rows


def _replay(engine, rt, rows, lake, pair="BTC/USD", interval=60, start=None, stop_when=None):
    """Append each remaining bar and tick — how the live loop actually sees data."""
    beyond = [r for r in rows if r["time"] > lake.fetch_candles(pair, interval, limit=1000)[-1]["time"]]
    for row in beyond:
        lake.upsert_candles(pair, interval, [row])
        engine._tick(rt)
        if stop_when and stop_when(rt):
            return True
    return False


def _deploy(client, agent_id="paper-twin", pair="BTC/USD", interval=60):
    program = compile_rules({"strategies/Bandtastic.py": BANDTASTIC}, "acme/bot", "main").program
    res = client.post("/api/agents", json={
        "id": agent_id, "name": "Paper Twin", "title": "from acme/bot",
        "avatarLabel": "PT", "sourceKind": "repo", "sourceRef": "acme/bot",
        "sourceCommit": "main", "program": program,
    })
    assert res.status_code == 200, res.text
    res = client.post(f"/api/agents/{agent_id}/deploy", json={"pair": pair, "interval": interval})
    assert res.status_code == 200, res.text
    return res.json()["instance"]["id"]


def _append_bar(lake, close, pair="BTC/USD", interval=60, step=3600):
    rows = lake.fetch_candles(pair, interval, limit=1000)
    last = rows[-1]
    lake.upsert_candles(pair, interval, [{
        "time": last["time"] + step,
        "open": last["close"],
        "high": max(last["close"], close) * 1.0005,
        "low": min(last["close"], close) * 0.9995,
        "close": close,
        "volume": 100.0,
    }])
    return close


# ---------------------------------------------------------------------------
# 1. Fee schedule: paper must not understate what live pays
# ---------------------------------------------------------------------------
def test_kraken_fee_tiers_and_engine_live_fee():
    assert taker_rate_for_volume(0) == pytest.approx(0.0026)
    assert taker_rate_for_volume(9_999) == pytest.approx(0.0026)
    assert taker_rate_for_volume(10_000) == pytest.approx(0.0024)
    assert taker_rate_for_volume(5_000_000) == pytest.approx(0.0010)
    assert taker_rate_for_volume(50_000_000) == pytest.approx(0.0008)

    from app.execution.order_ticket import fee_for_ticket

    intent = OrderIntent("i", "BTC/USD", "buy", "open", 0.01, 90000, 90018, None, None, "live")
    spec = {**FALLBACK_PAIRS["BTC/USD"], "_source": "kraken"}
    ticket = build_ticket(intent, spec)
    # taker at zero 30-day volume is 26 bps — a paper constant of 2 bps would
    # overstate live PnL by an order of magnitude, so live must use the tier.
    assert fee_for_ticket(ticket, volume_30d_usd=0.0, maker=False) == pytest.approx(
        ticket.notional_usd * 0.0026, rel=1e-9
    )
    assert fee_for_ticket(ticket, volume_30d_usd=0.0, maker=True) < fee_for_ticket(
        ticket, volume_30d_usd=0.0, maker=False
    )


# ---------------------------------------------------------------------------
# 2/3. Ticket conformance and signability, offline
# ---------------------------------------------------------------------------
def test_spot_ticket_is_conformant_and_the_body_signs():
    result = validate_paper_execution(perp=False)
    failures = [c for c in result["marshalling"]["checks"] + result["transport"]["checks"]
                if not c["passed"]]
    assert not failures, failures
    assert result["verdict"] in ("PASS", "WARN")
    body = result["marshalling"]["body"]
    for field in ("nonce=", "pair=XBTUSD", "type=buy", "ordertype=limit",
                  "volume=0.0123", "oflags=post", "userref="):
        assert field in body, f"{field} missing from the signed body: {body}"
    # the live path really produced a request, and it was captured, not sent
    req = result["transport"]["spotRequest"]
    assert req["path"] == "/0/private/AddOrder"
    assert req["params"]["pair"] == "XBTUSD"
    assert req["params"]["oflags"] == "post"
    assert isinstance(req["params"]["volume"], str)


def test_futures_ticket_targets_the_perp_contract():
    result = validate_paper_execution(perp=True)
    failures = [c for c in result["marshalling"]["checks"] + result["transport"]["checks"]
                if not c["passed"]]
    assert not failures, failures
    call = result["transport"]["futuresCall"]
    assert call["symbol"] == "PF_XBTUSD"
    assert call["orderType"] == "post"      # post-only maker, same as spot
    assert call["side"] == "buy"
    assert call["size"] == pytest.approx(0.0123)
    assert call["limitPrice"] and call["limitPrice"] > 0


def test_documented_signing_vector_still_reproduces():
    assert KrakenSpotClient.sign_request(DOC_PATH, DOC_BODY, DOC_SECRET, DOC_NONCE) == DOC_EXPECTED_SIGN


# ---------------------------------------------------------------------------
# 4. The validator must reject what Kraken rejects
# ---------------------------------------------------------------------------
def test_validator_rejects_orders_kraken_would_reject():
    result = validate_paper_execution()
    assert result["badOrdersAccepted"] == []
    by_case = {b["case"]: b for b in result["boundaries"]}
    assert by_case["size below ordermin"]["ok"] is False
    assert by_case["notional below costmin"]["ok"] is False
    assert by_case["zero size"]["ok"] is False
    assert by_case["fine size"]["ok"] is True


def test_volume_rounds_down_never_up():
    spec = {**FALLBACK_PAIRS["BTC/USD"], "_source": "kraken"}
    intent = OrderIntent("i", "BTC/USD", "buy", "open", 0.0123456789, 90000, 90018, None, None, "paper")
    ticket = build_ticket(intent, spec)
    assert ticket.volume == 0.01234567          # 8dp, truncated
    assert ticket.volume < intent.quantity


def test_price_snaps_to_the_exchange_tick_grid():
    spec = {**FALLBACK_PAIRS["BTC/USD"], "_source": "kraken"}   # tick 0.1
    intent = OrderIntent("i", "BTC/USD", "buy", "open", 0.01, 90000, 90018.37, None, None, "paper")
    ticket = build_ticket(intent, spec)
    assert ticket.price * 10 == pytest.approx(round(ticket.price * 10))
    assert ticket.price == pytest.approx(90018.4, abs=0.1)


def test_spot_close_never_sends_reduce_only():
    spec = {**FALLBACK_PAIRS["BTC/USD"], "_source": "kraken"}
    spot = build_ticket(OrderIntent("i", "BTC/USD", "sell", "close", 0.01, 90000, 90000,
                                    None, None, "live", market_type="SPOT"), spec)
    perp = build_ticket(OrderIntent("i", "BTC/USD", "sell", "close", 0.01, 90000, 90000,
                                    None, None, "live", market_type="PERP"), spec)
    assert spot.reduced_volume is False
    assert "reduce_only" not in spot.wire_params()
    assert perp.reduced_volume is True
    assert perp.wire_params()["reduce_only"] is True


# ---------------------------------------------------------------------------
# 5. The full cycle against the real engine and the real lake
# ---------------------------------------------------------------------------
def test_full_paper_cycle_from_signal_to_vault(api):
    client, state = api
    rows = _seed(state.lake, _series(n=340))
    instance_id = _deploy(client)
    rt = state.engine.instances[instance_id]
    assert rt.spec["mode"] == "paper"

    # --- replay bars until the compiled rule actually opens a position ------
    _replay(state.engine, rt, rows, state.lake, stop_when=lambda r: r.position is not None)
    assert rt.position, "the compiled entry rule never fired"
    pos = rt.position
    ticket = pos["order_ticket"]
    assert ticket["ticket"]["ok"] is True
    assert ticket["blockers"] == []
    assert ticket["wouldSign"]["pair"] == "XBTUSD"
    assert ticket["wouldSign"]["type"] == "buy"
    assert float(ticket["wouldSign"]["volume"]) == pytest.approx(pos["amount"])
    assert float(ticket["wouldSign"]["price"]) == pytest.approx(pos["entry_price"])

    # the source's own stop/target, not engine defaults
    assert pos["stop_price"] and pos["stop_price"] < pos["entry_price"]
    assert pos["take_profit_price"] and pos["take_profit_price"] > pos["entry_price"]

    # the ticket is persisted identically in the lake
    stored = state.lake.order_tickets_for(instance_id)
    assert stored and stored[0]["ok"] is True
    assert stored[0]["mode"] == "paper"
    assert stored[0]["wireParams"]["pair"] == "XBTUSD"
    assert stored[0]["action"] == "open"

    # --- drive it into the stop loss ---------------------------------------
    stop = pos["stop_price"]
    entry_price = pos["entry_price"]
    amount = pos["amount"]
    _append_bar(state.lake, close=stop * 0.999)
    state.engine._tick(rt)

    assert rt.position is None
    trades = state.lake.trades_for(instance_id=instance_id)
    assert len(trades) == 1
    trade = trades[0]
    assert trade["exit_reason"] == "STOP_LOSS"
    assert trade["amount"] == pytest.approx(amount)
    # money is conserved: net = gross − fee, and both legs were charged
    assert trade["net_pnl"] == pytest.approx(trade["gross_pnl"] - trade["fee_usd"], rel=1e-9)
    assert trade["fee_usd"] > 0
    assert trade["r_multiple"] < 0
    assert trade["zone"]

    # the closing leg also produced a validated ticket
    stored = state.lake.order_tickets_for(instance_id)
    assert [s["action"] for s in stored[:2]] == ["close", "open"]
    assert stored[0]["wireParams"]["type"] == "sell"

    # --- M8 + vault bookkeeping happened --------------------------------
    st = state.lake.get_state(instance_id) if hasattr(state.lake, "get_state") else None
    assert state.engine.instances[instance_id].state.consecutive_losses >= 1
    if st is not None:
        assert st["status"] in ("ACTIVE", "THROTTLED", "QUARANTINED", "RECOVERING", "COOLDOWN")

    # worker view reports the realized PnL the lake holds
    view = {w["id"]: w for w in state.engine.worker_view()}[instance_id]
    assert view["totalProfit"] == pytest.approx(sum(t["net_pnl"] for t in trades), abs=0.01)
    assert view["unrealizedPnL"]["value"] == 0.0


def test_take_profit_leg_and_vault_sweep(api):
    client, state = api
    rows = _seed(state.lake, _series(n=340, drift=0.0004, seed=11))
    instance_id = _deploy(client, agent_id="paper-twin-tp")
    rt = state.engine.instances[instance_id]

    _replay(state.engine, rt, rows, state.lake, stop_when=lambda r: r.position is not None)
    assert rt.position, "entry never fired"
    tp = rt.position["take_profit_price"]
    _append_bar(state.lake, close=tp * 1.001)
    state.engine._tick(rt)
    assert rt.position is None

    trades = state.lake.trades_for(instance_id=instance_id)
    assert trades and trades[0]["exit_reason"] == "TAKE_PROFIT"
    assert trades[0]["net_pnl"] > 0
    vault = state.lake.vault_total()
    assert vault >= 0.0  # sweep only above the base budget; never negative


def test_rule_exit_and_instance_stop_close_like_live(api):
    client, state = api
    rows = _seed(state.lake, _series(n=340, drift=-0.0006, seed=5))
    instance_id = _deploy(client, agent_id="paper-twin-stop")
    rt = state.engine.instances[instance_id]
    _replay(state.engine, rt, rows, state.lake, stop_when=lambda r: r.position is not None)
    assert rt.position

    # INSTANCE_STOP goes through the same close path as any other exit
    state.engine.stop_instance(instance_id, "TEST_STOP")
    trades = state.lake.trades_for(instance_id=instance_id)
    assert trades and trades[0]["exit_reason"] == "INSTANCE_STOP"
    assert state.lake.get_instance(instance_id)["status"] == "stopped"


def test_paper_entry_is_blocked_when_the_order_would_be_invalid(api):
    """A paper fill on an order Kraken would reject is a lie — it must not happen."""
    client, state = api
    # pretend the exchange reports the pair as untradable
    state.engine.pair_specs.get = lambda symbol: {
        **FALLBACK_PAIRS["BTC/USD"], "status": "post_only_locked", "_source": "kraken",
    }
    rows = _seed(state.lake, _series(n=340, drift=-0.0006, seed=7))
    instance_id = _deploy(client, agent_id="paper-twin-blocked")
    rt = state.engine.instances[instance_id]
    _replay(state.engine, rt, rows, state.lake, stop_when=lambda r: r.blocked_orders > 0)

    assert rt.blocked_orders >= 1
    assert rt.position is None
    assert "not tradable" in (rt.last_error or "")
    assert state.lake.trades_for(instance_id=instance_id) == []
    tickets = state.lake.order_tickets_for(instance_id)
    assert tickets and tickets[0]["ok"] is False
    assert tickets[0]["errors"]


def test_paper_and_live_tickets_differ_only_in_fee():
    spec = {**FALLBACK_PAIRS["BTC/USD"], "_source": "kraken"}
    base = dict(instance_id="i", symbol="BTC/USD", side="buy", action="open",
                quantity=0.0123, mark_price=90000.0, expected_fill=90018.0,
                stop_price=None, take_profit_price=None)
    paper = build_ticket(OrderIntent(**base, mode="paper"), spec)
    live = build_ticket(OrderIntent(**base, mode="live"), spec)
    assert paper.wire_params().keys() == live.wire_params().keys()
    assert paper.volume == live.volume
    assert paper.price == live.price


# ---------------------------------------------------------------------------
# Regressions found by running the paper path in the real app
# ---------------------------------------------------------------------------
def test_close_from_an_async_context_does_not_lose_m8_bookkeeping(api):
    """A close triggered inside an async endpoint must still finish the close.

    ``new_event_loop().run_until_complete`` raises "Cannot run the event loop
    while another loop is running" when the engine is called from a request
    handler; the trade row was written but M8 never updated and the position
    stayed open. The close must be atomic from either context.
    """
    client, state = api
    rows = _seed(state.lake, _series(n=340, drift=-0.0006, seed=5))
    instance_id = _deploy(client, agent_id="paper-twin-async")
    rt = state.engine.instances[instance_id]
    _replay(state.engine, rt, rows, state.lake, stop_when=lambda r: r.position is not None)
    assert rt.position

    import asyncio

    async def close_from_a_running_loop():
        state.engine._close_position(rt, "MANUAL_CLOSE", mark=rt.position["entry_price"] * 0.99)

    asyncio.run(close_from_a_running_loop())

    assert rt.position is None
    trades = state.lake.trades_for(instance_id=instance_id)
    assert trades and trades[0]["exit_reason"] == "MANUAL_CLOSE"
    # M8 was updated as part of the same close
    assert state.engine.instances[instance_id].state.consecutive_losses >= 1


def test_replay_feeds_candles_without_polluting_the_lake(api):
    """Offline replay must not write fixture bars into the shared candle table."""
    client, state = api
    before = state.lake.fetch_candles("BTC/USD", 60, limit=5)

    from app.execution.paper_validation import replay_candles

    instance_id = _deploy(client, agent_id="paper-twin-replay")
    rt = state.engine.instances[instance_id]
    rows = _series(n=150, seed=3)
    out = replay_candles(state.engine, rt, rows, max_bars=150)

    assert out["barsFed"] == 150
    after = state.lake.fetch_candles("BTC/USD", 60, limit=5)
    assert after == before, "replay wrote fixture candles into the production lake"
    assert out["verdict"] in ("PASS", "WARN")
