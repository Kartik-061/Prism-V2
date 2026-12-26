"""Unit tests for prism_v2.rebalancer contracts, target variants, and allocator (Tasks 1 & 3)."""

from __future__ import annotations

from datetime import date, datetime
from types import MappingProxyType
from typing import Any, cast

import pytest

from prism_v2.market_data.contracts import (
    IST,
    DepthLevel,
    INavSnapshot,
    INavSource,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
    TaxCategory,
)
from prism_v2.rebalancer.allocator import plan_rebalance
from prism_v2.rebalancer.contracts import (
    GuardStatus,
    RebalanceConfig,
    RebalanceError,
    RebalancePlan,
    RebalanceValidationError,
    SleeveDiagnostics,
    resolve_target_weights,
)
from prism_v2.tax_ledger.contracts import DematLotImport, FillRequest, PortfolioState, TaxLot
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger


def test_rebalance_config_validates_bounds_and_rejects_bool_or_non_finite() -> None:
    cfg = RebalanceConfig()
    assert cfg.min_ticket_value == pytest.approx(5_000.0)
    assert cfg.max_tickets_per_cycle == 3
    assert cfg.band_half_width == pytest.approx(0.05)
    assert cfg.trim_trigger_width == pytest.approx(0.10)
    assert cfg.max_mon100_premium == pytest.approx(0.025)
    assert cfg.max_spread_pct == pytest.approx(0.0035)
    assert cfg.min_depth_multiple == pytest.approx(2.0)

    # bool rejected on numeric & integer fields
    for bad_cfg in (
        {"min_ticket_value": cast(float, True)},
        {"max_tickets_per_cycle": cast(int, True)},
        {"max_tickets_per_cycle": 0},
        {"band_half_width": 0.0},
        {"band_half_width": 0.10, "trim_trigger_width": 0.10},  # band must be < trim_trigger
        {"band_half_width": 0.12, "trim_trigger_width": 0.10},
        {"trim_trigger_width": 1.0},
        {"min_depth_multiple": 0.99},  # must be >= 1.0
        {"max_mon100_premium": -0.01},
        {"max_spread_pct": float("nan")},
        {"buy_slippage_bps": -1.0},
        {"buy_statutory_bps": float("inf")},
        {"sell_slippage_bps": -0.5},
        {"sell_statutory_bps": -0.1},
        {"sell_dp_fee": -15.93},
    ):
        with pytest.raises(RebalanceValidationError):
            RebalanceConfig(**cast(dict[str, Any], bad_cfg))

    # Invalid upper/overflow bounds rejected
    for bad_overflow in (
        {"sell_slippage_bps": 10_000.0},
        {"sell_statutory_bps": 10_000.0},
        {"max_spread_pct": 2.0},
        {"max_tickets_per_cycle": 51},
        {"min_depth_multiple": 101.0},
        {"min_ticket_value": 1e12},
        {"enable_ltcg_trim": cast(bool, "yes")},
    ):
        with pytest.raises(RebalanceValidationError):
            RebalanceConfig(**cast(dict[str, Any], bad_overflow))


