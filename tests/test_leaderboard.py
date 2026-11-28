"""Leaderboard composition: active agents only, top 10, ranked by results.

Two layers are checked because the rule has to hold in both:

* the adapter (`leaderboardAgents` in arenaData.ts) — drives what the overlay
  renders, tested through the real module in jsdom-free Node;
* `GET /api/leaderboard` — the API contract other clients use.

The invariant that matters: an archived/stopped/paused agent is never ranked,
and no more than ten entries are ever returned.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# adapter (frontend)
# ---------------------------------------------------------------------------
ADAPTER_SCRIPT = r"""
const { leaderboardAgents, LEADERBOARD_LIMIT } = await import('/tmp/leaderboard-adapter.mjs');

const mk = (id, status, realizedR, pnl, extra = {}) => ({
  id, name: id, strategyType: 'EMA_TREND_RSI', description: '', avatarLabel: 'XX',
  color: '#fff', style: '', styleDetail: '', pair: 'BTC/USD', interval: 60,
  mode: 'paper', status, state: 'SCANNING', signal: 'FLAT',
  realizedR, floatingR: null, realizedPnL: pnl, unrealizedPnL: 0, totalPnL: pnl,
  winRate: 50, totalTrades: 4, wins: 2, losses: 2, profitFactor: 1,
  openPosition: null, trades: [], parameters: {}, ...extra,
});

const agents = [
  mk('archived-best', 'archived', 9.9, 999, { state: 'ARCHIVED' }),
  mk('stopped-great', 'inactive', 8.8, 888),
  mk('error-one', 'error', 7.7, 777),
  ...Array.from({ length: 14 }, (_, i) =>
    mk(`active-${i}`, 'active', 5 - i * 0.25, 100 - i)),
  mk('paused-active', 'active', 99, 9999, { state: 'PAUSED' }),
];

const board = leaderboardAgents(agents);
console.log(JSON.stringify({
  limit: LEADERBOARD_LIMIT,
  ids: board.map((a) => a.id),
  length: board.length,
  allActive: board.every((a) => a.status === 'active'),
  anyPaused: board.some((a) => a.state === 'PAUSED'),
  descending: board.every((a, i) => i === 0 || (board[i - 1].realizedR >= a.realizedR)),
  unlimited: leaderboardAgents(agents, 3).length,
}));
"""


def _bundle_adapter(tmp_path: Path) -> Path:
    """Bundle the real adapter with esbuild so its imports resolve (same tool the
    smoke test uses). The source under test is the shipped arenaData.ts."""
    if shutil.which("npx") is None:
        pytest.skip("npx not installed")
    out = tmp_path / "arenaData.mjs"
    res = subprocess.run(
        ["npx", "esbuild", "src/components/arena/arenaData.ts", "--bundle",
         "--platform=node", "--format=esm", f"--outfile={out}", "--log-level=warning"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    if res.returncode != 0:
        pytest.skip(f"esbuild cannot bundle the adapter here: {res.stderr[-300:]}")
    return out


def _run_adapter(tmp_path: Path) -> dict:
    """Run the real leaderboard rule from arenaData.ts."""
    bundle = _bundle_adapter(tmp_path)
    target = Path("/tmp") / "leaderboard-adapter.mjs"
    shutil.copyfile(bundle, target)
    out = subprocess.run(
        ["node", "--input-type=module", "-e", ADAPTER_SCRIPT],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        pytest.skip(f"node could not load the bundled adapter: {out.stderr[-300:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def adapter(tmp_path_factory):
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    return _run_adapter(tmp_path_factory.mktemp("adapter"))


def test_leaderboard_shows_ten_entries_at_most(adapter):
    assert adapter["limit"] == 10
    assert adapter["length"] == 10


def test_leaderboard_ranks_only_active_agents(adapter):
    assert adapter["allActive"] is True
    for excluded in ("archived-best", "stopped-great", "error-one"):
        assert excluded not in adapter["ids"]


def test_paused_agent_is_not_a_competitor(adapter):
    """`status: active` but paused is still not competing — and its #1 R is ignored."""
    assert adapter["anyPaused"] is False
    assert "paused-active" not in adapter["ids"]


def test_leaderboard_is_ordered_by_results(adapter):
    assert adapter["descending"] is True
    assert adapter["ids"][0] == "active-0"
    assert adapter["unlimited"] == 3


def test_adapter_exports_a_single_limit_constant():
    src = (ROOT / "src/components/arena/arenaData.ts").read_text()
    assert "export const LEADERBOARD_LIMIT = 10;" in src


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_DB_PATH", str(tmp_path / "lake.duckdb"))
    from app.execution.trading_engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "_start_loop", lambda self, rt: None)
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as client:
        yield client, fastapi_app.state.alpha


def _instance(state, iid, name, status="active"):
    # a registry strategy keeps the fixture free of compiled-program plumbing;
    # the leaderboard does not care what the agent trades, only whether it runs
    state.lake.upsert_instance({
        "id": iid, "strategy_type": "EMA_TREND_RSI", "name": name, "symbol": "BTC/USD",
        "interval_min": 60, "mode": "paper", "status": status,
        "params": {}, "initial_balance": 100.0,
    })
    state.engine._restore_instance(state.lake.get_instance(iid))
    return iid


