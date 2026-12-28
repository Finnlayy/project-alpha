"""Epic anime / shounen name forge for leaderboard rankers.

When an agent first earns a place on the leaderboard it stops being "Cut Test 3"
and becomes something a shounen narrator would shout. The name is minted **once**
and persisted, so an agent's identity never changes mid-season.

Design rules (deliberate, so this is not a random-word slot machine):

* **Deterministic.** The same agent id + rank always yields the same name. A
  restart, a re-render or a re-rank cannot rename anyone. There is no RNG and no
  network call.
* **Thematically derived.** The pool is chosen from the agent's *real*
  characteristics — realized R, trade count, profit factor, style, pair — so a
  mean-reversion bot on SOL does not get the same title as a trend bot on BTC.
* **Collision-safe.** Two agents on the same board never share a name; the
  generator walks its deterministic candidate sequence until it finds a free one.
* **Provenance preserved.** The original strategy name is kept; the ranked name
  is an additional field (`rankedName`), never an overwrite of the record.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence

# ---------------------------------------------------------------------------
# Word pools
# ---------------------------------------------------------------------------
PREFIXES: Sequence[str] = (
    "Crimson", "Void", "Astral", "Obsidian", "Eternal", "Thousand-Year",
    "Scarlet", "Abyssal", "Radiant", "Fractured", "Silver", "Blazing",
    "Cobalt", "Phantom", "Sovereign", "Hollow", "Stormforged", "Duskborn",
    "Nine-Tailed", "Gilded", "Wandering", "Heaven-Splitting", "Moonlit",
    "Iron-Willed", "Starfall", "Eclipsed", "Whispering", "Unbroken",
)

CORE_NOUNS: Sequence[str] = (
    "Blade", "Requiem", "Ascension", "Dominion", "Covenant", "Aria",
    "Judgement", "Horizon", "Spiral", "Cathedral", "Lattice", "Masquerade",
    "Crescendo", "Verdict", "Paradox", "Cascade", "Monolith", "Tempest",
    "Sanctum", "Reverie", "Crucible", "Oath", "Nebula", "Sermon",
)

TECHNIQUES: Sequence[str] = (
    "Heaven-Splitting Strike", "Silent Zero Form", "Thousand Cuts Dance",
    "Mirror-Soul Reversal", "Empty Throne Stance", "False Dawn Gambit",
    "One-Inch Execution", "Rivers-That-Devour", "Unseen Thread Weave",
    "Final Bell Rondo", "Star-Cleaving Draw", "Hollow Moon Descent",
    "Thirteenth Bell Toll", "Weightless Blade Art", "Inverted Heaven Step",
)

TITLES_LOW: Sequence[str] = (          # 0 < R < 1 — the scrappy underdog arc
    "the Hungry", "the Unbroken", "the Second Wind", "the Late Bloomer",
    "the Patient Fang", "the Grinder",
)
TITLES_MID: Sequence[str] = (          # 1 <= R < 3 — the rising rival
    "the Relentless", "the Ascendant", "the Turning Tide", "the Quiet Storm",
    "the Iron Oath", "the Sharpened Edge",
)
TITLES_HIGH: Sequence[str] = (         # 3 <= R < 8 — the arc antagonist
    "the Undefeated", "the Throne-Taker", "the Crimson Sovereign",
    "the Unbeaten General", "the Master of the Board", "the Reaper of Ranges",
)
TITLES_LEGEND: Sequence[str] = (       # R >= 8 — final-boss territory
    "the Absolute", "the End of All Charts", "the Nameless Zenith",
    "the Final Bull", "the Godslayer of Order Books", "the One Above the Tape",
)

TITLES_DEFENSIVE: Sequence[str] = (    # profit factor strong, R modest
    "the Wall That Breathes", "the Unbroken Guard", "the Patient Fortress",
)
TITLES_WOUNDED: Sequence[str] = (      # negative R that still made the board
    "the Wounded King", "the Scarred Challenger", "the Still-Standing",
)

# Art names get a second flavour word from the agent's own domain.
STYLE_FLAVOUR: Dict[str, Sequence[str]] = {
    "EMA_TREND_RSI": ("Trend-Riding", "Long-Wave", "Ascending", "River-Reading"),
    "DONCHIAN_BREAKOUT": ("Wall-Breaking", "Threshold-Crossing", "First-Strike"),
    "MEAN_REVERSION_ZSCORE": ("Returning", "Echo-Looping", "Elastic", "Back-Bending"),
    "COMPILED_TWIN": ("Twinborn", "Inherited", "Mirror-Copied", "Source-Forged"),
}
DEFAULT_FLAVOUR: Sequence[str] = ("Wandering", "Nameless", "Self-Made")


@dataclass(frozen=True)
class NameParts:
    flavour: Optional[str]
    prefix: str
    core: str
    title: str
    technique: str

    def headline(self) -> str:
        """Short form used in the leaderboard row."""
        if self.flavour:
            return f"{self.flavour} {self.prefix} {self.core}"
        return f"{self.prefix} {self.core}"

    def full(self) -> str:
        """Epithet form used in detail views."""
        return f"{self.headline()}, {self.title}"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "headline": self.headline(),
            "full": self.full(),
            "technique": self.technique,
            "title": self.title,
        }


def _seed(agent_id: str, rank: int) -> int:
    raw = f"{agent_id}:{rank}".encode()
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big")


def _pick(pool: Sequence[str], seed: int, salt: int = 0) -> str:
    return pool[(seed + salt * 7919) % len(pool)]


def _title_for(stats: Dict[str, Any], seed: int) -> str:
    realized_r = stats.get("realizedR")
    profit_factor = stats.get("profitFactor")
    if isinstance(realized_r, (int, float)):
        r = float(realized_r)
        if r >= 8:
            return _pick(TITLES_LEGEND, seed, 3)
        if r >= 3:
            return _pick(TITLES_HIGH, seed, 3)
        if r >= 1:
            return _pick(TITLES_MID, seed, 3)
        if r > 0:
            return _pick(TITLES_LOW, seed, 3)
        if r <= 0:
            return _pick(TITLES_WOUNDED, seed, 3)
    if isinstance(profit_factor, (int, float)) and profit_factor >= 1.5:
        return _pick(TITLES_DEFENSIVE, seed, 3)
    return _pick(TITLES_LOW, seed, 3)


def name_parts(agent: Dict[str, Any], rank: int) -> NameParts:
    """Deterministic name parts for an agent at a given rank."""
    agent_id = str(agent.get("id") or agent.get("strategyId") or "anonymous")
    style = str(agent.get("strategyType") or agent.get("strategy_type") or "UNKNOWN")
    seed = _seed(agent_id, rank)
    flavour_pool = STYLE_FLAVOUR.get(style, DEFAULT_FLAVOUR)
    return NameParts(
        flavour=_pick(flavour_pool, seed, 1),
        prefix=_pick(PREFIXES, seed, 2),
        core=_pick(CORE_NOUNS, seed, 4),
        title=_title_for(agent, seed),
        technique=_pick(TECHNIQUES, seed, 5),
    )


def generate_name(agent: Dict[str, Any], rank: int,
                  taken: Optional[Iterable[str]] = None) -> str:
    """Mint a headline name, guaranteed unique against ``taken``.

    Walks a deterministic salt sequence rather than looping on randomness, so the
    result is stable for (agent id, rank) given the same set of occupied names.
    """
    used = {t.casefold() for t in (taken or ()) if t}
    agent_id = str(agent.get("id") or agent.get("strategyId") or "anonymous")
    style = str(agent.get("strategyType") or agent.get("strategy_type") or "UNKNOWN")
    flavour_pool = STYLE_FLAVOUR.get(style, DEFAULT_FLAVOUR)

    for attempt in range(len(PREFIXES) * len(CORE_NOUNS)):
        s = _seed(agent_id, rank) + attempt * 104_729
        flavour = _pick(flavour_pool, s, 1)
        prefix = _pick(PREFIXES, s, 2 + attempt)
        core = _pick(CORE_NOUNS, s, 4 + attempt * 3)
        candidate = f"{flavour} {prefix} {core}"
        if candidate.casefold() not in used:
            return candidate

    # Exhausted the interesting space: fall back to a numbered epithet rather
    # than returning a duplicate (a board must never show two identical names).
    base = name_parts(agent, rank).headline()
    n = 2
    while f"{base} Mk-{n}".casefold() in used:
        n += 1
    return f"{base} Mk-{n}"


def technique_for(agent: Dict[str, Any], rank: int) -> str:
    """The signature move shown on the agent's detail card."""
    return name_parts(agent, rank).technique


