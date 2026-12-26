"""1:1 decision, FIFO lot, tax-rule, and cash parity tests: handoff_cli vs backtest_audit."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from prism_v2.backtest_audit.contracts import BacktestScenario
from prism_v2.backtest_audit.engine import (
    _align_common_dates,
    _build_march_harvest_bars,
    _build_sip_schedule,
    run_backtest,
)
from prism_v2.handoff_cli.context import CliProviders
from prism_v2.handoff_cli.service import (
    run_deposit,
    run_harvest_march,
    run_record_fill,
    run_status,
    run_ticket,
)
from prism_v2.market_data.contracts import (
    IST,
    DepthLevel,
    HistoricalSeries,
    HistoryOrigin,
    INavSnapshot,
    INavSource,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
)
from prism_v2.market_data.universe import get_instrument
from prism_v2.rebalancer.allocator import (
    compute_buy_limit_price,
    compute_sell_limit_price,
    plan_rebalance,
)
from prism_v2.rebalancer.contracts import (
    RebalanceConfig,
    RebalancePlan,
    SleeveVariant,
    resolve_target_weights,
)
from prism_v2.tax_ledger.contracts import FillRequest, HarvestPlan, PortfolioState, TaxPolicy
from prism_v2.tax_ledger.harvester import plan_march_harvest
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger
from prism_v2.tax_ledger.tax_rules import indian_fy


def _make_parity_universe(bdays: list[date]) -> dict[str, HistoricalSeries]:
    """Construct zero-gap daily series (Open == prev Close) exercising buys, trim, & harvest."""
    n = len(bdays)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in bdays])

    specs: list[tuple[str, float, float, HistoryOrigin]] = [
        ("NIFTYBEES.NS", 250.0, 2.80, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("JUNIORBEES.NS", 680.0, 0.35, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("MON100.NS", 210.0, 0.10, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GOLDBEES.NS", 420.0, 0.12, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("SILVERBEES.NS", 330.0, 0.08, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("LIQUIDCASE.NS", 490.0, 0.04, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("GILT5YBEES.NS", 470.0, 0.03, HistoryOrigin.EXCHANGE_LIVE_ETF),
        ("NIFTY50_TRI", 30_000.0, 0.25, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
        ("NIFTYNEXT50_TRI", 65_000.0, 0.15, HistoryOrigin.EXCHANGE_OFFICIAL_TRI),
    ]
    universe: dict[str, HistoricalSeries] = {}
    for sym, base, drift, origin in specs:
        closes = [round(base * (1.0 + drift * (i / max(1, n - 1))), 2) for i in range(n)]
        for i, d_bar in enumerate(bdays):
            if d_bar in {date(2026, 3, 17), date(2026, 3, 18)}:
                closes[i] = round(closes[i] * 0.99, 2)
        # Open[t] == Close[t-1] eliminates overnight gap divergence so T Close limit fills 1:1
        opens = [closes[0], *closes[:-1]]
        df = pd.DataFrame(
            {
                "Open": opens,
                "High": [max(o, c) * 1.002 for o, c in zip(opens, closes, strict=True)],
                "Low": [min(o, c) * 0.998 for o, c in zip(opens, closes, strict=True)],
                "Close": closes,
                "Volume": [50_000.0] * n,
            },
            index=idx,
        )
        universe[sym] = HistoricalSeries(symbol=sym, bars=df, origin=origin)
    return universe


class _SimQuoteClient:
    def __init__(self, close_map: dict[str, float], as_of: date) -> None:
        self._close_map = close_map
        self._ts = datetime(as_of.year, as_of.month, as_of.day, 15, 30, tzinfo=IST)

    def get_all_quotes(
        self,
        symbols: Sequence[str] | None = None,
        *,
        include_depth: bool = True,
    ) -> dict[str, QuoteSnapshot]:
        targets = list(self._close_map.keys()) if symbols is None else list(symbols)
        out: dict[str, QuoteSnapshot] = {}
        for sym in targets:
            spec = get_instrument(sym)
            ltp = self._close_map[sym]
            depth = (
                MarketDepth.from_levels(
                    bids=[DepthLevel(price=round(ltp * 0.9995, 2), quantity=100_000, orders=5)],
                    asks=[DepthLevel(price=round(ltp * 1.0005, 2), quantity=100_000, orders=5)],
                )
                if include_depth
                else None
            )
            out[sym] = QuoteSnapshot(
                symbol=sym,
                trading_symbol=spec.trading_symbol,
                token=spec.token,
                ltp=ltp,
                timestamp_ist=self._ts,
                source=QuoteSource.ANGEL_ONE_LIVE,
                depth=depth,
            )
        return out


class _SimInavClient:
    def fetch_inav(self, *, manual_override: float | None = None) -> INavSnapshot:
        assert manual_override is not None
        return INavSnapshot(
            symbol="MON100.NS",
            inav=manual_override,
            timestamp_ist=datetime(2025, 1, 1, 15, 30, tzinfo=IST),
            source=INavSource.MANUAL_OVERRIDE,
        )


def _bar_close(series: HistoricalSeries, d_t: date) -> float:
    return float(series.bars["Close"].loc[pd.Timestamp(d_t)])


@pytest.mark.parametrize("variant", ["default_liquidcase", "gilt_split_10"])
def test_cli_and_backtest_decision_and_ledger_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: SleeveVariant,
) -> None:
    """Prove 1:1 tickets, harvest legs, holdings, cash, and taxes between CLI & backtest."""
    bdays = [ts.date() for ts in pd.bdate_range("2024-06-03", "2026-04-30")]
    universe = _make_parity_universe(bdays)

    cfg_bt = RebalanceConfig(
        require_live_quotes=False,
        require_mon100_inav=False,
        require_depth_check=False,
    )
    scenario = BacktestScenario(
        name=f"Parity {variant}",
        variant=variant,
        initial_seed=500_000.0,
        monthly_deposit=20_000.0,
        enable_ltcg_trim=True,
        enable_march_harvest=True,
        tax_settlement_mode="internal_cash",
        rebalance_config=cfg_bt,
    )

    # Spy on engine calls cleanly without touching production code
    import prism_v2.backtest_audit.engine as bt_engine

    bt_rebalance_plans: list[tuple[date, RebalancePlan]] = []
    bt_harvest_plans: list[tuple[date, HarvestPlan]] = []

    def _spy_rebalance(
        state: PortfolioState,
        quotes: Mapping[str, QuoteSnapshot],
        as_of_date: date,
        *,
        deposit_amount: float = 0.0,
        target_weights: Mapping[str, float] | None = None,
        mon100_inav: INavSnapshot | None = None,
        config: RebalanceConfig | None = None,
    ) -> RebalancePlan:
        plan = plan_rebalance(
            state,
            quotes,
            as_of_date,
            deposit_amount=deposit_amount,
            target_weights=target_weights,
            mon100_inav=mon100_inav,
            config=config,
        )
        bt_rebalance_plans.append((plan.as_of_date, plan))
        return plan

    def _spy_harvest(
        ledger: SqliteTaxLedger,
        quotes: Mapping[str, QuoteSnapshot],
        as_of_date: date,
        *,
        external_ltcg_used: float = 0.0,
        min_ticket_value: float = 5_000.0,
        min_tax_saved: float = 50.0,
        allow_small_harvest: bool = False,
        require_live_quotes: bool = True,
        next_trading_date: date | None = None,
        policy: TaxPolicy | None = None,
    ) -> HarvestPlan:
        hplan = plan_march_harvest(
            ledger,
            quotes,
            as_of_date,
            external_ltcg_used=external_ltcg_used,
            min_ticket_value=min_ticket_value,
            min_tax_saved=min_tax_saved,
            allow_small_harvest=allow_small_harvest,
            require_live_quotes=require_live_quotes,
            next_trading_date=next_trading_date,
            policy=policy,
        )
        bt_harvest_plans.append((hplan.trigger_date, hplan))
        return hplan

    monkeypatch.setattr(bt_engine, "plan_rebalance", _spy_rebalance)
    monkeypatch.setattr(bt_engine, "plan_march_harvest", _spy_harvest)

    bt_res = run_backtest(scenario, universe_history=universe)

    # Step 2: Drive the exact same date sequence through handoff_cli.service on tmp_path SQLite
    weights = resolve_target_weights(variant)
    active_syms = [sym for sym, w in weights.items() if w > 0.0]
    aligned_dates = _align_common_dates(
        universe, [*active_syms, "NIFTY50_TRI", "NIFTYNEXT50_TRI"], None, None
    )
    harvest_triggers = _build_march_harvest_bars(aligned_dates, scenario)
    sip_schedule = _build_sip_schedule(
        aligned_dates, scenario, harvest_triggers=harvest_triggers
    )

    cli_db = tmp_path / f"cli_{variant}.db"
    buy_stat_mult = cfg_bt.buy_statutory_bps / 10_000.0
    sell_stat_mult = cfg_bt.sell_statutory_bps / 10_000.0
    current_date_box: list[date] = [aligned_dates[0]]

    def _make_providers(d_ref: date) -> CliProviders:
        close_prices = {sym: _bar_close(universe[sym], d_ref) for sym in active_syms}
        return CliProviders(
            quote_client_factory=lambda _cfg, _sib: _SimQuoteClient(close_prices, d_ref),
            inav_client_factory=_SimInavClient,
            ledger_factory=SqliteTaxLedger,
            today_fn=lambda: current_date_box[0],
        )

    cli_rebalance_plans: list[tuple[date, RebalancePlan]] = []
    cli_harvest_plans: list[tuple[date, HarvestPlan]] = []

    pending_reb: tuple[RebalancePlan, float] | None = None
    pending_harvest_pairs: list[tuple[str, int, int]] = []  # (symbol, shares, plan_id)
    pending_harvest_rebuys: list[tuple[str, int, int]] = []

    n = len(aligned_dates)
    for idx, d_t in enumerate(aligned_dates):
        current_date_box[0] = d_t

        if pending_reb is not None:
            reb_plan, dep_amt = pending_reb
            prov_exec = _make_providers(d_t)
            if dep_amt > 0.0:
                run_deposit(
                    db_path=cli_db,
                    tx_date=d_t,
                    amount=dep_amt,
                    external_ref=f"cli-dep-{idx}",
                    providers=prov_exec,
                )
            for b_idx, bt in enumerate(reb_plan.buy_tickets):
                open_px = float(universe[bt.symbol].bars["Open"].loc[pd.Timestamp(d_t)])
                exec_px = compute_buy_limit_price(open_px, cfg_bt.buy_slippage_bps)
                notional = bt.shares * exec_px
                stat = round(notional * buy_stat_mult, 2)
                run_record_fill(
                    db_path=cli_db,
                    fill=FillRequest(
                        trade_date=d_t,
                        symbol=bt.symbol,
                        side="BUY",
                        shares=bt.shares,
                        fill_price=exec_px,
                        statutory_cost=stat,
                        external_ref=f"cli-buy-{idx}-{b_idx}-{bt.symbol}",
                        notes="T+1 Open SIP BUY",
                    ),
                    providers=prov_exec,
                )
            for s_idx, st in enumerate(reb_plan.trim_tickets):
                open_px = float(universe[st.symbol].bars["Open"].loc[pd.Timestamp(d_t)])
                sell_px = compute_sell_limit_price(open_px, cfg_bt.sell_slippage_bps)
                notional = st.shares * sell_px
                stat = round(notional * sell_stat_mult + cfg_bt.sell_dp_fee, 2)
                run_record_fill(
                    db_path=cli_db,
                    fill=FillRequest(
                        trade_date=d_t,
                        symbol=st.symbol,
                        side="SELL",
                        shares=st.shares,
                        fill_price=sell_px,
                        statutory_cost=stat,
                        external_ref=f"cli-trim-{idx}-{s_idx}-{st.symbol}",
                        notes="T+1 Open LTCG Trim",
                    ),
                    providers=prov_exec,
                )
            pending_reb = None

        next_rebuys: list[tuple[str, int, int]] = []
        prov_t = _make_providers(d_t)
        for h_idx, (h_sym, h_shares, h_pid) in enumerate(pending_harvest_rebuys):
            open_px = float(universe[h_sym].bars["Open"].loc[pd.Timestamp(d_t)])
            exec_px = compute_buy_limit_price(open_px, cfg_bt.buy_slippage_bps)
            notional = h_shares * exec_px
            stat = round(notional * buy_stat_mult, 2)
            rec = run_record_fill(
                db_path=cli_db,
                fill=FillRequest(
                    trade_date=d_t,
                    symbol=h_sym,
                    side="BUY",
                    shares=h_shares,
                    fill_price=exec_px,
                    statutory_cost=stat,
                    external_ref=f"cli-hrebuy-{idx}-{h_idx}-{h_sym}",
                ),
                harvest_plan_id=h_pid,
                providers=prov_t,
            )
            assert rec.harvest_status == "COMPLETED"
        pending_harvest_rebuys = []

        for s_idx, (h_sym, h_shares, h_pid) in enumerate(pending_harvest_pairs):
            open_px = float(universe[h_sym].bars["Open"].loc[pd.Timestamp(d_t)])
            sell_px = compute_sell_limit_price(open_px, cfg_bt.sell_slippage_bps)
            notional = h_shares * sell_px
            stat = round(notional * sell_stat_mult + cfg_bt.sell_dp_fee, 2)
            rec = run_record_fill(
                db_path=cli_db,
                fill=FillRequest(
                    trade_date=d_t,
                    symbol=h_sym,
                    side="SELL",
                    shares=h_shares,
                    fill_price=sell_px,
                    statutory_cost=stat,
                    external_ref=f"cli-hsell-{idx}-{s_idx}-{h_sym}",
                ),
                harvest_plan_id=h_pid,
                providers=prov_t,
            )
            assert rec.harvest_status == "SOLD_AWAITING_REBUY"
            next_rebuys.append((h_sym, h_shares, h_pid))

        pending_harvest_pairs = []
        pending_harvest_rebuys = next_rebuys

        if pending_harvest_rebuys:
            mid_status = run_status(
                db_path=cli_db,
                variant=variant,
                offline=True,
                providers=prov_t,
            )
            assert len(mid_status.pending_harvest_rebuys) == len(pending_harvest_rebuys)

        # Interim FY settlement parity at March 31 FY rollover
        if idx < n - 1 and indian_fy(aligned_dates[idx + 1]) != indian_fy(d_t):
            ending_fy = indian_fy(d_t)
            with SqliteTaxLedger(cli_db) as cli_ledger:
                fy_sum = cli_ledger.summarize_fy_taxes(ending_fy, policy=TaxPolicy())
                if fy_sum.total_tax > 0.0:
                    paid = min(
                        cli_ledger.get_portfolio_state().cash_balance,
                        round(fy_sum.total_tax, 2),
                    )
                    if paid > 0.0:
                        cli_ledger.record_tax_payment(
                            d_t,
                            paid,
                            external_ref=f"cli-tax-{ending_fy}",
                        )

        if idx < n - 1:
            if idx in sip_schedule:
                dep = sip_schedule[idx]
                mon_ltp = _bar_close(universe["MON100.NS"], d_t)
                t_res = run_ticket(
                    db_path=cli_db,
                    deposit_amount=dep,
                    cash_already_deposited=False,
                    variant=variant,
                    mon100_inav_override=mon_ltp,
                    providers=prov_t,
                )
                buy_syms = {b.symbol for b in t_res.plan.buy_tickets}
                trim_syms = {t.symbol for t in t_res.plan.trim_tickets}
                assert buy_syms.isdisjoint(trim_syms)
                cli_rebalance_plans.append((d_t, t_res.plan))
                pending_reb = (t_res.plan, dep)

            if idx in harvest_triggers:
                h_res = run_harvest_march(
                    db_path=cli_db,
                    as_of_date=d_t,
                    next_trading_date=aligned_dates[idx + 2],
                    save=True,
                    providers=prov_t,
                )
                cli_harvest_plans.append((d_t, h_res.plan))
                sell_legs = [lg for lg in h_res.plan.legs if lg.action == "SELL"]
                assert len(h_res.saved_plan_ids) == len(sell_legs)
                for lg, pid in zip(sell_legs, h_res.saved_plan_ids, strict=True):
                    pending_harvest_pairs.append((lg.symbol, lg.shares, pid))

    # Pre-liquidation holdings must match 1:1
    pre_status = run_status(
        db_path=cli_db,
        variant=variant,
        offline=True,
        providers=_make_providers(aligned_dates[-1]),
    )
    assert dict(pre_status.holdings) == bt_res.final_holdings

    # Terminal liquidation via CLI record-fill -> compare net cash & wealth 1:1
    final_dt = aligned_dates[-1]
    prov_final = _make_providers(final_dt)
    for sym, sh in pre_status.holdings.items():
        if sh <= 0:
            continue
        c_px = _bar_close(universe[sym], final_dt)
        s_px = compute_sell_limit_price(c_px, cfg_bt.sell_slippage_bps)
        notional = sh * s_px
        stat = round(notional * sell_stat_mult + cfg_bt.sell_dp_fee, 2)
        run_record_fill(
            db_path=cli_db,
            fill=FillRequest(
                trade_date=final_dt,
                symbol=sym,
                side="SELL",
                shares=sh,
                fill_price=s_px,
                statutory_cost=stat,
                external_ref=f"cli-liq-{sym}",
            ),
            providers=prov_final,
        )

    final_fy = indian_fy(final_dt)
    with SqliteTaxLedger(cli_db) as cli_ledger:
        final_state = cli_ledger.get_portfolio_state()
        final_tax_sum = cli_ledger.summarize_fy_taxes(final_fy, policy=TaxPolicy())

    # Assert exact ticket, harvest, holdings, cash, and tax parity!
    assert len(cli_rebalance_plans) == len(bt_rebalance_plans)
    for (c_dt, c_plan), (b_dt, b_plan) in zip(
        cli_rebalance_plans, bt_rebalance_plans, strict=True
    ):
        assert c_dt == b_dt
        assert [(t.symbol, t.action, t.shares) for t in c_plan.buy_tickets] == [
            (t.symbol, t.action, t.shares) for t in b_plan.buy_tickets
        ]
        assert [(t.symbol, t.action, t.shares) for t in c_plan.trim_tickets] == [
            (t.symbol, t.action, t.shares) for t in b_plan.trim_tickets
        ]

    assert len(cli_harvest_plans) == len(bt_harvest_plans)
    for (c_hdt, c_hp), (b_hdt, b_hp) in zip(
        cli_harvest_plans, bt_harvest_plans, strict=True
    ):
        assert c_hdt == b_hdt
        assert [(lg.symbol, lg.action, lg.shares) for lg in c_hp.legs] == [
            (lg.symbol, lg.action, lg.shares) for lg in b_hp.legs
        ]

    assert bt_res.trim_events >= 1
    assert bt_res.harvest_events >= 1
    assert dict(final_state.holdings) == {}
    assert final_state.cash_balance == pytest.approx(bt_res.liquidation.gross_liquidation_value)
    assert final_tax_sum.total_tax == pytest.approx(bt_res.liquidation.terminal_exit_tax)
    assert bt_res.liquidation.unpaid_tax_liability == 0.0
    assert final_state.cash_balance - final_tax_sum.total_tax == pytest.approx(
        bt_res.liquidation.net_after_tax_wealth
    )


def test_cash_already_deposited_matches_pending_deposit_parity(tmp_path: Path) -> None:
    """Confirm `prism deposit` + `ticket --cash-already-deposited` matches pending deposit 1:1."""
    as_of = date(2025, 1, 2)
    universe = _make_parity_universe([as_of])
    weights = resolve_target_weights("default_liquidcase")
    syms = [s for s, w in weights.items() if w > 0.0]
    close_prices = {s: _bar_close(universe[s], as_of) for s in syms}

    prov = CliProviders(
        quote_client_factory=lambda _c, _s: _SimQuoteClient(close_prices, as_of),
        inav_client_factory=_SimInavClient,
        ledger_factory=SqliteTaxLedger,
        today_fn=lambda: as_of,
    )

    db_pending = tmp_path / "pending.db"
    plan_pending = run_ticket(
        db_path=db_pending,
        deposit_amount=20_000.0,
        cash_already_deposited=False,
        mon100_inav_override=close_prices["MON100.NS"],
        providers=prov,
    ).plan

    db_deposited = tmp_path / "deposited.db"
    run_deposit(
        db_path=db_deposited,
        tx_date=as_of,
        amount=20_000.0,
        external_ref="dep-1",
        providers=prov,
    )
    plan_deposited = run_ticket(
        db_path=db_deposited,
        deposit_amount=20_000.0,
        cash_already_deposited=True,
        mon100_inav_override=close_prices["MON100.NS"],
        providers=prov,
    ).plan

    assert [(b.symbol, b.shares, b.limit_price) for b in plan_pending.buy_tickets] == [
        (b.symbol, b.shares, b.limit_price) for b in plan_deposited.buy_tickets
    ]
    assert plan_pending.expected_cash_after == pytest.approx(plan_deposited.expected_cash_after)
