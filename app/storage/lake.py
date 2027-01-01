# instances.code stores user source. update_instance_columns writes only the named fields and never status.
"""
Real DuckDB-backed data lake.

Tables:
  candles(symbol, interval_min, ts, open, high, low, close, volume)
  instances(id, strategy_type, name, symbol, interval_min, mode, status, params_json, ...)
  trades(id, instance_id, strategy_id, mode, pair, side, entry/exit times+prices,
         amount, notional, fees, funding, gross/net pnl, MFE/MAE, zone, r_multiple)
  vault_ledger(entry_id, timestamp, strategy_id, type, amount_usd, balance_snapshot)  # blueprint v1.2.0
  state_machine(instance_id, status, base_budget_usd, current_budget_usd, ...)        # M8
  events(id, ts, level, module, message, strategy_id)
  paper_accounts(mode, balance_usd, updated_at)

Everything is real persistence — no in-memory pretend state.

A cross-book flatten records the quantity closed on both legs together. That
quantity is the full open quantity, or the same shortfall on both legs and
never more than half the open quantity. The residual open quantity is the
original open minus those closes. A zero close is not stored. This store does
not pick a pair, invent a lot step, or send a live order. The paper worker
flattens only when the open gap is at or under 0.0031.
"""
from __future__ import annotations

import json
import threading
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

import duckdb
import pyarrow as pa


def _iso_ts(value: Any) -> Optional[str]:
    """Serialize DuckDB candle ts (unix seconds, ms, or ISO text) for the dashboard."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        n = float(value)
    except (TypeError, ValueError):
        return str(value)
    if n <= 0:
        return None
    if n > 1e12:
        n = n / 1000.0
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(n)))


SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    symbol VARCHAR, interval_min INTEGER, ts BIGINT,
    open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE,
    PRIMARY KEY (symbol, interval_min, ts)
);
CREATE TABLE IF NOT EXISTS instances (
    id VARCHAR PRIMARY KEY,
    strategy_type VARCHAR, name VARCHAR, symbol VARCHAR,
    interval_min INTEGER, mode VARCHAR, status VARCHAR,
    params_json VARCHAR, created_at BIGINT, stopped_at BIGINT,
    stop_reason VARCHAR, initial_balance DOUBLE, genome_source VARCHAR,
    description VARCHAR,
    ranked_name VARCHAR,
    ranked_name_at BIGINT,
    ranked_rank INTEGER
);
CREATE TABLE IF NOT EXISTS trades (
    id VARCHAR PRIMARY KEY,
    instance_id VARCHAR, strategy_id VARCHAR, mode VARCHAR, pair VARCHAR,
    side VARCHAR, entry_time VARCHAR, exit_time VARCHAR,
    ts_open BIGINT, ts_close BIGINT,
    entry_price DOUBLE, exit_price DOUBLE, amount DOUBLE, notional_usd DOUBLE,
    fee_usd DOUBLE, funding_usd DOUBLE,
    gross_pnl DOUBLE, net_pnl DOUBLE, mfe_pct DOUBLE, mae_pct DOUBLE,
    exit_reason VARCHAR, r_multiple DOUBLE, zone VARCHAR,
    strategy_version VARCHAR
);
CREATE TABLE IF NOT EXISTS vault_ledger (
    entry_id VARCHAR PRIMARY KEY,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    strategy_id VARCHAR, type VARCHAR,
    amount_usd DOUBLE, balance_snapshot DOUBLE
);
CREATE TABLE IF NOT EXISTS state_machine (
    instance_id VARCHAR PRIMARY KEY,
    status VARCHAR, base_budget_usd DOUBLE, current_budget_usd DOUBLE,
    consecutive_losses INTEGER, budget_multiplier DOUBLE, updated_at BIGINT,
    consecutive_low_pf_days INTEGER DEFAULT 0,
    shadow_trades_count INTEGER DEFAULT 0,
    shadow_wins INTEGER DEFAULT 0,
    last_eod_date VARCHAR,
    quarantined_at BIGINT,
    last_recalibrated_at BIGINT,
    retired_at BIGINT
);
CREATE TABLE IF NOT EXISTS strategy_budgets (
    strategy_id VARCHAR PRIMARY KEY,
    status VARCHAR,
    base_budget_usd DOUBLE,
    current_budget_usd DOUBLE,
    budget_multiplier DOUBLE,
    consecutive_losses INTEGER,
    consecutive_low_pf_days INTEGER,
    total_swept_usd DOUBLE,
    last_eod_date VARCHAR,
    quarantined_at BIGINT,
    last_recalibrated_at BIGINT,
    retired_at BIGINT,
    updated_at BIGINT
);
CREATE TABLE IF NOT EXISTS leaderboard_snapshots (
    id VARCHAR PRIMARY KEY,
    ts BIGINT,
    instance_id VARCHAR,
    rank INTEGER,
    score DOUBLE,
    realized_r DOUBLE,
    net_pnl DOUBLE,
    trades INTEGER,
    ranked_name VARCHAR,
    reason VARCHAR
);
CREATE TABLE IF NOT EXISTS events (
    id BIGINT, ts BIGINT, level VARCHAR, module VARCHAR, message VARCHAR, strategy_id VARCHAR
);
CREATE TABLE IF NOT EXISTS order_tickets (
    id VARCHAR PRIMARY KEY,
    instance_id VARCHAR, created_at BIGINT, mode VARCHAR, pair VARCHAR,
    action VARCHAR, side VARCHAR, ordertype VARCHAR,
    volume DOUBLE, price DOUBLE, notional_usd DOUBLE,
    ok BOOLEAN, errors_json VARCHAR, warnings_json VARCHAR,
    wire_json VARCHAR, pair_spec_source VARCHAR
);
CREATE TABLE IF NOT EXISTS paper_accounts (
    mode VARCHAR PRIMARY KEY, balance_usd DOUBLE, updated_at BIGINT
);
CREATE TABLE IF NOT EXISTS propfirm_validations (
    validation_id VARCHAR PRIMARY KEY, strategy_name VARCHAR, challenge_name VARCHAR,
    badge VARCHAR, metrics_json VARCHAR, rules_json VARCHAR, params_json VARCHAR,
    trades_json VARCHAR, created_at BIGINT
);
CREATE TABLE IF NOT EXISTS propfirm_paper_challenges (
    challenge_id VARCHAR PRIMARY KEY, validation_id VARCHAR, status VARCHAR,
    state_json VARCHAR, updated_at BIGINT
);
-- Agent personas (the "soul" of a Battle Arena agent) -----------------------
CREATE TABLE IF NOT EXISTS agents (
    id VARCHAR PRIMARY KEY,
    name VARCHAR, title VARCHAR, strategy_type VARCHAR,
    strategy_params_json VARCHAR,
    avatar_label VARCHAR, color VARCHAR, symbol VARCHAR,
    backstory VARCHAR, voice VARCHAR, personality_json VARCHAR,
    source_kind VARCHAR, source_ref VARCHAR, source_commit VARCHAR,
    extraction_json VARCHAR, program_json VARCHAR,
    created_at BIGINT, updated_at BIGINT, archived BOOLEAN
);
CREATE TABLE IF NOT EXISTS agent_instances (
    agent_id VARCHAR, instance_id VARCHAR,
    linked_at BIGINT,
    PRIMARY KEY (agent_id, instance_id)
);
CREATE TABLE IF NOT EXISTS effect_dedup (
    effect_hash VARCHAR PRIMARY KEY,
    instance_id VARCHAR,
    symbol VARCHAR,
    action VARCHAR,
    payload_json VARCHAR,
    created_at BIGINT
);
CREATE TABLE IF NOT EXISTS academy_findings (
    id VARCHAR PRIMARY KEY,
    instance_id VARCHAR,
    strategy_version VARCHAR,
    strategy_type VARCHAR,
    params_json VARCHAR,
    trade_ids_json VARCHAR,
    drill_ids_json VARCHAR,
    created_at BIGINT,
    data_source VARCHAR,
    candle_from BIGINT,
    candle_to BIGINT,
    candle_count INTEGER,
    evidence_json VARCHAR,
    proposed_params_json VARCHAR,
    confidence VARCHAR,
    limitations VARCHAR,
    validation_status VARCHAR,
    challenger_id VARCHAR,
    comparison_json VARCHAR
);
CREATE TABLE IF NOT EXISTS academy_drill_runs (
    id VARCHAR PRIMARY KEY,
    drill_id VARCHAR,
    instance_id VARCHAR,
    created_at BIGINT,
    status VARCHAR,
    score INTEGER,
    detail VARCHAR,
    data_source VARCHAR
);
"""


