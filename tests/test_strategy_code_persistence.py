# Pair and interval writes share TradingEngine._lock with start, resume, restore, and bot toggle.
"""User strategy source is stored on the instance and returned as written.

Custom code without a strategyType is rejected. The registry has no custom-code
strategy, so the create endpoint must not invent one and must not fall back to
EMA_TREND_RSI.
"""
from __future__ import annotations

import threading
from typing import Any, Dict

import duckdb
import pytest
from fastapi.testclient import TestClient

from app.api.routes import MAX_STRATEGY_CODE_CHARS
from app.execution.trading_engine import TradingEngine
from app.storage.lake import SCHEMA, DataLake
from app.strategies.registry import describe_strategy_code

# Production _start_loop, captured before this file's fixture replaces it.
# The fixture stub matches tests/test_strategy_lifecycle.py:26 on 4af83b2.
_REAL_START_LOOP = TradingEngine._start_loop

CUSTOM_CODE = (
    "// user-owned source — not the registry template\n"
    "const note = \"quote and slash \\\\\";\n"
    "if (currentPrice > parameters.threshold) {\n"
    "  executeOrder('sell', 0.1); // λ\n"
    "}\n"
)
DESCRIPTION = "Headless custom trading script for ETH."


def _prepare(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.execution.trading_engine import TradingEngine

    # Same stub as tests/test_strategy_lifecycle.py:26 on 4af83b2.
    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    return fastapi_app, tmp_path / "lake.duckdb"


@pytest.fixture()
def api(tmp_path, monkeypatch):
    fastapi_app, db_path = _prepare(tmp_path, monkeypatch)
    with TestClient(fastapi_app) as client:
        yield client, db_path


def _pause(client: TestClient, sid: str) -> None:
    res = client.post("/api/run", json={"action": "pause", "id": sid})
    assert res.status_code == 200, res.text


def _listed(client: TestClient, sid: str) -> Dict[str, Any]:
    rows = client.get("/api/strategies").json()
    match = [row for row in rows if row["id"] == sid]
    assert len(match) == 1, rows
    return match[0]


def test_create_with_custom_code_round_trips_byte_for_byte(api):
    client, _ = api
    res = client.post("/api/strategies", json={
        "strategyType": "MEAN_REVERSION_ZSCORE",
        "name": "custom source",
        "description": DESCRIPTION,
        "assetPair": "BTC/USD",
        "interval": 60,
        "code": CUSTOM_CODE,
    })
    assert res.status_code == 200, res.text
    created = res.json()
    assert created["strategyType"] == "MEAN_REVERSION_ZSCORE"
    assert created["code"] == CUSTOM_CODE
    assert created["code"] != describe_strategy_code("MEAN_REVERSION_ZSCORE", created["parameters"])
    assert created["description"] == DESCRIPTION

    listed = _listed(client, created["id"])
    assert listed["code"] == CUSTOM_CODE
    assert listed["strategyType"] == "MEAN_REVERSION_ZSCORE"
    assert listed["description"] == DESCRIPTION


def test_post_custom_code_without_strategy_type_is_422(api):
    client, _ = api
    before = client.get("/api/strategies").json()
    res = client.post("/api/strategies", json={
        "name": "untyped custom",
        "description": DESCRIPTION,
        "assetPair": "BTC/USD",
        "interval": 60,
        "code": CUSTOM_CODE,
    })
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    assert "strategyType" in detail
    assert "not stored as EMA_TREND_RSI" in detail
    after = client.get("/api/strategies").json()
    assert [row["id"] for row in after] == [row["id"] for row in before]
    assert all(row.get("code") != CUSTOM_CODE for row in after)
    assert all(row.get("strategyType") != "EMA_TREND_RSI" for row in after)


def test_put_code_description_pair_and_interval_persist(api):
    client, _ = api
    created = client.post("/api/strategies", json={
        "strategyType": "DONCHIAN_BREAKOUT",
        "name": "put probe",
        "assetPair": "BTC/USD",
        "interval": 60,
    })
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    template = created.json()["code"]
    assert "executed by app/strategies/registry.py" in template
    _pause(client, sid)

    updated = client.put(f"/api/strategies/{sid}", json={
        "code": CUSTOM_CODE,
        "description": DESCRIPTION,
        "assetPair": "ETH/USD",
        "interval": 15,
    })
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["code"] == CUSTOM_CODE
    assert body["description"] == DESCRIPTION
    assert body["assetPair"] == "ETH/USD"
    assert body["interval"] == 15
    assert body["strategyType"] == "DONCHIAN_BREAKOUT"

    listed = _listed(client, sid)
    assert listed["code"] == CUSTOM_CODE
    assert listed["description"] == DESCRIPTION
    assert listed["assetPair"] == "ETH/USD"
    assert listed["interval"] == 15

    # A later edit that omits code must not wipe the stored source.
    renamed = client.put(f"/api/strategies/{sid}", json={"name": "put probe renamed"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["code"] == CUSTOM_CODE
    assert _listed(client, sid)["code"] == CUSTOM_CODE
    assert _listed(client, sid)["name"] == "put probe renamed"


def test_put_invalid_pair_and_interval_are_4xx_and_do_not_drop(api):
    client, _ = api
    created = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "reject probe",
        "assetPair": "BTC/USD",
        "interval": 60,
        "code": CUSTOM_CODE,
    })
    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    bad_interval = client.put(f"/api/strategies/{sid}", json={"interval": 7})
    assert 400 <= bad_interval.status_code < 500, bad_interval.text
    assert _listed(client, sid)["interval"] == 60
    assert _listed(client, sid)["code"] == CUSTOM_CODE

    bad_pair = client.put(f"/api/strategies/{sid}", json={"assetPair": "not-a-pair"})
    assert 400 <= bad_pair.status_code < 500, bad_pair.text
    assert _listed(client, sid)["assetPair"] == "BTC/USD"

    bad_code = client.put(f"/api/strategies/{sid}", json={"code": 12})
    assert bad_code.status_code == 422, bad_code.text
    assert _listed(client, sid)["code"] == CUSTOM_CODE


def test_put_survives_reload_and_a_new_lake_on_the_same_storage(tmp_path, monkeypatch):
    fastapi_app, db_path = _prepare(tmp_path, monkeypatch)
    with TestClient(fastapi_app) as client:
        created = client.post("/api/strategies", json={
            "strategyType": "EMA_TREND_RSI",
            "name": "restart probe",
            "assetPair": "BTC/USD",
            "interval": 60,
        })
        assert created.status_code == 200, created.text
        sid = created.json()["id"]
        _pause(client, sid)
        updated = client.put(f"/api/strategies/{sid}", json={
            "code": CUSTOM_CODE,
            "description": DESCRIPTION,
            "assetPair": "ETH/USD",
            "interval": 15,
        })
        assert updated.status_code == 200, updated.text
        listed = _listed(client, sid)
        assert listed["code"] == CUSTOM_CODE
        assert listed["description"] == DESCRIPTION
        assert listed["assetPair"] == "ETH/USD"
        assert listed["interval"] == 15

    restarted = DataLake(str(db_path))
    try:
        row = restarted.get_instance(sid)
        assert row is not None
        assert row["code"] == CUSTOM_CODE
        assert row["description"] == DESCRIPTION
        assert row["symbol"] == "ETH/USD"
        assert row["interval_min"] == 15
        assert row["strategy_type"] == "EMA_TREND_RSI"
    finally:
        restarted.close()


def test_code_and_description_edit_while_active_pair_and_interval_are_409(api):
    client, _ = api
    created = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "live binding",
        "assetPair": "BTC/USD",
        "interval": 60,
        "code": CUSTOM_CODE,
        "description": "original",
    })
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    assert created.json()["status"] == "active"

    edited = client.put(f"/api/strategies/{sid}", json={
        "code": CUSTOM_CODE + "// still ours\n",
        "description": "updated while active",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["code"] == CUSTOM_CODE + "// still ours\n"
    assert edited.json()["description"] == "updated while active"
    assert edited.json()["assetPair"] == "BTC/USD"
    assert edited.json()["interval"] == 60

    moved = client.put(f"/api/strategies/{sid}", json={"assetPair": "ETH/USD"})
    assert moved.status_code == 409, moved.text
    assert "active" in moved.json()["detail"]
    assert _listed(client, sid)["assetPair"] == "BTC/USD"
    assert _listed(client, sid)["code"].endswith("// still ours\n")

    retimed = client.put(f"/api/strategies/{sid}", json={"interval": 15})
    assert retimed.status_code == 409, retimed.text
    assert _listed(client, sid)["interval"] == 60


def test_open_position_and_running_worker_block_pair_change(api, monkeypatch):
    """Position comes from _open_position. The running loop comes from resume."""
    client, _ = api
    created = client.post("/api/strategies", json={
        "strategyType": "DONCHIAN_BREAKOUT",
        "name": "flat later",
        "assetPair": "BTC/USD",
        "interval": 60,
    })
    sid = created.json()["id"]
    _pause(client, sid)
    engine = client.app.state.alpha.engine
    runtime = engine.instances[sid]
    mark = 100.0
    engine._open_position(
        runtime,
        0.02,
        {"stop": mark * 0.9, "take_profit": mark * 1.2},
        mark,
        [],
    )
    assert runtime.position, runtime.last_error
    held = client.put(f"/api/strategies/{sid}", json={"assetPair": "ETH/USD"})
    assert held.status_code == 409, held.text
    assert "open position" in held.json()["detail"]
    assert _listed(client, sid)["assetPair"] == "BTC/USD"

    engine._close_position(runtime, "TEST_FLAT", force=True)
    assert runtime.position is None
    # Base seam, 4af83b2 app/execution/trading_engine.py:330: candle_override
    # is the only substitute for live OHLC. Fewer than min_bars bars make the
    # real loop wait instead of trading. The loop itself is production _start_loop.
    runtime.candle_override = [{"time": 1, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}]
    monkeypatch.setattr(TradingEngine, "_start_loop", _REAL_START_LOOP)
    resumed = client.post("/api/run", json={"action": "resume", "id": sid})
    assert resumed.status_code == 200, resumed.text
    assert runtime.loop_started is True
    try:
        running = client.put(f"/api/strategies/{sid}", json={"interval": 15})
        assert running.status_code == 409, running.text
        assert "running" in running.json()["detail"]
        assert _listed(client, sid)["interval"] == 60
        assert runtime.spec["symbol"] == "BTC/USD"
    finally:
        engine._stop_loop(runtime)


def test_resume_racing_a_pair_change_cannot_roll_status_back(api, monkeypatch):
    """Resume blocks on TradingEngine._lock until the column UPDATE finishes.

    The barrier is inside the test's wrapper of DataLake.update_instance_columns,
    which PUT calls while it already holds that lock. Resume therefore cannot
    start the loop until the pair is committed, and the UPDATE does not include
    status, so the paused snapshot cannot be written back.
    """
    client, _ = api
    created = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "race",
        "assetPair": "BTC/USD",
        "interval": 60,
    })
    sid = created.json()["id"]
    _pause(client, sid)
    engine = client.app.state.alpha.engine
    runtime = engine.instances[sid]
    # Base seam, 4af83b2 app/execution/trading_engine.py:330.
    runtime.candle_override = [{"time": 1, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}]
    monkeypatch.setattr(TradingEngine, "_start_loop", _REAL_START_LOOP)
    barrier = threading.Barrier(2)
    seen: Dict[str, Any] = {}
    original = DataLake.update_instance_columns

    def _wrapped_update(self, instance_id: str, changes: Dict[str, Any]) -> None:
        if instance_id == sid and changes.get("symbol") == "SOL/USD":
            current = self.get_instance(sid)
            seen["loop_started_during_write"] = engine.instances[sid].loop_started
            seen["status_during_write"] = None if current is None else current["status"]
            seen["wrote_status"] = "status" in changes
            barrier.wait(timeout=5)
        original(self, instance_id, changes)

    def _resume() -> None:
        barrier.wait(timeout=5)
        engine.resume_instance(sid)

    monkeypatch.setattr(DataLake, "update_instance_columns", _wrapped_update)
    worker = threading.Thread(target=_resume)
    worker.start()
    try:
        updated = client.put(f"/api/strategies/{sid}", json={"assetPair": "SOL/USD"})
        assert updated.status_code == 200, updated.text
        worker.join(timeout=5)
        assert not worker.is_alive()
        stored = engine.lake.get_instance(sid)
        runtime = engine.instances[sid]
        assert seen["loop_started_during_write"] is False
        assert seen["status_during_write"] == "paused"
        assert seen["wrote_status"] is False
        assert stored is not None
        assert stored["symbol"] == "SOL/USD"
        assert stored["status"] == "active"
        assert runtime.loop_started is True
        assert runtime.spec["symbol"] == stored["symbol"]
    finally:
        runtime = engine.instances.get(sid)
        if runtime is not None:
            engine._stop_loop(runtime)
        worker.join(timeout=5)


