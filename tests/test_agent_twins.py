"""Agent Twin extraction — offline analysis tests.

Invariant under test: a twin inherits only mechanisms actually present in its
source, each with file+line evidence. Nothing is invented; unreachable or
empty sources produce explicit gaps instead of fabricated strategy logic.
"""
from app.agents.extract import (
    Extraction,
    _is_candidate,
    analyze_sources,
    parse_repo_ref,
    rank_candidates,
)
from app.strategies.registry import REGISTRY


def test_parse_repo_ref_accepts_common_forms():
    assert parse_repo_ref("owner/repo") == ("owner", "repo")
    assert parse_repo_ref("https://github.com/owner/repo") == ("owner", "repo")
    assert parse_repo_ref("https://github.com/owner/repo.git") == ("owner", "repo")
    assert parse_repo_ref("github.com/owner/repo/") == ("owner", "repo")


def test_parse_repo_ref_rejects_bare_name():
    import pytest

    with pytest.raises(ValueError):
        parse_repo_ref("justaname")


def test_analyze_detects_indicators_with_evidence():
    files = {
        "app/strategies/mine.py": (
            "def on_bar(ctx):\n"
            "    ema_fast = ema(closes, 21)\n"
            "    ema_slow = ema(closes, 55)\n"
            "    if rsi(closes, 14) < 30:\n"
            "        return {'target': 1, 'stop': close - 2 * atr(closes, 14)}\n"
        )
    }
    ex = analyze_sources(files, source_ref="acme/bot")
    assert "ema" in ex.indicators
    assert "rsi" in ex.indicators
    assert "atr" in ex.indicators
    assert "stop_loss" in ex.mechanisms
    # every detected mechanism must carry a real locator
    for ev in ex.evidence:
        assert ev.path == "app/strategies/mine.py"
        assert ev.line >= 1
        assert ev.excerpt


def test_analyze_never_invents_when_source_is_empty():
    ex = analyze_sources({}, source_ref="acme/empty")
    assert ex.indicators == []
    assert ex.mechanisms == []
    assert ex.params == {}
    assert ex.gaps, "empty source must report gaps"
    assert any("No extractable trading evidence" in g for g in ex.gaps)


def test_analyze_reports_gaps_for_missing_exits_and_validation():
    ex = analyze_sources({"x.py": "ema_fast = ema(c, 9)\nema_slow = ema(c, 21)\n"})
    assert "stop_loss" not in ex.mechanisms
    assert any("stop loss" in g.lower() for g in ex.gaps)
    assert any("validation" in g.lower() for g in ex.gaps)


def test_selected_strategy_is_a_real_registry_strategy():
    files = {"s.py": "donchian_upper = max(highs[-20:])\nbreakout = close > donchian_upper\n"}
    ex = analyze_sources(files)
    assert ex.strategy_type in REGISTRY
    assert ex.strategy_type == "DONCHIAN_BREAKOUT"


def test_params_are_limited_to_declared_gene_space():
    """Harvested numbers must be clamped/dropped by the real strategy contract."""
    files = {"s.py": "ema_fast = 9\nema_slow = 21\ncompletely_made_up_param = 99\n"}
    ex = analyze_sources(files)
    valid = set(REGISTRY[ex.strategy_type]().param_space)
    assert set(ex.params) <= valid
    assert "completely_made_up_param" not in ex.params


def test_numeric_defaults_are_real_values_from_source():
    files = {"s.py": "ema_fast = 9\nema_slow = 34\nrsi_period = 21\n"}
    ex = analyze_sources(files)
    assert ex.params.get("ema_fast") == 9
    assert ex.params.get("ema_slow") == 34
    assert ex.params.get("rsi_period") == 21


def test_svg_stopcolor_is_not_a_stop_loss():
    """Regression: CSS/SVG 'stopColor' was previously counted as a stop loss."""
    files = {"ui/Chart.tsx": '<stop offset="5%" stopColor="#f59e0b" stopOpacity={0.6} />\n'}
    ex = analyze_sources(files)
    assert "stop_loss" not in ex.mechanisms


def test_candidate_filter_skips_assets_and_locks():
    assert not _is_candidate("public/assets/hero.png")
    assert not _is_candidate("package-lock.json")
    assert not _is_candidate("node_modules/x/index.js")
    assert _is_candidate("app/strategies/registry.py")


def test_rank_prefers_engine_over_ui_components():
    """Presentation files must never outrank real logic modules."""
    paths = [
        "src/components/StrategyAlphaChart.tsx",
        "app/strategies/registry.py",
        "server/engine/marketEngine.ts",
    ]
    ranked = rank_candidates(paths)
    assert ranked[0] in ("app/strategies/registry.py", "server/engine/marketEngine.ts")
    assert ranked.index("src/components/StrategyAlphaChart.tsx") == len(ranked) - 1


def test_rank_drops_unrelated_ui_files_entirely():
    """A chart component with no strategy vocabulary is not evidence at all."""
    assert rank_candidates(["src/components/FancyChart.tsx"]) == []


def test_extraction_dict_is_json_serializable():
    import json

    ex = analyze_sources({"s.py": "ema_fast = 9\nrsi(closes, 14)\n"}, source_ref="a/b", commit="abc123")
    payload = json.loads(json.dumps(ex.as_dict()))
    assert payload["sourceRef"] == "a/b"
    assert payload["sourceCommit"] == "abc123"
    assert isinstance(payload["evidence"], list)


def test_extraction_dataclass_defaults_are_independent():
    a, b = Extraction(), Extraction()
    a.gaps.append("x")
    assert b.gaps == []
