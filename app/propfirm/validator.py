from __future__ import annotations

import itertools
import math
from datetime import datetime, timezone, timedelta
from statistics import NormalDist
from typing import Any

import numpy as np


def wilson_lower_bound(passes: int, total: int, z: float = 1.959963984540054) -> float:
    if total <= 0:
        return 0.0
    p = passes / total
    den = 1 + z * z / total
    center = p + z * z / (2 * total)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total)
    return max(0.0, (center - margin) / den)


def _finite(value: Any, name: str, minimum: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be numeric") from None
    if not math.isfinite(number) or number < minimum:
        raise ValueError(f"{name} must be finite and >= {minimum}")
    return number


def _overfit_gates(candidate_returns: list[list[float]]) -> tuple[float | None, float | None, list[str]]:
    if len(candidate_returns) <= 1:
        return None, None, []
    matrix = np.asarray(candidate_returns, dtype=float)
    if matrix.ndim != 2 or matrix.shape[1] < 2 or matrix.shape[0] < 16 or not np.isfinite(matrix).all():
        return None, None, ["DSR/PBO nicht berechenbar: Kandidaten-Matrix benötigt >=16 Zeitpunkte je Set und endliche Werte."]
    n, k = matrix.shape
    sharpes = matrix.mean(axis=0) / np.maximum(matrix.std(axis=0, ddof=1), 1e-12)
    best_index = int(np.argmax(sharpes))
    best = float(sharpes[best_index])
    best_returns = matrix[:, best_index]
    centered = best_returns - best_returns.mean()
    sigma = max(float(best_returns.std(ddof=1)), 1e-12)
    skew = float(np.mean(centered ** 3) / sigma ** 3)
    kurtosis = float(np.mean(centered ** 4) / sigma ** 4)
    variance = (1 - skew * best + ((kurtosis - 1) / 4) * best * best) / max(n - 1, 1)
    se = math.sqrt(max(variance, 1e-12))
    gamma = 0.5772156649015329
    normal = NormalDist()
    expected_max_z = (1 - gamma) * normal.inv_cdf(1 - 1 / k) + gamma * normal.inv_cdf(1 - 1 / (k * math.e))
    expected_max_sharpe = expected_max_z * se
    dsr = float(normal.cdf((best - expected_max_sharpe) / se))
    blocks = np.array_split(np.arange(n), 8)
    pbo_bad = 0
    comparisons = 0
    for train_blocks in itertools.combinations(range(8), 4):
        train_ix = np.concatenate([blocks[i] for i in train_blocks])
        test_ix = np.concatenate([blocks[i] for i in range(8) if i not in train_blocks])
        train_sharpes = matrix[train_ix].mean(axis=0) / np.maximum(matrix[train_ix].std(axis=0, ddof=1), 1e-12)
        chosen = int(np.argmax(train_sharpes))
        test_sharpes = matrix[test_ix].mean(axis=0) / np.maximum(matrix[test_ix].std(axis=0, ddof=1), 1e-12)
        rank = int(np.sum(test_sharpes <= test_sharpes[chosen]))
        pbo_bad += rank <= k / 2
        comparisons += 1
    return dsr, pbo_bad / max(comparisons, 1), []


def run_autotest(trades: list[dict[str, Any]], rules: dict[str, Any], runs: int, costs: dict[str, Any], candidate_returns: list[list[float]] | None = None, tested_parameter_sets: int = 1) -> dict[str, Any]:
    if not 1 <= int(runs) <= 1000:
        raise ValueError("runs must be between 1 and 1000")
    initial = _finite(rules.get("initialBalance"), "initialBalance", 1)
    daily_pct = _finite(rules.get("dailyLossLimitPct"), "dailyLossLimitPct", 0.01)
    dd_pct = _finite(rules.get("maxDrawdownPct"), "maxDrawdownPct", 0.01)
    target_pct = _finite(rules.get("profitTargetPct"), "profitTargetPct", 0.01)
    spread_bps = _finite(costs.get("spreadBps"), "spreadBps")
    slippage_bps = _finite(costs.get("slippageBps"), "slippageBps")
    commission_bps = _finite(costs.get("commissionBps"), "commissionBps")
    if not isinstance(trades, list) or not trades:
        raise ValueError("OOS trade list is empty")
    parsed: list[dict[str, Any]] = []
    for index, trade in enumerate(trades):
        try:
            dt = datetime.fromisoformat(str(trade["exit_time"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                raise ValueError
            notional = _finite(trade["notional_usd"], f"trade[{index}].notional_usd", 0.01)
            gross = float(trade["gross_pnl_usd"])
            if not math.isfinite(gross):
                raise ValueError
            mae = abs(float(trade.get("mae_pct", 0.0)))
            if not math.isfinite(mae):
                raise ValueError
            parsed.append({"day": dt.astimezone(timezone.utc).date().isoformat(), "notional": notional,
                           "gross": gross, "mae_pct": mae,
                           "fee": _finite(trade.get("fee_usd", 0), f"trade[{index}].fee_usd"),
                           "funding": _finite(trade.get("funding_usd", 0), f"trade[{index}].funding_usd")})
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError(f"OOS trade {index + 1} lacks finite gross_pnl_usd, notional_usd, fee/funding and timezone-aware exit_time") from None
    warnings: list[str] = []
    measured_single_trade_loss_pct = max((trade["notional"] * trade["mae_pct"] / 100) / initial * 100 for trade in parsed)
    declared_stop_pct = rules.get("worstSingleStopLossPct")
    stop_loss_pct = max(measured_single_trade_loss_pct, _finite(declared_stop_pct, "worstSingleStopLossPct") if declared_stop_pct is not None else 0.0)
    if stop_loss_pct > daily_pct:
        warnings.append("Sanity-Check: gemessener intratrade MAE/einzelner Stop-Loss kann das Daily Loss Limit überschreiten.")
    groups: dict[str, list[dict[str, Any]]] = {}
    for t in parsed:
        groups.setdefault(t["day"], []).append(t)
    group_values = list(groups.values())
    rng = np.random.default_rng()
    dd_values: list[float] = []
    passed = daily_failures = 0
    failed_reasons: dict[str, int] = {}
    days_per_path = max(len(group_values), 1)
    daily_limit = initial * daily_pct / 100
    dd_limit = initial * dd_pct / 100
    target = initial * target_pct / 100
    for _ in range(int(runs)):
        balance = initial
        hwm = initial
        max_dd = 0.0
        hit_daily = False
        failed_reason = ""
        elapsed_days = 0
        sampled_trades = 0
        day_index = 0
        while day_index < days_per_path or sampled_trades < len(parsed):
            block = group_values[int(rng.integers(0, len(group_values)))]
            sampled_trades += len(block)
            day_index += 1
            day_start_balance = balance
            day_start_equity = balance
            day_start_reference = max(day_start_balance, day_start_equity)
            for t in block:
                # Genuinely charge observed commission/funding plus explicit spread and slippage.
                commission = max(t["fee"], t["notional"] * commission_bps / 10000)
                pnl = t["gross"] - commission - t["funding"] - t["notional"] * 2 * (spread_bps + slippage_bps) / 10000
                mae_loss = t["notional"] * t["mae_pct"] / 100
                intratrade_equity = balance - mae_loss
                balance += pnl
                equity = min(balance, intratrade_equity)
                if rules.get("drawdownType", "static") == "trailing":
                    hwm = max(hwm, balance)
                    reference = hwm
                else:
                    reference = initial
                current_dd = max(0.0, reference - equity)
                max_dd = max(max_dd, current_dd)
                if day_start_reference - equity >= daily_limit:
                    hit_daily, failed_reason = True, "daily_loss_limit"
                    break
                if current_dd >= dd_limit:
                    failed_reason = "max_drawdown"
                    break
            if failed_reason:
                break
            elapsed_days += 1
        dd_values.append(max_dd / initial * 100)
        if hit_daily:
            daily_failures += 1
        minimum_days = int(_finite(rules.get("minimumTradingDays", 0), "minimumTradingDays"))
        if not failed_reason and balance >= initial + target and elapsed_days >= minimum_days:
            passed += 1
        else:
            reason = failed_reason or ("minimum_trading_days_not_met" if balance >= initial + target and elapsed_days < minimum_days else "profit_target_not_reached")
            failed_reasons[reason] = failed_reasons.get(reason, 0) + 1
    lcb = wilson_lower_bound(passed, int(runs))
    dd95 = float(np.quantile(np.asarray(dd_values), 0.95)) if dd_values else 100.0
    daily_violation = daily_failures / int(runs)
    candidate_count = max(int(tested_parameter_sets), len(candidate_returns[0]) if candidate_returns and isinstance(candidate_returns[0], list) else 1)
    dsr, pbo, overfit_warnings = _overfit_gates(candidate_returns or [])
    warnings.extend(overfit_warnings)
    gates = {
        "sampleSize": int(runs) >= 30 and len(parsed) >= 100,
        "wilson": lcb >= 0.65,
        "tailRisk": dd95 <= 0.80 * dd_pct,
        "dailyLoss": daily_violation <= 0.05,
        "overfit": candidate_count <= 1 or (dsr is not None and dsr >= 0.95 and pbo is not None and pbo <= 0.50),
    }
    reasons = [name for name, ok in gates.items() if not ok]
    badge = "Validiert / Robust" if all(gates.values()) else ("Nicht bestanden" if passed == 0 or daily_violation > 0.25 else "Hohes Risiko")
    return {"runs": int(runs), "oosTrades": len(parsed), "passes": passed, "passRate": passed / int(runs),
            "wilsonLcb95": lcb, "maxDrawdownP95Pct": dd95, "dailyLossViolationProbability": daily_violation,
            "dsr": dsr, "pbo": pbo, "badge": badge, "gates": gates, "failedGates": reasons,
            "failureReasons": failed_reasons, "warnings": warnings, "costModelBps": {"spread": spread_bps, "slippage": slippage_bps, "commission": commission_bps}}
