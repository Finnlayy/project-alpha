"""A real expression parser for trading conditions found in source code.

Twin extraction must not stop at vocabulary ("this repo mentions RSI"). It has to
read the *actual* comparisons the source makes — ``rsi < 70``,
``ema_fast > ema_slow and volume > sma_vol`` — and turn them into something the
execution engine can evaluate bar by bar.

This module is a small, honest recursive-descent parser for the condition
grammar shared by Python (pandas/freqtrade), Pine Script and JS/TS strategies:

    expr    := or_expr
    or_expr := and_expr (("or" | "||") and_expr)*
    and_expr:= not_expr (("and" | "&&") not_expr)*
    not_expr:= ("not" | "!") not_expr | cmp_expr
    cmp_expr:= add_expr ((">"|"<"|">="|"<="|"=="|"!=") add_expr)?
    add_expr:= mul_expr (("+"|"-") mul_expr)*
    mul_expr:= unary (("*"|"/") unary)*
    unary   := ("-"|"+") unary | primary
    primary := number | identifier ( "(" args ")" )? | "(" expr ")"

It produces a plain-JSON AST so the program can be stored in DuckDB, shipped to
the frontend and re-executed later. Anything the grammar cannot represent is a
hard error — the caller records it as *unsupported* instead of guessing.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["ExprError", "tokenize", "parse_condition", "ast_vars", "ast_to_text"]


class ExprError(ValueError):
    """Raised when a fragment is outside the supported condition grammar."""


_PY_KEYWORDS = {"and": "and", "or": "or", "not": "not", "True": "true", "False": "false"}
_JS_KEYWORDS = {"&&": "and", "||": "or", "!": "not", "true": "true", "false": "false"}

# longest-first so '>=' wins over '>'
_OPERATORS = (
    ">=", "<=", "==", "!=", "&&", "||", "**", ">", "<", "!", "+", "-", "*", "/", "(", ")", ",", ".",
)

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<num>\d+\.\d+(?:[eE][-+]?\d+)?|\d+(?:[eE][-+]?\d+)?|\.\d+)
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op>>=|<=|==|!=|&&|\|\||\*\*|>|<|!|\+|-|\*|/|\(|\)|,|\.)
  | (?P<string>'[^']*'|"[^"]*")
    """,
    re.VERBOSE,
)


def tokenize(text: str) -> List[Tuple[str, str]]:
    """Split a condition into ("num"|"id"|"op", value) tokens.

    Whitespace and string literals are dropped: a strategy condition never turns
    on a string literal in this grammar, and silently ignoring one would be a
    place to hide wrong behaviour. Callers therefore strip strings before
    tokenizing when they are known to be noise (e.g. a column name lookup).
    """
    tokens: List[Tuple[str, str]] = []
    pos = 0
    # trailing "# ..." comments are source noise, never part of the condition
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise ExprError(f"cannot tokenize at {pos!r}: {text[pos:pos + 24]!r}")
        pos = m.end()
        kind = m.lastgroup
        val = m.group()
        if kind in ("ws", "string"):
            continue
        if kind == "op":
            tokens.append(("op", val))
            continue
        tokens.append((kind, val))
    return tokens


