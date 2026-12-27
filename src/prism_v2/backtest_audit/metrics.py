"""Exact Rupee XIRR (Act/365.25) and start-of-day Daily Pre-Tax TWR metrics."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from datetime import date, datetime

import numpy as np
import numpy.typing as npt

from prism_v2.backtest_audit.contracts import BacktestValidationError, StrategyMetrics

_XIRR_POS_GRID: tuple[float, ...] = (
    0.0,
    0.02,
    0.05,
    0.10,
    0.20,
    0.35,
    0.70,
    1.1,
    2.0,
    4.0,
    8.0,
    20.0,
    50.0,
    150.0,
    400.0,
    650.0,
)
_XIRR_NEG_GRID: tuple[float, ...] = (
    0.0,
    -0.02,
    -0.05,
    -0.10,
    -0.25,
    -0.50,
    -0.90,
    -1.5,
    -2.5,
    -4.0,
    -7.0,
    -15.0,
    -30.0,
    -80.0,
    -200.0,
    -500.0,
)


def _check_finite_num(val: object, name: str) -> float:
    if isinstance(val, (bool, np.bool_)) or not isinstance(val, (int, float, np.number)):
        raise BacktestValidationError(f"{name} must be finite numeric, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise BacktestValidationError(f"{name} must be finite, got {val!r}")
    return out


def compute_xirr(cashflows: Sequence[tuple[date, float]]) -> float:
    """Solve Act/365.25 annualized IRR in u=ln(1+r) space with zero-overflow dual anchors."""
    if len(cashflows) < 2:
        raise BacktestValidationError("compute_xirr requires at least 2 dated cashflows")

    grouped: dict[date, float] = {}
    for dt, amt in cashflows:
        if not isinstance(dt, date) or isinstance(dt, datetime):
            raise BacktestValidationError(f"Cashflow date must be exact date, got {dt!r}")
        clean_amt = _check_finite_num(amt, "cashflow amount")
        grouped[dt] = grouped.get(dt, 0.0) + clean_amt

    ordered = sorted((dt, amt) for dt, amt in grouped.items() if abs(amt) > 0.0)
    if len(ordered) < 2:
        raise BacktestValidationError(
            "compute_xirr requires at least 2 distinct non-zero cashflows"
        )

    has_neg = any(amt < 0.0 for _, amt in ordered)
    has_pos = any(amt > 0.0 for _, amt in ordered)
    if not (has_neg and has_pos):
        raise BacktestValidationError(
            "compute_xirr requires both negative inflows and positive exits"
        )

    d0 = ordered[0][0]
    d_last = ordered[-1][0]
    if (d_last - d0).days <= 0:
        raise BacktestValidationError("compute_xirr requires non-zero calendar date span")

    # Discount from d0 for u >= 0 (exp <= 1) and compound from d_last for u < 0 (exp <= 1).
    terms_pos = [((dt - d0).days / 365.25, amt) for dt, amt in ordered]
    terms_neg = [((d_last - dt).days / 365.25, amt) for dt, amt in ordered]

    def _eval_pos(u_rate: float) -> float:
        total = 0.0
        for years, amt in terms_pos:
            exponent = -years * u_rate
            if exponent > -700.0:
                total += amt * math.exp(exponent)
        return total

    def _eval_neg(u_rate: float) -> float:
        total = 0.0
        for tau, amt in terms_neg:
            exponent = tau * u_rate
            if exponent > -700.0:
                total += amt * math.exp(exponent)
        return total

    f0 = _eval_pos(0.0)
    if abs(f0) < 1e-10:
        return 0.0

    def _scan_grid(
        grid: Sequence[float], eval_fn: Callable[[float], float]
    ) -> tuple[float, float, float] | None:
        prev_u = grid[0]
        prev_v = f0
        for cand_u in grid[1:]:
            cand_v = eval_fn(cand_u)
            if abs(cand_v) < 1e-10:
                return (cand_u, cand_u, cand_u)
            if (prev_v > 0.0 and cand_v < 0.0) or (prev_v < 0.0 and cand_v > 0.0):
                lo_u, hi_u = (prev_u, cand_u) if prev_u <= cand_u else (cand_u, prev_u)
                return (lo_u, hi_u, cand_u)
            prev_u, prev_v = cand_u, cand_v
        return None

    pos_match = _scan_grid(_XIRR_POS_GRID, _eval_pos)
    neg_match = _scan_grid(_XIRR_NEG_GRID, _eval_neg)

    chosen: tuple[float, float, Callable[[float], float]] | None = None
    if pos_match is not None and neg_match is not None:
        if abs(pos_match[2]) <= abs(neg_match[2]):
            chosen = (pos_match[0], pos_match[1], _eval_pos)
        else:
            chosen = (neg_match[0], neg_match[1], _eval_neg)
    elif pos_match is not None:
        chosen = (pos_match[0], pos_match[1], _eval_pos)
    elif neg_match is not None:
        chosen = (neg_match[0], neg_match[1], _eval_neg)

    if chosen is None:
        raise BacktestValidationError("compute_xirr failed to bracket a real annualized rate")

    lo, hi, eval_fn = chosen
    if lo == hi:
        return math.expm1(lo)
    f_lo = eval_fn(lo)
    for _ in range(120):
        mid = 0.5 * (lo + hi)
        f_mid = eval_fn(mid)
        if abs(f_mid) < 1e-10 or abs(hi - lo) < 1e-12:
            return math.expm1(mid)
        if (f_lo > 0.0 and f_mid > 0.0) or (f_lo < 0.0 and f_mid < 0.0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    return math.expm1(0.5 * (lo + hi))


def compute_daily_twr_series(
    dates: Sequence[date],
    nav: Sequence[float],
    inflows: Sequence[float],
    tax_outflows: Sequence[float],
) -> npt.NDArray[np.float64]:
    """Compute cashflow- & tax-adjusted start-of-day Daily Pre-Tax TWR returns."""
    n = len(dates)
    if not (len(nav) == n and len(inflows) == n and len(tax_outflows) == n):
        raise BacktestValidationError("dates, nav, inflows, and tax_outflows lengths must match")
    returns = np.zeros(n, dtype=np.float64)
    for idx in range(n):
        nav_i = _check_finite_num(nav[idx], f"nav[{idx}]")
        inflow_i = _check_finite_num(inflows[idx], f"inflows[{idx}]")
        tax_i = _check_finite_num(tax_outflows[idx], f"tax_outflows[{idx}]")
        if idx == 0:
            continue
        denom = float(nav[idx - 1]) + inflow_i
        if denom <= 0.0:
            returns[idx] = 0.0
        else:
            returns[idx] = (nav_i + tax_i) / denom - 1.0
    return returns


def _solve_xirr_or_total_loss(cashflows: Sequence[tuple[date, float]]) -> float:
    """Solve XIRR, returning -1.0 (-100%) on total wipeout where terminal value <= 0."""
    if (
        len(cashflows) >= 2
        and cashflows[-1][1] <= 0.0
        and any(amt < 0.0 for _, amt in cashflows[:-1])
        and cashflows[-1][0] > min(dt for dt, amt in cashflows[:-1] if amt < 0.0)
    ):
        return -1.0
    return compute_xirr(cashflows)


def compute_strategy_metrics(
    *,
    dates: Sequence[date],
    daily_twr: npt.NDArray[np.float64],
    pre_tax_cashflows: Sequence[tuple[date, float]],
    after_tax_cashflows: Sequence[tuple[date, float]],
    total_turnover_notional: float,
    average_nav: float,
    risk_free_rate: float = 0.065,
) -> StrategyMetrics:
    """Compute XIRR (Pre-Tax & After-Tax) alongside Daily TWR risk-adjusted metrics."""
    n = len(dates)
    if n < 2 or len(daily_twr) != n:
        raise BacktestValidationError("compute_strategy_metrics requires at least 2 daily bars")
    _check_finite_num(total_turnover_notional, "total_turnover_notional")
    _check_finite_num(average_nav, "average_nav")
    _check_finite_num(risk_free_rate, "risk_free_rate")
    for idx, val in enumerate(daily_twr):
        _check_finite_num(val, f"daily_twr[{idx}]")

    pre_xirr = _solve_xirr_or_total_loss(pre_tax_cashflows)
    after_xirr = _solve_xirr_or_total_loss(after_tax_cashflows)

    first_invested_idx = 0
    for cf_dt, amt in pre_tax_cashflows:
        if amt < 0.0:
            for idx, d in enumerate(dates):
                if d >= cf_dt:
                    first_invested_idx = idx
                    break
            break

    # Bar 0 initializes daily_twr[0]=0.0 (Close[0]); bars >=1 include T Open->Close return!
    start_slice = 1 if first_invested_idx == 0 else first_invested_idx
    active_twr = daily_twr[start_slice:]
    if len(active_twr) == 0:
        cal_years = max((dates[-1] - dates[0]).days / 365.25, 1.0 / 365.25)
        return StrategyMetrics(
            pre_tax_xirr=pre_xirr,
            after_tax_xirr=after_xirr,
            twr_cagr=0.0,
            max_drawdown=0.0,
            sharpe_ratio=0.0,
            sortino_ratio=0.0,
            calmar_ratio=0.0,
            turnover_ratio=(total_turnover_notional / average_nav) if average_nav > 0 else 0.0,
            trading_days=n,
            calendar_years=cal_years,
        )

    wealth = np.cumprod(1.0 + active_twr)
    start_bar = dates[first_invested_idx]
    cal_days = max((dates[-1] - start_bar).days, 1)
    cal_years = cal_days / 365.25
    terminal_wealth = float(wealth[-1])
    twr_cagr = (terminal_wealth ** (1.0 / cal_years) - 1.0) if terminal_wealth > 0.0 else -1.0

    wealth_curve = np.concatenate(([1.0], wealth))
    peaks = np.maximum.accumulate(wealth_curve)
    drawdowns = wealth_curve / peaks - 1.0
    max_dd = float(np.min(drawdowns))

    ann_vol = float(np.std(active_twr, ddof=1) * math.sqrt(252.0)) if len(active_twr) > 1 else 0.0
    sharpe = ((twr_cagr - risk_free_rate) / ann_vol) if ann_vol > 0.0 else 0.0

    daily_rf = (1.0 + risk_free_rate) ** (1.0 / 252.0) - 1.0
    downside_diffs = np.minimum(0.0, active_twr - daily_rf)
    downside_rms = math.sqrt(float(np.mean(downside_diffs * downside_diffs)))
    downside_dev = downside_rms * math.sqrt(252.0)
    sortino = ((twr_cagr - risk_free_rate) / downside_dev) if downside_dev > 0.0 else 0.0
    calmar = (twr_cagr / abs(max_dd)) if max_dd < 0.0 else 0.0
    turnover_ratio = (total_turnover_notional / average_nav) if average_nav > 0.0 else 0.0

    return StrategyMetrics(
        pre_tax_xirr=pre_xirr,
        after_tax_xirr=after_xirr,
        twr_cagr=twr_cagr,
        max_drawdown=max_dd,
        sharpe_ratio=sharpe,
        sortino_ratio=sortino,
        calmar_ratio=calmar,
        turnover_ratio=turnover_ratio,
        trading_days=len(active_twr) if first_invested_idx >= 1 else len(active_twr) + 1,
        calendar_years=cal_years,
    )