def test_resolve_target_weights_variants_and_validation() -> None:
    default_w = resolve_target_weights("default_liquidcase")
    assert isinstance(default_w, MappingProxyType)
    assert dict(default_w) == {
        "NIFTYBEES.NS": pytest.approx(0.250),
        "JUNIORBEES.NS": pytest.approx(0.150),
        "MON100.NS": pytest.approx(0.150),
        "GOLDBEES.NS": pytest.approx(0.125),
        "SILVERBEES.NS": pytest.approx(0.075),
        "LIQUIDCASE.NS": pytest.approx(0.250),
    }

    gilt_w = resolve_target_weights("gilt_split_10")
    assert isinstance(gilt_w, MappingProxyType)
    assert dict(gilt_w) == {
        "NIFTYBEES.NS": pytest.approx(0.250),
        "JUNIORBEES.NS": pytest.approx(0.150),
        "MON100.NS": pytest.approx(0.150),
        "GOLDBEES.NS": pytest.approx(0.125),
        "SILVERBEES.NS": pytest.approx(0.075),
        "LIQUIDCASE.NS": pytest.approx(0.150),
        "GILT5YBEES.NS": pytest.approx(0.100),
    }
    assert sum(gilt_w.values()) == pytest.approx(1.0)

    # Custom canonicalizes aliases and wraps result in MappingProxyType
    custom_w = resolve_target_weights(
        "custom",
        custom_weights={
            "niftybees": 0.40,
            "LIQUIDCASE-EQ": 0.40,
            "gilt5ybees": 0.20,
        },
    )
    assert dict(custom_w) == {
        "NIFTYBEES.NS": pytest.approx(0.40),
        "LIQUIDCASE.NS": pytest.approx(0.40),
        "GILT5YBEES.NS": pytest.approx(0.20),
    }
    with pytest.raises(TypeError):
        cast(dict[str, float], custom_w)["NIFTYBEES.NS"] = 0.99

    # Error cases for custom / variant weights
    with pytest.raises(RebalanceValidationError):
        resolve_target_weights("custom", custom_weights=None)
    with pytest.raises(RebalanceValidationError):
        resolve_target_weights("custom", custom_weights={})
    with pytest.raises(RebalanceValidationError):
        resolve_target_weights(
            "custom", custom_weights={"NIFTY50_TRI": 0.5, "LIQUIDCASE.NS": 0.5}
        )
    with pytest.raises(RebalanceValidationError):
        resolve_target_weights(
            "custom",
            custom_weights={
                "NIFTYBEES.NS": cast(float, True),
                "LIQUIDCASE.NS": 0.0,
            },
        )
    with pytest.raises(RebalanceValidationError):
        resolve_target_weights(
            "custom", custom_weights={"NIFTYBEES.NS": 0.6, "LIQUIDCASE.NS": 0.5}
        )
    with pytest.raises(RebalanceValidationError):
        resolve_target_weights(
            "custom",
            custom_weights={"niftybees": 0.5, "NIFTYBEES.NS": 0.5},
        )


def test_rebalance_plan_immutability_and_error_hierarchy() -> None:
    err = RebalanceValidationError("bad config", details={"field": "min_ticket_value"})
    assert isinstance(err, RebalanceError)
    assert err.code == "REBALANCE_VALIDATION_ERROR"
    assert err.details == {"field": "min_ticket_value"}

    plan = RebalancePlan(
        as_of_date=date(2026, 12, 26),
        target_weights={"NIFTYBEES.NS": 1.0},
        total_nav_before=0.0,
        cash_before=0.0,
        deposit_amount=0.0,
        expected_cash_after=0.0,
        pending_settlement_cash=0.0,
        expected_post_nav=0.0,
        buy_tickets=(),
        trim_tickets=(),
        diagnostics={
            "NIFTYBEES.NS": SleeveDiagnostics(
                symbol="NIFTYBEES.NS",
                target_weight=1.0,
                pre_shares=0,
                post_shares=0,
                ltp=250.0,
                pre_value=0.0,
                post_value=0.0,
                pre_weight=0.0,
                post_weight=0.0,
                deficit_inr=0.0,
                status="IN_BAND",
            )
        },
        guards={
            "NIFTYBEES.NS": GuardStatus(
                symbol="NIFTYBEES.NS",
                allowed_to_buy=True,
                block_reason=None,
                max_depth_capped_notional=None,
                spread_pct=0.001,
                top5_ask_notional=100_000.0,
                mon100_premium_pct=None,
                detail="ok",
            )
        },
        warnings=(),
    )
    assert isinstance(plan.target_weights, MappingProxyType)
    assert isinstance(plan.diagnostics, MappingProxyType)
    assert isinstance(plan.guards, MappingProxyType)
    with pytest.raises(TypeError):
        cast(dict[str, float], plan.target_weights)["X"] = 1.0

    # Direct construction coerces sequence fields to tuples and freezes error details
    list_plan = RebalancePlan(
        as_of_date=date(2026, 12, 26),
        target_weights={"NIFTYBEES.NS": 1.0},
        total_nav_before=0.0,
        cash_before=0.0,
        deposit_amount=0.0,
        expected_cash_after=0.0,
        pending_settlement_cash=0.0,
        expected_post_nav=0.0,
        buy_tickets=cast(tuple[Any, ...], []),
        trim_tickets=cast(tuple[Any, ...], []),
        diagnostics={},
        guards={},
        warnings=cast(tuple[str, ...], ["w"]),
    )
    assert isinstance(list_plan.buy_tickets, tuple)
    assert isinstance(list_plan.trim_tickets, tuple)
    assert isinstance(list_plan.warnings, tuple)


