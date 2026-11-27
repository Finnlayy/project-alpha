"""Agent Twin extraction — inspect an external repo and derive a REAL strategy profile.

Design rule (see README "Agent Twins"):
    A twin may only inherit mechanisms that were actually found in the source,
    each with a file path and line number as evidence. When nothing is found the
    extraction reports gaps and falls back to an explicit, labelled default — it
    never invents an indicator, threshold or "secret" entry rule.

The pure analysis (``analyze_sources``) is separated from I/O
(``extract_from_github``) so it is fully unit-testable without network access.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

from app.strategies.registry import REGISTRY, get_strategy

GITHUB_API = "https://api.github.com"
MAX_FILES = 60
MAX_FILE_BYTES = 120_000

# Vocabulary: token pattern -> (mechanism id, human label)
INDICATOR_PATTERNS: List[Tuple[str, str, str]] = [
    (r"\bema\b|exponential[_ ]?moving", "ema", "EMA (exponential moving average)"),
    (r"\bsma\b|simple[_ ]?moving", "sma", "SMA (simple moving average)"),
    (r"\brsi\b|relative[_ ]?strength", "rsi", "RSI"),
    (r"\bmacd\b", "macd", "MACD"),
    (r"\batr\b|average[_ ]?true[_ ]?range", "atr", "ATR (volatility / stop sizing)"),
    (r"\bbollinger\b|\bbb_?upper\b", "bollinger", "Bollinger Bands"),
    (r"\bvwap\b", "vwap", "VWAP"),
    (r"\bzscore\b|z[_ ]?score", "zscore", "Z-score / mean deviation"),
    (r"\bdonchian\b|donchian[_ ]?channel", "donchian", "Donchian channel"),
    (r"\bhurst\b|\bdfa\b", "hurst", "Hurst exponent / DFA"),
    (r"\badx\b|\bdmi\b", "adx", "ADX / DMI trend strength"),
    (r"\bstoch\b|stochastic", "stochastic", "Stochastic oscillator"),
    (r"\bsupertrend\b", "supertrend", "Supertrend"),
    (r"\bichimoku\b", "ichimoku", "Ichimoku cloud"),
    (r"\bfibonacci\b|\bfib\b", "fibonacci", "Fibonacci levels"),
]

MECHANISM_PATTERNS: List[Tuple[str, str, str]] = [
    (r"\bstop[ _-]?loss\b|\bstoploss\b|\bhard[ _]?stop\b", "stop_loss", "Stop loss"),
    (r"['\"]stop[ _]?(?:loss|price)?['\"]\s*[:=]", "stop_loss", "Stop loss (code field)"),
    (r"\btake[ _-]?profit\b|\btakeprofit\b|\btp[123]\b", "take_profit", "Take profit / targets"),
    (r"['\"]take[ _]?profit['\"]\s*[:=]|['\"]target['\"]\s*[:=]", "take_profit", "Take profit (code field)"),
    (r"trailing[_ ]?stop", "trailing_stop", "Trailing stop"),
    (r"break[_ ]?even", "break_even", "Break-even move"),
    (r"position[_ ]?siz|risk[_ ]?per[_ ]?trade|kelly", "position_sizing", "Position sizing / risk per trade"),
    (r"\bleverage\b|\bmax[_ ]?leverage\b", "leverage", "Leverage constraint"),
    (r"drawdown", "drawdown", "Drawdown guard"),
    (r"\bfunding\b|\bborrow\b|\bswap\b", "funding", "Funding / borrow cost"),
    (r"backtest|walk[_ ]?forward|out[_ ]?of[_ ]?sample", "validation", "Backtest / validation"),
    (r"\bbreak[ _-]?out\b", "breakout", "Breakout logic"),
    (r"mean[ _-]?revers|\breversion\b|\bfade\b", "mean_reversion", "Mean-reversion logic"),
    (r"trend[ _-]?follow|\bmomentum\b|ema[_ ]?cross", "trend_following", "Trend-following logic"),
    (r"long[_ ]?only|short[_ ]?only", "direction_bias", "Direction bias"),
]

# Which registry strategy best matches a detected vocabulary.
STRATEGY_MATCH = {
    "EMA_TREND_RSI": {"ema", "rsi", "atr", "trend_following", "stop_loss", "take_profit"},
    "MEAN_REVERSION_ZSCORE": {"zscore", "bollinger", "mean_reversion", "atr", "stop_loss", "take_profit"},
    "DONCHIAN_BREAKOUT": {"donchian", "breakout", "trend_following", "atr", "stop_loss", "take_profit"},
}

# Numeric defaults we can legitimately harvest from source text.
PARAM_PATTERNS: Dict[str, Tuple[str, ...]] = {
    "ema_fast": (r"ema[_ ]?fast\s*[=:]\s*(\d+)", r"fast[_ ]?period\s*[=:]\s*(\d+)", r"fast[_ ]?ema\s*[=:]\s*(\d+)"),
    "ema_slow": (r"ema[_ ]?slow\s*[=:]\s*(\d+)", r"slow[_ ]?period\s*[=:]\s*(\d+)", r"slow[_ ]?ema\s*[=:]\s*(\d+)"),
    "rsi_period": (r"rsi[_ ]?period\s*[=:]\s*(\d+)", r"rsi[_ ]?len\s*[=:]\s*(\d+)", r"rsi\s*\(\s*close[^,]*,\s*(\d+)"),
    "rsi_buy": (r"rsi[_ ]?(?:buy|long|entry)\s*[=:]\s*(\d+)", r"rsi[_ ]?oversold\s*[=:]\s*(\d+)"),
    "rsi_sell": (r"rsi[_ ]?(?:sell|short|exit)\s*[=:]\s*(\d+)", r"rsi[_ ]?overbought\s*[=:]\s*(\d+)"),
    "atr_period": (r"atr[_ ]?period\s*[=:]\s*(\d+)", r"atr[_ ]?len\s*[=:]\s*(\d+)"),
    "atr_stop_mult": (r"atr[_ ]?(?:stop[_ ]?)?mult\w*\s*[=:]\s*([\d.]+)", r"stop[_ ]?atr\s*\*\s*([\d.]+)"),
    "lookback": (r"lookback\s*[=:]\s*(\d+)", r"donchian[_ ]?period\s*[=:]\s*(\d+)", r"zscore[_ ]?window\s*[=:]\s*(\d+)"),
}

STRATEGY_HINTS = ("strateg", "signal", "indicator", "ema", "rsi", "breakout", "donchian", "backtest", "risk", "entry", "exit", "trade", "engine", "market", "quant", "worker", "bot", "scanner")
SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".pdf", ".zip", ".mp4", ".woff", ".ttf", ".lock")
SKIP_PATH = ("node_modules/", "dist/", "build/", ".git/", "vendor/", "package-lock", "bun.lock", ".min.", "public/assets/", ".aistudio/", "coverage/")


@dataclass
class Evidence:
    mechanism: str
    label: str
    path: str
    line: int
    excerpt: str

    def as_dict(self) -> Dict[str, Any]:
        return {"mechanism": self.mechanism, "label": self.label, "path": self.path, "line": self.line, "excerpt": self.excerpt}


@dataclass
class Extraction:
    source_kind: str = "repo"
    source_ref: str = ""
    source_commit: str = ""
    files_scanned: int = 0
    files_scanned_paths: List[str] = field(default_factory=list)
    indicators: List[str] = field(default_factory=list)
    mechanisms: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
    strategy_type: str = "EMA_TREND_RSI"
    strategy_match_score: Dict[str, int] = field(default_factory=dict)
    evidence: List[Evidence] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    compiled: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "sourceKind": self.source_kind,
            "sourceRef": self.source_ref,
            "sourceCommit": self.source_commit,
            "filesScanned": self.files_scanned,
            "filesScannedPaths": self.files_scanned_paths[:40],
            "indicators": self.indicators,
            "mechanisms": self.mechanisms,
            "params": self.params,
            "strategyType": self.strategy_type,
            "strategyMatchScore": self.strategy_match_score,
            "evidence": [e.as_dict() for e in self.evidence[:60]],
            "gaps": self.gaps,
            "notes": self.notes,
            "compiled": self.compiled,
        }


def _iter_lines(text: str) -> Iterable[Tuple[int, str]]:
    for i, line in enumerate(text.splitlines(), 1):
        if len(line) > 400:
            line = line[:400]
        yield i, line


def analyze_sources(files: Dict[str, str], source_ref: str = "", commit: str = "", source_kind: str = "repo") -> Extraction:
    """Derive a strategy profile from already-fetched source files.

    Deterministic and offline: the only inputs are the file contents.
    """
    ex = Extraction(source_kind=source_kind, source_ref=source_ref, source_commit=commit)
    seen_ind: set = set()
    seen_mech: set = set()
    ex.files_scanned = len(files)
    ex.files_scanned_paths = sorted(files.keys())[:40]

    for path, text in files.items():
        low_path = path.lower()
        for i, line in _iter_lines(text):
            low = line.lower()
            for pattern, mech_id, label in INDICATOR_PATTERNS:
                if mech_id in seen_ind:
                    continue
                if re.search(pattern, low):
                    seen_ind.add(mech_id)
                    ex.indicators.append(mech_id)
                    ex.evidence.append(Evidence(mech_id, label, path, i, line.strip()[:160]))
            for pattern, mech_id, label in MECHANISM_PATTERNS:
                if mech_id in seen_mech:
                    continue
                if re.search(pattern, low):
                    seen_mech.add(mech_id)
                    ex.mechanisms.append(mech_id)
                    ex.evidence.append(Evidence(mech_id, label, path, i, line.strip()[:160]))

    # numeric parameter defaults, first match wins (real values only)
    for param, patterns in PARAM_PATTERNS.items():
        for path, text in files.items():
            found = None
            for pattern in patterns:
                m = re.search(pattern, text, re.IGNORECASE)
                if m:
                    found = m.group(1)
                    break
            if found is not None:
                try:
                    ex.params[param] = int(found) if float(found).is_integer() else float(found)
                except (TypeError, ValueError):
                    continue
                break

    # choose the closest real registry strategy by vocabulary overlap
    vocabulary = set(ex.indicators) | set(ex.mechanisms)
    scores = {name: len(vocabulary & tokens) for name, tokens in STRATEGY_MATCH.items()}
    ex.strategy_match_score = scores
    ex.strategy_type = max(scores, key=lambda k: (scores[k], k)) if any(scores.values()) else "EMA_TREND_RSI"
    if not any(scores.values()):
        ex.notes.append("No strategy vocabulary matched — defaulting to EMA_TREND_RSI; treat twin logic as unverified.")

    # keep only params that the chosen strategy actually declares
    valid_keys = set(get_strategy(ex.strategy_type).param_space) if ex.strategy_type in REGISTRY else set()
    dropped = [k for k in ex.params if k not in valid_keys]
    if dropped:
        ex.notes.append(f"Dropped params not declared by {ex.strategy_type}: {dropped}")
        for k in dropped:
            ex.params.pop(k, None)

    if not ex.params:
        ex.gaps.append("No numeric parameter defaults found in source — registry defaults apply.")
    for need in ("stop_loss", "take_profit"):
        if need not in ex.mechanisms:
            ex.gaps.append(f"No explicit {need.replace('_', ' ')} found — twin uses the registry default exit logic.")
    if "validation" not in ex.mechanisms:
        ex.gaps.append("No backtest/validation code detected — twin performance is unproven against its source.")
    if not ex.evidence:
        ex.gaps.append("No extractable trading evidence found in the scanned files.")

    ex.indicators.sort()
    ex.mechanisms.sort()

    # --- real logic: compile the source's own entry/exit conditions -----------
    from app.agents.rules import compile_rules

    result = compile_rules(files, source_ref=source_ref, commit=commit)
    ex.compiled = result.as_dict()
    if result.program is not None:
        # the compiled program IS the twin's logic; the vocabulary guess is only a fallback
        ex.strategy_type = result.program.get("rules") and "COMPILED_TWIN" or ex.strategy_type
        ex.notes.append("Logic compiled from source — the twin executes the source's own conditions.")
        if result.unsupported:
            ex.gaps.append(
                f"{len(result.unsupported)} condition(s) in the source could not be compiled; "
                "they are listed under compiled.unsupported and are NOT executed."
            )
        for skipped in result.notes:
            if skipped.startswith("skipped line"):
                ex.notes.append(skipped.replace("skipped line", "source line", 1))
    else:
        ex.gaps.extend(result.gaps)
        ex.notes.extend(result.notes)
    return ex


# --------------------------------------------------------------------- GitHub I/O
def _gh_headers() -> Dict[str, str]:
    return {"Accept": "application/vnd.github+json", "User-Agent": "projekt-alpha-agent-twin"}


def parse_repo_ref(raw: str) -> Tuple[str, str]:
    """Accept 'owner/name', full URLs, or '.git' URLs. Returns (owner, name)."""
    ref = raw.strip()
    ref = re.sub(r"^(https?://)?(www\.)?github\.com/", "", ref)
    ref = ref.rstrip("/")
    if ref.endswith(".git"):
        ref = ref[:-4]
    parts = [p for p in ref.split("/") if p]
    if len(parts) < 2:
        raise ValueError("expected owner/repo (or a github.com URL)")
    return parts[0], parts[1]


def _is_candidate(path: str) -> bool:
    low = path.lower()
    if any(s in low for s in SKIP_PATH):
        return False
    if low.endswith(SKIP_EXT):
        return False
    if not low.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".md", ".ipynb", ".pine", ".json", ".yaml", ".yml")):
        return False
    return any(h in low for h in STRATEGY_HINTS)


def rank_candidates(paths: List[str], limit: int = MAX_FILES) -> List[str]:
    """Prefer real logic modules (engine/server/strategy) over UI components."""

    def score(p: str) -> Tuple[int, str]:
        low = p.lower()
        s = 0
        for weight, token in ((6, "strategies/"), (6, "engine/"), (5, "strateg"), (5, "backtest"), (4, "indicators"), (4, "signals/"), (3, "server/"), (3, "risk"), (2, "trade"), (1, ".py"), (1, ".pine")):
            if token in low:
                s += weight
        # presentation layers are weak evidence for trading logic
        for weight, token in ((6, "components/"), (4, ".tsx"), (4, ".jsx"), (3, "views/"), (3, "styles"), (3, "assets/"), (6, "data/")):
            if token in low:
                s -= weight
        return (-s, low)

    return sorted([p for p in paths if _is_candidate(p)], key=score)[:limit]


def _fetch_file(client: httpx.Client, owner: str, name: str, ref: str, path: str, headers: Dict[str, str]) -> Optional[str]:
    """Fetch one file's text.

    Uses the contents API (base64) first because raw.githubusercontent.com is not
    always reachable, then falls back to the raw host.
    """
    import base64

    try:
        res = client.get(f"{GITHUB_API}/repos/{owner}/{name}/contents/{path}?ref={ref}", headers=headers)
        if res.status_code == 200:
            doc = res.json()
            if isinstance(doc, dict) and doc.get("encoding") == "base64" and doc.get("content"):
                body = base64.b64decode(doc["content"]).decode("utf-8", "ignore")
                return body[:MAX_FILE_BYTES]
    except Exception:  # noqa: BLE001
        pass
    try:
        raw = client.get(f"https://raw.githubusercontent.com/{owner}/{name}/{ref}/{path}", headers={"User-Agent": headers["User-Agent"]})
        if raw.status_code == 200:
            return raw.text[:MAX_FILE_BYTES]
    except Exception:  # noqa: BLE001
        pass
    return None


def extract_from_github(repo: str, token: Optional[str] = None, max_files: int = MAX_FILES, timeout: float = 15.0) -> Extraction:
    """Fetch a public GitHub repo and extract a real strategy profile from it."""
    owner, name = parse_repo_ref(repo)
    headers = _gh_headers()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        meta_res = client.get(f"{GITHUB_API}/repos/{owner}/{name}", headers=headers)
        if meta_res.status_code == 404:
            raise ValueError(f"repository not found: {owner}/{name}")
        meta_res.raise_for_status()
        meta = meta_res.json()
        branch = meta.get("default_branch") or "main"

        tree_res = client.get(f"{GITHUB_API}/repos/{owner}/{name}/git/trees/{branch}?recursive=1", headers=headers)
        tree_res.raise_for_status()
        tree = tree_res.json().get("tree") or []
        paths = [node["path"] for node in tree if node.get("type") == "blob"]

        files: Dict[str, str] = {}
        for path in rank_candidates(paths, max_files):
            body = _fetch_file(client, owner, name, branch, path, headers)
            if body:
                files[path] = body

    ex = analyze_sources(files, source_ref=f"{owner}/{name}", commit=branch, source_kind="repo")
    if not files:
        ex.gaps.append("No candidate strategy files could be downloaded from the repository.")
    return ex


def github_commit_sha(repo: str, token: Optional[str] = None, timeout: float = 15.0) -> str:
    """Resolve the current HEAD sha so a twin records exactly what it was built from."""
    owner, name = parse_repo_ref(repo)
    headers = _gh_headers()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            res = client.get(f"{GITHUB_API}/repos/{owner}/{name}/commits?per_page=1", headers=headers)
            res.raise_for_status()
            rows = res.json()
            return (rows[0].get("sha") if rows else "") or ""
    except Exception:  # noqa: BLE001 - provenance is best-effort, never fatal
        return ""