def _decode_effect_payload(payload_json: str) -> Dict[str, Any]:
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError("corrupt cross-book effect payload") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("corrupt cross-book effect payload")
    return payload


def _effect_base_qty(payload: Dict[str, Any]) -> Decimal:
    raw = payload.get("base_qty")
    if isinstance(raw, bool) or raw is None:
        raise RuntimeError("cross-book effect base quantity is missing")
    try:
        number = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise RuntimeError("cross-book effect base quantity is unreadable") from exc
    if not number.is_finite() or number <= 0:
        raise RuntimeError("cross-book effect base quantity is not positive")
    return number


class DataLake:
    def _migrate(self) -> None:
        """Additive, idempotent migrations for lakes created by older versions."""
        def columns(table: str) -> set:
            # DESCRIBE returns (column_name, column_type, ...) — reliable across versions
            return {row[0] for row in self._conn.execute(f"DESCRIBE {table}").fetchall()}

        if "program_json" not in columns("instances"):
            self._conn.execute("ALTER TABLE instances ADD COLUMN program_json VARCHAR")
        if "code" not in columns("instances"):
            self._conn.execute("ALTER TABLE instances ADD COLUMN code VARCHAR")
        if "program_json" not in columns("agents"):
            self._conn.execute("ALTER TABLE agents ADD COLUMN program_json VARCHAR")
        inst_cols = columns("instances")
        for col, ddl in (
            ("ranked_name", "VARCHAR"),
            ("ranked_name_at", "BIGINT"),
            ("ranked_rank", "INTEGER"),
        ):
            if col not in inst_cols:
                # the leaderboard name is minted once and never re-rolled
                self._conn.execute(f"ALTER TABLE instances ADD COLUMN {col} {ddl}")
        sm_cols = columns("state_machine")
        for col, ddl in (
            ("consecutive_low_pf_days", "INTEGER DEFAULT 0"),
            ("shadow_trades_count", "INTEGER DEFAULT 0"),
            ("shadow_wins", "INTEGER DEFAULT 0"),
            ("last_eod_date", "VARCHAR"),
            ("quarantined_at", "BIGINT"),
            ("last_recalibrated_at", "BIGINT"),
            ("retired_at", "BIGINT"),
        ):
            if col not in sm_cols:
                self._conn.execute(f"ALTER TABLE state_machine ADD COLUMN {col} {ddl}")
        if "strategy_version" not in columns("trades"):
            self._conn.execute("ALTER TABLE trades ADD COLUMN strategy_version VARCHAR")

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = duckdb.connect(path)
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                self._conn.execute(stmt)
        self._migrate()
        self._event_seq = self._next_event_id()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save_prop_validation(self, record: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO propfirm_validations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [record["validation_id"], record["strategy_name"], record["challenge_name"], record["badge"],
                 json.dumps(record["metrics"], separators=(",", ":")),
                 json.dumps(record["rules"], separators=(",", ":")),
                 json.dumps(record["params"], separators=(",", ":")),
                 json.dumps(record["trades"], separators=(",", ":")), record["created_at"]],
            )

    def list_prop_validations(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT validation_id, strategy_name, challenge_name, badge, metrics_json, rules_json, params_json, created_at FROM propfirm_validations ORDER BY created_at DESC"
            ).fetchall()
        return [{"validationId": r[0], "strategyName": r[1], "challengeName": r[2], "badge": r[3],
                 "metrics": json.loads(r[4]), "rules": json.loads(r[5]), "params": json.loads(r[6]), "createdAt": r[7]} for r in rows]

    def _prop_challenge_row(self, running_only: bool) -> Optional[Dict[str, Any]]:
        query = "SELECT challenge_id, validation_id, state_json, updated_at FROM propfirm_paper_challenges"
        if running_only:
            query += " WHERE status='running'"
        query += " ORDER BY updated_at DESC LIMIT 1"
        with self._lock:
            row = self._conn.execute(query).fetchone()
        if not row:
            return None
        return {"challengeId": row[0], "validationId": row[1], "state": json.loads(row[2]), "updatedAt": row[3]}

    def get_active_prop_challenge(self) -> Optional[Dict[str, Any]]:
        return self._prop_challenge_row(running_only=True)

    def get_latest_prop_challenge(self) -> Optional[Dict[str, Any]]:
        return self._prop_challenge_row(running_only=False)

    def save_prop_paper_challenge(self, challenge_id: str, validation_id: str, state: Dict[str, Any], status: str = "running") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO propfirm_paper_challenges VALUES (?, ?, ?, ?, ?)",
                [challenge_id, validation_id, status, json.dumps(state, separators=(",", ":")), int(time.time())],
            )

    def get_prop_validation(self, validation_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT validation_id, strategy_name, challenge_name, badge, metrics_json, rules_json, params_json, trades_json, created_at FROM propfirm_validations WHERE validation_id=?",
                [validation_id],
            ).fetchone()
        if not row:
            return None
        return {"validationId": row[0], "strategyName": row[1], "challengeName": row[2], "badge": row[3],
                "metrics": json.loads(row[4]), "rules": json.loads(row[5]), "params": json.loads(row[6]),
                "trades": json.loads(row[7]), "createdAt": row[8]}

    # ------------------------------------------------------------------ candles
    def upsert_candles(self, symbol: str, interval_min: int, rows: List[Dict[str, Any]]) -> int:
        """rows: {time (epoch s), open, high, low, close, volume}."""
        if not rows:
            return 0
        table = pa.Table.from_pylist([
            {
                "symbol": symbol,
                "interval_min": int(interval_min),
                "ts": int(r["time"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r.get("volume", 0.0)),
            }
            for r in rows
        ])
        with self._lock:
            # A cursor is required: fetchone() elsewhere can leave this connection
            # with an unfinished result, and register() refuses to run in that state.
            cur = self._conn.cursor()
            try:
                cur.register("_candle_upsert", table)
                cur.execute(
                    "INSERT OR REPLACE INTO candles SELECT symbol, interval_min, ts, open, high, low, close, volume FROM _candle_upsert"
                ).fetchall()
            finally:
                cur.close()
        return len(rows)

    def fetch_candles(self, symbol: str, interval_min: int, limit: int = 1000, since_ts: Optional[int] = None) -> List[Dict[str, Any]]:
        q = "SELECT ts, open, high, low, close, volume FROM candles WHERE symbol=? AND interval_min=?"
        args: list = [symbol, interval_min]
        if since_ts:
            q += " AND ts >= ?"
            args.append(since_ts)
        q += " ORDER BY ts ASC"
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        if len(rows) > limit:
            rows = rows[-limit:]
        return [{"time": int(r[0]), "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]), "volume": float(r[5])} for r in rows]

    # ---------------------------------------------------------------- instances
    def upsert_instance(self, inst: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                # explicit column list: positional INSERTs silently corrupt rows
                # as soon as a migration appends a column
                """INSERT OR REPLACE INTO instances
                   (id, strategy_type, name, symbol, interval_min, mode, status,
                    params_json, created_at, stopped_at, stop_reason, initial_balance,
                    genome_source, description, program_json,
                    ranked_name, ranked_name_at, ranked_rank, code)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    inst["id"], inst.get("strategy_type", ""), inst.get("name", ""), inst.get("symbol", ""),
                    int(inst.get("interval_min") or 15), inst.get("mode", "paper"), inst.get("status", "active"),
                    json.dumps(inst.get("params", {})), int(inst.get("created_at") or time.time() * 1000),
                    int(inst.get("stopped_at") or 0) or None, inst.get("stop_reason"),
                    float(inst.get("initial_balance") or 0.0), inst.get("genome_source"),
                    inst.get("description", ""),
                    json.dumps(inst["program"]) if inst.get("program") else None,
                    # a minted leaderboard name is permanent once assigned
                    inst.get("ranked_name"), inst.get("ranked_name_at"),
                    inst.get("ranked_rank"),
                    inst.get("code"),
                ],
            )

    # Columns a strategy edit may change. status is intentionally absent: a stale
    # snapshot must not roll a resumed worker back to paused.
    _INSTANCE_EDIT_COLUMNS = {
        "name": "name",
        "symbol": "symbol",
        "interval_min": "interval_min",
        "mode": "mode",
        "description": "description",
        "code": "code",
        "params": "params_json",
    }

    def update_instance_columns(self, instance_id: str, changes: Dict[str, Any]) -> None:
        """UPDATE only the columns in `changes`. Unknown keys raise."""
        if not changes:
            return
        assignments: List[str] = []
        values: List[Any] = []
        for key, value in changes.items():
            column = self._INSTANCE_EDIT_COLUMNS.get(key)
            if column is None:
                raise ValueError(f"refusing to write instances column for {key!r}")
            if key == "params":
                value = json.dumps(value)
            assignments.append(f"{column}=?")
            values.append(value)
        values.append(instance_id)
        sql = "UPDATE instances SET " + ", ".join(assignments) + " WHERE id=?"
        with self._lock:
            self._conn.execute(sql, values)

    # ------------------------------------------------------------ order tickets
    def add_order_ticket(self, ticket_id: str, instance_id: str, mode: str,
                         summary: Dict[str, Any]) -> None:
        """Persist an order ticket, valid or blocked — paper and live alike."""
        intent = summary.get("intent") or {}
        tk = summary.get("ticket") or {}
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO order_tickets
                   (id, instance_id, created_at, mode, pair, action, side, ordertype,
                    volume, price, notional_usd, ok, errors_json, warnings_json,
                    wire_json, pair_spec_source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    ticket_id, instance_id, int(time.time() * 1000), mode, intent.get("symbol"),
                    intent.get("action"), tk.get("type"), tk.get("ordertype"),
                    float(tk.get("volume") or 0), float(tk.get("price") or 0),
                    float(tk.get("notionalUsd") or 0), bool(tk.get("ok")),
                    json.dumps(summary.get("blockers") or []),
                    json.dumps(summary.get("warnings") or []),
                    json.dumps(summary.get("wouldSign")) if summary.get("wouldSign") else None,
                    tk.get("pairSpecSource"),
                ],
            )

    def order_tickets_for(self, instance_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        q = "SELECT * FROM order_tickets"
        args: List[Any] = []
        if instance_id:
            q += " WHERE instance_id=?"
            args.append(instance_id)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        cols = ("id", "instance_id", "created_at", "mode", "pair", "action", "side", "ordertype",
                "volume", "price", "notional_usd", "ok", "errors_json", "warnings_json",
                "wire_json", "pair_spec_source")
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            d["errors"] = json.loads(d.pop("errors_json") or "[]")
            d["warnings"] = json.loads(d.pop("warnings_json") or "[]")
            raw = d.pop("wire_json", None)
            d["wireParams"] = json.loads(raw) if raw else None
            out.append(d)
        return out

    def get_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        rows = self._instance_rows("SELECT * FROM instances WHERE id=?", [instance_id])
        return rows[0] if rows else None

    def list_instances(self, include_stopped: bool = False) -> List[Dict[str, Any]]:
        q = "SELECT * FROM instances"
        if not include_stopped:
            q += " WHERE status IN ('active','paused')"
        return self._instance_rows(q + " ORDER BY created_at ASC")

    def set_ranked_name(self, instance_id: str, ranked_name: str, rank: int) -> None:
        """Persist the name minted on first leaderboard entry (write once)."""
        with self._lock:
            self._conn.execute(
                "UPDATE instances SET ranked_name=?, ranked_name_at=?, ranked_rank=? "
                "WHERE id=? AND (ranked_name IS NULL OR ranked_name='')",
                [ranked_name, int(time.time() * 1000), int(rank), instance_id],
            )

    def clear_ranked_name(self, instance_id: str) -> None:
        """Drop an unearned name (agent has no closed trade). Self-healing."""
        with self._lock:
            self._conn.execute(
                "UPDATE instances SET ranked_name=NULL, ranked_name_at=NULL, ranked_rank=NULL "
                "WHERE id=?",
                [instance_id],
            )

    def ranked_names(self) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ranked_name FROM instances WHERE ranked_name IS NOT NULL AND ranked_name<>''"
            ).fetchall()
        return [r[0] for r in rows]

    def delete_instance(self, instance_id: str) -> bool:
        """Remove an instance and everything scoped to it.

        `DELETE /api/strategies/{id}` used to only stop the in-memory engine
        instance, so the row (and its trades, state, ticket history and agent
        links) came back on the next list/restart — a delete that silently
        undeletes is worse than no delete at all.

        Trade history is deleted with it: an instance's ledger has no meaning
        once the instance it belongs to is gone, and leaving orphan rows would
        let a dead strategy keep feeding portfolio-wide aggregates.
        """
        if not self.get_instance(instance_id):
            return False
        with self._lock:
            for table in ("trades", "order_tickets", "state_machine", "agent_instances", "leaderboard_snapshots"):
                self._conn.execute(f"DELETE FROM {table} WHERE instance_id = ?", [instance_id])
            self._conn.execute("DELETE FROM strategy_budgets WHERE strategy_id = ?", [instance_id])
            self._conn.execute("DELETE FROM instances WHERE id = ?", [instance_id])
        return True

    def set_instance_status(self, instance_id: str, status: str, stop_reason: Optional[str] = None) -> None:
        stopped_at = int(time.time() * 1000) if status == "stopped" else None
        with self._lock:
            self._conn.execute(
                "UPDATE instances SET status=?, stopped_at=COALESCE(?, stopped_at), stop_reason=COALESCE(?, stop_reason) WHERE id=?",
                [status, stopped_at, stop_reason, instance_id],
            )

    _INSTANCE_TABLE = "instances"

    def _instance_columns(self) -> List[str]:
        """Column names in physical order (DESCRIBE is stable across DuckDB versions)."""
        with self._lock:
            return [r[0] for r in self._conn.execute(f"DESCRIBE {self._INSTANCE_TABLE}").fetchall()]

    def _instance_rows(self, query: str, args: Optional[list] = None) -> List[Dict[str, Any]]:
        """SELECT instances by name, never by position."""
        cols = self._instance_columns()
        with self._lock:
            rows = self._conn.execute(query, args or []).fetchall()
        return [self._row_to_instance(row, cols) for row in rows]

    @staticmethod
    def _row_to_instance(row, columns: Optional[List[str]] = None) -> Dict[str, Any]:
        # Read by NAME from the cursor, never by position: a migration that adds a
        # column would otherwise shift every field one slot and turn `program_json`
        # into `ranked_rank`, corrupting the record (found in review).
        if columns is not None:
            d = dict(zip(columns, row))
        elif hasattr(row, "keys"):  # pragma: no cover - duckdb returns tuples
            d = {k: row[k] for k in row.keys()}
        else:  # pragma: no cover - defensive fallback
            cols = ("id", "strategy_type", "name", "symbol", "interval_min", "mode", "status",
                    "params_json", "created_at", "stopped_at", "stop_reason", "initial_balance",
                    "genome_source", "description", "program_json", "ranked_name",
                    "ranked_name_at", "ranked_rank", "code")
            d = dict(zip(cols, row))
        d["params"] = json.loads(d.pop("params_json") or "{}")
        raw = d.pop("program_json", None)
        d["program"] = json.loads(raw) if raw else None
        stored_code = d.get("code")
        if stored_code is not None and not isinstance(stored_code, str):
            raise ValueError(
                f"instances.code must be a string or NULL, got {type(stored_code).__name__}"
            )
        d["code"] = stored_code
        return d

    # ------------------------------------------------------------------- trades
    def add_trade(self, t: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    t["id"], t.get("instance_id"), t.get("strategy_id"), t.get("mode"), t.get("pair"),
                    t.get("side"), t.get("entry_time"), t.get("exit_time"),
                    int(t.get("ts_open", 0)), int(t.get("ts_close", 0)),
                    float(t.get("entry_price", 0)), float(t.get("exit_price", 0)), float(t.get("amount", 0)),
                    float(t.get("notional_usd", 0)), float(t.get("fee_usd", 0)), float(t.get("funding_usd", 0)),
                    float(t.get("gross_pnl", 0)), float(t.get("net_pnl", 0)), float(t.get("mfe_pct", 0)),
                    float(t.get("mae_pct", 0)), t.get("exit_reason"), t.get("r_multiple"), t.get("zone"),
                    t.get("strategy_version"),
                ],
            )

    def trades_for(self, instance_id: Optional[str] = None, mode: Optional[str] = None, limit: int = 1000) -> List[Dict[str, Any]]:
        q = "SELECT id, instance_id, strategy_id, mode, pair, side, entry_time, exit_time, entry_price, exit_price, amount, notional_usd, fee_usd, funding_usd, gross_pnl, net_pnl, mfe_pct, mae_pct, exit_reason, r_multiple, zone, ts_open, ts_close, strategy_version FROM trades"
        where, args = [], []
        if instance_id:
            where.append("instance_id=?")
            args.append(instance_id)
        if mode:
            where.append("mode=?")
            args.append(mode)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY ts_close ASC"
        with self._lock:
            rows = self._conn.execute(q + f" LIMIT {int(limit)}", args).fetchall()
        cols = ("id", "instance_id", "strategy_id", "mode", "pair", "side", "entry_time", "exit_time", "entry_price", "exit_price", "amount", "notional_usd", "fee_usd", "funding_usd", "gross_pnl", "net_pnl", "mfe_pct", "mae_pct", "exit_reason", "r_multiple", "zone", "ts_open", "ts_close", "strategy_version")
        return [dict(zip(cols, r)) for r in rows]

    def show_candles(self, symbol: str, interval_min: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, open, high, low, close FROM candles WHERE symbol=? AND interval_min=? ORDER BY ts DESC LIMIT 64",
                [symbol, interval_min],
            ).fetchall()
        return [dict(zip(("time", "open", "high", "low", "close"), row)) for row in reversed(rows)]

    def show_closed(self, since_ms: int, pending: list[str]) -> list[dict]:
        """Bounded recent paper closes and exact Academy outcome matches."""
        fields = ("id", "instance_id", "pair", "side", "entry_price", "exit_price", "net_pnl", "exit_reason", "ts_open", "ts_close")
        projection = ", ".join(fields)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {projection} FROM trades WHERE mode='paper' AND ts_close>=? ORDER BY ts_close DESC LIMIT 256",
                [since_ms],
            ).fetchall()
            if pending:
                rows.extend(self._conn.execute(
                    f"SELECT {projection} FROM trades WHERE mode='paper' AND id IN (SELECT unnest(?))",
                    [pending],
                ).fetchall())
        return [dict(zip(fields, row)) for row in {row[0]: row for row in rows}.values()]

    # -------------------------------------------------------------------- vault
    def sweep_vault(self, entry_id: str, strategy_id: str, amount_usd: float, balance_snapshot: float, vtype: str = "PROFIT_SWEEP") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO vault_ledger VALUES (?, CURRENT_TIMESTAMP, ?, ?, ?, ?)",
                [entry_id, strategy_id, vtype, amount_usd, balance_snapshot],
            )
            # keep strategy_budgets.total_swept_usd synchronized with vault_ledger
            if self.get_strategy_budget(strategy_id):
                total_swept = self.vault_total_for(strategy_id)
                self._conn.execute(
                    "UPDATE strategy_budgets SET total_swept_usd=?, updated_at=? WHERE strategy_id=?",
                    [total_swept, int(time.time() * 1000), strategy_id],
                )

    def vault_total(self) -> float:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(SUM(amount_usd),0) FROM vault_ledger WHERE type='PROFIT_SWEEP'").fetchone()
        return float(row[0])

    def vault_total_for(self, strategy_id: str) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(amount_usd),0) FROM vault_ledger WHERE type='PROFIT_SWEEP' AND strategy_id=?",
                [strategy_id],
            ).fetchone()
        return float(row[0])

    def vault_entries(self, strategy_id: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        q = "SELECT entry_id, CAST(timestamp AS VARCHAR), strategy_id, type, amount_usd, balance_snapshot FROM vault_ledger"
        args: list = []
        if strategy_id:
            q += " WHERE strategy_id=?"
            args.append(strategy_id)
        q += " ORDER BY timestamp DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        cols = ("entry_id", "timestamp", "strategy_id", "type", "amount_usd", "balance_snapshot")
        return [dict(zip(cols, r)) for r in rows]

    # ------------------------------------------------------------------- state
    def upsert_state(
        self,
        instance_id: str,
        status: str,
        base_budget: float,
        current_budget: float,
        consecutive_losses: int,
        multiplier: float,
        *,
        consecutive_low_pf_days: int = 0,
        shadow_trades_count: int = 0,
        shadow_wins: int = 0,
        last_eod_date: Optional[str] = None,
        quarantined_at: Optional[int] = None,
        last_recalibrated_at: Optional[int] = None,
        retired_at: Optional[int] = None,
    ) -> None:
        now = int(time.time() * 1000)
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO state_machine
                   (instance_id, status, base_budget_usd, current_budget_usd,
                    consecutive_losses, budget_multiplier, updated_at,
                    consecutive_low_pf_days, shadow_trades_count, shadow_wins,
                    last_eod_date, quarantined_at, last_recalibrated_at, retired_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    instance_id, status, base_budget, current_budget,
                    consecutive_losses, multiplier, now,
                    int(consecutive_low_pf_days), int(shadow_trades_count), int(shadow_wins),
                    last_eod_date, quarantined_at, last_recalibrated_at, retired_at,
                ],
            )
            self.sync_strategy_budget(
                instance_id,
                status=status,
                base_budget=base_budget,
                current_budget=current_budget,
                multiplier=multiplier,
                consecutive_losses=consecutive_losses,
                consecutive_low_pf_days=consecutive_low_pf_days,
                last_eod_date=last_eod_date,
                quarantined_at=quarantined_at,
                last_recalibrated_at=last_recalibrated_at,
                retired_at=retired_at,
                updated_at=now,
            )

    def fetch_state(self, instance_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cols = [r[0] for r in self._conn.execute("DESCRIBE state_machine").fetchall()]
            row = self._conn.execute("SELECT * FROM state_machine WHERE instance_id=?", [instance_id]).fetchone()
        if not row:
            return None
        return dict(zip(cols, row))

    # -------------------------------------------------------- strategy_budgets
    def sync_strategy_budget(
        self,
        strategy_id: str,
        *,
        status: str,
        base_budget: float,
        current_budget: float,
        multiplier: float,
        consecutive_losses: int = 0,
        consecutive_low_pf_days: int = 0,
        last_eod_date: Optional[str] = None,
        quarantined_at: Optional[int] = None,
        last_recalibrated_at: Optional[int] = None,
        retired_at: Optional[int] = None,
        updated_at: Optional[int] = None,
    ) -> None:
        now = updated_at or int(time.time() * 1000)
        with self._lock:
            total_swept = self.vault_total_for(strategy_id)
            self._conn.execute(
                """INSERT OR REPLACE INTO strategy_budgets
                   (strategy_id, status, base_budget_usd, current_budget_usd,
                    budget_multiplier, consecutive_losses, consecutive_low_pf_days,
                    total_swept_usd, last_eod_date, quarantined_at,
                    last_recalibrated_at, retired_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    strategy_id, status, float(base_budget), float(current_budget),
                    float(multiplier), int(consecutive_losses), int(consecutive_low_pf_days),
                    float(total_swept), last_eod_date, quarantined_at,
                    last_recalibrated_at, retired_at, now,
                ],
            )

    def get_strategy_budget(self, strategy_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cols = [r[0] for r in self._conn.execute("DESCRIBE strategy_budgets").fetchall()]
            row = self._conn.execute("SELECT * FROM strategy_budgets WHERE strategy_id=?", [strategy_id]).fetchone()
        return dict(zip(cols, row)) if row else None

    def list_strategy_budgets(self) -> List[Dict[str, Any]]:
        with self._lock:
            cols = [r[0] for r in self._conn.execute("DESCRIBE strategy_budgets").fetchall()]
            rows = self._conn.execute("SELECT * FROM strategy_budgets ORDER BY updated_at DESC").fetchall()
        return [dict(zip(cols, r)) for r in rows]

    # -------------------------------------------------- leaderboard_snapshots
    def record_leaderboard_snapshot(
        self,
        instance_id: str,
        rank: int,
        score: Optional[float],
        realized_r: Optional[float],
        net_pnl: float,
        trades: int,
        ranked_name: Optional[str] = None,
        reason: str = "RANK_UPDATE",
    ) -> None:
        now = int(time.time() * 1000)
        snap_id = f"snap-{instance_id}-{now}-{rank}"
        with self._lock:
            self._conn.execute(
                """INSERT INTO leaderboard_snapshots
                   (id, ts, instance_id, rank, score, realized_r, net_pnl, trades, ranked_name, reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [snap_id, now, instance_id, int(rank), score, realized_r, float(net_pnl), int(trades), ranked_name, reason],
            )

    def leaderboard_history(self, instance_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        q = "SELECT id, ts, instance_id, rank, score, realized_r, net_pnl, trades, ranked_name, reason FROM leaderboard_snapshots"
        args: list = []
        if instance_id:
            q += " WHERE instance_id=?"
            args.append(instance_id)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        cols = ("id", "ts", "instance_id", "rank", "score", "realized_r", "net_pnl", "trades", "ranked_name", "reason")
        return [dict(zip(cols, r)) for r in rows]

    # ------------------------------------------------------------------ events
    def _next_event_id(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()
            return int(row[0]) + 1

    def log_event(self, level: str, module: str, message: str, strategy_id: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?)",
                [self._event_seq, int(time.time() * 1000), level, module, message[:2000], strategy_id],
            )
            self._event_seq += 1

    def recent_events(
        self,
        limit: int = 200,
        level: Optional[str] = None,
        module: Optional[str] = None,
        strategy_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        q = "SELECT id, ts, level, module, message, strategy_id FROM events"
        where, args = [], []
        if level:
            where.append("level=?")
            args.append(level)
        if module:
            where.append("module=?")
            args.append(module)
        if strategy_id:
            where.append("strategy_id=?")
            args.append(strategy_id)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [{"id": r[0], "ts": r[1], "level": r[2], "module": r[3], "message": r[4], "strategy_id": r[5]} for r in reversed(rows)]

    # ----------------------------------------------------------------- accounts
    def set_paper_balance(self, mode: str, balance: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO paper_accounts VALUES (?,?,?)", [mode, balance, int(time.time() * 1000)]
            )

    def get_paper_balance(self, mode: str) -> Optional[float]:
        with self._lock:
            row = self._conn.execute("SELECT balance_usd FROM paper_accounts WHERE mode=?", [mode]).fetchone()
        return float(row[0]) if row else None

    # ------------------------------------------------------------------ agents
    _AGENT_COLS = (
        "id", "name", "title", "strategy_type", "strategy_params_json",
        "avatar_label", "color", "symbol", "backstory", "voice",
        "personality_json", "source_kind", "source_ref", "source_commit",
        "extraction_json", "program_json", "created_at", "updated_at", "archived",
    )

    def _row_to_agent(self, row) -> Dict[str, Any]:
        d = dict(zip(self._AGENT_COLS, row))
        d["strategy_params"] = json.loads(d.pop("strategy_params_json") or "{}")
        d["personality"] = json.loads(d.pop("personality_json") or "{}")
        d["extraction"] = json.loads(d.pop("extraction_json") or "{}")
        raw_program = d.pop("program_json", None)
        d["program"] = json.loads(raw_program) if raw_program else None
        d["archived"] = bool(d.get("archived"))
        return d

    def upsert_agent(self, agent: Dict[str, Any]) -> Dict[str, Any]:
        now = int(time.time() * 1000)
        existing = self.get_agent(agent["id"]) or {}
        vals = {
            "id": agent["id"],
            "name": agent.get("name", agent["id"]),
            "title": agent.get("title", ""),
            "strategy_type": agent.get("strategy_type", ""),
            "strategy_params_json": json.dumps(agent.get("strategy_params", {})),
            "avatar_label": agent.get("avatar_label", "AG"),
            "color": agent.get("color", "#38bdf8"),
            "symbol": agent.get("symbol", ""),
            "backstory": agent.get("backstory", ""),
            "voice": agent.get("voice", ""),
            "personality_json": json.dumps(agent.get("personality", {})),
            "source_kind": agent.get("source_kind", "manual"),
            "source_ref": agent.get("source_ref", ""),
            "source_commit": agent.get("source_commit", ""),
            "extraction_json": json.dumps(agent.get("extraction", {})),
            "program_json": json.dumps(agent["program"]) if agent.get("program") else None,
            "created_at": existing.get("created_at") or agent.get("created_at") or now,
            "updated_at": now,
            "archived": bool(agent.get("archived", existing.get("archived", False))),
        }
        cols = list(vals.keys())
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO agents ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                [vals[c] for c in cols],
            )
        return self.get_agent(agent["id"])

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(f"SELECT {','.join(self._AGENT_COLS)} FROM agents WHERE id=?", [agent_id]).fetchone()
        return self._row_to_agent(row) if row else None

    def list_agents(self, include_archived: bool = False) -> List[Dict[str, Any]]:
        q = f"SELECT {','.join(self._AGENT_COLS)} FROM agents"
        if not include_archived:
            q += " WHERE archived = FALSE"
        with self._lock:
            rows = self._conn.execute(q + " ORDER BY created_at ASC").fetchall()
        return [self._row_to_agent(r) for r in rows]

    def archive_agent(self, agent_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE agents SET archived=TRUE, updated_at=? WHERE id=?", [int(time.time() * 1000), agent_id])

    def link_agent_instance(self, agent_id: str, instance_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO agent_instances VALUES (?,?,?)",
                [agent_id, instance_id, int(time.time() * 1000)],
            )

    def agent_instances(self, agent_id: str) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT instance_id FROM agent_instances WHERE agent_id=? ORDER BY linked_at ASC", [agent_id]
            ).fetchall()
        return [r[0] for r in rows]

    def agent_for_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {','.join('a.' + c for c in self._AGENT_COLS)} FROM agents a "
                "JOIN agent_instances ai ON ai.agent_id = a.id WHERE ai.instance_id=?",
                [instance_id],
            ).fetchone()
        return self._row_to_agent(row) if row else None

    # ----------------------------------------------------------- effect dedup
    def effect_exists(self, effect_hash: str) -> bool:
        with self._lock:
            return self._effect_exists_locked(effect_hash)

    def _effect_exists_locked(self, effect_hash: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM effect_dedup WHERE effect_hash=?", [effect_hash]).fetchone()
        return row is not None

    def claim_effect(self, effect_hash: str, instance_id: str, symbol: str, action: str, payload_json: str) -> bool:
        """Insert the effect once. False means this exact effect was already claimed."""
        with self._lock:
            if self._effect_exists_locked(effect_hash):
                return False
            self._conn.execute(
                "INSERT INTO effect_dedup VALUES (?,?,?,?,?,?)",
                [effect_hash, instance_id, symbol, action, payload_json, int(time.time() * 1000)],
            )
            return True

    def commit_cross_flatten(self, effect_hash: str, instance_id: str, symbol: str, payload_json: str, trade: Dict[str, Any]) -> bool:
        """Persist the flatten trade and its effect together. False if the effect was already claimed."""
        with self._lock:
            if self._effect_exists_locked(effect_hash):
                return False
            self.add_trade(trade)
            self._conn.execute(
                "INSERT INTO effect_dedup VALUES (?,?,?,?,?,?)",
                [effect_hash, instance_id, symbol, "flatten", payload_json, int(time.time() * 1000)],
            )
            return True

    def unflattened_cross_open(self, symbol: str) -> Optional[Dict[str, Any]]:
        """The single open cross for a symbol that still has quantity, or None.

        Each flatten base_qty is the quantity closed on both legs. The residual
        is the open quantity minus the sum of those closes. A flatten that
        covers the open quantity removes it. One leg is never stored alone.
        """
        with self._lock:
            opens = self._conn.execute(
                """SELECT effect_hash, instance_id, payload_json, created_at
                   FROM effect_dedup WHERE symbol=? AND action='open' ORDER BY created_at ASC""",
                [symbol],
            ).fetchall()
            flats = self._conn.execute(
                "SELECT payload_json FROM effect_dedup WHERE symbol=? AND action='flatten'",
                [symbol],
            ).fetchall()
        closed_by_open: Dict[str, Decimal] = {}
        for (payload_json,) in flats:
            payload = _decode_effect_payload(payload_json)
            opened = payload.get("opens_effect_hash")
            if not isinstance(opened, str) or not opened:
                raise RuntimeError(f"flatten effect for {symbol} does not name its open; entry refused")
            closed_by_open[opened] = closed_by_open.get(opened, Decimal("0")) + _effect_base_qty(payload)
        live = []
        for effect_hash, instance_id, payload_json, created_at in opens:
            payload = _decode_effect_payload(payload_json)
            original = _effect_base_qty(payload)
            closed = closed_by_open.get(effect_hash, Decimal("0"))
            if closed < 0 or closed > original:
                raise RuntimeError(f"flatten quantity exceeds open quantity for {symbol}; entry refused")
            if closed == original:
                continue
            remaining = original - closed
            if remaining <= 0:
                raise RuntimeError(f"flatten residual for {symbol} is not positive; entry refused")
            live.append(
                {
                    "effect_hash": effect_hash,
                    "instance_id": instance_id,
                    "payload": payload,
                    "created_at": int(created_at or 0),
                    "remaining_base_qty": format(remaining, "f"),
                }
            )
        if len(live) > 1:
            raise RuntimeError(f"multiple unflattened paper crosses for {symbol}; entry refused")
        if not live:
            return None
        return live[0]

    # ------------------------------------------------------------------ summary
    def summary(self) -> Dict[str, Any]:
        with self._lock:
            candle_rows = self._conn.execute(
                "SELECT symbol, interval_min, COUNT(*), MIN(ts), MAX(ts) FROM candles GROUP BY symbol, interval_min"
            ).fetchall()
            n_candles = sum(int(r[2]) for r in candle_rows)
            n_trades = int(self._conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0])
            n_instances = int(self._conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0])
            n_events = int(self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        file_size = 0
        try:
            file_size = __import__("os").path.getsize(self.path)
        except OSError:
            pass
        return {
            "totalParquetFiles": 0,
            "duckdbFileBytes": file_size,
            "totalSizeBytes": file_size,
            "total_size_mb": round(file_size / 1048576.0, 2),
            "totalRows": n_candles + n_trades + n_events,
            "total_rows": n_candles + n_trades + n_events,
            "totalCandles": n_candles,
            "totalTrades": n_trades,
            "totalInstances": n_instances,
            "symbols": [
                {
                    "symbol": r[0],
                    "intervalMin": int(r[1]),
                    "rows": int(r[2]),
                    "start_time": _iso_ts(r[3]),
                    "end_time": _iso_ts(r[4]),
                }
                for r in candle_rows
            ],
            "oldestTimestamp": _iso_ts(min((r[3] for r in candle_rows), default=None)),
            "newestTimestamp": _iso_ts(max((r[4] for r in candle_rows), default=None)),
            "status": "healthy",
        }

    # ------------------------------------------------------------------ parquet
    def export_candles_parquet(self, symbol: str, interval_min: int, out_path: str) -> int:
        from app.execution.StorageUtils import write_parquet_atomically

        rows = self.fetch_candles(symbol, interval_min, limit=10_000_000)
        if not rows:
            return 0
        table = pa.Table.from_pylist(
            [{"ts": r["time"], "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"], "volume": r["volume"]} for r in rows]
        )
        write_parquet_atomically(out_path, table)
        return len(rows)

    def save_academy_finding(self, record: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO academy_findings VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    record["id"], record.get("instance_id"), record.get("strategy_version"),
                    record.get("strategy_type"), json.dumps(record.get("params") or {}, separators=(",", ":")),
                    json.dumps(record.get("trade_ids") or [], separators=(",", ":")),
                    json.dumps(record.get("drill_ids") or [], separators=(",", ":")),
                    int(record.get("created_at") or 0), record.get("data_source"),
                    record.get("candle_from"), record.get("candle_to"), int(record.get("candle_count") or 0),
                    json.dumps(record.get("evidence") or {}, separators=(",", ":"), default=str),
                    json.dumps(record.get("proposed_params") or {}, separators=(",", ":")),
                    record.get("confidence"), record.get("limitations"), record.get("validation_status"),
                    record.get("challenger_id"),
                    json.dumps(record.get("comparison") or {}, separators=(",", ":"), default=str),
                ],
            )

    def academy_findings(self, instance_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        q = """SELECT id, instance_id, strategy_version, strategy_type, params_json, trade_ids_json,
                      drill_ids_json, created_at, data_source, candle_from, candle_to, candle_count,
                      evidence_json, proposed_params_json, confidence, limitations, validation_status,
                      challenger_id, comparison_json
               FROM academy_findings"""
        args: List[Any] = []
        if instance_id:
            q += " WHERE instance_id=?"
            args.append(instance_id)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        out = []
        for row in rows:
            out.append({
                "id": row[0],
                "instanceId": row[1],
                "strategyVersion": row[2],
                "strategyType": row[3],
                "params": json.loads(row[4] or "{}"),
                "tradeIds": json.loads(row[5] or "[]"),
                "drillIds": json.loads(row[6] or "[]"),
                "createdAt": row[7],
                "dataSource": row[8],
                "candleFrom": row[9],
                "candleTo": row[10],
                "candleCount": row[11],
                "evidence": json.loads(row[12] or "{}"),
                "proposedParams": json.loads(row[13] or "{}"),
                "confidence": row[14],
                "limitations": row[15],
                "validationStatus": row[16],
                "challengerId": row[17],
                "comparison": json.loads(row[18] or "{}"),
            })
        return out

    def save_academy_drill_run(self, record: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO academy_drill_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    record["id"], record.get("drill_id"), record.get("instance_id"),
                    int(record.get("created_at") or 0), record.get("status"),
                    int(record.get("score") or 0), record.get("detail"), record.get("data_source"),
                ],
            )

    def academy_drill_runs(self, drill_id: Optional[str] = None, instance_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        q = "SELECT id, drill_id, instance_id, created_at, status, score, detail, data_source FROM academy_drill_runs"
        where, args = [], []
        if drill_id:
            where.append("drill_id=?")
            args.append(drill_id)
        if instance_id:
            where.append("instance_id=?")
            args.append(instance_id)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [
            {
                "id": r[0], "drillId": r[1], "instanceId": r[2], "createdAt": r[3],
                "status": r[4], "score": r[5], "detail": r[6], "dataSource": r[7],
            }
            for r in rows
        ]

    def import_candles_parquet(self, symbol: str, interval_min: int, in_path: str) -> int:
        import pyarrow.parquet as pq

        t = pq.read_table(in_path)
        rows = t.to_pylist()
        return self.upsert_candles(symbol, interval_min, [{"time": r["ts"], "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"], "volume": r["volume"]} for r in rows])
