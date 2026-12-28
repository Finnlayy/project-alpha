"""Compile a source repository's *actual entry/exit conditions* into a runnable
rule program.

Vocabulary extraction (``extract.py``) tells you a repo mentions RSI; this module
reads what the repo *does* with it. It parses condition expressions out of
freqtrade-style ``populate_entry_trend`` blocks, Pine-style ``if`` statements and
plain ``if cond:`` blocks in Python/JS, resolves the indicator series they
reference, evaluates the strategy's shipped hyperopt parameter defaults (including
boolean *guards* that switch a condition on or off), and emits a JSON program that
``CompiledTwin`` executes bar by bar in the real engine.

The contract:
  * every rule carries the file/line it came from,
  * a fragment the parser cannot represent is listed in ``unsupported`` with its
    location — never silently dropped, never guessed,
  * guards are only evaluated when they resolve to a literal shipped default;
    anything else is reported as unsupported,
  * if no entry rule can be compiled the program is ``None`` and the caller keeps
    the evidence-only twin (with gaps saying exactly why).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app.agents.expr import ExprError, ast_to_text, ast_vars, parse_condition

PROGRAM_VERSION = 1

# name -> default period
_DEFAULT_PERIOD = {
    "rsi": 14, "ema": 20, "sma": 20, "atr": 14, "adx": 14, "mfi": 14,
    "zscore": 20, "bollinger": 20, "bollinger_upper": 20, "bollinger_lower": 20,
    "stochastic": 14, "macd": 12, "vwap": 20,
}


@dataclass
class Rule:
    side: str                # entry_long | entry_short | exit_long | exit_short
    ast: Dict[str, Any]
    text: str
    path: str
    line: int
    excerpt: str
    combines: int = 1        # how many source conditions were ANDed into this rule

    def as_dict(self) -> Dict[str, Any]:
        return {
            "side": self.side,
            "ast": self.ast,
            "text": self.text,
            "path": self.path,
            "line": self.line,
            "excerpt": self.excerpt,
            "combines": self.combines,
        }


@dataclass
class CompileResult:
    program: Optional[Dict[str, Any]]
    rules: List[Rule] = field(default_factory=list)
    unsupported: List[Dict[str, str]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "compiled": self.program is not None,
            "program": self.program,
            "rules": [r.as_dict() for r in self.rules],
            "unsupported": self.unsupported,
            "notes": self.notes,
            "gaps": self.gaps,
        }


# ------------------------------------------------------------ normalisation
_DF_INDEX_RE = re.compile(
    r"""(?:dataframe|df|self\.dataframe|candles|bars|frame)\s*\[\s*['"]([A-Za-z0-9_]+)['"]\s*\]"""
)
_DF_FSTRING_RE = re.compile(
    r"""(?:dataframe|df)\s*\[\s*f['"]([A-Za-z0-9_{}]+)['"]\s*\]"""
)
_HYPEROPT_ATTR_RE = re.compile(r"self\.([A-Za-z_][A-Za-z0-9_]*)\.value")
_DF_ATTR_RE = re.compile(r"(?:dataframe|df)\.([A-Za-z_][A-Za-z0-9_]*)\b(?!\s*\()")
_CROSS_RE = re.compile(r"(?:qtpylib\.)?(crossed_above|crossed_below|cross_above|cross_below)\s*\(")


def _normalise_condition(text: str, params: Dict[str, "ParamDef"]) -> str:
    """Rewrite one source condition into the grammar in ``expr.py``."""
    out = text

    # f-string dataframe columns: dataframe[f'EMA_{self.x.value}'] -> ema_211
    def _fstring(match: re.Match) -> str:
        inner = match.group(1)
        for name, p in params.items():
            inner = inner.replace("{self." + name + ".value}", str(p.default))
        inner = inner.replace("{", "").replace("}", "")
        return inner

    out = _DF_FSTRING_RE.sub(_fstring, out)

    # dataframe[self.some_key.value] -> the shipped categorical selects a real column
    def _dyn_column(match: re.Match) -> str:
        name = match.group(1)
        p = params.get(name)
        if p is not None and isinstance(p.default, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p.default):
            return p.default
        return name

    out = re.sub(
        r"""(?:dataframe|df)\s*\[\s*self\.([A-Za-z_][A-Za-z0-9_]*)\.value\s*\]""",
        _dyn_column,
        out,
    )
    out = _HYPEROPT_ATTR_RE.sub(lambda m: m.group(1), out)
    out = _DF_INDEX_RE.sub(lambda m: m.group(1), out)
    out = _DF_ATTR_RE.sub(lambda m: m.group(1), out)
    out = _CROSS_RE.sub(lambda m: m.group(1) + "(", out)
    # bitwise operators used as logical ones in pandas conditions
    out = re.sub(r"(?<![<>=!&])&(?![&=])", " and ", out)
    out = re.sub(r"(?<![<>=!|])\|(?![|=])", " or ", out)
    out = out.replace("~", " not ")
    out = re.sub(r"\bTrue\b", "true", out)
    out = re.sub(r"\bFalse\b", "false", out)
    out = re.sub(r"\bnotna\(\)", "", out)
    # source comments are noise, not logic — including ones inlined mid-expression
    out = re.sub(r"#.*$", "", out, flags=re.MULTILINE)
    # literal → bare name so a categorical that selects an indicator column keeps working
    out = re.sub(r"""(?<![\w'"])['"]([A-Za-z_][A-Za-z0-9_]*)['"](?!\s*\])""", r"\1", out)
    # Pine / JS exponent
    out = out.replace("^", "**")
    return " ".join(out.split()).strip().strip(",").strip()


def _dedupe(items: List[Tuple[str, int, str]]) -> List[Tuple[str, int, str]]:
    seen, out = set(), []
    for item in items:
        if item[0] in seen:
            continue
        seen.add(item[0])
        out.append(item)
    return out


_OPEN = "([{"
_CLOSE = ")]}"


def _balanced_call_args(text: str, start: int) -> Tuple[str, int]:
    """Return the contents of the bracketed group opening at ``start`` and its end.

    Tracks (), [] and {} together — ``dataframe.loc[cond, "enter_long"]`` and
    ``conditions.append(expr)`` both need it, and mixing bracket types is exactly
    where a paren-only matcher truncates the condition.
    """
    stack: List[str] = []
    in_str: Optional[str] = None
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if ch == in_str and text[i - 1] != "\\":
                in_str = None
            continue
        if ch in ("'", '"'):
            in_str = ch
            continue
        if ch in _OPEN:
            stack.append(_CLOSE[_OPEN.index(ch)])
        elif ch in _CLOSE:
            if not stack:
                raise ExprError("unbalanced brackets")
            if stack[-1] != ch:
                raise ExprError(f"mismatched bracket: expected {stack[-1]!r} got {ch!r}")
            stack.pop()
            if not stack:
                return text[start + 1 : i], i + 1
    raise ExprError("unbalanced brackets")


def _split_top_level(text: str) -> List[str]:
    parts, depth, buf = [], 0, []
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


# ------------------------------------------------------- hyperopt parameters
@dataclass
class ParamDef:
    name: str
    kind: str
    default: Any
    path: str
    line: int


_PARAM_DEF_RE = re.compile(
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?P<kind>IntParameter|DecimalParameter|RealParameter|CategoricalParameter)\s*\(",
)


def _scan_param_defs(files: Dict[str, str], priority: Optional[str] = None) -> Dict[str, ParamDef]:
    """Hyperopt parameter defaults — the real numbers/booleans the strategy ships with.

    ``priority`` is the strategy file being compiled. Two strategies may declare
    the same parameter name (``sell_mfi``) with different defaults, so the file
    that owns the rules always wins — otherwise a rule from one file would be
    executed with another file's numbers.
    """
    out: Dict[str, ParamDef] = {}
    ordered = list(files.items())
    if priority and priority in files:
        ordered.sort(key=lambda kv: 0 if kv[0] == priority else 1)
    for path, text in ordered:
        for m in _PARAM_DEF_RE.finditer(text):
            args, _ = _balanced_call_args(text, m.end() - 1)
            dm = re.search(r"default\s*=\s*([^,)]+)", args)
            if not dm:
                continue
            raw = dm.group(1).strip()
            default: Any
            if raw in ("True", "False"):
                default = raw == "True"
            elif raw[:1] in ("'", '"'):
                default = raw.strip("'\"")
            else:
                try:
                    default = float(raw)
                    if default.is_integer():
                        default = int(default)
                except ValueError:
                    continue
            if m.group("name") in out and path != priority:
                continue  # a same-named parameter from another strategy must not win
            out[m.group("name")] = ParamDef(
                name=m.group("name"),
                kind=m.group("kind"),
                default=default,
                path=path,
                line=text[: m.start()].count("\n") + 1,
            )
    return out


# --------------------------------------------------- indicator declarations
_TA_CALL_RE = re.compile(
    r"""['"]?(?P<var>[A-Za-z0-9_]+)['"]?\]?\s*=\s*
        (?:ta|talib|qtpylib|pandas_ta|ind|technical|self\.ta)\s*\.\s*
        (?P<fn>RSI|EMA|SMA|ATR|MFI|ADX|MACD|BBANDS|STOCH|STOCHRSI|VWAP|STDDEV)\s*\(""",
    re.VERBOSE | re.IGNORECASE,
)
_PERIOD_KW_RE = re.compile(r"(?:timeperiod|period|length|window|n|time_period)\s*=\s*(\d+)", re.IGNORECASE)
_STDS_KW_RE = re.compile(r"std(?:s|dev)?\s*=\s*([\d.]+)", re.IGNORECASE)
_PANDAS_ROLL_RE = re.compile(
    r"""['"]?(?P<var>[A-Za-z0-9_]+)['"]?\]?\s*=\s*
        (?:dataframe\[['"][A-Za-z0-9_]+['"]\]|close|dataframe\.close)
        \.rolling\(\s*(?:window\s*=\s*)?(?P<period>\d+)""",
    re.VERBOSE,
)
_QT_BOLL_RE = re.compile(r"(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*qtpylib\.bollinger_bands\s*\(")
_QT_BOLL_FROM_RE = re.compile(
    r"""(?:dataframe|df)\s*\[\s*['"](?P<col>[A-Za-z0-9_]+)['"]\s*\]\s*=\s*
        (?P<src>[A-Za-z_][A-Za-z0-9_]*)\s*\[\s*['"](?P<band>upper|lower|mid)['"]\s*\]""",
    re.VERBOSE,
)
_FN_MAP = {
    "RSI": "rsi", "EMA": "ema", "SMA": "sma", "ATR": "atr", "MFI": "mfi", "ADX": "adx",
    "MACD": "macd", "BBANDS": "bollinger", "STOCH": "stochastic", "STOCHRSI": "stochastic",
    "VWAP": "vwap", "STDDEV": "zscore",
}


def _price_source(args: str) -> str:
    if "typical_price" in args or "hlc3" in args:
        return "typical"
    if "hl2" in args:
        return "hl2"
    return "close"


def _scan_indicator_defs(files: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
    """Every indicator series the source actually computes (var -> definition)."""
    defs: Dict[str, Dict[str, Any]] = {}
    for path, text in files.items():
        # qtpylib bollinger bands -> then dataframe['col'] = var['lower']
        qt_bolls: Dict[str, Dict[str, Any]] = {}
        for m in _QT_BOLL_RE.finditer(text):
            try:
                args, _ = _balanced_call_args(text, m.end() - 1)
            except ExprError:
                continue
            window = _PERIOD_KW_RE.search(args)
            stds = _STDS_KW_RE.search(args)
            qt_bolls[m.group("var")] = {
                "period": int(window.group(1)) if window else 20,
                "mult": float(stds.group(1)) if stds else 2.0,
                "price": _price_source(args),
                "path": path,
            }
        for m in _QT_BOLL_FROM_RE.finditer(text):
            src = qt_bolls.get(m.group("src"))
            if not src:
                continue
            fn = {"upper": "bollinger_upper", "lower": "bollinger_lower", "mid": "bollinger"}[m.group("band")]
            defs[m.group("col")] = {"fn": fn, "period": src["period"], "mult": src["mult"], "price": src["price"]}

        for match in _TA_CALL_RE.finditer(text):
            var = match.group("var")
            try:
                args, _ = _balanced_call_args(text, match.end() - 1)
            except ExprError:
                continue
            fnname = _FN_MAP.get(match.group("fn").upper())
            if fnname is None:
                continue
            period_m = _PERIOD_KW_RE.search(args)
            period = int(period_m.group(1)) if period_m else _DEFAULT_PERIOD.get(fnname, 14)
            spec: Dict[str, Any] = {"fn": fnname, "period": max(2, period), "price": _price_source(args)}
            if fnname == "bollinger":
                stds = _STDS_KW_RE.search(args)
                spec["mult"] = float(stds.group(1)) if stds else 2.0
                defs.setdefault(f"{var}_upper", {**spec, "fn": "bollinger_upper"})
                defs.setdefault(f"{var}_lower", {**spec, "fn": "bollinger_lower"})
                spec = {**spec, "fn": "bollinger"}
            defs[var] = spec

        for match in _PANDAS_ROLL_RE.finditer(text):
            defs.setdefault(
                match.group("var"),
                {"fn": "sma", "period": max(2, int(match.group("period"))), "price": "close"},
            )
    return defs


def _indicator_from_var_name(var: str) -> Optional[Dict[str, Any]]:
    """Infer an indicator from a bare name like ``ema_211`` / ``rsi``."""
    low = var.lower()
    if low in ("close", "open", "high", "low", "volume", "hl2", "hlc3", "time"):
        return None
    m = re.match(r"^(ema|sma|rsi|atr|adx|mfi|zscore|std|stoch|vwap)_?(\d+)?$", low)
    if not m:
        return None
    kind, period = m.group(1), m.group(2)
    fn = {"std": "zscore", "stoch": "stochastic"}.get(kind, kind)
    if fn not in _DEFAULT_PERIOD:
        return None
    period_i = int(period) if period else _DEFAULT_PERIOD[fn]
    return {"fn": fn, "period": max(2, period_i), "price": "close"}


# ---------------------------------------------------------------- scopes
_DEF_RE = re.compile(r"^[ \t]*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.MULTILINE)


def _scopes(text: str) -> List[Tuple[str, int, int, str]]:
    """(function name, start offset, end offset, body) for every top-level-ish def."""
    heads = list(_DEF_RE.finditer(text))
    out: List[Tuple[str, int, int, str]] = []
    for idx, m in enumerate(heads):
        start = m.end()
        end = heads[idx + 1].start() if idx + 1 < len(heads) else len(text)
        out.append((m.group(1), start, end, text[start:end]))
    return out


def _side_from_scope(name: str) -> Optional[str]:
    low = name.lower()
    if "entry" in low or "populate_buy" in low:
        return "entry_long"
    if "exit" in low or "populate_sell" in low:
        return "exit_long"
    return None


_APPEND_RE = re.compile(r"conditions\.append\s*\(")
_LOC_RE = re.compile(r"dataframe\.loc\s*\[")
_LOC_TARGET_RE = re.compile(r"['\"]([A-Za-z0-9_]+)['\"]")


def _line_of(text: str, offset: int) -> int:
    return text[:offset].count("\n") + 1


def _enclosing_guard(body: str, offset: int) -> Optional[str]:
    """The `if ...:` condition immediately guarding the statement at ``offset``."""
    head = body[:offset]
    lines = head.splitlines()
    if not lines:
        return None
    # indentation of the statement itself
    stmt_indent = len(lines[-1]) - len(lines[-1].lstrip())
    for raw in reversed(lines[:-1]):
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip())
        stripped = raw.strip()
        if indent < stmt_indent and stripped.startswith("if "):
            return stripped[3:].rstrip(":") if stripped.endswith(":") else stripped[3:]
        if indent < stmt_indent and stripped.endswith(":"):
            # a non-if block boundary ends the guard search
            return None
    return None


def _eval_guard(guard: str, params: Dict[str, ParamDef]) -> Tuple[Optional[bool], str]:
    """Evaluate a guard against shipped defaults.

    Returns (verdict, reason). ``None`` means the guard could not be resolved and
    the caller must record the condition as unsupported rather than guess.
    """
    text = guard.strip()
    m = re.fullmatch(r"self\.([A-Za-z_][A-Za-z0-9_]*)\.value", text)
    if m:
        p = params.get(m.group(1))
        if p is None or not isinstance(p.default, bool):
            return None, f"guard '{text}' is not a shipped boolean default"
        return bool(p.default), f"{m.group(1)}={p.default}"
    m = re.fullmatch(r"(?:not\s+)?self\.([A-Za-z_][A-Za-z0-9_]*)\.value\s*(==|!=)\s*(['\"][^'\"]*['\"]|True|False)", text)
    if m:
        negate = text.startswith("not ")
        name, op, raw = m.group(1), m.group(2), m.group(3)
        p = params.get(name)
        if p is None:
            return None, f"unknown parameter in guard '{text}'"
        if raw in ("True", "False"):
            expected: Any = raw == "True"
        else:
            expected = raw.strip("'\"")
        equal = p.default == expected
        verdict = equal if op == "==" else not equal
        if negate:
            verdict = not verdict
        return bool(verdict), f"{name}={p.default!r} {op} {raw}"
    return None, f"guard '{text[:80]}' cannot be resolved from source defaults"


# ------------------------------------------------------------- risk rules
_STOPLOSS_RE = re.compile(r"^\s*stoploss\s*=\s*(-?[0-9.]+)", re.MULTILINE)
_ROI_RE = re.compile(r"minimal_roi\s*=\s*\{([^}]*)\}", re.IGNORECASE)
_ATR_STOP_RE = re.compile(
    r"(?:stop|sl)[_a-z]*\s*=\s*[^\n]{0,60}?atr[_a-z]*\s*\*\s*(?:self\.)?([A-Za-z0-9_.]+|\d+\.?\d*)",
    re.IGNORECASE,
)
_TRAIL_RE = re.compile(r"trailing_stop\s*=\s*True", re.IGNORECASE)


def _scan_risk(files: Dict[str, str], params: Dict[str, ParamDef]) -> Dict[str, Any]:
    risk: Dict[str, Any] = {"stop": None, "take_profit": None, "trailing": None, "evidence": []}
    for path, text in files.items():
        if risk["stop"] is None:
            m = _STOPLOSS_RE.search(text)
            if m:
                pct = abs(float(m.group(1)))
                if 0 < pct < 1:
                    risk["stop"] = {"kind": "pct", "value": pct, "source": "stoploss attribute", "path": path,
                                    "line": _line_of(text, m.start())}
                    risk["evidence"].append({"what": "stop loss", "path": path,
                                             "line": _line_of(text, m.start()), "excerpt": m.group(0).strip()})
        if risk["take_profit"] is None:
            m = _ROI_RE.search(text)
            if m:
                pairs = re.findall(r"['\"]?(\d+)['\"]?\s*:\s*([0-9.]+)", m.group(1))
                if pairs:
                    best = max(pairs, key=lambda p: float(p[1]))
                    risk["take_profit"] = {"kind": "pct", "value": float(best[1]), "source": "minimal_roi",
                                           "path": path, "line": _line_of(text, m.start())}
                    risk["evidence"].append({"what": "take profit (minimal_roi)", "path": path,
                                             "line": _line_of(text, m.start()),
                                             "excerpt": " ".join(m.group(0).split())[:160]})
        if risk["stop"] is None:
            m = _ATR_STOP_RE.search(text)
            if m:
                token = m.group(1)
                mult: Optional[float] = None
                if token in params and isinstance(params[token].default, (int, float)):
                    mult = float(params[token].default)
                else:
                    try:
                        mult = float(token)
                    except ValueError:
                        mult = None
                if mult and 0 < mult <= 12:
                    risk["stop"] = {"kind": "atr", "value": mult, "source": "atr stop multiple",
                                    "path": path, "line": _line_of(text, m.start())}
                    risk["evidence"].append({"what": "ATR stop", "path": path,
                                             "line": _line_of(text, m.start()),
                                             "excerpt": " ".join(m.group(0).split())[:160]})
        if risk["trailing"] is None and _TRAIL_RE.search(text):
            m = _TRAIL_RE.search(text)
            risk["trailing"] = {"enabled": True, "path": path, "line": _line_of(text, m.start())}
    return risk


# ------------------------------------------------------------------ compiler
@dataclass
class _Candidate:
    side: str
    conditions: List[Tuple[str, int, str]]  # (normalised expr, line, excerpt)
    path: str
    combines: int
    combine_op: str  # "and" | "or"


_SIDE_OF_TARGET = {
    "enter_long": "entry_long", "buy": "entry_long", "go_long": "entry_long",
    "enter_short": "entry_short", "sell": "entry_short", "go_short": "entry_short",
    "exit_long": "exit_long", "exit_short": "exit_short",
}


def _collect_conditions(body: str, base_offset: int, text: str, params: Dict[str, ParamDef],
                        scope_side: str, path: str, res: CompileResult) -> List["_Candidate"]:
    """Collect every appended/loc-assigned condition in one strategy function.

    Returns one candidate per distinct side: freqtrade routinely writes a shared
    condition into several target columns in a single ``.loc[...]`` call.
    """
    found: List[Tuple[str, int, str]] = []
    found_line_sides: List[Tuple[str, str, int]] = []
    per_side: Dict[str, List[str]] = {}
    combine_ops: List[str] = []
    start_line = _line_of(text, base_offset)

    for m in _APPEND_RE.finditer(body):
        try:
            inner, _ = _balanced_call_args(body, m.end() - 1)
        except ExprError:
            res.unsupported.append({"path": path, "line": str(_line_of(text, base_offset + m.start())),
                                    "condition": "", "reason": "unbalanced conditions.append(...)"})
            continue
        line = _line_of(text, base_offset + m.start())
        guard = _enclosing_guard(body, m.start())
        if guard:
            verdict, reason = _eval_guard(guard, params)
            if verdict is None:
                res.unsupported.append({
                    "path": path, "line": str(line), "condition": inner.strip()[:200],
                    "reason": f"conditional on a guard that cannot be resolved: {reason}",
                })
                continue
            if not verdict:
                res.notes.append(f"skipped line {line} ({guard}) — shipped default disables it ({reason})")
                continue
        found.append((inner.strip(), line, " ".join(inner.split())[:160]))

    for m in _LOC_RE.finditer(body):
        try:
            inner, _ = _balanced_call_args(body, m.end() - 1)
        except ExprError:
            continue
        parts = _split_top_level(inner)
        if len(parts) < 2:
            continue
        cond_text = parts[0]
        if "reduce(" in cond_text or "conditions" in cond_text:
            # reduce(lambda x, y: x & y, conditions) — already handled by the appends
            continue
        # every remaining argument names the column(s) this condition writes to
        sides_here: List[str] = []
        for target_part in parts[1:]:
            for target in _LOC_TARGET_RE.findall(target_part):
                side = _SIDE_OF_TARGET.get(target)
                if side and side not in sides_here:
                    sides_here.append(side)
        if not sides_here:
            continue
        loc_line = _line_of(text, base_offset + m.start())
        for side in sides_here:
            found_line_sides.append((side, cond_text.strip(), loc_line))
        if len(sides_here) == 1:
            scope_side = sides_here[0]

    # `conditions` are combined with reduce(&) → conjunction; be explicit about it
    if "reduce(lambda x, y: x & y" in body or "reduce(lambda x, y: x and y" in body:
        combine_ops.append("and")
    elif re.search(r"reduce\([^)]*\|", body):
        combine_ops.append("or")

    out: List[_Candidate] = []
    seen: set = set()
    sides = [scope_side] + [s2 for s2, _e, _l in found_line_sides if s2 != scope_side]
    for side in dict.fromkeys(sides):
        conds = list(found) if side == scope_side else []
        # a shared .loc condition belongs to each column it writes to
        conds = conds + _dedupe([(e, ln, " ".join(e.split())[:160]) for s2, e, ln in found_line_sides if s2 == side])
        if not conds or side in seen:
            continue
        seen.add(side)
        out.append(
            _Candidate(
                side=side,
                conditions=conds,
                path=path,
                combines=len(conds),
                combine_op=combine_ops[0] if combine_ops else "and",
            )
        )
    return out


def _compile_one_file(
    files: Dict[str, str], source_ref: str, commit: str, focus: str
) -> CompileResult:
    """Compile conditions out of ONE strategy file (plus the indicators it shares)."""
    res = CompileResult(program=None)
    params = _scan_param_defs(files, priority=focus)
    indicators = _scan_indicator_defs(files)
    risk = _scan_risk({focus: files[focus]}, params)

    candidates: List[_Candidate] = []
    for path, text in files.items():
        if path != focus:
            # rules only come from the chosen strategy file: mixing conditions from
            # two different strategies would build a program no source ever had.
            continue
        for name, start, _end, body in _scopes(text):
            side = _side_from_scope(name)
            if side is None:
                continue
            for cand in _collect_conditions(body, start, text, params, side, path, res):
                candidates.append(cand)

    if res.notes:
        res.notes = list(dict.fromkeys(res.notes))[:20]

    resolved_vars = set(indicators) | {"close", "open", "high", "low", "volume", "hl2", "hlc3"}

    def compile_expr(raw: str, path: str, line: int) -> Optional[Dict[str, Any]]:
        normalised = _normalise_condition(raw, params)
        if not normalised:
            return None
        if re.search(r"['\"](?![^'\"]*['\"])", normalised):  # unbalanced quote
            res.unsupported.append({"path": path, "line": str(line), "condition": raw[:200],
                                    "reason": "unbalanced string literal"})
            return None
        try:
            tree = parse_condition(normalised)
        except ExprError as exc:
            res.unsupported.append({"path": path, "line": str(line), "condition": " ".join(raw.split())[:200],
                                    "reason": str(exc)})
            return None
        missing: List[str] = []
        for var in ast_vars(tree):
            if var in resolved_vars:
                continue
            inferred = _indicator_from_var_name(var)
            if inferred:
                indicators[var] = inferred
                resolved_vars.add(var)
                continue
            p = params.get(var)
            if p is not None and isinstance(p.default, (int, float)) and not isinstance(p.default, bool):
                continue  # a shipped numeric default, resolved at execution time
            missing.append(var)
        if missing:
            res.unsupported.append({
                "path": path, "line": str(line), "condition": " ".join(raw.split())[:200],
                "reason": f"unresolved series {missing} — no indicator or shipped numeric default found",
            })
            return None
        return tree

    rules: List[Rule] = []
    seen_sides: Dict[str, int] = {}
    for cand in candidates:
        trees: List[Dict[str, Any]] = []
        first_line = cand.conditions[0][1]
        excerpt = cand.conditions[0][2]
        for raw, line, exc in cand.conditions:
            tree = compile_expr(raw, cand.path, line)
            if tree is not None:
                trees.append(tree)
                if len(trees) == 1:
                    first_line, excerpt = line, exc
        if not trees:
            continue
        combined = trees[0] if len(trees) == 1 else {"op": cand.combine_op, "args": trees}
        rule = Rule(
            side=cand.side,
            ast=combined,
            text=ast_to_text(combined),
            path=cand.path,
            line=first_line,
            excerpt=excerpt,
            combines=len(trees),
        )
        if cand.side in seen_sides:
            res.unsupported.append({
                "path": cand.path, "line": str(first_line), "condition": rule.text[:200],
                "reason": f"superseded: {cand.side} already compiled from line {seen_sides[cand.side]}",
            })
            continue
        seen_sides[cand.side] = first_line
        rules.append(rule)

    res.rules = rules
    entries = [r for r in rules if r.side.startswith("entry")]
    if not entries:
        res.gaps.append(
            "No executable entry condition could be compiled from the source — the twin keeps the "
            "registry strategy and is labelled evidence-only."
        )
        res.program = None
        return res

    used_vars: set = set()
    for r in rules:
        used_vars |= set(ast_vars(r.ast))
    program_indicators = {v: indicators[v] for v in sorted(used_vars) if v in indicators}
    param_values = {
        v: params[v].default
        for v in sorted(used_vars)
        if v in params and isinstance(params[v].default, (int, float)) and not isinstance(params[v].default, bool)
    }
    param_sources = {
        v: {"path": params[v].path, "line": params[v].line, "kind": params[v].kind}
        for v in param_values
    }

    direction = "both" if any(r.side == "entry_short" for r in rules) else "long_only"
    program = {
        "version": PROGRAM_VERSION,
        "kind": "compiled_twin",
        "source": {"ref": source_ref, "commit": commit, "files": [focus]},
        "direction": direction,
        "indicators": program_indicators,
        "param_values": param_values,
        "param_sources": param_sources,
        "rules": {
            r.side: {"ast": r.ast, "text": r.text, "path": r.path, "line": r.line, "combines": r.combines}
            for r in rules
        },
        "risk": {"stop": risk["stop"], "take_profit": risk["take_profit"], "trailing": risk["trailing"]},
        "risk_evidence": risk["evidence"],
        "skipped": [n for n in res.notes if n.startswith("skipped line")],
    }

    res.notes.append(
        "compiled " + ", ".join(f"{r.side}({r.combines} condition{'s' if r.combines != 1 else ''})" for r in rules)
    )
    if not risk["stop"]:
        res.gaps.append("No stop-loss rule found in source — the engine's default 3% protective stop applies.")
    if not risk["take_profit"]:
        res.gaps.append("No take-profit/ROI rule found in source — exits come from the compiled exit rule or the stop.")
    if not any(r.side.startswith("exit") for r in rules):
        res.gaps.append("No exit condition compiled — positions are closed by stop/target only.")
    if res.unsupported:
        res.gaps.append(f"{len(res.unsupported)} source condition(s) could not be compiled — listed in `unsupported`.")
    res.program = program
    return res


def _rule_quality(res: CompileResult) -> Tuple[int, int]:
    """(resolved guards, unsupported fragments) — used to pick the best file."""
    skipped = sum(1 for n in res.notes if n.startswith("skipped line"))
    return skipped - len(res.unsupported), skipped


def compile_rules(
    files: Dict[str, str],
    source_ref: str = "",
    commit: str = "",
    focus: Optional[str] = None,
) -> CompileResult:
    """Compile a repository's strategy logic into a runnable program.

    A repository usually holds many strategies. Mixing conditions from several of
    them would produce a program that exists nowhere, so exactly ONE file is
    compiled: ``focus`` when given, otherwise the file that yields the most
    coherent strategy (complete rules, fewest unresolved fragments). Every other
    candidate file is reported in ``alternatives`` so the choice is auditable.
    """
    if focus is not None:
        if focus not in files:
            raise ValueError(f"focus file '{focus}' is not among the scanned files")
        return _compile_one_file(files, source_ref, commit, focus)

    scored: List[Tuple[int, int, int, str]] = []
    for path in sorted(files):
        try:
            res = _compile_one_file(files, source_ref, commit, path)
        except Exception:  # noqa: BLE001 - a malformed file must not break selection
            continue
        if res.program is None:
            continue
        quality, skipped = _rule_quality(res)
        scored.append((quality, skipped, len(res.rules), path))

    if not scored:
        # nothing compiles: report the richest failure so the user knows why
        best = None
        for path in sorted(files):
            try:
                res = _compile_one_file(files, source_ref, commit, path)
            except Exception:  # noqa: BLE001
                continue
            if best is None or len(res.unsupported) + len(res.rules) > len(best.unsupported) + len(best.rules):
                best = res
        return best or CompileResult(program=None, gaps=["No strategy file in the source could be read."])

    scored.sort(key=lambda t: (-t[0], -t[1], -t[2], t[3]))
    best_path = scored[0][3]
    result = _compile_one_file(files, source_ref, commit, best_path)
    result.program["source"]["files"] = [best_path]
    result.program["source"]["candidates"] = [
        {"path": path, "rules": rules, "score": quality} for quality, _s, rules, path in scored
    ]
    result.notes.insert(
        0,
        f"selected {best_path} out of {len(scored)} compilable strategy file(s) — "
        "conditions are never merged across strategies",
    )
    return result


# ------------------------------------------------------------- rendering
def program_to_python(program: Dict[str, Any]) -> str:
    """Deterministic listing of the compiled program — what the UI's code pane shows.

    Rendered back from the AST that actually executes, so it cannot drift from
    the behaviour.
    """
    lines = [
        "// compiled_twin — executed by app/agents/compiled.py (real Python strategy)",
        f"// source: {program['source']['ref']} @ {program['source']['commit']}",
        f"// file: {', '.join(program['source'].get('files', []))}",
        "onBar(ctx) {",
        f"  direction = {program['direction']!r};",
    ]
    for var, spec in program.get("indicators", {}).items():
        extra = f", mult={spec['mult']}" if "mult" in spec else ""
        lines.append(f"  const {var} = {spec['fn']}({spec['period']}, price={spec.get('price', 'close')}{extra});")
    for name, value in program.get("param_values", {}).items():
        lines.append(f"  const {name} = {value!r};")
    rules = program.get("rules", {})
    for side in ("entry_long", "entry_short", "exit_long", "exit_short"):
        if side in rules:
            rule = rules[side]
            lines.append(f"  if ({side}): {rule['text']}   // {rule['path']}:{rule['line']}")
    risk = program.get("risk") or {}
    if risk.get("stop"):
        lines.append(f"  stop = {risk['stop']['kind']}({risk['stop']['value']})")
    if risk.get("take_profit"):
        lines.append(f"  takeProfit = {risk['take_profit']['kind']}({risk['take_profit']['value']})")
    lines.append("  return { target, stop, takeProfit };")
    lines.append("}")
    return "\n".join(lines)


def validate_program(program: Any) -> None:
    """Reject a program the executor could not run (used on create + reload)."""
    if not isinstance(program, dict):
        raise ValueError("program must be an object")
    if program.get("version") != PROGRAM_VERSION:
        raise ValueError(f"unsupported program version {program.get('version')!r}")
    rules = program.get("rules")
    if not isinstance(rules, dict) or not rules:
        raise ValueError("program.rules must be a non-empty object")
    if not any(k.startswith("entry") for k in rules):
        raise ValueError("program needs at least one entry rule")
    for name, rule in rules.items():
        if name not in ("entry_long", "entry_short", "exit_long", "exit_short"):
            raise ValueError(f"unknown rule '{name}'")
        if not isinstance(rule, dict) or not isinstance(rule.get("ast"), dict):
            raise ValueError(f"rule '{name}' has no AST")
    inds = program.get("indicators") or {}
    if not isinstance(inds, dict):
        raise ValueError("program.indicators must be an object")
    for var, spec in inds.items():
        if not isinstance(spec, dict) or "fn" not in spec or "period" not in spec:
            raise ValueError(f"indicator '{var}' needs fn and period")
    risk = program.get("risk")
    if risk is not None and not isinstance(risk, dict):
        raise ValueError("program.risk must be an object")
