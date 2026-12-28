"""Lifecycle contracts: create → run → archive → restore → delete.

These pinned three real bugs found by exercising the running app rather than
reading the code:

* DELETE returned 200 but only stopped the in-memory instance, so the strategy
  was still in `/api/strategies` (and came back after a restart).
* archive/restore returned the bare view while the UI reads `data.strategy`,
  so both wrote `undefined` into the roster.
* a replay WARN had no explanation, leaving a legitimate rejection
  (e.g. shorting a spot pair) indistinguishable from a broken engine.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """Isolated app instance: temp lake, no background tick loop."""
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.execution.trading_engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield client, fastapi_app.state.alpha


def _create(client, name="lifecycle probe"):
    res = client.post("/api/strategies", json={
        "strategyType": "EMA_TREND_RSI", "name": name,
        "assetPair": "BTC/USD", "interval": 60,
    })
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _ids(client):
    return {s["id"] for s in client.get("/api/strategies").json()}


def test_delete_actually_removes_the_strategy(api):
    client, _ = api
    sid = _create(client)
    assert sid in _ids(client)

    res = client.delete(f"/api/strategies/{sid}")
    assert res.status_code == 200
    assert res.json()["deleted"] is True

    assert sid not in _ids(client), "the deleted strategy is still in the roster"
    assert not [a for a in client.get("/api/leaderboard").json()["agents"]
                if a["strategyId"] == sid]


def test_delete_is_idempotent_and_reports_it(api):
    client, _ = api
    sid = _create(client, "idempotent probe")
    assert client.delete(f"/api/strategies/{sid}").json()["deleted"] is True
    second = client.delete(f"/api/strategies/{sid}")
    assert second.status_code == 200
    assert second.json()["deleted"] is False


def test_delete_purges_trades_and_state(api):
    """No orphan ledger rows: a dead instance must not feed aggregates."""
    client, state = api
    sid = _create(client, "purge probe")
    state.lake.upsert_state(sid, "active", 100.0, 100.0, 0, 1.0)
    assert state.lake.fetch_state(sid) is not None

    client.delete(f"/api/strategies/{sid}")
    assert state.lake.get_instance(sid) is None
    assert state.lake.fetch_state(sid) is None
    assert state.lake.trades_for(instance_id=sid) == []


def test_archive_and_restore_return_the_shape_the_client_reads(api):
    """The UI does `data.strategy`; a bare view became `undefined`."""
    client, _ = api
    sid = _create(client, "archive probe")

    archived = client.post(f"/api/strategies/{sid}/archive")
    assert archived.status_code == 200
    body = archived.json()
    assert "strategy" in body, "archive must nest the row under `strategy`"
    assert body["strategy"]["id"] == sid
    assert body["strategy"]["status"] == "archived"

    restored = client.post(f"/api/strategies/{sid}/restore")
    assert restored.status_code == 200
    body = restored.json()
    assert "strategy" in body, "restore must nest the row under `strategy`"
    assert body["strategy"]["id"] == sid
    assert body["strategy"]["status"] == "active"


def test_archived_agent_stays_out_of_the_leaderboard(api):
    client, _ = api
    sid = _create(client, "archive exclusion probe")
    client.post(f"/api/strategies/{sid}/archive")
    agents = client.get("/api/leaderboard").json()["agents"]
    assert not [a for a in agents if a["strategyId"] == sid]


def test_restore_of_a_missing_instance_is_404(api):
    client, _ = api
    assert client.post("/api/strategies/does-not-exist/restore").status_code == 404


def test_replay_warns_with_a_reason(api):
    """A WARN must say why, or it is indistinguishable from a broken engine."""
    client, _ = api
    sid = _create(client, "replay probe")
    client.post("/api/run", json={"action": "start", "id": sid})
    res = client.post("/api/execution/paper/replay",
                      json={"instanceId": sid, "bars": 300, "seed": 7})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["verdict"] in ("PASS", "WARN", "FAIL")
    assert body["candleSource"].startswith("replayed fixture bars")
    if body["verdict"] != "PASS":
        assert body.get("reason"), "a non-PASS replay must explain itself"