def _live_q(
    symbol: str,
    ltp: float,
    *,
    spread_pct: float = 0.001,
    ask_notional: float = 200_000.0,
) -> QuoteSnapshot:
    half = spread_pct / 2.0
    bid = round(ltp * (1.0 - half), 4)
    ask = round(ltp * (1.0 + half), 4)
    qty = max(1, round(ask_notional / ask))
    return QuoteSnapshot(
        symbol=symbol,
        trading_symbol=symbol.replace(".NS", "-EQ"),
        token="10576",
        ltp=ltp,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
        depth=MarketDepth.from_levels(
            [DepthLevel(bid, qty, 1)],
            [DepthLevel(ask, qty, 1)],
        ),
    )


def _inav(price: float = 200.0) -> INavSnapshot:
    return INavSnapshot(
        symbol="MON100.NS",
        inav=price,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=INavSource.MOTILAL_LIVE,
    )


def _default_quotes(
    *,
    nifty: float = 250.0,
    junior: float = 700.0,
    mon100: float = 200.0,
    gold: float = 100.0,
    silver: float = 120.0,
    liquid: float = 105.0,
    gilt: float | None = None,
    mon_ask: float = 200_000.0,
) -> dict[str, QuoteSnapshot]:
    q = {
        "NIFTYBEES.NS": _live_q("NIFTYBEES.NS", nifty),
        "JUNIORBEES.NS": _live_q("JUNIORBEES.NS", junior),
        "MON100.NS": _live_q("MON100.NS", mon100, ask_notional=mon_ask),
        "GOLDBEES.NS": _live_q("GOLDBEES.NS", gold),
        "SILVERBEES.NS": _live_q("SILVERBEES.NS", silver),
        "LIQUIDCASE.NS": _live_q("LIQUIDCASE.NS", liquid),
    }
    if gilt is not None:
        q["GILT5YBEES.NS"] = _live_q("GILT5YBEES.NS", gilt)
    return q


def test_empty_portfolio_zero_deposit_and_seed_greedy_chunking() -> None:
    quotes = _default_quotes()
    empty_state = PortfolioState(
        holdings={},
        cash_balance=0.0,
        open_lots=(),
        fy_realized_eq_ltcg={},
    )
    as_of = date(2026, 12, 26)

    # Zero NAV & zero deposit returns cleanly with active guards populated
    zero_plan = plan_rebalance(
        empty_state, quotes, as_of, deposit_amount=0.0, mon100_inav=_inav(200.0)
    )
    assert zero_plan.total_nav_before == 0.0
    assert zero_plan.expected_cash_after == 0.0
    assert zero_plan.pending_settlement_cash == 0.0
    assert zero_plan.expected_post_nav == 0.0
    assert zero_plan.buy_tickets == ()
    assert zero_plan.trim_tickets == ()
    assert set(zero_plan.guards) == set(resolve_target_weights("default_liquidcase"))

    # Day-1 ₹20,000 SIP: equal top deficits tie-break alphabetically (LIQUIDCASE < NIFTYBEES)
    # because 3-way 5:5:3 split puts #3 (JUNIORBEES) at ~₹4,615 < ₹5,000
    seed_plan = plan_rebalance(
        empty_state, quotes, as_of, deposit_amount=20_000.0, mon100_inav=_inav(200.0)
    )
    assert [(t.symbol, t.shares) for t in seed_plan.buy_tickets] == [
        ("LIQUIDCASE.NS", 95),
        ("NIFTYBEES.NS", 39),
    ]
    assert seed_plan.trim_tickets == ()
    assert seed_plan.pending_settlement_cash == 0.0
    assert seed_plan.expected_cash_after >= 0.0
    for ticket in seed_plan.buy_tickets:
        assert ticket.action == "BUY"
        assert ticket.shares >= 1
        assert ticket.trade_notional >= 5_000.0
        assert ticket.limit_price == pytest.approx(round(ticket.ltp * 1.001, 2))
        assert ticket.total_cash_impact == pytest.approx(
            ticket.trade_notional + ticket.estimated_statutory_cost
        )
    # Mark-to-market at ltp on post_value, slippage/fees reflected in expected_post_nav
    assert sum(d.post_value for d in seed_plan.diagnostics.values()) == pytest.approx(
        sum(d.post_shares * d.ltp for d in seed_plan.diagnostics.values())
    )
    assert seed_plan.expected_post_nav == pytest.approx(
        sum(d.post_value for d in seed_plan.diagnostics.values())
        + seed_plan.expected_cash_after
        + seed_plan.pending_settlement_cash
    )
    # Confirm 0-sum deposit cash rollover when budget < ₹5,000
    tiny_plan = plan_rebalance(
        empty_state, quotes, as_of, deposit_amount=3_500.0, mon100_inav=_inav(200.0)
    )
    assert tiny_plan.buy_tickets == ()
    assert tiny_plan.expected_cash_after == pytest.approx(3_500.0)