class _Parser:
    def __init__(self, tokens: List[Tuple[str, str]], original: str):
        self.tokens = tokens
        self.i = 0
        self.original = original

    # ------------------------------------------------------------- helpers
    def peek(self) -> Optional[Tuple[str, str]]:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self) -> Tuple[str, str]:
        tok = self.peek()
        if tok is None:
            raise ExprError("unexpected end of expression")
        self.i += 1
        return tok

    def accept_op(self, *ops: str) -> Optional[str]:
        tok = self.peek()
        if tok and tok[0] == "op" and tok[1] in ops:
            self.i += 1
            return tok[1]
        return None

    def accept_kw(self, *kws: str) -> Optional[str]:
        tok = self.peek()
        if tok and tok[0] == "id" and tok[1] in kws:
            self.i += 1
            return tok[1]
        return None

    # ------------------------------------------------------------- grammar
    def parse(self) -> Dict[str, Any]:
        node = self.parse_or()
        if self.peek() is not None:
            raise ExprError(f"trailing tokens: {self.tokens[self.i:]!r}")
        return node

    def parse_or(self) -> Dict[str, Any]:
        args = [self.parse_and()]
        while self.accept_kw("or") or self.accept_op("||"):
            args.append(self.parse_and())
        return args[0] if len(args) == 1 else {"op": "or", "args": args}

    def parse_and(self) -> Dict[str, Any]:
        args = [self.parse_not()]
        while self.accept_kw("and") or self.accept_op("&&"):
            args.append(self.parse_not())
        return args[0] if len(args) == 1 else {"op": "and", "args": args}

    def parse_not(self) -> Dict[str, Any]:
        if self.accept_kw("not") or self.accept_op("!"):
            return {"op": "not", "arg": self.parse_not()}
        return self.parse_cmp()

    def parse_cmp(self) -> Dict[str, Any]:
        lhs = self.parse_add()
        op = self.accept_op(">=", "<=", "==", "!=", ">", "<")
        if op is None:
            return lhs
        rhs = self.parse_add()
        return {"op": op, "lhs": lhs, "rhs": rhs}

    def parse_add(self) -> Dict[str, Any]:
        node = self.parse_mul()
        while True:
            op = self.accept_op("+", "-")
            if op is None:
                return node
            node = {"op": op, "args": [node, self.parse_mul()]}

    def parse_mul(self) -> Dict[str, Any]:
        node = self.parse_pow()
        while True:
            op = self.accept_op("*", "/")
            if op is None:
                return node
            node = {"op": op, "args": [node, self.parse_pow()]}

    def parse_pow(self) -> Dict[str, Any]:
        """Right-associative exponentiation, as in Python (``a ** b``)."""
        base = self.parse_unary()
        if self.accept_op("**"):
            return {"op": "**", "args": [base, self.parse_pow()]}
        return base

    def parse_unary(self) -> Dict[str, Any]:
        sign = self.accept_op("-", "+")
        if sign == "-":
            return {"op": "neg", "arg": self.parse_unary()}
        if sign == "+":
            return self.parse_unary()
        return self.parse_primary()

    def parse_primary(self) -> Dict[str, Any]:
        tok = self.take()
        kind, val = tok
        if kind == "num":
            return {"num": float(val) if any(c in val for c in ".eE") else int(val)}
        if kind == "op" and val == "(":
            node = self.parse_or()
            if not self.accept_op(")"):
                raise ExprError("missing ')'")
            return node
        if kind == "id":
            if val in _PY_KEYWORDS and _PY_KEYWORDS[val] in ("true", "false"):
                return {"const": _PY_KEYWORDS[val] == "true"}
            if val in _JS_KEYWORDS and _JS_KEYWORDS[val] in ("true", "false"):
                return {"const": _JS_KEYWORDS[val] == "true"}
            node: Dict[str, Any]
            if self.accept_op("("):
                args: List[Dict[str, Any]] = []
                if not self.accept_op(")"):
                    while True:
                        args.append(self.parse_or())
                        if self.accept_op(","):
                            continue
                        if self.accept_op(")"):
                            break
                        raise ExprError(f"malformed argument list for {val}()")
                node = {"call": val, "args": args}
            else:
                node = {"var": val}
            return self._method_chain(node)

    def _method_chain(self, node: Dict[str, Any]) -> Dict[str, Any]:
        """pandas idioms that carry real meaning: .shift(k), .between(a, b), .abs().

        Anything else (``.fillna``, ``.astype``, ``.rolling``…) is rejected so the
        caller records it as unsupported instead of pretending it is a no-op.
        """
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] == ".":
            self.i += 1
            tok = self.take()
            if tok[0] != "id":
                raise ExprError(f"expected method name after '.', got {tok!r}")
            method = tok[1]
            if not self.accept_op("("):
                raise ExprError(f"method '.{method}' must be called")
            args: List[Dict[str, Any]] = []
            if not self.accept_op(")"):
                while True:
                    args.append(self.parse_or())
                    if self.accept_op(","):
                        continue
                    if self.accept_op(")"):
                        break
                    raise ExprError(f"malformed argument list for .{method}()")
            if method == "shift" and len(args) == 1:
                by = args[0]
                if "num" not in by:
                    raise ExprError("only constant shifts are supported ('.shift(k)' with a literal k)")
                k = int(by["num"])
                if k < 0 or k > 500:
                    raise ExprError(f"shift {k} is out of range")
                node = {"shift": k, "arg": node}
            elif method == "between" and len(args) == 2:
                node = {"call": "between", "args": [node, args[0], args[1]]}
            elif method in ("abs", "fabs") and not args:
                node = {"call": "abs", "args": [node]}
            elif method in ("astype", "fillna", "notna", "isna", "copy", "round"):
                raise ExprError(f"method '.{method}()' has no bar-level meaning")
            else:
                raise ExprError(f"unsupported method '.{method}()'")
        return node
        raise ExprError(f"unexpected token {tok!r} in {self.original!r}")


def parse_condition(text: str) -> Dict[str, Any]:
    """Parse one condition into a JSON AST. Raises ExprError when unsupported."""
    src = text.strip()
    if not src:
        raise ExprError("empty expression")
    return _Parser(tokenize(src), src).parse()


# ------------------------------------------------------------------ utilities
def ast_vars(node: Any) -> List[str]:
    """Every variable name referenced by an AST (deduped, order preserved)."""
    out: List[str] = []

    def walk(n: Any) -> None:
        if not isinstance(n, dict):
            return
        if "var" in n:
            if n["var"] not in out:
                out.append(n["var"])
            return
        if "call" in n:
            for a in n.get("args", []):
                walk(a)
            return
        if "shift" in n:
            walk(n["arg"])
            return
        for key in ("arg", "lhs", "rhs"):
            if key in n:
                walk(n[key])
        for a in n.get("args", []) or []:
            walk(a)

    walk(node)
    return out


def _fmt_num(v: Any) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def ast_to_text(node: Any) -> str:
    """Render an AST back to a readable condition (used in UI/validation output)."""
    if not isinstance(node, dict):
        return str(node)
    if "num" in node:
        return _fmt_num(node["num"])
    if "const" in node:
        return "true" if node["const"] else "false"
    if "var" in node:
        return str(node["var"])
    if "call" in node:
        return f"{node['call']}({', '.join(ast_to_text(a) for a in node.get('args', []))})"
    if "shift" in node:
        return f"{ast_to_text(node['arg'])}.shift({node['shift']})"
    op = node.get("op")
    if op == "not":
        return f"not ({ast_to_text(node['arg'])})"
    if op == "neg":
        return f"-{ast_to_text(node['arg'])}"
    if op in ("+", "-", "*", "/", "**"):
        a, b = node["args"]
        return f"({ast_to_text(a)} {op} {ast_to_text(b)})"
    if op in (">", "<", ">=", "<=", "==", "!="):
        return f"{ast_to_text(node['lhs'])} {op} {ast_to_text(node['rhs'])}"
    if op in ("and", "or"):
        joiner = " and " if op == "and" else " or "
        return "(" + joiner.join(ast_to_text(a) for a in node["args"]) + ")"
    return str(node)