def test_create_racing_a_pause_keeps_status_aligned(api, monkeypatch):
    """Pause waits on the create lock, then the column write leaves status alone.

    The barrier is inside the test wrapper of DataLake.update_instance_columns.
    Create holds TradingEngine._lock across that call, so pause cannot change
    status until the text columns are written. Pause then sets paused. A full-row
    upsert of the create snapshot would put status back to active while the
    base _start_loop stub (tests/test_strategy_lifecycle.py:26) left the loop stopped.
    """
    client, _ = api
    engine = client.app.state.alpha.engine
    barrier = threading.Barrier(2)
    original_update = DataLake.update_instance_columns
    created_id: Dict[str, str] = {}
    paused_row: Dict[str, Any] = {}

    def _wrapped_update(self, instance_id: str, changes: Dict[str, Any]) -> None:
        if changes.get("code") == CUSTOM_CODE:
            assert "status" not in changes
            created_id["id"] = instance_id
            barrier.wait(timeout=5)
        original_update(self, instance_id, changes)

    def _pause_when_released() -> None:
        barrier.wait(timeout=5)
        row = engine.pause_instance(created_id["id"])
        if row is not None:
            paused_row.update(row)

    monkeypatch.setattr(DataLake, "update_instance_columns", _wrapped_update)
    worker = threading.Thread(target=_pause_when_released)
    worker.start()
    try:
        created = client.post("/api/strategies", json={
            "strategyType": "EMA_TREND_RSI",
            "name": "create race",
            "assetPair": "BTC/USD",
            "interval": 60,
            "code": CUSTOM_CODE,
            "description": DESCRIPTION,
        })
        assert created.status_code == 200, created.text
        worker.join(timeout=5)
        assert not worker.is_alive()
        sid = created.json()["id"]
        stored = engine.lake.get_instance(sid)
        runtime = engine.instances[sid]
        assert stored is not None
        assert stored["code"] == CUSTOM_CODE
        assert stored["status"] == "paused"
        assert paused_row["status"] == stored["status"]
        assert runtime.loop_started is False
    finally:
        DataLake.update_instance_columns = original_update  # type: ignore[method-assign]
        if worker.is_alive():
            barrier.abort()
            worker.join(timeout=5)