def test_plus_5pct_freeze_mon100_block_and_waterfill_redistribution() -> None:
    as_of = date(2026, 12, 26)
    quotes = _default_quotes(
        nifty=250.0,
        junior=700.0,
        mon100=206.0,
        gold=100.0,
        silver=120.0,
        liquid=105.0,
        mon_ask=14_000.0,
    )
    # Portfolio ₹100,000 before deposit:
    # NIFTYBEES 150 sh = ₹37,500 -> 37,500 / 120,000 = 31.25% (> 30% buy-freeze)
    state = PortfolioState(
        holdings={
            "NIFTYBEES.NS": 150,   # ₹37,500 (31.25% post-deposit > 30% freeze)
            "JUNIORBEES.NS": 20,   # ₹14,000 (15% of 120k = 18k -> def 4k)
            "MON100.NS": 10,       # ₹2,060 (def ~15.9k -> top-1, BUT blocked by +3.0% iNAV!)
            "GOLDBEES.NS": 80,     # ₹8,000 (def 7k)
            "SILVERBEES.NS": 50,   # ₹6,000 (def 3k)
            "LIQUIDCASE.NS": 200,  # ₹21,000 (def 9k -> top-1 eligible!)
        },
        cash_balance=11_440.0,     # total_nav_before = 100,000; deposit 20k -> buy_budget = 31,440
        open_lots=(),
        fy_realized_eq_ltcg={},
    )
    # Note: post_deposit_nav = 120,000; NIFTYBEES = 31.25% -> frozen (>30%, <=35% trim)
    plan = plan_rebalance(
        state, quotes, as_of, deposit_amount=20_000.0, mon100_inav=_inav(200.0)
    )
    assert plan.diagnostics["NIFTYBEES.NS"].status == "FROZEN_OVERWEIGHT"
    assert plan.diagnostics["NIFTYBEES.NS"].deficit_inr == 0.0
    assert plan.diagnostics["MON100.NS"].status == "GUARD_BLOCKED"
    assert plan.guards["MON100.NS"].block_reason == "MON100_INAV_PREMIUM_EXCEEDED"
    buy_syms = {t.symbol for t in plan.buy_tickets}
    assert "NIFTYBEES.NS" not in buy_syms
    assert "MON100.NS" not in buy_syms
    assert "LIQUIDCASE.NS" in buy_syms
    assert all(t.trade_notional >= 5_000.0 for t in plan.buy_tickets)
    assert plan.expected_cash_after >= 0.0

    # Water-fill redistribution when MON100 is depth-capped (~₹7,000 on ₹14k ask / 2x)
    # using gilt_split_10 variant.
    gilt_quotes = _default_quotes(mon100=201.0, mon_ask=14_000.0, gilt=50.0)
    gilt_weights = resolve_target_weights("gilt_split_10")
    gilt_state = PortfolioState(
        holdings={
            "NIFTYBEES.NS": 250,   # ₹62,500
            "JUNIORBEES.NS": 50,   # ₹35,000
            "MON100.NS": 50,       # ₹10,050 (deficit ~27.5k, depth-capped ~7k)
            "GOLDBEES.NS": 300,    # ₹30,000
            "SILVERBEES.NS": 150,  # ₹18,000
            "LIQUIDCASE.NS": 350,  # ₹36,750
            "GILT5YBEES.NS": 100,  # ₹5,000  (target 10% of 250k = 25k -> def ~20k, gets surplus!)
        },
        cash_balance=52_700.0,
        open_lots=(),
        fy_realized_eq_ltcg={},
    )
    wf_plan = plan_rebalance(
        gilt_state,
        gilt_quotes,
        as_of,
        deposit_amount=0.0,
        target_weights=gilt_weights,
        mon100_inav=_inav(200.0),
    )
    # Exact water-fill ticket check: MON100 capped by ask_notional/2 -> GILT gets 650 full band
    assert [(t.symbol, t.shares) for t in wf_plan.buy_tickets] == [
        ("MON100.NS", 34),
        ("GILT5YBEES.NS", 650),
        ("JUNIORBEES.NS", 19),
    ]
    assert wf_plan.expected_cash_after == pytest.approx(52_700.0 - sum(
        t.total_cash_impact for t in wf_plan.buy_tickets
    ))


