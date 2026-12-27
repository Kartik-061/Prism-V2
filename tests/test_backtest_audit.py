"""Tests for prism_v2.backtest_audit metrics, TWR invariance, engine, and TRI benchmarks."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pytest

from prism_v2.backtest_audit.benchmarks import simulate_tri_benchmark
from prism_v2.backtest_audit.contracts import (
    BacktestScenario,
    BacktestValidationError,
)
from prism_v2.backtest_audit.engine import run_backtest
from prism_v2.backtest_audit.metrics import (
    compute_daily_twr_series,
    compute_strategy_metrics,
    compute_xirr,
)
from prism_v2.backtest_audit.reporting import (
    compare_scenarios,
    format_audit_markdown,
    write_audit_outputs,
)
from prism_v2.market_data.contracts import HistoricalSeries, HistoryOrigin
from prism_v2.rebalancer.contracts import RebalanceConfig
from prism_v2.tax_ledger.contracts import TaxPolicy


def test_scenario_validation_and_xirr_analytical_accuracy() -> None:
    # Exact 1-year +10% return -> XIRR == 0.10
    xirr_10 = compute_xirr(
        [
            (date(2025, 1, 1), -100_000.0),
            (date(2026, 1, 1), 100_000.0 * (1.10 ** (365.0 / 365.25))),
        ]
    )
    assert xirr_10 == pytest.approx(0.10, abs=1e-7)

    # Monthly SIP +12% annualized compounding accuracy
    cfs = [(date(2025, m, 1), -10_000.0) for m in range(1, 13)]
    end_dt = date(2026, 1, 1)
    expected_fv = sum(10_000.0 * (1.12 ** ((end_dt - dt).days / 365.25)) for dt, _ in cfs)
    cfs.append((end_dt, expected_fv))
    assert compute_xirr(cfs) == pytest.approx(0.12, abs=1e-6)

    # Degenerate single-sign or empty cashflows rejected cleanly
    with pytest.raises(BacktestValidationError):
        compute_xirr([])
    with pytest.raises(BacktestValidationError):
        compute_xirr([(date(2025, 1, 1), -10_000.0), (date(2026, 1, 1), -5_000.0)])

    # BacktestScenario rejects bool, negative deposits, invalid harvest days, bad date windows
    for bad in (
        {"initial_seed": cast(float, True)},
        {"monthly_deposit": -1.0},
        {"sip_day_of_month_bar": 0},
        {"start_date": date(2026, 5, 1), "end_date": date(2026, 4, 1)},
        {"start_date": cast(date, datetime(2026, 1, 1, 9, 0))},
        {"march_harvest_month": 4},
        {"march_harvest_min_day": 32},
    ):
        with pytest.raises(BacktestValidationError):
            BacktestScenario(name="bad", **cast(dict[str, Any], bad))


def test_daily_twr_flat_price_inflow_and_fy_tax_outflow_invariance() -> None:
    # Prices are 100% flat every day!
    # Day 0: seed ₹100,000 -> NAV[0]=100k
    # Day 1: fresh SIP inflow ₹20,000 -> NAV[1]=120k (TWR MUST be 0.0!)
    # Day 2 (FY end March 31): tax outflow ₹5,000 -> NAV[2]=115k (TWR MUST be 0.0!)
    # Day 3: normal flat bar -> NAV[3]=115k (TWR MUST be 0.0!)
    dates = [date(2026, 3, 29), date(2026, 3, 30), date(2026, 3, 31), date(2026, 4, 1)]
    navs = [100_000.0, 120_000.0, 115_000.0, 115_000.0]
    inflows = [100_000.0, 20_000.0, 0.0, 0.0]
    tax_outflows = [0.0, 0.0, 5_000.0, 0.0]

    twr = compute_daily_twr_series(dates, navs, inflows, tax_outflows)
    assert list(twr) == pytest.approx([0.0, 0.0, 0.0, 0.0], abs=1e-12)

    metrics = compute_strategy_metrics(
        dates=dates,
        daily_twr=twr,
        pre_tax_cashflows=[
            (date(2026, 3, 29), -100_000.0),
            (date(2026, 3, 30), -20_000.0),
            (date(2026, 4, 1), 120_000.0),
        ],
        after_tax_cashflows=[
            (date(2026, 3, 29), -100_000.0),
            (date(2026, 3, 30), -20_000.0),
            (date(2026, 4, 1), 115_000.0),
        ],
        total_turnover_notional=120_000.0,
        average_nav=112_500.0,
    )
    assert metrics.twr_cagr == pytest.approx(0.0, abs=1e-9)
    assert metrics.max_drawdown == pytest.approx(0.0, abs=1e-9)
    assert metrics.after_tax_xirr < metrics.pre_tax_xirr


def _make_hist_series(
    symbol: str,
    dates: list[date],
    opens: list[float],
    closes: list[float],
    *,
    origin: HistoryOrigin = HistoryOrigin.EXCHANGE_LIVE_ETF,
) -> HistoricalSeries:
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in dates])
    df = pd.DataFrame(
        {
            "Open": opens,
            "High": [max(o, c) * 1.005 for o, c in zip(opens, closes, strict=True)],
            "Low": [min(o, c) * 0.995 for o, c in zip(opens, closes, strict=True)],
            "Close": closes,
            "Volume": [10_000.0] * len(dates),
        },
        index=idx,
    )
    if origin == HistoryOrigin.PROXY_HISTORY:
        return HistoricalSeries(
            symbol=symbol,
            bars=df,
            origin=origin,
            proxy_start=dates[0],
            proxy_end=dates[len(dates) // 2],
            proxy_methodology="Test backward-chained proxy",
        )
    return HistoricalSeries(symbol=symbol, bars=df, origin=origin)


def _build_synthetic_universe(
    *,
    with_proxy: bool = False,
    gap_up_on_idx1: bool = False,
    flat_mode: bool = False,
) -> dict[str, HistoricalSeries]:
    # Build ~16 months of daily business bars across FY2024-25..FY2025-26
    bdays = [ts.date() for ts in pd.bdate_range("2025-01-02", "2026-04-30")]
    n = len(bdays)

    def _curve(base: float, drift: float) -> tuple[list[float], list[float]]:
        if flat_mode:
            return [base] * n, [base] * n
        closes = [round(base * (1.0 + drift * (i / n)), 2) for i in range(n)]
        opens = list(closes)
        if gap_up_on_idx1 and n > 2:
            opens[1] = round(closes[0] * 1.08, 2)  # +8% overnight gap on d_1!
            closes[1] = opens[1]
        return opens, closes

    specs: list[tuple[str, float, float, HistoryOrigin]] = [
        ("NIFTYBEES.NS", 250.0, 2.20, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("JUNIORBEES.NS", 700.0, 0.05, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("MON100.NS", 200.0, 0.05, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GOLDBEES.NS", 100.0, 0.05, HistoryOrigin.EXCHANGE_LIVE_ETF),
        (
            "SILVERBEES.NS",
            120.0,
            0.05,
            HistoryOrigin.PROXY_HISTORY if with_proxy else HistoryOrigin.EXCHANGE_LIVE_ETF,
        ),
        ("LIQUIDCASE.NS", 105.0, 0.04, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GILT5YBEES.NS", 50.0, 0.05, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("NIFTY50_TRI", 30_000.0, 0.22, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
        ("NIFTYNEXT50_TRI", 65_000.0, 0.16, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
    ]
    universe: dict[str, HistoricalSeries] = {}
    for sym, base, drift, orig in specs:
        opens, closes = _curve(base, drift)
        universe[sym] = _make_hist_series(sym, bdays, opens, closes, origin=orig)
    return universe


def test_engine_t1_open_gap_seed_variants_and_march_harvest_and_tri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    universe_gap = _build_synthetic_universe(with_proxy=True, gap_up_on_idx1=True)

    # 1. Gap-up test with initial_seed=50k + 20k SIP (all 70k committed -> +8% gap clips shares)
    scen_proxy = BacktestScenario(
        name="Default Proxy + Trim + Harvest",
        history_mode="proxy_extended_2011",
        variant="default_liquidcase",
        initial_seed=50_000.0,
        monthly_deposit=20_000.0,
        enable_ltcg_trim=True,
        enable_march_harvest=True,
    )
    res_proxy = run_backtest(scen_proxy, universe_history=universe_gap)
    assert res_proxy.has_proxy_history is True
    assert any("[PROXY_HISTORY]" in lbl for lbl in res_proxy.proxy_labels)
    assert res_proxy.overnight_gap_adjustments >= 1
    assert res_proxy.harvest_events >= 1
    assert res_proxy.final_cash_balance >= 0.0
    assert "Proxy History Disclosures" in format_audit_markdown([res_proxy])
    assert res_proxy.liquidation.gross_liquidation_value > 0.0
    assert (
        res_proxy.liquidation.net_after_tax_wealth
        <= res_proxy.liquidation.gross_liquidation_value
    )
    assert set(res_proxy.benchmarks) == {"NIFTY50_TRI", "NIFTYNEXT50_TRI"}
    assert (
        res_proxy.benchmarks["NIFTY50_TRI"].origin == HistoryOrigin.EXCHANGE_OFFICIAL_TRI
    )

    # 2. A/B Variant comparison (default_liquidcase vs gilt_split_10 vs trim off) + Markdown report
    universe_clean = _build_synthetic_universe(with_proxy=False, gap_up_on_idx1=False)
    results = compare_scenarios(
        [
            BacktestScenario(name="Liquidcase Default", variant="default_liquidcase"),
            BacktestScenario(name="Gilt Split 10", variant="gilt_split_10"),
            BacktestScenario(
                name="No Trim Variant", variant="default_liquidcase", enable_ltcg_trim=False
            ),
        ],
        universe_history=universe_clean,
    )
    assert all(not r.has_proxy_history for r in results)
    report_md = format_audit_markdown(results)
    assert "Liquidcase Default" in report_md
    assert "Gilt Split 10" in report_md
    assert "NIFTY50_TRI" in report_md

    # 3. Direct fractional TRI benchmark helper check (Sec 112A exemption & zero integer drag)
    tri_res = simulate_tri_benchmark(
        universe_clean["NIFTY50_TRI"],
        deposit_schedule=[
            (date(2025, 1, 3), 20_000.0),
            (date(2025, 6, 3), 20_000.0),
        ],
        all_dates=[ts.date() for ts in universe_clean["NIFTY50_TRI"].bars.index],
        tax_policy=TaxPolicy(),
    )
    assert tri_res.liquidation.total_contributed_capital == pytest.approx(40_000.0)
    assert tri_res.metrics.pre_tax_xirr > 0.0

    # Save report artifact only to isolated tmp_path cleanly via reporting + CLI main
    assert "No scenarios" in format_audit_markdown([])
    out_md, out_csv = write_audit_outputs([res_proxy, *results], tmp_path / "out")
    assert out_md.exists() and out_csv.exists()
    assert "PROXY_HISTORY" in out_csv.read_text(encoding="utf-8")

    # External cash tax settlement & LTCG trim + FY interim tax coverage check
    bdays_long = [ts.date() for ts in pd.bdate_range("2024-06-03", "2026-04-30")]
    n_long = len(bdays_long)
    long_univ: dict[str, HistoricalSeries] = {}
    for sym, base, _drift, orig in [
        ("NIFTYBEES.NS", 100.0, 3.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("JUNIORBEES.NS", 500.0, 0.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("MON100.NS", 200.0, 0.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GOLDBEES.NS", 100.0, 0.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("SILVERBEES.NS", 120.0, 0.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("LIQUIDCASE.NS", 105.0, 0.02, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GILT5YBEES.NS", 50.0, 0.02, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("NIFTY50_TRI", 30_000.0, 0.25, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
        ("NIFTYNEXT50_TRI", 65_000.0, 0.15, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
    ]:
        px = (
            [round(base * (1.0 + 3.0 * (i / n_long)), 2) for i in range(n_long)]
            if sym == "NIFTYBEES.NS"
            else [base] * n_long
        )
        long_univ[sym] = _make_hist_series(sym, bdays_long, px, px, origin=orig)

    trim_res = run_backtest(
        BacktestScenario(
            name="LTCG Trim + Interim Tax",
            initial_seed=800_000.0,
            monthly_deposit=5_000.0,
            enable_ltcg_trim=True,
            enable_march_harvest=False,
            tax_settlement_mode="internal_cash",
        ),
        universe_history=long_univ,
    )
    assert trim_res.trim_events >= 1
    assert trim_res.liquidation.interim_fy_taxes_paid > 0.0

    ext_res = run_backtest(
        BacktestScenario(
            name="External Tax Settlement",
            initial_seed=800_000.0,
            monthly_deposit=5_000.0,
            enable_ltcg_trim=True,
            enable_march_harvest=False,
            tax_settlement_mode="external_tracked",
        ),
        universe_history=long_univ,
    )
    assert ext_res.final_cash_balance >= 0.0
    assert ext_res.liquidation.interim_fy_taxes_paid > 0.0

    # CLI __main__.main tests (mocked store so 100% offline)
    from prism_v2.backtest_audit import __main__ as bt_main

    monkeypatch.setattr(bt_main, "compare_scenarios", lambda _scens: [res_proxy])
    cli_out = tmp_path / "cli_out"
    assert (
        bt_main.main(
            [
                "--mode",
                "proxy_extended_2011",
                "--variant",
                "default_liquidcase",
                "--seed",
                "50000",
                "--deposit",
                "20000",
                "--start",
                "2025-01-02",
                "--end",
                "2026-04-30",
                "--disable-trim",
                "--disable-harvest",
                "--out-dir",
                str(cli_out),
            ]
        )
        == 0
    )
    assert (cli_out / "audit_summary.md").exists()
    assert bt_main.main(["--seed", "-5"]) == 1

    # 4. Flat-price multi-month seed + SIP produces 0% TWR CAGR cleanly!
    flat_univ = _build_synthetic_universe(flat_mode=True)
    flat_res = run_backtest(
        BacktestScenario(
            name="Flat TWR check",
            initial_seed=50_000.0,
            monthly_deposit=20_000.0,
            enable_march_harvest=False,
        ),
        universe_history=flat_univ,
    )
    assert flat_res.metrics.twr_cagr == pytest.approx(0.0, abs=0.005)

    # 5. Exact 0-bps flat-price engine FY-boundary TWR invariance check
    flat_zero_res = run_backtest(
        BacktestScenario(
            name="Flat Zero-Bps TWR check",
            initial_seed=50_000.0,
            monthly_deposit=20_000.0,
            enable_march_harvest=False,
            rebalance_config=RebalanceConfig(
                require_live_quotes=False,
                require_mon100_inav=False,
                require_depth_check=False,
                buy_slippage_bps=0.0,
                buy_statutory_bps=0.0,
                sell_slippage_bps=0.0,
                sell_statutory_bps=0.0,
                sell_dp_fee=0.0,
            ),
        ),
        universe_history=flat_univ,
    )
    assert flat_zero_res.metrics.twr_cagr == pytest.approx(0.0, abs=1e-9)
    assert flat_zero_res.metrics.max_drawdown == pytest.approx(0.0, abs=1e-9)


def test_reconciled_metrics_collision_carryforward_reporting_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import numpy as np

    from prism_v2.market_data.contracts import MarketDataError

    # 1. Day-1 Open->Close TWR return is NOT dropped (+10% Day 1, -30% crash Day 1)
    d3 = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)]
    nav_up = [0.0, 110.0, 110.0]
    twr_up = compute_daily_twr_series(d3, nav_up, [0.0, 100.0, 0.0], [0.0, 0.0, 0.0])
    m_up = compute_strategy_metrics(
        dates=d3,
        daily_twr=twr_up,
        pre_tax_cashflows=[(date(2025, 1, 3), -100.0), (date(2025, 1, 6), 110.0)],
        after_tax_cashflows=[(date(2025, 1, 3), -100.0), (date(2025, 1, 6), 110.0)],
        total_turnover_notional=100.0,
        average_nav=73.3,
    )
    assert m_up.twr_cagr > 1.0  # (1.10 ** (365.25/3) - 1), strictly NOT 0.0!

    twr_dn = compute_daily_twr_series(
        d3, [0.0, 70.0, 70.0], [0.0, 100.0, 0.0], [0.0, 0.0, 0.0]
    )
    m_dn = compute_strategy_metrics(
        dates=d3,
        daily_twr=twr_dn,
        pre_tax_cashflows=[(date(2025, 1, 3), -100.0), (date(2025, 1, 6), 70.0)],
        after_tax_cashflows=[(date(2025, 1, 3), -100.0), (date(2025, 1, 6), 70.0)],
        total_turnover_notional=100.0,
        average_nav=46.7,
    )
    assert m_dn.max_drawdown <= -0.29

    # 2. Short 2-day high IRR (> 200x annualized) succeeds cleanly
    high_xirr = compute_xirr(
        [(date(2025, 1, 1), -100.0), (date(2025, 1, 3), 104.0)]
    )
    assert high_xirr > 200.0

    # 3. BacktestScenario cross-validation + np.bool_/NaN/HistoricalSeries copy isolation
    with pytest.raises(BacktestValidationError):
        BacktestScenario(name="zero-cap", initial_seed=0.0, monthly_deposit=0.0)
    with pytest.raises(BacktestValidationError):
        BacktestScenario(name="mismatch", custom_weights={"NIFTYBEES.NS": 1.0})
    with pytest.raises(BacktestValidationError):
        BacktestScenario(name="missing-custom", variant="custom", custom_weights=None)

    raw_df = pd.DataFrame(
        {
            "Open": [100.0, 101.0],
            "High": [101.0, 102.0],
            "Low": [99.0, 100.0],
            "Close": [100.0, 101.0],
            "Volume": [1000.0, 1000.0],
        },
        index=pd.DatetimeIndex([pd.Timestamp("2025-01-02"), pd.Timestamp("2025-01-03")]),
    )
    hs = HistoricalSeries("NIFTYBEES.NS", raw_df, HistoryOrigin.EXCHANGE_LIVE_ETF)
    raw_df.loc[pd.Timestamp("2025-01-02"), "Close"] = 9999.0
    assert float(hs.bars["Close"].iloc[0]) == 100.0

    with pytest.raises(BacktestValidationError):
        compute_daily_twr_series(
            [date(2025, 1, 2), date(2025, 1, 3)],
            [100.0, cast(float, np.bool_(True))],
            [100.0, 0.0],
            [0.0, 0.0],
        )

    # 4. Mid-March sip_day_of_month_bar=13 does NOT crash or starve T+2 harvest rebuy
    univ_coll = _build_synthetic_universe(with_proxy=False, gap_up_on_idx1=False)
    coll_res = run_backtest(
        BacktestScenario(
            name="Mid-March SIP + Harvest + Trim",
            initial_seed=500_000.0,
            monthly_deposit=20_000.0,
            sip_day_of_month_bar=13,
            enable_ltcg_trim=True,
            enable_march_harvest=True,
        ),
        universe_history=univ_coll,
    )
    assert coll_res.harvest_events >= 1
    assert coll_res.final_cash_balance >= 0.0

    # 5. Terminal small position (<= DP fee) still liquidates, zero phantom sub-paisa tax
    bdays_fy = [ts.date() for ts in pd.bdate_range("2025-03-03", "2025-04-30")]
    n_fy = len(bdays_fy)
    tiny_univ: dict[str, HistoricalSeries] = {}
    for sym, px_val, orig in [
        ("NIFTYBEES.NS", 10.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("JUNIORBEES.NS", 100.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("MON100.NS", 100.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GOLDBEES.NS", 100.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("SILVERBEES.NS", 100.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("LIQUIDCASE.NS", 100.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GILT5YBEES.NS", 100.0, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("NIFTY50_TRI", 1000.0, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
        ("NIFTYNEXT50_TRI", 1000.0, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
    ]:
        arr = [px_val] * n_fy
        tiny_univ[sym] = _make_hist_series(sym, bdays_fy, arr, arr, origin=orig)

    tiny_res = run_backtest(
        BacktestScenario(
            name="=CMD_INJECT",
            variant="custom",
            custom_weights={"NIFTYBEES.NS": 1.0},
            initial_seed=10.0,
            monthly_deposit=0.0,
            enable_march_harvest=False,
            rebalance_config=RebalanceConfig(
                min_ticket_value=5.0,
                require_live_quotes=False,
                require_mon100_inav=False,
                require_depth_check=False,
            ),
        ),
        universe_history=tiny_univ,
    )
    assert tiny_res.liquidation.gross_liquidation_value >= 0.0
    assert tiny_res.liquidation.unpaid_tax_liability == 0.0

    # 6. Reporting distinguishes benchmarks across deposits & escapes CSV formula cells
    r1 = run_backtest(
        BacktestScenario(name="=D10", initial_seed=10_000.0, monthly_deposit=5_000.0),
        universe_history=univ_coll,
    )
    r2 = run_backtest(
        BacktestScenario(name="D20", initial_seed=10_000.0, monthly_deposit=25_000.0),
        universe_history=univ_coll,
    )
    md_ab = format_audit_markdown([r1, r2])
    assert md_ab.count("Benchmark: NIFTY50_TRI") == 2
    _, csv_ab = write_audit_outputs([r1], tmp_path / "ab_out")
    assert "'=D10" in csv_ab.read_text(encoding="utf-8")

    # 7. __main__.py handles MarketDataError to stderr & rejects empty --out-dir ""
    from prism_v2.backtest_audit import __main__ as bt_main

    def _boom_compare(_scens: object) -> list[object]:
        raise MarketDataError("DATA_FAIL", "history missing")

    monkeypatch.setattr(bt_main, "compare_scenarios", _boom_compare)
    assert bt_main.main([]) == 1
    assert "DATA_FAIL" in capsys.readouterr().err
    monkeypatch.setattr(bt_main, "compare_scenarios", lambda _s: [r1])
    assert bt_main.main(["--out-dir", ""]) == 1
    assert bt_main.main(["--seed", "-5"]) == 1

    # 8. Zero investable window raises BacktestDataError cleanly & engine propagates FY LTCL
    cf_bdays = [ts.date() for ts in pd.bdate_range("2025-01-02", "2026-04-30")]
    n_cf = len(cf_bdays)
    cf_univ: dict[str, HistoricalSeries] = {}
    for sym, orig in [
        ("NIFTYBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("JUNIORBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("MON100.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GOLDBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("SILVERBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("LIQUIDCASE.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GILT5YBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("NIFTY50_TRI", HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
        ("NIFTYNEXT50_TRI", HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
    ]:
        px_cf = [100.0] * n_cf
        if sym == "NIFTYBEES.NS":
            # Bought at 100 in Jan 2025; slightly down at 92 in Feb-Mar 2026 (>12m), rallies 220!
            px_cf = [
                92.0
                if date(2026, 1, 15) <= dt <= date(2026, 3, 25)
                else (220.0 if dt >= date(2026, 4, 15) else 100.0)
                for dt in cf_bdays
            ]
        elif sym in {"JUNIORBEES.NS", "MON100.NS", "GOLDBEES.NS", "SILVERBEES.NS", "LIQUIDCASE.NS"}:
            # Crash -85% by Jan 2026 so NIFTYBEES (>40% wt) triggers >12m loss-making LTCG trim
            px_cf = [15.0 if dt >= date(2025, 12, 1) else 100.0 for dt in cf_bdays]
        cf_univ[sym] = _make_hist_series(sym, cf_bdays, px_cf, px_cf, origin=orig)

    from prism_v2.backtest_audit.contracts import BacktestDataError

    cf_res = run_backtest(
        BacktestScenario(
            name="Carry-forward FY LTCL",
            initial_seed=1_000_000.0,
            monthly_deposit=5_000.0,
            enable_ltcg_trim=True,
            enable_march_harvest=False,
        ),
        universe_history=cf_univ,
    )
    assert cf_res.trim_events >= 1

    # 3-bar window where SIP lands on final bar raises clear BacktestDataError (not cryptic XIRR)
    short_univ = {
        k: HistoricalSeries(k, v.bars.iloc[:3].copy(), v.origin) for k, v in cf_univ.items()
    }
    with pytest.raises(BacktestDataError, match="investable"):
        run_backtest(
            BacktestScenario(
                name="Short uninvestable window",
                initial_seed=0.0,
                monthly_deposit=20_000.0,
                sip_day_of_month_bar=2,
            ),
            universe_history=short_univ,
        )


def test_compute_xirr_long_15y_sip_has_zero_overflow_and_accurate_root() -> None:
    # 184 monthly -20k inflows (2011..2026) -> +11.245M terminal exit must yield ~+12.7%, not -1.0!
    sip_dates: list[date] = []
    yr, mo = 2011, 4
    while (yr, mo) <= (2026, 7):
        sip_dates.append(date(yr, mo, 1))
        mo += 1
        if mo > 12:
            mo = 1
            yr += 1
    cfs_pos = [(dt, -20_000.0) for dt in sip_dates] + [(date(2026, 12, 24), 11_245_136.0)]
    xirr_pos = compute_xirr(cfs_pos)
    assert 0.10 < xirr_pos < 0.20

    # Deeply negative 15-year return (-20k * 184 = 3.68M invested -> 1.5M terminal exit)
    cfs_neg = [(dt, -20_000.0) for dt in sip_dates] + [(date(2026, 12, 24), 1_500_000.0)]
    xirr_neg = compute_xirr(cfs_neg)
    assert -0.20 < xirr_neg < -0.05


def test_align_common_dates_rejects_outage_gap_and_excessive_missing_days() -> None:
    from prism_v2.backtest_audit.contracts import BacktestDataError

    bdays = [ts.date() for ts in pd.bdate_range("2020-01-01", "2020-10-30")]
    full_px = [100.0 + 0.05 * i for i in range(len(bdays))]
    base_univ: dict[str, HistoricalSeries] = {}
    for sym, orig in [
        ("NIFTYBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("JUNIORBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("MON100.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GOLDBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("SILVERBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("LIQUIDCASE.NS", HistoryOrigin.PROXY_HISTORY),
        ("GILT5YBEES.NS", HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("NIFTY50_TRI", HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
        ("NIFTYNEXT50_TRI", HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
    ]:
        base_univ[sym] = _make_hist_series(sym, bdays, full_px, full_px, origin=orig)

    # (a) >30 calendar-day internal hole in LIQUIDCASE covered by NIFTY50_TRI fails cleanly
    hole_univ = dict(base_univ)
    hole_mask = [not (date(2020, 1, 28) <= d <= date(2020, 8, 12)) for d in bdays]
    hole_dates = [d for d, keep in zip(bdays, hole_mask, strict=True) if keep]
    hole_px = [px for px, keep in zip(full_px, hole_mask, strict=True) if keep]
    hole_univ["LIQUIDCASE.NS"] = _make_hist_series(
        "LIQUIDCASE.NS", hole_dates, hole_px, hole_px, origin=HistoryOrigin.PROXY_HISTORY
    )
    with pytest.raises(BacktestDataError, match="gap"):
        run_backtest(
            BacktestScenario(
                name="Internal outage hole",
                initial_seed=100_000.0,
                monthly_deposit=20_000.0,
            ),
            universe_history=hole_univ,
        )

    # (b) >15% scattered missing NIFTY50_TRI days raises BacktestDataError even without 30d hole
    sparse_univ = dict(base_univ)
    keep_idx = [i for i in range(len(bdays)) if i % 4 != 1]  # drops 25% of dates (max gap <= 4d)
    sparse_dates = [bdays[i] for i in keep_idx]
    sparse_px = [full_px[i] for i in keep_idx]
    sparse_univ["LIQUIDCASE.NS"] = _make_hist_series(
        "LIQUIDCASE.NS", sparse_dates, sparse_px, sparse_px, origin=HistoryOrigin.PROXY_HISTORY
    )
    with pytest.raises(BacktestDataError, match="missing"):
        run_backtest(
            BacktestScenario(
                name="Scattered >15% missingness",
                initial_seed=100_000.0,
                monthly_deposit=20_000.0,
            ),
            universe_history=sparse_univ,
        )