def test_empty_code_is_422_and_oversized_code_is_413(api):
    client, _ = api
    created = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "bounded",
        "assetPair": "BTC/USD",
        "interval": 60,
        "code": CUSTOM_CODE,
    })
    sid = created.json()["id"]
    empty = client.put(f"/api/strategies/{sid}", json={"code": ""})
    assert empty.status_code == 422, empty.text
    assert _listed(client, sid)["code"] == CUSTOM_CODE

    huge = "x" * (MAX_STRATEGY_CODE_CHARS + 1)
    oversized = client.put(f"/api/strategies/{sid}", json={"code": huge})
    assert oversized.status_code == 413, oversized.text
    assert _listed(client, sid)["code"] == CUSTOM_CODE

    rejected = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "too big",
        "code": huge,
    })
    assert rejected.status_code == 413, rejected.text
    assert all(row["name"] != "too big" for row in client.get("/api/strategies").json())

    blank = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI",
        "name": "blank code",
        "code": "",
    })
    assert blank.status_code == 422, blank.text
    assert all(row["name"] != "blank code" for row in client.get("/api/strategies").json())


def test_legacy_instances_gain_a_null_code_column(tmp_path):
    path = tmp_path / "legacy.duckdb"
    con = duckdb.connect(str(path))
    try:
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                con.execute(stmt)
        con.execute(
            """INSERT INTO instances
               (id, strategy_type, name, symbol, interval_min, mode, status,
                params_json, created_at, description)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ["legacy-1", "EMA_TREND_RSI", "old", "BTC/USD", 60, "paper", "active", "{}", 1, "seeded"],
        )
    finally:
        con.close()

    lake = DataLake(str(path))
    try:
        columns = {row[0]: row[1] for row in lake._conn.execute("DESCRIBE instances").fetchall()}
        assert columns["code"] == "VARCHAR"
        row = lake.get_instance("legacy-1")
        assert row is not None
        assert row["code"] is None
        assert row["description"] == "seeded"
        assert row["strategy_type"] == "EMA_TREND_RSI"
    finally:
        lake.close()