def test_plus_10pct_trim_ltcg_only_and_never_both_buy_and_sell(tmp_path: Any) -> None:
    as_of = date(2026, 12, 26)
    quotes = _default_quotes(
        nifty=250.0,
        junior=700.0,
        mon100=200.0,
        gold=100.0,
        silver=120.0,
        liquid=105.0,
        gilt=50.0,
    )
    # 1) NIFTYBEES overweight (> 35% even post-deposit):
    #    Lot 1: 400 sh @ 180 (2024-01-01 -> LTCG >12m)
    #    Lot 2: 500 sh @ 240 (2026-06-01 -> STCG <=12m; MUST NOT BE TOUCHED!)
    #    Post-deposit weight ~43% (> 35%); trim toward 30% within 400 LTCG prefix.
    # 2) LIQUIDCASE (DEBT_50AA) > 40% is NEVER trimmed; legacy GILT5YBEES valued in NAV.
    with SqliteTaxLedger(tmp_path / "trim_parity.db") as ledger:
        ledger.import_demat_lots(
            [
                DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 400, 180.0),
                DematLotImport("NIFTYBEES.NS", date(2026, 6, 1), 500, 240.0),
                DematLotImport("LIQUIDCASE.NS", date(2024, 1, 1), 2000, 95.0),  # ₹210,000 (> 40%)
                DematLotImport("GOLDBEES.NS", date(2024, 1, 1), 400, 70.0),     # ₹40,000
                DematLotImport("SILVERBEES.NS", date(2024, 1, 1), 100, 90.0),  # ₹12,000
                # Legacy held target_weight == 0 sleeve valued cleanly in NAV!
                DematLotImport("GILT5YBEES.NS", date(2024, 1, 1), 310, 48.0),   # ₹15,500
            ],
            as_of_date=as_of,
        )
        state = ledger.get_portfolio_state()
        plan = plan_rebalance(
            state,
            quotes,
            as_of,
            deposit_amount=20_000.0,
            mon100_inav=_inav(200.0),
        )

        # GILT5YBEES (zero-target held sleeve) valued cleanly in diagnostics!
        assert "GILT5YBEES.NS" in plan.diagnostics
        assert plan.diagnostics["GILT5YBEES.NS"].pre_value == pytest.approx(15_500.0)
        # LIQUIDCASE (DEBT_50AA > 40%) is untrimmable -> strictly FROZEN_OVERWEIGHT!
        assert plan.diagnostics["LIQUIDCASE.NS"].status == "FROZEN_OVERWEIGHT"
        assert plan.diagnostics["NIFTYBEES.NS"].status == "TRIM_ELIGIBLE"

        # Only NIFTYBEES trimmed; LIQUIDCASE (DEBT_50AA) is NEVER trimmed even if > target+10%
        assert len(plan.trim_tickets) == 1
        trim = plan.trim_tickets[0]
        assert trim.symbol == "NIFTYBEES.NS"
        assert trim.action == "SELL"
        assert trim.shares <= 400  # strictly LTCG FIFO prefix only
        assert plan.pending_settlement_cash == pytest.approx(
            trim.trade_notional - trim.estimated_statutory_cost
        )
        # Same-day BUY draws strictly from deposit_amount (₹20k), NOT pending_settlement_cash!
        assert sum(t.total_cash_impact for t in plan.buy_tickets) <= 20_000.0
        assert plan.expected_post_nav == pytest.approx(
            sum(d.post_value for d in plan.diagnostics.values())
            + plan.expected_cash_after
            + plan.pending_settlement_cash
        )

        # Symbol can NEVER appear in both trim_tickets and buy_tickets in the same cycle!
        trim_syms = {t.symbol for t in plan.trim_tickets}
        buy_syms = {t.symbol for t in plan.buy_tickets}
        assert trim_syms.isdisjoint(buy_syms)

        # Execute the trim ticket into SqliteTaxLedger -> 1:1 parity on realized LTCG!
        gains = ledger.record_fill(
            FillRequest(
                trade_date=as_of,
                symbol=trim.symbol,
                side="SELL",
                shares=trim.shares,
                fill_price=trim.limit_price,
                statutory_cost=trim.estimated_statutory_cost,
            )
        )
        assert sum(g.gross_gain for g in gains) == pytest.approx(trim.expected_ltcg)
        assert all(g.is_long_term for g in gains)

        # Test disable switch (enable_ltcg_trim=False) omits trims completely
        no_trim = plan_rebalance(
            state,
            quotes,
            as_of,
            deposit_amount=20_000.0,
            mon100_inav=_inav(200.0),
            config=RebalanceConfig(enable_ltcg_trim=False),
        )
        assert no_trim.trim_tickets == ()
        assert no_trim.pending_settlement_cash == 0.0

    # Test STCG-only > +10% sleeve is NOT trimmed, and incoming cash curing +10.5% -> +9% skips trim
    stcg_only = PortfolioState(
        holdings={
            "NIFTYBEES.NS": 200,   # ₹50,000
            "LIQUIDCASE.NS": 450,  # ₹47,250
        },
        cash_balance=0.0,
        open_lots=(
            TaxLot(1, "NIFTYBEES.NS", date(2026, 6, 1), 200, 200, 220.0, TaxCategory.EQUITY_112A),
        ),
        fy_realized_eq_ltcg={},
    )
    stcg_plan = plan_rebalance(
        stcg_only,
        _default_quotes(),
        as_of,
        deposit_amount=20_000.0,
        mon100_inav=_inav(200.0),
    )
    assert stcg_plan.trim_tickets == ()
    assert any("stcg" in w.lower() or "trim skipped" in w.lower() for w in stcg_plan.warnings)

    # Fresh deposit cures +10.5% pre-deposit drift down to +9.0% post-deposit -> NO trim triggered!
    cured_state = PortfolioState(
        holdings={"NIFTYBEES.NS": 144, "LIQUIDCASE.NS": 610},  # 36,000 + 64,050 = 100,050 (35.98%)
        cash_balance=0.0,
        open_lots=(
            TaxLot(1, "NIFTYBEES.NS", date(2024, 1, 1), 144, 144, 180.0, TaxCategory.EQUITY_112A),
        ),
        fy_realized_eq_ltcg={},
    )
    cured_plan = plan_rebalance(
        cured_state,
        _default_quotes(),
        as_of,
        deposit_amount=20_000.0,  # post_deposit_nav = 120,050 -> weight = 29.99% <= 35%
        mon100_inav=_inav(200.0),
    )
    assert cured_plan.trim_tickets == ()


