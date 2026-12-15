# Proves user strategy code, description, pair, and interval persist across reload and a new lake on the same file.
"""User strategy source is stored on the instance and returned as written.

Custom code without a strategyType is rejected. The registry has no custom-code
strategy, so the create endpoint must not invent one and must not fall back to
EMA_TREND_RSI.
"""
from __future__ import annotations

from typing import Any, Dict

import duckdb
import pytest
from fastapi.testclient import TestClient

from app.storage.lake import SCHEMA, DataLake
from app.strategies.registry import describe_strategy_code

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

    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    return fastapi_app, tmp_path / "lake.duckdb"


@pytest.fixture()
def api(tmp_path, monkeypatch):
    fastapi_app, db_path = _prepare(tmp_path, monkeypatch)
    with TestClient(fastapi_app) as client:
        yield client, db_path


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
