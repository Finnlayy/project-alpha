"""CROSS_BOOK_KRAKEN_SPOT_PRO_PAPER tests.

Flatten contract: both legs paper-close the full open quantity when both
opposite tops can fill it. The half cap does not limit that full close.
Otherwise both legs paper-close the same shortfall, the lesser top, and never
more than half the open quantity. A zero shortfall or missing quotes closes
neither leg. An open gap still above 0.0031 does not flatten. The open stays
all-or-nothing. Live create stays refused. No network and no exchange order.

Paper learning ledger, trace alpha-paper-ledger-20261003. The append-only
file is data/memory/paper_learning.jsonl from the repository root. Tests
point that path at a temporary file. One JSON line is appended only after
a cross paper flatten newly commits and the in-memory position for that
close is cleared. The line has seven keys: "what worked" is "paper flatten
committed"; "what failed", "root cause", "strategy update", and "human
feedback" are empty strings; "confidence before" and "confidence after"
are null. A failed append leaves the paper fill in place. A missing,
empty, or unreadable file does not stop the tick. The last line is read
at the start of a tick and is not used to place an order, change a gap
check, or apply a strategy update. An open, a tick that does not commit a
flatten, a refused flatten, a duplicate effect that did not newly commit,
and stop_instance do not append a line.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import strategies_create, strategies_delete, strategies_update
from app.config import Settings
import app.execution.cross_book_paper as cross_book_paper
from app.execution.cross_book_paper import flatten_cross_book, tick_cross_book
from app.execution.trading_engine import TradingEngine
from app.kraken.futures_client import KrakenFuturesClient
from app.kraken.spot_client import KrakenError, KrakenSpotClient
from app.logbus import LogBus
from app.storage.lake import DataLake
from app.strategies.cross_book_kraken_spot_pro_paper import (
    FEE_HURDLE,
    FUTURES_PAPER_FEE_RATE,
    SPOT_PAPER_FEE_RATE,
    STRATEGY_NAME,
    TRACE_ID,
    CrossDecision,
    ExecutableTop,
    LiveCreateRefused,
    contract_size_from_instruments,
    effect_sha256,
    evaluate_cross,
    executable_top,
    flatten_quotes,
    futures_book_from_orderbook,
    normalize_symbol,
    open_effect_payload,
    open_gross_gap,
    spot_book_from_depth,
)
from app.strategies.registry import REGISTRY, get_strategy


def test_fee_hurdle_is_the_verified_paper_sum():
    assert SPOT_PAPER_FEE_RATE == Decimal("0.0026")
    assert FUTURES_PAPER_FEE_RATE == Decimal("0.0005")
    assert FEE_HURDLE == Decimal("0.0031")
    assert FEE_HURDLE != Decimal("0.0002")


def test_strategy_is_registered_and_symbol_is_not_a_gene():
    assert STRATEGY_NAME in REGISTRY
    strategy = get_strategy(STRATEGY_NAME)
    assert strategy.paper_only is True
    assert strategy.book_worker is True
    assert strategy.param_space == {}
    assert "BTC" not in strategy.name
    assert normalize_symbol("eth/usd") == "ETH/USD"
    assert normalize_symbol("SOL/USD") == "SOL/USD"
    with pytest.raises(ValueError):
        normalize_symbol("BTCUSD")
    listing = strategy.code_listing({})
    assert TRACE_ID in listing
    assert "0.0026" in listing
    assert "0.0005" in listing


def _top(bid, bid_size, ask, ask_size) -> ExecutableTop:
    return ExecutableTop(
        bid=Decimal(bid),
        bid_size=Decimal(bid_size),
        ask=Decimal(ask),
        ask_size=Decimal(ask_size),
    )


def test_no_entry_when_gap_would_only_clear_a_two_bp_fee():
    # 4 bps clears 0.0002 and does not clear 0.0031.
    decision = evaluate_cross(
        _top("99", "1", "100", "1"),
        _top("100.04", "1", "100.10", "1"),
        Decimal("1"),
    )
    assert decision.enter is False


def test_exact_hurdle_does_not_enter():
    decision = evaluate_cross(
        _top("99", "1", "100", "1"),
        _top("100.31", "1", "100.50", "1"),
        Decimal("1"),
    )
    assert decision.enter is False
    assert decision.reason == "gross gap does not exceed fee hurdle 0.0031"


def test_buy_cheaper_spot_ask_and_sell_richer_futures_bid():
    decision = evaluate_cross(
        _top("99", "2", "100", "1.5"),
        _top("100.40", "1", "100.80", "2"),
        Decimal("1"),
    )
    assert decision.enter is True
    assert decision.spot_side == "buy"
    assert decision.futures_side == "sell"
    assert decision.spot_price == Decimal("100")
    assert decision.futures_price == Decimal("100.40")
    assert decision.base_qty == Decimal("1")
    assert decision.futures_contracts == Decimal("1")
    assert decision.gross_gap is not None and decision.gross_gap > FEE_HURDLE


def test_sell_richer_spot_bid_and_buy_cheaper_futures_ask():
    decision = evaluate_cross(
        _top("101", "2", "101.5", "2"),
        _top("100", "2", "100.20", "0.5"),
        Decimal("1"),
    )
    assert decision.enter is True
    assert decision.spot_side == "sell"
    assert decision.futures_side == "buy"
    assert decision.spot_price == Decimal("101")
    assert decision.futures_price == Decimal("100.20")
    assert decision.base_qty == Decimal("0.5")


def test_zero_size_top_is_not_executable_and_missing_size_refuses():
    assert executable_top([["100", "0", 1], ["99", "2", 1]], side="bid") == (Decimal("99"), Decimal("2"))
    assert executable_top([["100", "0", 1]], side="ask") is None


def test_futures_book_uses_best_bid_and_best_ask_not_the_first_level():
    # Kraken futures bids arrive worst-first. The first bid is not the hurdle price.
    book = futures_book_from_orderbook(
        {
            "orderBook": {
                "bids": [[1, 5], [84493, 1]],
                "asks": [[90000, 2], [84494, 0.4]],
            },
            "symbol": "PF_XBTUSD",
        },
        "PF_XBTUSD",
    )
    assert book is not None
    assert book.bid == Decimal("84493")
    assert book.bid_size == Decimal("1")
    assert book.ask == Decimal("84494")
    assert book.ask_size == Decimal("0.4")
    decision = evaluate_cross(
        _top("99", "1", "100", "0"),
        _top("110", "1", "111", "1"),
        Decimal("1"),
    )
    assert decision.enter is False


def test_missing_contract_size_refuses_entry():
    decision = evaluate_cross(_top("99", "1", "100", "1"), _top("110", "1", "111", "1"), None)
    assert decision.enter is False
    assert "contractSize" in decision.reason
    assert contract_size_from_instruments({"instruments": []}, "PF_XBTUSD") is None
    assert contract_size_from_instruments(
        {"instruments": [{"symbol": "PF_ETHUSD", "contractSize": 1}]},
        "PF_ETHUSD",
    ) == Decimal("1")


def test_crossed_book_is_rejected():
    payload = {"result": {"XBTUSD": {"bids": [["100", "1", 1]], "asks": [["100", "1", 1]]}}}
    assert spot_book_from_depth(payload, "XBTUSD") is None
    assert futures_book_from_orderbook(
        {"orderBook": {"bids": [[100, 1]], "asks": [[99, 1]]}, "symbol": "PF_XBTUSD"},
        "PF_XBTUSD",
    ) is None


def test_effect_hash_is_stable_and_order_independent():
    decision = CrossDecision(
        True,
        "buy spot ask, sell futures bid",
        spot_side="buy",
        futures_side="sell",
        spot_price=Decimal("100"),
        futures_price=Decimal("100.40"),
        base_qty=Decimal("1"),
        futures_contracts=Decimal("1"),
        gross_gap=Decimal("0.004"),
        contract_size=Decimal("1"),
    )
    first = open_effect_payload("BTC/USD", "inst-a", decision, "PF_XBTUSD")
    second = {key: first[key] for key in reversed(list(first))}
    assert effect_sha256(first) == effect_sha256(second)
    assert len(effect_sha256(first)) == 64


class Books:
    def __init__(self):
        self.spot = {
            "error": [],
            "result": {"XBTUSD": {"bids": [["99", "2", 1]], "asks": [["100", "2", 1]]}},
        }
        self.futures = {
            "result": "success",
            "symbol": "PF_XBTUSD",
            "orderBook": {"bids": [[100.05, 2]], "asks": [[100.20, 2]]},
        }
        self.instrument_catalog = {
            "instruments": [
                {"symbol": "PF_XBTUSD", "contractSize": 1},
                {"symbol": "PF_ETHUSD", "contractSize": 1},
                {"symbol": "PF_XRPUSD", "contractSize": 1},
            ]
        }
        self.fail_futures = False

    def depth(self, pair, count=10):
        return self.spot

    def orderbook(self, symbol):
        if self.fail_futures:
            raise KrakenError("futures book down")
        return self.futures

    def instruments(self):
        return self.instrument_catalog


def _quiesce(engine, instance_id):
    rt = engine.instances[instance_id]
    engine._stop_loop(rt)
    if rt._thread is not None:
        rt._thread.join(timeout=5)
        assert not rt._thread.is_alive()
    return rt


@pytest.fixture
def engine_env(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        learning = Path(tmp) / "data" / "memory" / "paper_learning.jsonl"
        monkeypatch.setattr(
            "app.execution.cross_book_paper.paper_learning_path",
            lambda: learning,
        )
        settings = Settings()
        settings.db_path = os.path.join(tmp, "test.duckdb")
        settings.min_poll_seconds = 30
        settings.execution_mode = "paper"
        settings.request_timeout = 0.2
        lake = DataLake(settings.db_path)
        bus = LogBus(capacity=256)
        engine = TradingEngine(settings, lake, bus)
        books = Books()

        def _refuse_live(*_args, **_kwargs):
            raise AssertionError("live order refused")

        engine.spot.depth = books.depth
        engine.spot.add_order = _refuse_live
        books.send_order = _refuse_live
        engine._futures = books
        yield engine, lake, books
        for rt in list(engine.instances.values()):
            engine._stop_loop(rt)
            if rt._thread is not None:
                rt._thread.join(timeout=5)
        lake.close()


def test_paper_start_is_idempotent_per_symbol_and_refuses_live(engine_env):
    engine, lake, _books = engine_env
    first = engine.start_instance(STRATEGY_NAME, "btc", "btc/usd", 1, {}, "paper")
    second = engine.start_instance(STRATEGY_NAME, "btc-again", "BTC/USD", 1, {}, "paper")
    eth = engine.start_instance(STRATEGY_NAME, "eth", "ETH/USD", 1, {}, "paper")
    assert first["id"] == second["id"]
    assert first["symbol"] == "BTC/USD"
    assert first["mode"] == "paper"
    assert first["strategy_type"] == STRATEGY_NAME
    assert eth["id"] != first["id"]
    assert eth["symbol"] == "ETH/USD"
    assert lake.get_instance(first["id"])["status"] == "active"
    with pytest.raises(LiveCreateRefused):
        engine.start_instance(STRATEGY_NAME, "live", "BTC/USD", 1, {}, "live")
    engine.settings.execution_mode = "live"
    with pytest.raises(LiveCreateRefused):
        engine.start_instance(STRATEGY_NAME, "default-live", "SOL/USD", 1, {}, None)


def test_paper_open_requires_both_books_and_dedups(engine_env):
    engine, lake, books = engine_env
    row = engine.start_instance(STRATEGY_NAME, "btc", "BTC/USD", 1, {}, "paper")
    rt = _quiesce(engine, row["id"])
    assert rt.position is None

    books.fail_futures = True
    tick_cross_book(engine, rt)
    assert rt.position is None
    assert "futures book unavailable" in (rt.last_error or "")

    books.fail_futures = False
    books.futures = {
        "result": "success",
        "symbol": "PF_XBTUSD",
        "orderBook": {"bids": [[100.40, 1]], "asks": [[100.80, 2]]},
    }
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.position["kind"] == "cross_book"
    assert rt.position["spot_side"] == "buy"
    assert rt.position["futures_side"] == "sell"
    assert rt.position["base_qty"] == Decimal("1")
    opened = rt.position["effect_hash"]

    rt.position = None
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.position["effect_hash"] == opened
    opens = lake._conn.execute(
        "SELECT COUNT(*) FROM effect_dedup WHERE symbol=? AND action='open'",
        ["BTC/USD"],
    ).fetchone()
    assert opens[0] == 1


def test_flatten_closes_both_legs_or_neither(engine_env):
    engine, lake, books = engine_env
    row = engine.start_instance(STRATEGY_NAME, "btc", "BTC/USD", 1, {}, "paper")
    rt = _quiesce(engine, row["id"])
    books.futures = {
        "result": "success",
        "symbol": "PF_XBTUSD",
        "orderBook": {"bids": [[100.40, 1]], "asks": [[100.80, 2]]},
    }
    tick_cross_book(engine, rt)
    assert rt.position is not None

    books.futures = {
        "result": "success",
        "symbol": "PF_XBTUSD",
        "orderBook": {"bids": [[100.40, 0.1]], "asks": [[100.50, 0.1]]},
    }
    engine._close_position(rt, "INSTANCE_STOP")
    assert rt.position is not None
    assert lake.trades_for(instance_id=row["id"]) == []
    assert "neither leg closed" in (rt.last_error or "")

    books.spot = {
        "error": [],
        "result": {"XBTUSD": {"bids": [["100.10", "2", 1]], "asks": [["100.20", "2", 1]]}},
    }
    books.futures = {
        "result": "success",
        "symbol": "PF_XBTUSD",
        "orderBook": {"bids": [[100.00, 2]], "asks": [[100.30, 2]]},
    }
    engine._close_position(rt, "INSTANCE_STOP")
    assert rt.position is None
    trades = lake.trades_for(instance_id=row["id"])
    assert len(trades) == 1
    assert trades[0]["mode"] == "paper"
    assert trades[0]["side"] == "cross"
    assert trades[0]["exit_reason"] == "INSTANCE_STOP"
    # spot bought at 100 and sold at 100.10; futures sold at 100.40 and bought at 100.30.
    assert trades[0]["net_pnl"] != 0
    engine._close_position(rt, "INSTANCE_STOP")
    assert len(lake.trades_for(instance_id=row["id"])) == 1


def test_api_create_starts_paper_and_refuses_live(engine_env):
    engine, _lake, _books = engine_env

    class Request:
        def __init__(self, body):
            self._body = body
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    alpha=SimpleNamespace(engine=engine, settings=engine.settings, lake=engine.lake)
                )
            )

        async def json(self):
            return self._body

    with pytest.raises(HTTPException) as live_err:
        asyncio.run(
            strategies_create(
                Request({"strategyType": STRATEGY_NAME, "assetPair": "BTC/USD", "executionMode": "live"})
            )
        )
    assert live_err.value.status_code == 422
    assert "refuses live" in live_err.value.detail

    with pytest.raises(HTTPException) as missing:
        asyncio.run(strategies_create(Request({"strategyType": STRATEGY_NAME, "executionMode": "paper"})))
    assert missing.value.status_code == 422

    created = asyncio.run(
        strategies_create(
            Request({"strategyType": STRATEGY_NAME, "assetPair": "XRP/USD", "executionMode": "paper", "name": "xrp-paper"})
        )
    )
    assert created["strategyType"] == STRATEGY_NAME
    assert created["assetPair"] == "XRP/USD"
    assert created["executionMode"] == "paper"

    with pytest.raises(HTTPException) as update_err:
        asyncio.run(strategies_update(Request({"executionMode": "live"}), created["id"]))
    assert update_err.value.status_code == 422
    assert engine.lake.get_instance(created["id"])["mode"] == "paper"


def test_stopped_open_cross_reuses_the_same_worker(engine_env):
    engine, _lake, books = engine_env
    row = engine.start_instance(STRATEGY_NAME, "btc", "BTC/USD", 1, {}, "paper")
    rt = _quiesce(engine, row["id"])
    books.futures = {
        "result": "success",
        "symbol": "PF_XBTUSD",
        "orderBook": {"bids": [[100.40, 1]], "asks": [[100.80, 2]]},
    }
    tick_cross_book(engine, rt)
    assert rt.position is not None
    books.futures = {
        "result": "success",
        "symbol": "PF_XBTUSD",
        "orderBook": {"bids": [[100.40, 0.01]], "asks": [[100.50, 0.01]]},
    }
    stopped = engine.stop_instance(row["id"], "INSTANCE_STOP")
    assert stopped["status"] == "stopped"
    assert rt.position is not None
    again = engine.start_instance(STRATEGY_NAME, "btc-2", "BTC/USD", 1, {}, "paper")
    assert again["id"] == row["id"]
    assert again["status"] == "active"
    assert engine.instances[row["id"]].position["effect_hash"] == rt.position["effect_hash"]


def _spot_book(bid, bid_size, ask, ask_size, native="XBTUSD"):
    return {
        "error": [],
        "result": {native: {"bids": [[bid, bid_size, 1]], "asks": [[ask, ask_size, 1]]}},
    }


def _futures_book(bid, bid_size, ask, ask_size, symbol="PF_XBTUSD"):
    return {
        "result": "success",
        "symbol": symbol,
        "orderBook": {"bids": [[bid, bid_size]], "asks": [[ask, ask_size]]},
    }


def _open_cross(engine, books, qty="2"):
    row = engine.start_instance(STRATEGY_NAME, "cross", "BTC/USD", 1, {}, "paper")
    rt = _quiesce(engine, row["id"])
    books.spot = _spot_book("99", qty, "100", qty)
    books.futures = _futures_book("100.40", qty, "100.80", qty)
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal(qty)
    assert rt.position["futures_contracts"] == Decimal(qty)
    return row, rt


def _exit_books(books, bid_size, ask_size, futures_bid="100.00"):
    """Buy-spot cross exit books. Gap uses futures bid against spot ask 100.

    The futures ask stays above the bid so the book is not crossed. Closing a
    short futures leg buys that ask.
    """
    books.spot = _spot_book("99.50", bid_size, "100", "2")
    books.futures = _futures_book(futures_bid, "2", "101", ask_size)


def _flatten_payloads(lake, symbol="BTC/USD"):
    rows = lake._conn.execute(
        "SELECT payload_json FROM effect_dedup WHERE symbol=? AND action='flatten' ORDER BY created_at",
        [symbol],
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _order_guard(engine, books):
    calls = {"n": 0}

    def _refuse(*_args, **_kwargs):
        calls["n"] += 1
        raise AssertionError("exchange order refused")

    engine.spot.add_order = _refuse
    books.send_order = _refuse
    return calls


def test_module_does_not_bind_a_pair():
    import app.execution.cross_book_paper as worker
    import app.strategies.cross_book_kraken_spot_pro_paper as strategy

    for module in (strategy, worker):
        source = inspect.getsource(module)
        for pair in ("BTC", "LTC", "ETH", "XBT", "XRP", "SOL"):
            assert pair not in source


def test_open_stays_all_or_nothing():
    refused = evaluate_cross(
        _top("99", "1", "100", "0"),
        _top("110", "1", "111", "1"),
        Decimal("1"),
    )
    assert refused.enter is False
    assert refused.base_qty is None
    assert refused.spot_side is None
    assert refused.futures_side is None
    entered = evaluate_cross(
        _top("99", "5", "100", "1.5"),
        _top("100.40", "1", "100.80", "4"),
        Decimal("1"),
    )
    assert entered.enter is True
    assert entered.spot_side == "buy"
    assert entered.futures_side == "sell"
    assert entered.base_qty == Decimal("1")
    assert entered.futures_contracts == Decimal("1")


def test_flatten_quotes_full_close_is_not_capped_at_half():
    position = {
        "spot_side": "sell",
        "futures_side": "buy",
        "base_qty": Decimal("4"),
        "futures_contracts": Decimal("2"),
        "contract_size": Decimal("2"),
    }
    quotes = flatten_quotes(
        position,
        _top("10", "9", "11", "9"),
        _top("9", "5", "9.5", "4"),
    )
    assert quotes is not None
    assert quotes["full"] is True
    assert quotes["base_qty"] == Decimal("4")
    assert quotes["futures_contracts"] == Decimal("2")
    assert quotes["spot_exit_side"] == "buy"
    assert quotes["futures_exit_side"] == "sell"


def test_flatten_quotes_shortfall_is_the_lesser_top_capped_at_half():
    position = {
        "spot_side": "sell",
        "futures_side": "buy",
        "base_qty": Decimal("4"),
        "futures_contracts": Decimal("2"),
        "contract_size": Decimal("2"),
    }
    both_thin = flatten_quotes(
        position,
        _top("10", "4", "11", "1"),
        _top("9", "1.5", "9.5", "1"),
    )
    assert both_thin is not None
    assert both_thin["full"] is False
    assert both_thin["base_qty"] == Decimal("1")
    assert both_thin["futures_contracts"] == Decimal("0.5")
    above_half = flatten_quotes(
        position,
        _top("10", "4", "11", "3"),
        _top("9", "1.5", "9.5", "1"),
    )
    assert above_half is not None
    assert above_half["full"] is False
    assert above_half["base_qty"] == Decimal("2")
    assert above_half["futures_contracts"] == Decimal("1")
    assert above_half["base_qty"] == position["base_qty"] * Decimal("0.5")
    zero = flatten_quotes(
        position,
        _top("10", "4", "11", "0"),
        _top("9", "2", "9.5", "1"),
    )
    assert zero is None


def test_full_tops_paper_close_the_full_quantity_on_both_legs(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    opened = rt.position["effect_hash"]
    _exit_books(books, "2", "2", futures_bid="100.00")
    engine._close_position(rt, "GAP_COLLAPSED")
    assert calls["n"] == 0
    assert rt.position is None
    assert rt.last_signal["full_close"] is True
    assert rt.last_signal["closed_base_qty"] == "2"
    trades = lake.trades_for(instance_id=row["id"])
    assert len(trades) == 1
    assert trades[0]["mode"] == "paper"
    assert trades[0]["side"] == "cross"
    assert Decimal(str(trades[0]["amount"])) == Decimal("2")
    payloads = _flatten_payloads(lake)
    assert len(payloads) == 1
    assert payloads[0]["base_qty"] == "2"
    assert payloads[0]["futures_contracts"] == "2"
    assert payloads[0]["spot_exit_side"] == "sell"
    assert payloads[0]["futures_exit_side"] == "buy"
    assert payloads[0]["opens_effect_hash"] == opened
    assert lake.unflattened_cross_open("BTC/USD") is None


def test_thinner_tops_paper_close_the_lesser_quantity_on_both_legs(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    opened = rt.position["effect_hash"]
    _exit_books(books, "0.4", "0.7", futures_bid="100.00")
    engine._close_position(rt, "GAP_COLLAPSED")
    assert calls["n"] == 0
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("1.6")
    assert rt.position["futures_contracts"] == Decimal("1.6")
    assert rt.position["futures_contracts"] * rt.position["contract_size"] == rt.position["base_qty"]
    assert rt.position["effect_hash"] == opened
    trades = lake.trades_for(instance_id=row["id"])
    assert len(trades) == 1
    assert Decimal(str(trades[0]["amount"])) == Decimal("0.4")
    payloads = _flatten_payloads(lake)
    assert len(payloads) == 1
    assert payloads[0]["base_qty"] == "0.4"
    assert payloads[0]["futures_contracts"] == "0.4"
    assert payloads[0]["spot_exit_side"] == "sell"
    assert payloads[0]["futures_exit_side"] == "buy"
    assert Decimal(payloads[0]["base_qty"]) <= Decimal("2") * Decimal("0.5")
    rt.position = None
    # Restore must see the residual. Entry books keep the gap above the hurdle
    # so this tick does not flatten the restored quantity.
    books.spot = _spot_book("99", "2", "100", "2")
    books.futures = _futures_book("100.40", "2", "100.80", "2")
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.position["effect_hash"] == opened
    assert rt.position["base_qty"] == Decimal("1.6")
    assert rt.position["futures_contracts"] == Decimal("1.6")


def test_shortfall_above_half_closes_only_half_on_both_legs(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "1.5", "1.8", futures_bid="100.00")
    engine._close_position(rt, "GAP_COLLAPSED")
    assert calls["n"] == 0
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("1")
    assert rt.position["futures_contracts"] == Decimal("1")
    trades = lake.trades_for(instance_id=row["id"])
    assert len(trades) == 1
    assert Decimal(str(trades[0]["amount"])) == Decimal("1")
    payloads = _flatten_payloads(lake)
    assert Decimal(payloads[0]["base_qty"]) == Decimal("1")
    assert Decimal(payloads[0]["futures_contracts"]) == Decimal("1")
    assert payloads[0]["spot_exit_side"] == "sell"
    assert payloads[0]["futures_exit_side"] == "buy"
    assert Decimal(payloads[0]["base_qty"]) == Decimal("2") * Decimal("0.5")


def test_zero_shortfall_or_missing_quotes_closes_neither_leg(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    opened_qty = rt.position["base_qty"]
    books.spot = {"error": [], "result": {}}
    engine._close_position(rt, "GAP_COLLAPSED")
    assert calls["n"] == 0
    assert rt.position is not None
    assert rt.position["base_qty"] == opened_qty
    assert lake.trades_for(instance_id=row["id"]) == []
    assert rt.last_error == "flatten refused; executable top missing; neither leg closed"

    _exit_books(books, "2", "2", futures_bid="100.00")
    rt.position["contract_size"] = Decimal("0")
    engine._close_position(rt, "GAP_COLLAPSED")
    assert rt.position["base_qty"] == opened_qty
    assert rt.position["futures_contracts"] == Decimal("2")
    assert lake.trades_for(instance_id=row["id"]) == []
    assert rt.last_error == "flatten refused; shortfall quantity is zero; neither leg closed"
    assert _flatten_payloads(lake) == []


def test_open_gap_above_hurdle_does_not_flatten(engine_env):
    engine, lake, books = engine_env
    assert FEE_HURDLE == Decimal("0.0031")
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "2", "2", futures_bid="100.32")
    gap = open_gross_gap(rt.position, _top("99.50", "2", "100", "2"), _top("100.32", "2", "100.50", "2"))
    assert gap == Decimal("0.0032")
    assert gap > FEE_HURDLE
    engine._close_position(rt, "GAP_COLLAPSED")
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("2")
    assert lake.trades_for(instance_id=row["id"]) == []
    assert rt.last_error == "flatten refused; open gap still exceeds 0.0031; neither leg closed"

    _exit_books(books, "2", "2", futures_bid="100.31")
    equal_gap = open_gross_gap(rt.position, _top("99.50", "2", "100", "2"), _top("100.31", "2", "100.50", "2"))
    assert equal_gap == FEE_HURDLE
    engine._close_position(rt, "GAP_COLLAPSED")
    assert rt.position is None
    assert Decimal(str(lake.trades_for(instance_id=row["id"])[0]["amount"])) == Decimal("2")


def test_flatten_never_closes_one_leg(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    books.spot = _spot_book("99.50", "2", "100", "2")
    books.futures = _futures_book("100.00", "2", "100.20", "0")
    engine._close_position(rt, "GAP_COLLAPSED")
    assert calls["n"] == 0
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("2")
    assert rt.position["futures_contracts"] == Decimal("2")
    assert lake.trades_for(instance_id=row["id"]) == []
    assert "neither leg closed" in (rt.last_error or "")

    _exit_books(books, "0.3", "0.9", futures_bid="100.00")
    engine._close_position(rt, "GAP_COLLAPSED")
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("1.7")
    assert rt.position["futures_contracts"] == Decimal("1.7")
    payloads = _flatten_payloads(lake)
    assert len(payloads) == 1
    assert payloads[0]["spot_exit_side"] == "sell"
    assert payloads[0]["futures_exit_side"] == "buy"
    assert payloads[0]["base_qty"] == payloads[0]["futures_contracts"] == "0.3"
    assert len(lake.trades_for(instance_id=row["id"])) == 1


def test_live_flatten_is_still_refused(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "2", "2", futures_bid="100.00")
    rt.spec["mode"] = "live"
    engine._close_position(rt, "GAP_COLLAPSED")
    assert calls["n"] == 0
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("2")
    assert lake.trades_for(instance_id=row["id"]) == []
    assert rt.last_error == "CROSS_BOOK_KRAKEN_SPOT_PRO_PAPER refuses live create"


def test_native_pair_mapping_stays_on_the_kraken_clients():
    assert KrakenSpotClient.pair_to_native("XRP/USD") == "XRPUSD"
    assert KrakenFuturesClient.symbol_to_contract("XRP/USD") == "PF_XRPUSD"
    book = spot_book_from_depth(
        {"result": {"XRPUSD": {"bids": [["1.0", "3", 1]], "asks": [["1.1", "3", 1]]}}},
        "XRPUSD",
    )
    assert book is not None and book.ask == Decimal("1.1")
    fut = futures_book_from_orderbook(
        {"orderBook": {"bids": [[1.2, 3]], "asks": [[1.3, 3]]}},
        "PF_XRPUSD",
    )
    assert fut is not None and fut.bid == Decimal("1.2")


def _expected_learning_line():
    return {
        "what worked": "paper flatten committed",
        "what failed": "",
        "root cause": "",
        "strategy update": "",
        "human feedback": "",
        "confidence before": None,
        "confidence after": None,
    }


def _learning_path() -> Path:
    return cross_book_paper.paper_learning_path()


def _learning_rows():
    path = _learning_path()
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def test_successful_flatten_appends_one_learning_line(engine_env):
    engine, lake, books = engine_env
    path = _learning_path()
    row, rt = _open_cross(engine, books, "2")
    assert not path.exists()
    _exit_books(books, "2", "2", futures_bid="100.00")
    result = flatten_cross_book(engine, rt, "GAP_COLLAPSED")
    assert result is None
    assert rt.position is None
    assert rt.last_error is None
    assert rt.last_signal["flattened"] is True
    assert len(lake.trades_for(instance_id=row["id"])) == 1
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    assert raw_lines and len([line for line in raw_lines if line.strip()]) == 1
    parsed = json.loads(raw_lines[0])
    assert list(parsed) == list(_expected_learning_line())
    assert parsed == _expected_learning_line()
    assert len(parsed) == 7


def test_refused_flatten_appends_nothing(engine_env):
    engine, lake, books = engine_env
    path = _learning_path()
    row, rt = _open_cross(engine, books, "2")
    assert not path.exists()
    _exit_books(books, "2", "2", futures_bid="100.32")
    result = flatten_cross_book(engine, rt, "GAP_COLLAPSED")
    assert result is None
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("2")
    assert lake.trades_for(instance_id=row["id"]) == []
    assert rt.last_error == "flatten refused; open gap still exceeds 0.0031; neither leg closed"
    assert not path.exists()


def test_missing_learning_file_does_not_stop_the_tick(engine_env):
    engine, _lake, books = engine_env
    path = _learning_path()
    assert not path.exists()
    _row, rt = _open_cross(engine, books, "2")
    assert rt.position is not None
    assert rt.last_error is None
    assert rt.position["base_qty"] == Decimal("2")
    assert not path.exists()
    assert not path.parent.exists()


def test_empty_or_unreadable_learning_file_does_not_stop_the_tick(engine_env, monkeypatch):
    engine, _lake, books = engine_env
    path = _learning_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n", encoding="utf-8")
    row = engine.start_instance(STRATEGY_NAME, "empty-ledger", "ETH/USD", 1, {}, "paper")
    rt = _quiesce(engine, row["id"])
    books.spot = _spot_book("99", "2", "100", "2", native="ETHUSD")
    books.futures = _futures_book("100.40", "2", "100.80", "2", symbol="PF_ETHUSD")
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.last_error is None
    assert path.read_text(encoding="utf-8") == "\n"

    blocked = {"n": 0}
    real_read_text = Path.read_text

    def _read_text(self, *args, **kwargs):
        if self.name == "paper_learning.jsonl":
            blocked["n"] += 1
            raise OSError("ledger unreadable")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read_text)
    rt.position = None
    tick_cross_book(engine, rt)
    assert blocked["n"] >= 1
    assert rt.position is not None
    assert rt.last_error == "flatten refused; open gap still exceeds 0.0031; neither leg closed"


def test_learning_line_is_read_and_not_applied(engine_env):
    engine, _lake, books = engine_env
    path = _learning_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(_expected_learning_line(), ensure_ascii=True, separators=(",", ":"))
    original = line + "\n" + line + "\n"
    path.write_text(original, encoding="utf-8")
    row = engine.start_instance(STRATEGY_NAME, "cross", "BTC/USD", 1, {}, "paper")
    rt = _quiesce(engine, row["id"])
    books.spot = _spot_book("99", "2", "100", "2")
    books.futures = _futures_book("100.04", "2", "100.80", "2")
    tick_cross_book(engine, rt)
    assert rt.position is None
    assert rt.last_error == "gross gap does not exceed fee hurdle 0.0031"
    books.futures = _futures_book("100.40", "2", "100.80", "2")
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("2")
    assert path.read_text(encoding="utf-8") == original


def test_duplicate_flatten_does_not_append_again(engine_env):
    engine, lake, books = engine_env
    row, rt = _open_cross(engine, books, "2")
    held = rt.position
    _exit_books(books, "2", "2", futures_bid="100.00")
    flatten_cross_book(engine, rt, "GAP_COLLAPSED")
    assert _learning_rows() == [_expected_learning_line()]
    assert len(lake.trades_for(instance_id=row["id"])) == 1
    rt.position = held
    result = flatten_cross_book(engine, rt, "GAP_COLLAPSED")
    assert result is None
    assert rt.position is None
    assert len(lake.trades_for(instance_id=row["id"])) == 1
    assert _learning_rows() == [_expected_learning_line()]


def test_partial_flatten_appends_one_learning_line(engine_env):
    engine, lake, books = engine_env
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "0.4", "0.7", futures_bid="100.00")
    result = flatten_cross_book(engine, rt, "GAP_COLLAPSED")
    assert result is None
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("1.6")
    assert len(lake.trades_for(instance_id=row["id"])) == 1
    assert _learning_rows() == [_expected_learning_line()]


def test_stop_instance_does_not_append_a_learning_line(engine_env):
    engine, lake, books = engine_env
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "2", "2", futures_bid="100.00")
    stopped = engine.stop_instance(row["id"], "INSTANCE_STOP")
    assert stopped["status"] == "stopped"
    assert rt.position is None
    assert len(lake.trades_for(instance_id=row["id"])) == 1
    assert _learning_rows() == []
    assert not _learning_path().exists()


def test_failed_learning_append_leaves_the_committed_fill(engine_env, monkeypatch, tmp_path):
    engine, lake, books = engine_env
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "2", "2", futures_bid="100.00")
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    monkeypatch.setattr(
        "app.execution.cross_book_paper.paper_learning_path",
        lambda: blocker / "paper_learning.jsonl",
    )
    result = flatten_cross_book(engine, rt, "GAP_COLLAPSED")
    assert result is None
    assert rt.position is None
    assert rt.last_error is None
    assert rt.last_signal["flattened"] is True
    assert rt.last_signal["full_close"] is True
    assert rt.last_signal["closed_base_qty"] == "2"
    trades = lake.trades_for(instance_id=row["id"])
    assert len(trades) == 1
    assert trades[0]["mode"] == "paper"
    assert Decimal(str(trades[0]["amount"])) == Decimal("2")
    assert blocker.is_file()
    assert not (blocker / "paper_learning.jsonl").exists()


def test_tick_flattens_an_open_cross_when_the_gap_converges(engine_env):
    engine, lake, books = engine_env
    calls = _order_guard(engine, books)
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "2", "2", futures_bid="100.31")
    tick_cross_book(engine, rt)
    assert calls["n"] == 0
    assert rt.position is None
    assert rt.last_error is None
    trades = lake.trades_for(instance_id=row["id"])
    assert len(trades) == 1
    assert trades[0]["exit_reason"] == "GAP_COLLAPSED"
    assert lake.unflattened_cross_open("BTC/USD") is None
    assert _learning_rows() == [_expected_learning_line()]


def test_tick_keeps_an_open_cross_while_the_gap_stays_above_the_hurdle(engine_env):
    engine, lake, books = engine_env
    row, rt = _open_cross(engine, books, "2")
    _exit_books(books, "2", "2", futures_bid="100.32")
    tick_cross_book(engine, rt)
    assert rt.position is not None
    assert rt.position["base_qty"] == Decimal("2")
    assert lake.trades_for(instance_id=row["id"]) == []
    assert rt.last_error == "flatten refused; open gap still exceeds 0.0031; neither leg closed"
    assert _learning_rows() == []


def test_delete_refuses_while_a_residual_cross_stays_open(engine_env):
    engine, lake, books = engine_env
    row, _rt = _open_cross(engine, books, "2")

    class Request:
        def __init__(self):
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    alpha=SimpleNamespace(engine=engine, settings=engine.settings, lake=engine.lake)
                )
            )

    with pytest.raises(HTTPException) as refused:
        strategies_delete(Request(), row["id"])
    assert refused.value.status_code == 409
    assert lake.get_instance(row["id"]) is not None
    held = lake.unflattened_cross_open("BTC/USD")
    assert held is not None
    assert held["instance_id"] == row["id"]
    again = engine.start_instance(STRATEGY_NAME, "btc-again", "BTC/USD", 1, {}, "paper")
    assert again["id"] == row["id"]

    _exit_books(books, "2", "2", futures_bid="100.00")
    deleted = strategies_delete(Request(), row["id"])
    assert deleted["deleted"] is True
    assert lake.get_instance(row["id"]) is None
    assert lake.unflattened_cross_open("BTC/USD") is None
    assert engine.instances.get(row["id"]) is None