def test_rank1_cap_infeasible_promotion_and_ieee754_exact_cap_floor() -> None:
    as_of = date(2026, 12, 26)
    # JUNIORBEES (rank #1 deficit) has ask_notional = 10_200 -> max_cap = 5_100 >= 5_000,
    # BUT limit_price = 700.70 so max integer shares = 7 (7 * 700.70 = 4,904.90 < 5_000)!
    # Rank #1 MUST be skipped cleanly and ranks #2/#3 promoted instead of starving buys.
    quotes = _default_quotes(nifty=250.0, junior=700.0, mon100=200.0, liquid=105.0)
    quotes["JUNIORBEES.NS"] = QuoteSnapshot(
        symbol="JUNIORBEES.NS",
        trading_symbol="JUNIORBEES-EQ",
        token="10939",
        ltp=700.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
        depth=MarketDepth(
            best_bid=699.5,
            best_ask=700.0,
            spread_pct=0.0007,
            top5_ask_notional=10_200.0,
            bids=(),
            asks=(),
        ),
    )
    # Exact IEEE-754 boundary cap: lp = 250.25, 20 sh * 250.25 = 5_005.00 exact (ask 10_010 / 2)
    quotes["MON100.NS"] = QuoteSnapshot(
        symbol="MON100.NS",
        trading_symbol="MON100-EQ",
        token="22739",
        ltp=250.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
        depth=MarketDepth(
            best_bid=249.875,
            best_ask=250.125,
            spread_pct=0.001,
            top5_ask_notional=10_010.0,
            bids=(),
            asks=(),
        ),
    )
    state = PortfolioState(
        holdings={
            "NIFTYBEES.NS": 300,   # ₹75,000 (overweight slightly vs target, small deficit)
            "GOLDBEES.NS": 300,    # ₹30,000
            "SILVERBEES.NS": 150,  # ₹18,000
            "LIQUIDCASE.NS": 400,  # ₹42,000 (rank #3 deficit ~8k)
            "JUNIORBEES.NS": 0,    # ₹0 (rank #1 deficit ₹30k, depth-cap discretizes 4,904.90!)
            "MON100.NS": 20,       # ₹5,000 (rank #2 deficit ₹25k, exact 20 sh IEEE-754 cap!)
        },
        cash_balance=30_000.0,
        open_lots=(),
        fy_realized_eq_ltcg={},
    )
    plan = plan_rebalance(
        state, quotes, as_of, deposit_amount=0.0, mon100_inav=_inav(250.0)
    )
    buy_syms = {t.symbol for t in plan.buy_tickets}
    assert "JUNIORBEES.NS" not in buy_syms
    assert "MON100.NS" in buy_syms
    assert "LIQUIDCASE.NS" in buy_syms
    mon_ticket = next(t for t in plan.buy_tickets if t.symbol == "MON100.NS")
    assert mon_ticket.shares == 20
    assert any("discretizes" in w.lower() or "juniorbees" in w.lower() for w in plan.warnings)