def title_for(agent: Dict[str, Any], rank: int, stats: Optional[Dict[str, Any]] = None) -> str:
    merged = {**agent, **(stats or {})}
    return _title_for(merged, _seed(str(agent.get("id") or "anonymous"), rank))


def assemble(agent: Dict[str, Any], rank: int, stats: Optional[Dict[str, Any]] = None) -> NameParts:
    """Name parts with the stats-aware title applied."""
    parts = name_parts(agent, rank)
    if stats is not None:
        return NameParts(parts.flavour, parts.prefix, parts.core,
                         title_for(agent, rank, stats), parts.technique)
    return parts


def name_candidates(agent: Dict[str, Any], rank: int, count: int = 5) -> List[str]:
    """A few alternates, for a user who wants a different draw."""
    out: List[str] = []
    seen = set()
    for attempt in range(count * 3):
        s = _seed(str(agent.get("id") or "anonymous"), rank) + attempt * 104_729
        style = str(agent.get("strategyType") or "UNKNOWN")
        flavour = _pick(STYLE_FLAVOUR.get(style, DEFAULT_FLAVOUR), s, 1)
        candidate = f"{flavour} {_pick(PREFIXES, s, 2 + attempt)} {_pick(CORE_NOUNS, s, 4 + attempt * 3)}"
        if candidate not in seen:
            seen.add(candidate)
            out.append(candidate)
        if len(out) >= count:
            break
    return out
