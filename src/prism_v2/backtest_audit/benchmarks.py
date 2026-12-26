"""Matched-cashflow continuous-fractional TRI benchmark simulator (Sec 112A)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime
from typing import SupportsFloat

import numpy as np
import pandas as pd

from prism_v2.backtest_audit.contracts import (
    BacktestDataError,
    BacktestValidationError,
    BenchmarkResult,
    LiquidationAudit,
)
from prism_v2.backtest_audit.metrics import (
    compute_daily_twr_series,
    compute_strategy_metrics,
)
from prism_v2.market_data.contracts import HistoricalSeries, TaxCategory
from prism_v2.tax_ledger.contracts import RealizedGainRecord, TaxPolicy
from prism_v2.tax_ledger.tax_rules import compute_fy_tax_summary, indian_fy, is_long_term


def _extract_bar_price(bars: pd.DataFrame, trade_date: date, col: str) -> float:
    ts = pd.Timestamp(trade_date)
    raw = bars.at[ts, col]
    if isinstance(raw, (bool, np.bool_)) or not isinstance(raw, SupportsFloat):
        raise BacktestDataError(f"Invalid numeric bar value at {trade_date} {col}: {raw!r}")
    out = float(raw)
    if not math.isfinite(out) or out <= 0.0:
        raise BacktestDataError(f"Bar price must be finite > 0 at {trade_date} {col}: {out!r}")
    return out


def _validate_non_neg_float(value: object, name: str, *, max_val: float = 1e12) -> float:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.number)):
        raise BacktestValidationError(f"{name} must be finite numeric, got {value!r}")
    out = float(value)
    if not math.isfinite(out) or out < 0.0 or out > max_val:
        raise BacktestValidationError(f"{name} must be finite in [0, {max_val:g}], got {value!r}")
    return out


def simulate_tri_benchmark(
    series: HistoricalSeries,
    *,
    deposit_schedule: Sequence[tuple[date, float]],
    all_dates: Sequence[date],
    buy_slippage_bps: float = 10.0,
    buy_statutory_bps: float = 1.5,
    sell_slippage_bps: float = 10.0,
    sell_statutory_bps: float = 12.0,
    sell_dp_fee: float = 15.93,
    tax_policy: TaxPolicy | None = None,
    external_ltcg_used: float = 0.0,
    risk_free_rate: float = 0.065,
) -> BenchmarkResult:
    """Simulate 100% matched-cashflow continuous fractional TRI SIP + terminal Sec 112A exit."""
    if not all_dates or len(all_dates) < 2:
        raise BacktestValidationError("Benchmark simulation requires at least 2 dates")
    if not deposit_schedule:
        raise BacktestValidationError("Benchmark simulation requires non-empty deposit_schedule")

    _validate_non_neg_float(buy_slippage_bps, "buy_slippage_bps", max_val=9_999.0)
    _validate_non_neg_float(buy_statutory_bps, "buy_statutory_bps", max_val=9_999.0)
    _validate_non_neg_float(sell_slippage_bps, "sell_slippage_bps", max_val=9_999.0)
    _validate_non_neg_float(sell_statutory_bps, "sell_statutory_bps", max_val=9_999.0)
    _validate_non_neg_float(sell_dp_fee, "sell_dp_fee", max_val=100_000.0)
    _validate_non_neg_float(external_ltcg_used, "external_ltcg_used")
    _validate_non_neg_float(risk_free_rate, "risk_free_rate", max_val=1.0)

    valid_dates = set(all_dates)
    policy = tax_policy or TaxPolicy()
    deposits_by_date: dict[date, float] = {}
    for dep_dt, amt in deposit_schedule:
        if not isinstance(dep_dt, date) or isinstance(dep_dt, datetime):
            raise BacktestValidationError(f"Deposit date must be exact date, got {dep_dt!r}")
        if dep_dt not in valid_dates:
            raise BacktestValidationError(f"Deposit date {dep_dt} missing from benchmark dates")
        clean_amt = _validate_non_neg_float(amt, "benchmark deposit")
        if clean_amt > 0.0:
            deposits_by_date[dep_dt] = deposits_by_date.get(dep_dt, 0.0) + clean_amt

    if not deposits_by_date:
        raise BacktestValidationError("Benchmark deposit_schedule has zero positive inflows")

    buy_mult = (1.0 + buy_slippage_bps / 10_000.0) * (1.0 + buy_statutory_bps / 10_000.0)
    # Fractional TRI FIFO lots: (acquired_date, frac_units, unit_cost)
    tri_lots: list[tuple[date, float, float]] = []
    total_units = 0.0
    total_contributed = 0.0
    total_turnover = 0.0

    navs: list[float] = []
    inflows: list[float] = []
    tax_outflows: list[float] = []
    cashflows_raw: list[tuple[date, float]] = []

    for d_t in all_dates:
        day_inflow = deposits_by_date.get(d_t, 0.0)
        if day_inflow > 0.0:
            open_px = _extract_bar_price(series.bars, d_t, "Open")
            eff_cost = open_px * buy_mult
            units = day_inflow / eff_cost
            tri_lots.append((d_t, units, eff_cost))
            total_units += units
            total_contributed += day_inflow
            total_turnover += day_inflow
            cashflows_raw.append((d_t, -day_inflow))

        close_px = _extract_bar_price(series.bars, d_t, "Close")
        navs.append(total_units * close_px)
        inflows.append(day_inflow)
        tax_outflows.append(0.0)

    final_dt = all_dates[-1]
    final_close = _extract_bar_price(series.bars, final_dt, "Close")
    sell_px = final_close * (1.0 - sell_slippage_bps / 10_000.0)
    gross_exit = total_units * sell_px
    stat_cost = gross_exit * (sell_statutory_bps / 10_000.0) + (
        sell_dp_fee if total_units > 0.0 else 0.0
    )
    net_proceeds = max(0.0, gross_exit - stat_cost)
    sell_unit_net = (net_proceeds / total_units) if total_units > 0.0 else 0.0
    final_fy = indian_fy(final_dt)

    realized: list[RealizedGainRecord] = []
    for lot_idx, (acq_dt, units, buy_cost) in enumerate(tri_lots, start=1):
        realized.append(
            RealizedGainRecord(
                sell_tx_id=1,
                lot_id=lot_idx,
                symbol=series.symbol,
                acquired_date=acq_dt,
                sold_date=final_dt,
                shares_sold=max(1, round(units)),
                buy_unit_cost=buy_cost,
                sell_unit_net_price=sell_unit_net,
                gross_gain=(sell_unit_net - buy_cost) * units,
                is_long_term=is_long_term(acq_dt, final_dt),
                tax_category=TaxCategory.EQUITY_112A,
                financial_year=final_fy,
            )
        )

    fy_sum = compute_fy_tax_summary(
        realized,
        final_fy,
        policy=policy,
        external_ltcg_used=external_ltcg_used,
    )
    exit_tax = fy_sum.total_tax
    net_wealth = net_proceeds - exit_tax

    daily_twr = compute_daily_twr_series(all_dates, navs, inflows, tax_outflows)
    pre_cfs = [*cashflows_raw, (final_dt, net_proceeds)]
    after_cfs = [*cashflows_raw, (final_dt, net_wealth)]
    avg_nav = sum(navs) / len(navs) if navs else 0.0

    metrics = compute_strategy_metrics(
        dates=all_dates,
        daily_twr=daily_twr,
        pre_tax_cashflows=pre_cfs,
        after_tax_cashflows=after_cfs,
        total_turnover_notional=total_turnover,
        average_nav=avg_nav,
        risk_free_rate=risk_free_rate,
    )
    liquidation = LiquidationAudit(
        liquidation_date=final_dt,
        gross_liquidation_value=net_proceeds,
        total_contributed_capital=total_contributed,
        interim_fy_taxes_paid=0.0,
        unpaid_tax_liability=0.0,
        terminal_exit_tax=exit_tax,
        total_lifetime_tax=exit_tax,
        net_after_tax_wealth=net_wealth,
    )
    return BenchmarkResult(
        symbol=series.symbol,
        origin=series.origin,
        metrics=metrics,
        liquidation=liquidation,
    )