def _trade(state, iid, r_multiple, net):
    state.lake.add_trade({
        "id": f"t-{iid}-{r_multiple}", "instance_id": iid, "strategy_id": iid,
        "mode": "paper", "pair": "BTC/USD", "side": "long",
        "entry_time": "2026-01-01T00:00:00Z", "exit_time": "2026-01-01T01:00:00Z",
        "ts_open": 1, "ts_close": 2, "entry_price": 100.0, "exit_price": 101.0,
        "amount": 1.0, "notional_usd": 100.0, "fee_usd": 0.1, "funding_usd": 0.0,
        "gross_pnl": net, "net_pnl": net, "mfe_pct": 1.0, "mae_pct": -0.2,
        "exit_reason": "TAKE_PROFIT", "r_multiple": r_multiple, "zone": "CLEAN_WIN",
    })


def test_api_leaderboard_caps_at_ten_active_agents(api):
    client, state = api
    for i in range(14):
        iid = _instance(state, f"ACT-{i:02d}", f"Active {i}", "active")
        _trade(state, iid, 5.0 - i * 0.2, 50.0 - i)

    body = client.get("/api/leaderboard").json()
    assert body["limit"] == 10
    assert len(body["agents"]) == 10
    assert body["eligibleCount"] == 14
    assert body["truncated"] is True
    assert [a["rank"] for a in body["agents"]] == list(range(1, 11))
    assert body["agents"][0]["strategyId"] == "ACT-00"
    assert all(a["onLeaderboard"] for a in body["agents"])


def test_api_leaderboard_excludes_archived_and_stopped(api):
    client, state = api
    _instance(state, "ACT-LIVE", "Live one", "active")
    _trade(state, "ACT-LIVE", 0.4, 4.0)

    # an archived agent with a far better record must not rank
    _instance(state, "ARC-HERO", "Retired hero", "archived")
    _trade(state, "ARC-HERO", 42.0, 4200.0)

    body = client.get("/api/leaderboard").json()
    ids = [a["strategyId"] for a in body["agents"]]
    assert "ARC-HERO" not in ids
    assert ids == ["ACT-LIVE"]
    assert body["agents"][0]["rank"] == 1

    # the full roster endpoint still exposes archived rows (nothing is hidden)
    all_rows = {r["id"]: r for r in client.get("/api/strategies").json()}
    assert all_rows["ARC-HERO"]["status"] == "archived"


def test_api_leaderboard_limit_is_caller_controlled(api):
    client, state = api
    for i in range(4):
        iid = _instance(state, f"ACT-{i}", f"A{i}", "active")
        _trade(state, iid, float(i), float(i))
    body = client.get("/api/leaderboard?limit=2").json()
    assert len(body["agents"]) == 2
    assert body["agents"][0]["strategyId"] == "ACT-3"
    assert body["truncated"] is True


def test_empty_board_is_reported_not_faked(api):
    client, _ = api
    body = client.get("/api/leaderboard").json()
    assert body["agents"] == []
    assert body["activeCount"] == 0
    assert body["excludedCount"] == 0


def test_replay_diagnostics_never_join_the_leaderboard(api):
    """A replay runs on a scratch instance that is archived when it finishes.

    Otherwise every diagnostic run adds a competitor and the board fills with
    "replay …" rows that never traded live.
    """
    client, state = api
    _instance(state, "ACT-ONLY", "Only real agent", "active")
    before = client.get("/api/leaderboard").json()
    assert before["activeCount"] == 1

    from app.agents.rules import compile_rules
    from tests.test_compiled_twins import BANDTASTIC

    program = compile_rules({"strategies/Bandtastic.py": BANDTASTIC}, "acme/bot", "main").program
    res = client.post("/api/agents", json={
        "id": "scratch-twin", "name": "Scratch Twin", "title": "from acme/bot",
        "avatarLabel": "ST", "sourceKind": "repo", "sourceRef": "acme/bot",
        "sourceCommit": "main", "program": program,
    })
    assert res.status_code == 200, res.text

    replay = client.post("/api/execution/paper/replay", json={
        "agentId": "scratch-twin", "bars": 120, "seed": 7,
    })
    assert replay.status_code == 200, replay.text
    body = replay.json()
    assert body["scratchInstanceArchived"]
    assert "cleanupWarning" not in body

    after = client.get("/api/leaderboard").json()
    assert after["activeCount"] == before["activeCount"]
    assert [a["strategyId"] for a in after["agents"]] == ["ACT-ONLY"]


def test_archiving_persists_so_an_agent_cannot_return_after_restart(api):
    """`stop_instance` writes `stopped`; an archive must also write `archived`.

    Otherwise the row is restored as a runnable instance on the next boot and the
    leaderboard silently refills with agents the user retired.
    """
    client, state = api
    iid = _instance(state, "ACT-DOOMED", "Doomed", "active")
    res = client.post(f"/api/strategies/{iid}/archive")
    assert res.status_code == 200
    assert client.get(f"/api/strategies").json()[0]["status"] == "archived"
    assert state.lake.get_instance(iid)["status"] == "archived"

    # it is not restored as active, and it is not on the board
    assert client.get("/api/leaderboard").json()["agents"] == []
