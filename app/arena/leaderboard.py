"""The leaderboard evaluation, in one place.

Review findings this module fixes (all were real, all were reachable):

1. **`maxDrawdown` was hardcoded `0.0`** in the queue row, so a strategy that
   bled every trade still displayed a zero drawdown.
2. **`realizedR` collapsed two different facts into one**: "no closed trades"
   and "closed trades whose R is exactly 0" both produced a rank key of 0.0
   while, for the UI, only one of them was `None`. A never-traded agent could
   therefore outrank a traded one with a genuinely negative R, and the order
   depended on which comparison ran.
3. **Realized R was the whole ranking basis.** R is leverage- and size-blind and
   undefined for trade-less agents; tie-breakers on raw USD PnL then compared
   agents with different budgets. Ranking now uses a documented composite.
4. **`profitFactor` was skipped** (`sum(losses) != 0`), so an agent with exactly
   one losing trade reported `pf = 0.0` and an all-winning agent reported `999`.

Ranking key (deterministic, documented, and exposed to the caller):

    score = realized_r                       # sample-size weighted
          + 0.15 * log1p(clamped profit factor)   (bounded bonus)
          - 0.50 * max_drawdown_pct            (penalise the ride)
    tie-breakers: score, then realized R, then net PnL *in R units* (net divided
    by the agent's own initial balance, so budgets are comparable), then win
    rate, then trade count, then id (stable).

Agents with no closed trades are ranked **below every agent that has traded**
and carry `sample: 0` — they are shown, never allowed to win an empty board.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from app.arena import naming

LEADERBOARD_LIMIT = 10


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------
@dataclass
class Metrics:
    trades: int = 0
    wins: int = 0
    losses: int = 0
    net_pnl: float = 0.0
    realized_r: Optional[float] = None
    win_rate: float = 0.0
    profit_factor: Optional[float] = None
    max_drawdown_usd: float = 0.0
    max_drawdown_pct: float = 0.0
    expectancy_usd: float = 0.0
    initial_balance: float = 0.0
    score: float = 0.0
    sample: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "netPnL": round(self.net_pnl, 4),
            "realizedR": None if self.realized_r is None else round(self.realized_r, 4),
            "winRate": round(self.win_rate, 2),
            "profitFactor": None if self.profit_factor is None else round(self.profit_factor, 4),
            "maxDrawdownUSD": round(self.max_drawdown_usd, 4),
            "maxDrawdownPercent": round(self.max_drawdown_pct, 4),
            "expectancyUSD": round(self.expectancy_usd, 4),
            # -inf is a valid internal sentinel but NOT valid JSON: expose null
            "score": None if math.isinf(self.score) else round(self.score, 4),
            "sample": self.sample,
        }


def _net(trade: Dict[str, Any]) -> float:
    return float(trade.get("net_pnl") or 0.0)


def _r(trade: Dict[str, Any]) -> Optional[float]:
    value = trade.get("r_multiple")
    return float(value) if isinstance(value, (int, float)) else None


def compute_metrics(trades: Sequence[Dict[str, Any]], initial_balance: float = 0.0) -> Metrics:
    """Full, honest stats for one agent. No constants, no default-to-zero lies."""
    ordered = sorted(trades, key=lambda t: (t.get("ts_close") or 0, t.get("id") or ""))
    nets = [_net(t) for t in ordered]
    r_values = [r for r in (_r(t) for t in ordered) if r is not None]

    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    flat = [x for x in nets if x == 0]

    # profit factor: gross win / gross loss. All-wins => None (infinity, not 999),
    # no-wins => 0.0. `sum(losses) != 0` was the bug that reported 0.0 for a
    # single losing trade.
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        profit_factor: Optional[float] = gross_win / gross_loss
    elif gross_win > 0:
        profit_factor = None
    else:
        profit_factor = 0.0

    equity = initial_balance or 0.0
    peak = equity
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        dd = peak - equity
        if dd > max_dd_usd:
            max_dd_usd = dd
            base = peak if peak else (initial_balance or 0.0)
            max_dd_pct = (100.0 * dd / base) if base else 0.0

    realized_r = sum(r_values) if r_values else None
    n = len(nets)
    m = Metrics(
        trades=n,
        wins=len(wins),
        losses=len(losses),
        net_pnl=sum(nets),
        realized_r=realized_r,
        win_rate=(100.0 * len(wins) / n) if n else 0.0,
        profit_factor=profit_factor,
        max_drawdown_usd=max_dd_usd,
        max_drawdown_pct=max_dd_pct,
        expectancy_usd=(sum(nets) / n) if n else 0.0,
        initial_balance=initial_balance or 0.0,
        sample=n - len(flat),
    )
    m.score = score_of(m)
    return m


def queue_metrics(trades: Sequence[Dict[str, Any]], initial_balance: float = 0.0) -> Dict[str, Any]:
    """Stats for a queue-matrix row — same math as the board, no constants."""
    return compute_metrics(trades, initial_balance).as_dict()


def score_of(m: Metrics) -> float:
    """Documented composite score. Higher is better; trade-less agents score -inf."""
    if m.trades == 0 or m.realized_r is None:
        return float("-inf")
    # a 5-trade fluke should not beat a 60-trade grind on equal R: shrink toward
    # zero with a sample-size factor (Kelly-flavoured, bounded, monotone)
    confidence = m.sample / (m.sample + 5.0)
    base = m.realized_r * confidence
    pf = m.profit_factor
    pf_bonus = 0.0 if pf is None else 0.15 * math.log1p(min(max(pf, 0.0), 10.0))
    dd_penalty = 0.50 * min(m.max_drawdown_pct, 100.0)
    return base + pf_bonus - dd_penalty


def rank_key(m: Metrics, row: Dict[str, Any]) -> tuple:
    """Total order. Trade-less agents always sort last; ties resolve stably."""
    has_sample = m.trades > 0 and m.realized_r is not None
    balance = m.initial_balance or 0.0
    pnl_in_r = (m.net_pnl / balance) if balance else 0.0
    return (
        1 if has_sample else 0,
        m.score if has_sample else float("-inf"),
        m.realized_r if (has_sample and m.realized_r is not None) else float("-inf"),
        pnl_in_r,
        m.win_rate,
        m.trades,
        str(row.get("strategyId") or row.get("id") or ""),
    )


# ---------------------------------------------------------------------------
# the board
# ---------------------------------------------------------------------------
@dataclass
class Entry:
    row: Dict[str, Any]
    metrics: Metrics
    rank: int = 0
    on_board: bool = False

    def key(self) -> tuple:
        return rank_key(self.metrics, self.row)

    def score_value(self) -> Optional[float]:
        return None if math.isinf(self.metrics.score) else round(self.metrics.score, 4)


def build_board(instances: Sequence[Dict[str, Any]],
                trades_by_instance: Dict[str, Sequence[Dict[str, Any]]],
                view_fn,
                limit: int = LEADERBOARD_LIMIT,
                name_fn=None) -> List[Entry]:
    """Rank instances and cut to ``limit``. `view_fn` shapes a row (API layer)."""
    entries: List[Entry] = []
    for inst in instances:
        trades = list(trades_by_instance.get(inst["id"], []))
        balance = float(inst.get("initial_balance") or 0.0)
        m = compute_metrics(trades, balance)
        row = view_fn(inst, trades)
        row.update(m.as_dict())
        entries.append(Entry(row=row, metrics=m))

    entries.sort(key=Entry.key, reverse=True)
    for idx, entry in enumerate(entries):
        entry.rank = idx + 1
        entry.on_board = idx < limit
        entry.row["rank"] = entry.rank
        entry.row["onLeaderboard"] = entry.on_board
        entry.row["rankedBy"] = (
            "sample-weighted realizedR + profit-factor bonus - drawdown penalty"
        )
    if name_fn is not None:
        name_fn(entries)
    return entries


def apply_names(entries: Sequence[Entry], mint) -> None:
    """Give every agent that first reaches the board a permanent name.

    `mint(entry) -> name` is responsible for persistence. The headline replaces
    the display name only for ranked agents; `strategyName` (the underlying
    record) is always preserved next to it.
    """
    for entry in entries:
        if not entry.on_board:
            continue
        minted = mint(entry)
        if minted:
            entry.row["rankedName"] = minted
            entry.row["rankedNameAt"] = entry.row.get("rankedNameAt")


def mint_names(entries: Sequence[Entry], lake, limit: int = LEADERBOARD_LIMIT,
               require_sample: bool = True) -> None:
    """Assign stable shounen names to first-time board entrants (persisted).

    A name is earned, not decorative: by default the agent must have at least one
    closed trade. An agent that has never traded is shown under its raw strategy
    name with an `unproven` marker, and receives its name the moment it qualifies
    with a real ledger record. Otherwise the board fills with epic titles for
    bots that have done nothing, which is exactly the substance-free pattern this
    project forbids.
    """
    taken = list(lake.ranked_names())
    for entry in entries:
        if not entry.on_board:
            continue
        if require_sample and entry.metrics.trades == 0:
            # self-healing: a name minted before this rule existed is not earned,
            # so it is dropped here and re-minted on the agent's first real trade
            record = lake.get_instance(entry.row["strategyId"]) or {}
            if record.get("ranked_name"):
                lake.clear_ranked_name(entry.row["strategyId"])
            entry.row["rankedName"] = None
            entry.row["displayName"] = entry.row.get("strategyName")
            entry.row["unproven"] = True
            continue
        entry.row["unproven"] = False
        record = lake.get_instance(entry.row["strategyId"]) or {}
        existing = record.get("ranked_name")
        if existing:
            entry.row["rankedName"] = existing
            entry.row["rankedNameAt"] = record.get("ranked_name_at")
            entry.row["rankedRankFirst"] = record.get("ranked_rank")
            continue
        agent = {
            "id": entry.row["strategyId"],
            "strategyType": entry.row.get("strategyType"),
            "realizedR": entry.metrics.realized_r,
            "profitFactor": entry.metrics.profit_factor,
        }
        name = naming.generate_name(agent, entry.rank, taken)
        lake.set_ranked_name(entry.row["strategyId"], name, entry.rank)
        taken.append(name)
        entry.row["rankedName"] = name
        entry.row["rankedRankFirst"] = entry.rank
        entry.row["rankedNameMinted"] = True


def board_summary(entries: Sequence[Entry], limit: int, active: int) -> Dict[str, Any]:
    return {
        "limit": limit,
        "activeCount": active,
        "eligibleCount": sum(1 for e in entries if e.metrics.trades > 0),
        "excludedCount": max(0, active - len(entries)),
        "truncated": len(entries) > limit,
        "tradedCount": sum(1 for e in entries if e.metrics.trades > 0),
        "untradedCount": sum(1 for e in entries if e.metrics.trades == 0),
        "rankedBy": "sample-weighted realizedR + profit-factor bonus - drawdown penalty",
        "tieBreakers": ["realizedR", "netPnL/initialBalance", "winRate", "trades", "id"],
    }
