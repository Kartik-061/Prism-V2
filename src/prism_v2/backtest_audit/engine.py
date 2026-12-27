"""1:1 historical simulation engine invoking SqliteTaxLedger, rebalancer, and harvester."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import SupportsFloat

import numpy as np
import pandas as pd

from prism_v2.backtest_audit.benchmarks import simulate_tri_benchmark
from prism_v2.backtest_audit.contracts import (
    BacktestDataError,
    BacktestResult,
    BacktestScenario,
    BenchmarkResult,
    LiquidationAudit,
)
from prism_v2.backtest_audit.metrics import (
    compute_daily_twr_series,
    compute_strategy_metrics,
)
from prism_v2.market_data.contracts import (
    IST,
    HistoricalSeries,
    HistoryOrigin,
    QuoteSnapshot,
    QuoteSource,
    TaxCategory,
)
from prism_v2.market_data.tri_history import HistoricalDataStore
from prism_v2.market_data.universe import get_instrument
from prism_v2.rebalancer.allocator import (
    compute_buy_limit_price,
    compute_sell_limit_price,
    plan_rebalance,
)
from prism_v2.rebalancer.contracts import RebalanceConfig, RebalancePlan, resolve_target_weights
from prism_v2.tax_ledger.contracts import FillRequest, HarvestLeg
from prism_v2.tax_ledger.harvester import plan_march_harvest
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger
from prism_v2.tax_ledger.tax_rules import indian_fy


def _validate_alignment_coverage(
    series_map: Mapping[str, HistoricalSeries],
    symbols: Sequence[str],
    dates: Sequence[date],
) -> None:
    """Reject aligned windows where any sleeve suffers an unbridged outage vs NIFTY50_TRI."""
    if "NIFTY50_TRI" not in series_map or len(dates) < 3:
        return
    first_dt, last_dt = dates[0], dates[-1]
    ref_in_window = sorted(
        ts.date()
        for ts in series_map["NIFTY50_TRI"].bars.index
        if first_dt <= ts.date() <= last_dt
    )
    if len(ref_in_window) < 5:
        return
    for sym in symbols:
        if sym == "NIFTY50_TRI":
            continue
        sym_in_window = sorted(
            ts.date()
            for ts in series_map[sym].bars.index
            if first_dt <= ts.date() <= last_dt
        )
        for idx in range(1, len(sym_in_window)):
            prev_d = sym_in_window[idx - 1]
            curr_d = sym_in_window[idx]
            span_days = (curr_d - prev_d).days
            if span_days > 30 and any(prev_d < ref_d < curr_d for ref_d in ref_in_window):
                raise BacktestDataError(
                    f"{sym} has an unbridged {span_days}-day internal data gap "
                    f"({prev_d}..{curr_d}) while NIFTY50_TRI traded",
                    details={"symbol": sym, "gap_start": str(prev_d), "gap_end": str(curr_d)},
                )
        sym_set = set(sym_in_window)
        missing_count = sum(1 for ref_d in ref_in_window if ref_d not in sym_set)
        missing_frac = missing_count / len(ref_in_window)
        if missing_frac > 0.15:
            raise BacktestDataError(
                f"{sym} is missing {missing_count}/{len(ref_in_window)} "
                f"({missing_frac:.1%}) NIFTY50_TRI sessions inside {first_dt}..{last_dt}",
                details={"symbol": sym, "missing_fraction": round(missing_frac, 4)},
            )


def _align_common_dates(
    series_map: Mapping[str, HistoricalSeries],
    symbols: Sequence[str],
    start_date: date | None,
    end_date: date | None,
) -> list[date]:
    common_idx: pd.DatetimeIndex | None = None
    for sym in symbols:
        if sym not in series_map:
            raise BacktestDataError(f"Missing HistoricalSeries for {sym}")
        idx = pd.DatetimeIndex(series_map[sym].bars.index)
        common_idx = idx if common_idx is None else pd.DatetimeIndex(common_idx.intersection(idx))

    if common_idx is None or common_idx.empty:
        raise BacktestDataError(f"No overlapping trading dates across symbols {list(symbols)}")

    dates = [ts.date() for ts in sorted(common_idx)]
    if start_date is not None:
        dates = [d for d in dates if d >= start_date]
    if end_date is not None:
        dates = [d for d in dates if d <= end_date]
    if len(dates) < 3:
        raise BacktestDataError(
            f"Insufficient aligned bars ({len(dates)}) for T Close -> T+1 Open simulation"
        )
    _validate_alignment_coverage(series_map, symbols, dates)
    return dates


def _bar_val(series: HistoricalSeries, trade_date: date, col: str) -> float:
    raw = series.bars.at[pd.Timestamp(trade_date), col]
    if isinstance(raw, (bool, np.bool_)) or not isinstance(raw, SupportsFloat):
        raise BacktestDataError(
            f"Invalid numeric bar value for {series.symbol} on {trade_date} {col}: {raw!r}"
        )
    out = float(raw)
    if not math.isfinite(out) or out <= 0.0:
        raise BacktestDataError(
            f"Bar price must be finite > 0 for {series.symbol} on {trade_date} {col}: {out!r}"
        )
    return out


def _make_close_quotes(
    series_map: Mapping[str, HistoricalSeries],
    symbols: Sequence[str],
    trade_date: date,
) -> dict[str, QuoteSnapshot]:
    ts = datetime(trade_date.year, trade_date.month, trade_date.day, 15, 30, tzinfo=IST)
    quotes: dict[str, QuoteSnapshot] = {}
    for sym in symbols:
        spec = get_instrument(sym)
        close_px = _bar_val(series_map[sym], trade_date, "Close")
        quotes[sym] = QuoteSnapshot(
            symbol=sym,
            trading_symbol=spec.trading_symbol,
            token=spec.token,
            ltp=close_px,
            timestamp_ist=ts,
            source=QuoteSource.LOCAL_FALLBACK_STALE,
            depth=None,
        )
    return quotes


def _build_sip_schedule(
    dates: Sequence[date],
    scenario: BacktestScenario,
    harvest_triggers: set[int] | None = None,
) -> dict[int, float]:
    """Return mapping of signal bar index T -> deposit executed at T+1 Open."""
    last_exec_limit = len(dates) - 2  # T+1 must be <= N
    if last_exec_limit < 0:
        return {}

    blocked_sip_bars: set[int] = set()
    for h_idx in harvest_triggers or ():
        # Block signal on h_idx (same-day trim/buy conflict) & h_idx+1 (spends SELL cash).
        blocked_sip_bars.add(h_idx)
        blocked_sip_bars.add(h_idx + 1)

    month_bars: dict[tuple[int, int], list[int]] = {}
    for idx, d_t in enumerate(dates):
        month_bars.setdefault((d_t.year, d_t.month), []).append(idx)

    schedule: dict[int, float] = {}
    if scenario.initial_seed > 0.0:
        schedule[0] = scenario.initial_seed

    if scenario.monthly_deposit > 0.0:
        for bar_indices in month_bars.values():
            pick = bar_indices[min(scenario.sip_day_of_month_bar - 1, len(bar_indices) - 1)]
            if pick <= last_exec_limit:
                while pick in blocked_sip_bars and pick + 1 <= last_exec_limit:
                    pick += 1
                if pick in blocked_sip_bars:
                    earlier = [
                        b
                        for b in bar_indices
                        if b <= last_exec_limit and b not in blocked_sip_bars
                    ]
                    if not earlier:
                        continue
                    pick = earlier[-1]
                schedule[pick] = schedule.get(pick, 0.0) + scenario.monthly_deposit

    return schedule


def _build_march_harvest_bars(dates: Sequence[date], scenario: BacktestScenario) -> set[int]:
    """Pick one March harvest signal bar T per FY where T+1 SELL and T+2 REBUY stay in FY."""
    if not scenario.enable_march_harvest:
        return set()
    chosen_fys: set[str] = set()
    triggers: set[int] = set()
    max_idx = len(dates) - 3  # Need T+1 SELL and T+2 REBUY
    for idx, d_t in enumerate(dates):
        if idx > max_idx:
            break
        if d_t.month != scenario.march_harvest_month or d_t.day < scenario.march_harvest_min_day:
            continue
        fy_t = indian_fy(d_t)
        if fy_t in chosen_fys:
            continue
        if indian_fy(dates[idx + 2]) == fy_t:
            chosen_fys.add(fy_t)
            triggers.add(idx)
    return triggers


def _gap_adjust_and_fill_buy(
    ledger: SqliteTaxLedger,
    *,
    exec_date: date,
    symbol: str,
    planned_shares: int,
    exec_price: float,
    stat_mult: float,
    external_ref: str,
    notes: str,
) -> tuple[int, float]:
    """Clip buy shares on overnight gap-up so allow_negative_cash=False holds strictly."""
    avail_cash = ledger.get_portfolio_state().cash_balance
    adj_shares = planned_shares
    while adj_shares > 0:
        notional = adj_shares * exec_price
        stat = round(notional * stat_mult, 2)
        if notional + stat <= avail_cash:
            break
        adj_shares -= 1

    if adj_shares <= 0:
        return 0, 0.0

    notional = adj_shares * exec_price
    stat = round(notional * stat_mult, 2)
    ledger.record_fill(
        FillRequest(
            trade_date=exec_date,
            symbol=symbol,
            side="BUY",
            shares=adj_shares,
            fill_price=exec_price,
            statutory_cost=stat,
            external_ref=external_ref,
            notes=notes,
        ),
        allow_negative_cash=False,
    )
    return adj_shares, notional


def run_backtest(
    scenario: BacktestScenario,
    universe_history: Mapping[str, HistoricalSeries] | None = None,
    *,
    store: HistoricalDataStore | None = None,
) -> BacktestResult:
    """Execute T Close -> T+1 Open simulation calling SqliteTaxLedger, rebalancer, and harvester."""
    weights = resolve_target_weights(scenario.variant, custom_weights=scenario.custom_weights)
    active_syms = [sym for sym, w in weights.items() if w > 0.0]

    if universe_history is None:
        hist_store = store or HistoricalDataStore()
        series_map: Mapping[str, HistoricalSeries] = hist_store.get_universe_history(
            symbols=active_syms,
            mode=scenario.history_mode,
            start_date=scenario.start_date,
            end_date=scenario.end_date,
            include_benchmarks=True,
        )
    else:
        series_map = universe_history

    benchmark_syms = [b for b in ("NIFTY50_TRI", "NIFTYNEXT50_TRI") if b in series_map]
    alignment_syms = [*active_syms, *benchmark_syms]
    dates = _align_common_dates(
        series_map, alignment_syms, scenario.start_date, scenario.end_date
    )

    used_origins = {sym: series_map[sym].origin for sym in alignment_syms}
    has_proxy = any(orig == HistoryOrigin.PROXY_HISTORY for orig in used_origins.values())
    proxy_labels = tuple(
        f"[PROXY_HISTORY] {sym}: {series_map[sym].proxy_start}..{series_map[sym].proxy_end} "
        f"({series_map[sym].proxy_methodology})"
        for sym in alignment_syms
        if series_map[sym].origin == HistoryOrigin.PROXY_HISTORY
    )

    cfg: RebalanceConfig = scenario.rebalance_config
    buy_stat_mult = cfg.buy_statutory_bps / 10_000.0
    sell_stat_mult = cfg.sell_statutory_bps / 10_000.0

    harvest_triggers = _build_march_harvest_bars(dates, scenario)
    sip_schedule = _build_sip_schedule(dates, scenario, harvest_triggers=harvest_triggers)

    cf_stcl_tranches: list[tuple[int, float]] = []
    cf_ltcl_tranches: list[tuple[int, float]] = []

    def _consume_fifo(tranches: list[tuple[int, float]], used: float) -> None:
        rem = used
        while tranches and rem > 1e-12:
            yr, amt = tranches[0]
            if amt <= rem + 1e-12:
                rem -= amt
                tranches.pop(0)
            else:
                tranches[0] = (yr, amt - rem)
                rem = 0.0

    def _summarize_fy_with_cf(ledger_obj: SqliteTaxLedger, fy_label: str) -> tuple[float, float]:
        fy_start_yr = int(fy_label[2:6])
        cf_stcl_tranches[:] = [
            (yr, amt) for yr, amt in cf_stcl_tranches if (fy_start_yr - yr) <= 8 and amt > 0.0
        ]
        cf_ltcl_tranches[:] = [
            (yr, amt) for yr, amt in cf_ltcl_tranches if (fy_start_yr - yr) <= 8 and amt > 0.0
        ]
        avail_stcl = sum(amt for _, amt in cf_stcl_tranches)
        avail_ltcl = sum(amt for _, amt in cf_ltcl_tranches)
        fy_sum = ledger_obj.summarize_fy_taxes(
            fy_label,
            policy=scenario.tax_policy,
            external_ltcg_used=scenario.external_ltcg_used,
            prior_carry_forward_stcl=avail_stcl,
            prior_carry_forward_ltcl=avail_ltcl,
        )
        rem_stcl = fy_sum.carry_forward_stcl
        if rem_stcl < avail_stcl:
            _consume_fifo(cf_stcl_tranches, avail_stcl - rem_stcl)
        elif rem_stcl > avail_stcl:
            cf_stcl_tranches.append((fy_start_yr, rem_stcl - avail_stcl))

        rem_ltcl = fy_sum.carry_forward_ltcl
        if rem_ltcl < avail_ltcl:
            _consume_fifo(cf_ltcl_tranches, avail_ltcl - rem_ltcl)
        elif rem_ltcl > avail_ltcl:
            cf_ltcl_tranches.append((fy_start_yr, rem_ltcl - avail_ltcl))
        return fy_sum.total_tax, round(fy_sum.total_tax, 2)

    n = len(dates)
    inflows = [0.0] * n
    tax_outflows = [0.0] * n
    navs = [0.0] * n

    pre_tax_cashflows: list[tuple[date, float]] = []
    after_tax_cashflows: list[tuple[date, float]] = []
    benchmark_deposits: list[tuple[date, float]] = []

    pending_rebalance: tuple[RebalancePlan, float] | None = None
    pending_harvest_sells: tuple[HarvestLeg, ...] = ()
    pending_harvest_rebuys: list[tuple[str, int]] = []

    total_turnover = 0.0
    total_contributed = 0.0
    interim_taxes_paid = 0.0
    unpaid_tax_liability = 0.0
    overnight_gap_adjustments = 0
    harvest_events = 0
    trim_events = 0

    with SqliteTaxLedger(":memory:") as ledger:
        for idx, d_t in enumerate(dates):
            # Step A: Execute T+1 Open orders queued from Day T signals (d_{t-1} -> d_t Open)
            next_day_rebuys: list[tuple[str, int]] = []

            if pending_rebalance is not None:
                plan, dep_amt = pending_rebalance
                if dep_amt > 0.0:
                    ledger.record_cash_deposit(d_t, dep_amt, external_ref=f"bt-dep-{idx}")
                    inflows[idx] += dep_amt
                    total_contributed += dep_amt
                    pre_tax_cashflows.append((d_t, -dep_amt))
                    after_tax_cashflows.append((d_t, -dep_amt))
                    benchmark_deposits.append((d_t, dep_amt))

            # Execute Day T+2 exact-symbol harvest REBUY legs before discretionary buys
            for h_idx, (h_sym, h_shares) in enumerate(pending_harvest_rebuys):
                open_px = _bar_val(series_map[h_sym], d_t, "Open")
                exec_px = compute_buy_limit_price(open_px, cfg.buy_slippage_bps)
                filled_sh, filled_notional = _gap_adjust_and_fill_buy(
                    ledger,
                    exec_date=d_t,
                    symbol=h_sym,
                    planned_shares=h_shares,
                    exec_price=exec_px,
                    stat_mult=buy_stat_mult,
                    external_ref=f"bt-harv-rebuy-{idx}-{h_idx}-{h_sym}",
                    notes="T+2 Open March Harvest REBUY",
                )
                if filled_sh < h_shares:
                    overnight_gap_adjustments += 1
                total_turnover += filled_notional

            if pending_rebalance is not None:
                plan, _ = pending_rebalance
                # Execute BUYs from settled cash + deposit only (allow_negative_cash=False)
                for b_idx, bt in enumerate(plan.buy_tickets):
                    open_px = _bar_val(series_map[bt.symbol], d_t, "Open")
                    exec_px = compute_buy_limit_price(open_px, cfg.buy_slippage_bps)
                    filled_sh, filled_notional = _gap_adjust_and_fill_buy(
                        ledger,
                        exec_date=d_t,
                        symbol=bt.symbol,
                        planned_shares=bt.shares,
                        exec_price=exec_px,
                        stat_mult=buy_stat_mult,
                        external_ref=f"bt-buy-{idx}-{b_idx}-{bt.symbol}",
                        notes="T+1 Open SIP BUY",
                    )
                    if filled_sh < bt.shares:
                        overnight_gap_adjustments += 1
                    total_turnover += filled_notional

                # Execute LTCG-only trim SELLs second
                for s_idx, st in enumerate(plan.trim_tickets):
                    open_px = _bar_val(series_map[st.symbol], d_t, "Open")
                    sell_px = compute_sell_limit_price(open_px, cfg.sell_slippage_bps)
                    notional = st.shares * sell_px
                    stat = round(notional * sell_stat_mult + cfg.sell_dp_fee, 2)
                    if notional > stat:
                        ledger.record_fill(
                            FillRequest(
                                trade_date=d_t,
                                symbol=st.symbol,
                                side="SELL",
                                shares=st.shares,
                                fill_price=sell_px,
                                statutory_cost=stat,
                                external_ref=f"bt-trim-{idx}-{s_idx}-{st.symbol}",
                                notes="T+1 Open LTCG Trim",
                            )
                        )
                        total_turnover += notional
                        trim_events += 1

                pending_rebalance = None

            # Execute Day T+1 harvest SELL legs & queue Day T+2 REBUY
            for s_idx, h_leg in enumerate(pending_harvest_sells):
                open_px = _bar_val(series_map[h_leg.symbol], d_t, "Open")
                sell_px = compute_sell_limit_price(open_px, cfg.sell_slippage_bps)
                notional = h_leg.shares * sell_px
                stat = round(notional * sell_stat_mult + cfg.sell_dp_fee, 2)
                if notional > stat:
                    ledger.record_fill(
                        FillRequest(
                            trade_date=d_t,
                            symbol=h_leg.symbol,
                            side="SELL",
                            shares=h_leg.shares,
                            fill_price=sell_px,
                            statutory_cost=stat,
                            external_ref=f"bt-harv-sell-{idx}-{s_idx}-{h_leg.symbol}",
                            notes="T+1 Open March Harvest SELL",
                        )
                    )
                    total_turnover += notional
                    next_day_rebuys.append((h_leg.symbol, h_leg.shares))
                    harvest_events += 1

            pending_harvest_sells = ()
            pending_harvest_rebuys = next_day_rebuys

            # Step B: Interim FY settlement at March 31 FY rollover (t < N)
            if idx < n - 1 and indian_fy(dates[idx + 1]) != indian_fy(d_t):
                ending_fy = indian_fy(d_t)
                _, fy_tax_due = _summarize_fy_with_cf(ledger, ending_fy)
                if fy_tax_due > 0.0:
                    if scenario.tax_settlement_mode == "internal_cash":
                        cash_now = ledger.get_portfolio_state().cash_balance
                        paid = min(cash_now, fy_tax_due)
                        if paid > 0.0:
                            ledger.record_tax_payment(
                                d_t,
                                paid,
                                external_ref=f"bt-tax-{ending_fy}",
                                notes=f"Interim FY tax settlement {ending_fy}",
                            )
                            tax_outflows[idx] += paid
                            interim_taxes_paid += paid
                            pre_tax_cashflows.append((d_t, paid))
                        rem_unpaid = max(0.0, fy_tax_due - paid)
                        unpaid_tax_liability += 0.0 if rem_unpaid < 0.005 else round(rem_unpaid, 2)
                    else:
                        interim_taxes_paid += fy_tax_due
                        after_tax_cashflows.append((d_t, -fy_tax_due))

            # Step C: Mark-to-market daily valuation at Close[d_t]
            state_t = ledger.get_portfolio_state()
            assets_val = sum(
                state_t.holdings.get(sym, 0) * _bar_val(series_map[sym], d_t, "Close")
                for sym in active_syms
            )
            navs[idx] = assets_val + state_t.cash_balance

            # Step D: Generate T Close signals for d_{t+1} Open execution
            if idx < n - 1:
                close_quotes_t = _make_close_quotes(series_map, active_syms, d_t)
                if idx in sip_schedule:
                    dep = sip_schedule[idx]
                    plan_t = plan_rebalance(
                        state_t,
                        close_quotes_t,
                        d_t,
                        deposit_amount=dep,
                        target_weights=weights,
                        config=cfg,
                    )
                    pending_rebalance = (plan_t, dep)

                if idx in harvest_triggers:
                    eq_quotes_t = {
                        sym: q
                        for sym, q in close_quotes_t.items()
                        if get_instrument(sym).tax_category == TaxCategory.EQUITY_112A
                    }
                    h_plan = plan_march_harvest(
                        ledger,
                        eq_quotes_t,
                        d_t,
                        external_ltcg_used=scenario.external_ltcg_used,
                        min_ticket_value=cfg.min_ticket_value,
                        require_live_quotes=False,
                        next_trading_date=dates[idx + 2],
                        policy=scenario.tax_policy,
                    )
                    sell_legs = tuple(leg for leg in h_plan.legs if leg.action == "SELL")
                    if sell_legs:
                        pending_harvest_sells = sell_legs

        # Step E: Terminal full exit liquidation at final bar d_N Close
        final_dt = dates[-1]
        pre_liq_state = ledger.get_portfolio_state()
        final_holdings = dict(pre_liq_state.holdings)

        for sym, sh in final_holdings.items():
            if sh <= 0:
                continue
            close_px = _bar_val(series_map[sym], final_dt, "Close")
            sell_px = compute_sell_limit_price(close_px, cfg.sell_slippage_bps)
            notional = sh * sell_px
            stat = round(notional * sell_stat_mult + cfg.sell_dp_fee, 2)
            if notional > 0.0:
                max_stat = max(0.0, math.floor((notional - 1e-9) * 100.0) / 100.0)
                eff_stat = min(stat, max_stat)
                ledger.record_fill(
                    FillRequest(
                        trade_date=final_dt,
                        symbol=sym,
                        side="SELL",
                        shares=sh,
                        fill_price=sell_px,
                        statutory_cost=eff_stat,
                        external_ref=f"bt-liq-{sym}",
                        notes="Terminal exit liquidation",
                    )
                )
                total_turnover += notional

        gross_liq_val = ledger.get_portfolio_state().cash_balance
        final_fy = indian_fy(final_dt)
        terminal_exit_tax, _ = _summarize_fy_with_cf(ledger, final_fy)
        total_lifetime_tax = interim_taxes_paid + unpaid_tax_liability + terminal_exit_tax
        net_after_tax_wealth = gross_liq_val - terminal_exit_tax - unpaid_tax_liability

    if not pre_tax_cashflows or min(dt for dt, _ in pre_tax_cashflows) >= final_dt:
        raise BacktestDataError(
            "Simulation window has zero investable capital span before final liquidation bar"
        )

    daily_twr = compute_daily_twr_series(dates, navs, inflows, tax_outflows)
    pre_cfs = [*pre_tax_cashflows, (final_dt, gross_liq_val)]
    after_cfs = [*after_tax_cashflows, (final_dt, net_after_tax_wealth)]
    avg_nav = sum(navs) / len(navs)

    metrics = compute_strategy_metrics(
        dates=dates,
        daily_twr=daily_twr,
        pre_tax_cashflows=pre_cfs,
        after_tax_cashflows=after_cfs,
        total_turnover_notional=total_turnover,
        average_nav=avg_nav,
        risk_free_rate=scenario.risk_free_rate,
    )
    liquidation = LiquidationAudit(
        liquidation_date=final_dt,
        gross_liquidation_value=gross_liq_val,
        total_contributed_capital=total_contributed,
        interim_fy_taxes_paid=interim_taxes_paid,
        unpaid_tax_liability=unpaid_tax_liability,
        terminal_exit_tax=terminal_exit_tax,
        total_lifetime_tax=total_lifetime_tax,
        net_after_tax_wealth=net_after_tax_wealth,
    )

    benchmarks: dict[str, BenchmarkResult] = {}
    if benchmark_deposits:
        for b_sym in benchmark_syms:
            benchmarks[b_sym] = simulate_tri_benchmark(
                series_map[b_sym],
                deposit_schedule=benchmark_deposits,
                all_dates=dates,
                buy_slippage_bps=cfg.buy_slippage_bps,
                buy_statutory_bps=cfg.buy_statutory_bps,
                sell_slippage_bps=cfg.sell_slippage_bps,
                sell_statutory_bps=cfg.sell_statutory_bps,
                sell_dp_fee=cfg.sell_dp_fee,
                tax_policy=scenario.tax_policy,
                external_ltcg_used=scenario.external_ltcg_used,
                risk_free_rate=scenario.risk_free_rate,
            )

    nav_series = pd.Series(
        navs,
        index=pd.DatetimeIndex([pd.Timestamp(d) for d in dates]),
        name=scenario.name,
    )
    return BacktestResult(
        scenario=scenario,
        start_date=dates[0],
        end_date=dates[-1],
        history_origins=used_origins,
        has_proxy_history=has_proxy,
        proxy_labels=proxy_labels,
        metrics=metrics,
        liquidation=liquidation,
        benchmarks=benchmarks,
        daily_nav=nav_series,
        final_holdings=final_holdings,
        final_cash_balance=pre_liq_state.cash_balance,
        overnight_gap_adjustments=overnight_gap_adjustments,
        harvest_events=harvest_events,
        trim_events=trim_events,
    )