def test_day1_lumpsum_anniversary_multilot_trim_and_multimonth_ledger_parity(
    tmp_path: Any,
) -> None:
    as_of = date(2026, 12, 26)
    quotes = _default_quotes(
        nifty=250.0, junior=700.0, mon100=200.0, gold=100.0, silver=120.0, liquid=105.0
    )
    empty = PortfolioState(holdings={}, cash_balance=0.0, open_lots=(), fy_realized_eq_ltcg={})

    # Day-1 ₹5,00,000 lump sum: band caps activate cleanly so top-3 never breach +10% (35%)!
    lump = plan_rebalance(empty, quotes, as_of, deposit_amount=500_000.0, mon100_inav=_inav(200.0))
    for diag in lump.diagnostics.values():
        assert diag.post_weight <= diag.target_weight + 0.05 + 1e-6

    # Exact 12-month LTCG anniversary (2025-12-26 STCG blocked vs 2025-12-25 LTCG trimmed)
    # + Multi-lot FIFO partial trim parity + zero-target legacy exit toward 0%
    with SqliteTaxLedger(tmp_path / "sim_parity.db") as ledger:
        ledger.import_demat_lots(
            [
                DematLotImport("GOLDBEES.NS", date(2024, 1, 1), 100, 70.0),    # LTCG lot 1
                DematLotImport("GOLDBEES.NS", date(2025, 12, 25), 500, 80.0),  # LTCG lot 2 (>1y)
                DematLotImport("GOLDBEES.NS", date(2025, 12, 26), 1000, 90.0),  # STCG 1y exact
                DematLotImport("MON100.NS", date(2024, 1, 1), 100, 120.0),      # Legacy exit=0
            ],
            as_of_date=as_of,
        )
        custom_w = {
            "NIFTYBEES.NS": 0.40,
            "GOLDBEES.NS": 0.15,
            "LIQUIDCASE.NS": 0.45,
        }
        state = ledger.get_portfolio_state()
        trim_plan = plan_rebalance(
            state,
            {k: quotes[k] for k in ("NIFTYBEES.NS", "GOLDBEES.NS", "MON100.NS", "LIQUIDCASE.NS")},
            as_of,
            deposit_amount=0.0,
            target_weights=custom_w,
            mon100_inav=_inav(200.0),
        )
        # GOLDBEES value 160k / 180k = 88.9% -> excess 1240 sh, capped at 600 LTCG!
        # MON100 value 20k / 180k = 11.11% > 10% (zero-target) -> trims ALL 100 sh -> 0%!
        gold_trim = next(t for t in trim_plan.trim_tickets if t.symbol == "GOLDBEES.NS")
        mon_trim = next(t for t in trim_plan.trim_tickets if t.symbol == "MON100.NS")
        assert gold_trim.shares == 600
        assert mon_trim.shares == 100
        for trim_t in trim_plan.trim_tickets:
            gains = ledger.record_fill(
                FillRequest(
                    trade_date=as_of,
                    symbol=trim_t.symbol,
                    side="SELL",
                    shares=trim_t.shares,
                    fill_price=trim_t.limit_price,
                    statutory_cost=trim_t.estimated_statutory_cost,
                )
            )
            assert sum(g.gross_gain for g in gains) == pytest.approx(trim_t.expected_ltcg)
            assert all(g.is_long_term for g in gains)

    # 16-month multi-cycle SIP + LTCG trim + BUY simulation (allow_negative_cash=False)
    with SqliteTaxLedger(tmp_path / "loop_16m.db") as sim_ledger:
        month_prices = [
            (250.0, 700.0, 200.0, 100.0, 120.0, 105.0),
            (240.0, 710.0, 202.0, 103.0, 122.0, 105.5),
            (235.0, 720.0, 208.0, 105.0, 125.0, 106.0),  # MON100 iNAV 200 -> blocked!
            (230.0, 725.0, 203.0, 108.0, 130.0, 106.5),
            (225.0, 730.0, 204.0, 110.0, 132.0, 107.0),
            (220.0, 740.0, 205.0, 112.0, 135.0, 107.5),
            (215.0, 745.0, 201.0, 115.0, 138.0, 108.0),
            (210.0, 750.0, 202.0, 116.0, 140.0, 108.5),
            (215.0, 760.0, 203.0, 118.0, 142.0, 109.0),
            (220.0, 770.0, 204.0, 120.0, 144.0, 109.5),
            (225.0, 780.0, 205.0, 121.0, 145.0, 110.0),
            (230.0, 790.0, 206.0, 122.0, 146.0, 110.5),
            (240.0, 800.0, 207.0, 123.0, 147.0, 111.0),
            (620.0, 780.0, 204.0, 124.0, 148.0, 111.5),  # Month 14 NIFTYBEES surge -> LTCG trim!
            (625.0, 785.0, 205.0, 125.0, 149.0, 112.0),
            (630.0, 795.0, 206.0, 126.0, 150.0, 112.5),
        ]
        saw_trim = False
        for m_idx, (n_p, j_p, m_p, g_p, s_p, l_p) in enumerate(month_prices):
            trade_dt = date(2025 + (m_idx // 12), 1 + (m_idx % 12), 15)
            q_m = _default_quotes(
                nifty=n_p, junior=j_p, mon100=m_p, gold=g_p, silver=s_p, liquid=l_p
            )
            state_before = sim_ledger.get_portfolio_state()
            rebal = plan_rebalance(
                state_before,
                q_m,
                trade_dt,
                deposit_amount=20_000.0,
                mon100_inav=_inav(200.0),
            )
            assert rebal.expected_cash_after >= 0.0
            assert {t.symbol for t in rebal.trim_tickets}.isdisjoint(
                {t.symbol for t in rebal.buy_tickets}
            )
            for b_t in rebal.buy_tickets:
                assert b_t.trade_notional >= 5_000.0

            # Deposit, then replay BUYs first (using settled cash only), then T+1 trim sells!
            sim_ledger.record_cash_deposit(trade_dt, 20_000.0)
            for b_t in rebal.buy_tickets:
                sim_ledger.record_fill(
                    FillRequest(
                        trade_dt,
                        b_t.symbol,
                        "BUY",
                        shares=b_t.shares,
                        fill_price=b_t.limit_price,
                        statutory_cost=b_t.estimated_statutory_cost,
                    ),
                    allow_negative_cash=False,
                )
            assert sim_ledger.get_portfolio_state().cash_balance == pytest.approx(
                rebal.expected_cash_after
            )
            for s_t in rebal.trim_tickets:
                saw_trim = True
                sim_ledger.record_fill(
                    FillRequest(
                        trade_dt,
                        s_t.symbol,
                        "SELL",
                        shares=s_t.shares,
                        fill_price=s_t.limit_price,
                        statutory_cost=s_t.estimated_statutory_cost,
                    )
                )
        assert saw_trim is True

    # Invalid plan_rebalance & TaxLot boundary validation
    with pytest.raises(RebalanceValidationError):
        plan_rebalance(empty, quotes, cast(date, datetime(2026, 12, 26, 10, 0)))
    with pytest.raises(RebalanceValidationError):
        plan_rebalance(empty, quotes, as_of, deposit_amount=float("nan"))
    with pytest.raises(RebalanceValidationError):
        plan_rebalance(empty, quotes, as_of, deposit_amount=1e308, mon100_inav=_inav(200.0))
    for bad_lot in (
        TaxLot(
            1,
            "NIFTYBEES.NS",
            cast(date, datetime(2024, 1, 1)),
            10,
            10,
            200.0,
            TaxCategory.EQUITY_112A,
        ),
        TaxLot(1, "NIFTYBEES.NS", date(2027, 1, 1), 10, 10, 200.0, TaxCategory.EQUITY_112A),
        TaxLot(1, "NIFTYBEES.NS", date(2024, 1, 1), 10, 10, float("nan"), TaxCategory.EQUITY_112A),
        TaxLot(1, "NIFTYBEES.NS", date(2024, 1, 1), 10, 10, 200.0, TaxCategory.DEBT_50AA),
        TaxLot(1, "UNKNOWN", date(2024, 1, 1), 10, 10, 200.0, TaxCategory.EQUITY_112A),
    ):
        bad_lot_state = PortfolioState(
            holdings={"NIFTYBEES.NS": 10},
            cash_balance=0.0,
            open_lots=(bad_lot,),
            fy_realized_eq_ltcg={},
        )
        with pytest.raises(RebalanceValidationError):
            plan_rebalance(bad_lot_state, quotes, as_of, mon100_inav=_inav(200.0))

