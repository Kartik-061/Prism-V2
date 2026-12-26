"""Unit tests for quote source, MON100 iNAV, spread, and ask-depth guards (Task 2)."""

from __future__ import annotations

from datetime import datetime
from types import MappingProxyType
from typing import cast

import pytest

from prism_v2.market_data.contracts import (
    IST,
    DepthLevel,
    INavSnapshot,
    INavSource,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
)
from prism_v2.rebalancer.contracts import (
    QuoteSourceError,
    RebalanceConfig,
    RebalanceValidationError,
    resolve_target_weights,
)
from prism_v2.rebalancer.guards import (
    evaluate_all_guards,
    evaluate_buy_guard,
    normalize_and_validate_quotes,
)


def _quote(
    symbol: str,
    ltp: float | None = 250.0,
    *,
    source: QuoteSource = QuoteSource.ANGEL_ONE_LIVE,
    spread_pct: float | None = 0.001,
    ask_notional: float = 50_000.0,
    with_depth: bool = True,
) -> QuoteSnapshot:
    depth: MarketDepth | None = None
    if with_depth:
        if spread_pct is not None and ltp is not None:
            half_spread = spread_pct / 2.0
            bid = round(ltp * (1.0 - half_spread), 4)
            ask = round(ltp * (1.0 + half_spread), 4)
            qty = max(1, round(ask_notional / ask))
            depth = MarketDepth.from_levels(
                [DepthLevel(bid, qty, 1)],
                [DepthLevel(ask, qty, 1)],
            )
        else:
            depth = MarketDepth(
                best_bid=None,
                best_ask=None,
                spread_pct=None,
                top5_ask_notional=ask_notional,
                bids=(),
                asks=(),
            )
    return QuoteSnapshot(
        symbol=symbol,
        trading_symbol=symbol.replace(".NS", "-EQ"),
        token="10576",
        ltp=ltp,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=source,
        depth=depth,
    )


def test_normalize_and_validate_quotes_enforces_source_and_symbol_match() -> None:
    target_syms = ("NIFTYBEES.NS", "LIQUIDCASE.NS", "GILT5YBEES.NS")
    valid = {
        "niftybees": _quote("NIFTYBEES.NS", 250.0),
        "LIQUIDCASE-EQ": _quote("LIQUIDCASE.NS", 105.0),
        "gilt5ybees": _quote("GILT5YBEES.NS", 60.0),
    }
    norm = normalize_and_validate_quotes(valid, target_syms, require_live_quotes=True)
    assert set(norm) == set(target_syms)

    # Stale or unavailable rejects immediately when require_live_quotes=True
    for bad_source in (QuoteSource.LOCAL_FALLBACK_STALE, QuoteSource.UNAVAILABLE):
        bad_quotes = dict(valid)
        bad_quotes["LIQUIDCASE-EQ"] = _quote(
            "LIQUIDCASE.NS",
            105.0 if bad_source == QuoteSource.LOCAL_FALLBACK_STALE else None,
            source=bad_source,
            with_depth=False,
        )
        with pytest.raises(QuoteSourceError):
            normalize_and_validate_quotes(bad_quotes, target_syms, require_live_quotes=True)

    # Offline backtest skips source gate cleanly when ltp > 0 is finite
    offline = dict(valid)
    offline["LIQUIDCASE-EQ"] = _quote(
        "LIQUIDCASE.NS", 105.0, source=QuoteSource.LOCAL_FALLBACK_STALE, with_depth=False
    )
    ok_offline = normalize_and_validate_quotes(offline, target_syms, require_live_quotes=False)
    assert ok_offline["LIQUIDCASE.NS"].ltp == pytest.approx(105.0)

    # Key vs snapshot symbol mismatch, missing required symbol, or duplicate canonical keys raise
    with pytest.raises(RebalanceValidationError):
        normalize_and_validate_quotes(
            {**valid, "NIFTYBEES.NS": _quote("JUNIORBEES.NS", 250.0)},
            target_syms,
            require_live_quotes=True,
        )
    with pytest.raises(RebalanceValidationError):
        normalize_and_validate_quotes(
            {"NIFTYBEES.NS": _quote("NIFTYBEES.NS", 250.0)},
            target_syms,
            require_live_quotes=True,
        )
    with pytest.raises(RebalanceValidationError):
        normalize_and_validate_quotes(
            {**valid, "NIFTYBEES.NS": _quote("NIFTYBEES.NS", 255.0)},
            target_syms,
            require_live_quotes=True,
        )


def test_mon100_inav_gate_fails_closed_unless_manual_or_under_cap() -> None:
    cfg = RebalanceConfig()
    q_mon = _quote("MON100.NS", 205.0, ask_notional=40_000.0)

    # Missing or UNAVAILABLE iNAV fails closed (no synthetic estimate!)
    blocked_none = evaluate_buy_guard("MON100.NS", q_mon, config=cfg, mon100_inav=None)
    assert blocked_none.allowed_to_buy is False
    assert blocked_none.block_reason == "MON100_INAV_UNAVAILABLE"

    blocked_unavail = evaluate_buy_guard(
        "MON100.NS",
        q_mon,
        config=cfg,
        mon100_inav=INavSnapshot(
            symbol="MON100.NS",
            inav=None,
            timestamp_ist=None,
            source=INavSource.UNAVAILABLE,
            error="upstream down",
        ),
    )
    assert blocked_unavail.allowed_to_buy is False
    assert blocked_unavail.block_reason == "MON100_INAV_UNAVAILABLE"

    # Premium +2.55% (> +2.50%) blocks cleanly
    inav_200 = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=INavSource.MOTILAL_LIVE,
    )
    blocked_prem = evaluate_buy_guard(
        "MON100.NS", _quote("MON100.NS", 205.1), config=cfg, mon100_inav=inav_200
    )
    assert blocked_prem.allowed_to_buy is False
    assert blocked_prem.block_reason == "MON100_INAV_PREMIUM_EXCEEDED"
    assert blocked_prem.mon100_premium_pct == pytest.approx(0.0255)

    # Manual override at +2.49% passes cleanly
    inav_manual = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=INavSource.MANUAL_OVERRIDE,
    )
    ok_manual = evaluate_buy_guard(
        "MON100.NS", _quote("MON100.NS", 204.98), config=cfg, mon100_inav=inav_manual
    )
    assert ok_manual.allowed_to_buy is True
    assert ok_manual.block_reason is None
    assert ok_manual.mon100_premium_pct == pytest.approx(0.0249)


def test_spread_missing_depth_and_ask_depth_guards() -> None:
    cfg = RebalanceConfig(min_ticket_value=5_000.0, max_spread_pct=0.0035, min_depth_multiple=2.0)

    # Missing depth fails closed when require_depth_check=True, passes when False
    no_depth = _quote("GILT5YBEES.NS", 60.0, with_depth=False)
    blocked_depth = evaluate_buy_guard("GILT5YBEES.NS", no_depth, config=cfg)
    assert blocked_depth.allowed_to_buy is False
    assert blocked_depth.block_reason == "DEPTH_UNAVAILABLE"

    cfg_allow_no_depth = RebalanceConfig(require_depth_check=False)
    ok_no_depth = evaluate_buy_guard("GILT5YBEES.NS", no_depth, config=cfg_allow_no_depth)
    assert ok_no_depth.allowed_to_buy is True
    assert ok_no_depth.max_depth_capped_notional is None

    # Wide spread (0.40% > 0.35%) blocks, while 0.34% passes
    wide = _quote("GILT5YBEES.NS", 60.0, spread_pct=0.0040, ask_notional=50_000.0)
    assert evaluate_buy_guard("GILT5YBEES.NS", wide, config=cfg).block_reason == "SPREAD_TOO_WIDE"

    tight = _quote("GILT5YBEES.NS", 60.0, spread_pct=0.0034, ask_notional=50_000.0)
    assert evaluate_buy_guard("GILT5YBEES.NS", tight, config=cfg).allowed_to_buy is True

    # Ask depth < 2 * 5,000 (= 10,000) blocks; >= 10,000 caps at ask_notional / 2
    thin = _quote("GILT5YBEES.NS", 60.0, spread_pct=0.001, ask_notional=9_000.0)
    res_thin = evaluate_buy_guard("GILT5YBEES.NS", thin, config=cfg)
    assert res_thin.allowed_to_buy is False
    assert res_thin.block_reason == "INSUFFICIENT_ASK_DEPTH"

    partial_cap = _quote("GILT5YBEES.NS", 60.0, spread_pct=0.001, ask_notional=16_000.0)
    res_cap = evaluate_buy_guard("GILT5YBEES.NS", partial_cap, config=cfg)
    assert res_cap.allowed_to_buy is True
    expected_cap = (round(16_000.0 / (60.0 * 1.0005)) * (60.0 * 1.0005)) / 2.0
    assert res_cap.max_depth_capped_notional == pytest.approx(expected_cap)

    # Exact equality boundaries pass: +2.50% MON100, 0.35% spread, 2x * min_ticket ask
    inav_exact = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=INavSource.NSE_INAV_LIVE,
    )
    mon_exact = QuoteSnapshot(
        symbol="MON100.NS",
        trading_symbol="MON100-EQ",
        token="22739",
        ltp=205.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
        depth=MarketDepth(
            best_bid=204.64125,
            best_ask=205.35875,
            spread_pct=0.0035,
            top5_ask_notional=10_000.0,
            bids=(DepthLevel(204.64125, 49, 1),),
            asks=(DepthLevel(205.35875, 49, 1),),
        ),
    )
    res_exact = evaluate_buy_guard("MON100.NS", mon_exact, config=cfg, mon100_inav=inav_exact)
    assert res_exact.allowed_to_buy is True
    assert res_exact.mon100_premium_pct == pytest.approx(0.025)


def test_evaluate_buy_guard_enforces_live_source_depth_and_boundary_validation() -> None:
    cfg = RebalanceConfig()
    stale = _quote("NIFTYBEES.NS", 250.0, source=QuoteSource.LOCAL_FALLBACK_STALE)
    with pytest.raises(QuoteSourceError):
        evaluate_buy_guard("NIFTYBEES.NS", stale, config=cfg)

    unavail = _quote("NIFTYBEES.NS", 250.0, source=QuoteSource.UNAVAILABLE)
    with pytest.raises(QuoteSourceError):
        evaluate_buy_guard("NIFTYBEES.NS", unavail, config=cfg)

    # Null LTP allowed only when require_live_quotes=False -> blocks QUOTE_LTP_MISSING
    null_ltp = _quote("NIFTYBEES.NS", None, source=QuoteSource.UNAVAILABLE, with_depth=False)
    res_null = evaluate_buy_guard(
        "NIFTYBEES.NS", null_ltp, config=RebalanceConfig(require_live_quotes=False)
    )
    assert res_null.allowed_to_buy is False
    assert res_null.block_reason == "QUOTE_LTP_MISSING"

    # Unvalidated direct MarketDepth NaN/inf/bool/negative -> RebalanceValidationError
    for bad_ask, bad_spread in (
        (float("nan"), 0.001),
        (float("inf"), 0.001),
        (-100.0, 0.001),
        (cast(float, True), 0.001),
        (50_000.0, cast(float, False)),
        (50_000.0, -0.001),
    ):
        crafted_depth = MarketDepth(
            best_bid=249.0,
            best_ask=250.0,
            spread_pct=bad_spread,
            top5_ask_notional=bad_ask,
            bids=(),
            asks=(),
        )
        q_bad = QuoteSnapshot(
            symbol="NIFTYBEES.NS",
            trading_symbol="NIFTYBEES-EQ",
            token="10576",
            ltp=250.0,
            timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
            source=QuoteSource.ANGEL_ONE_LIVE,
            depth=crafted_depth,
        )
        with pytest.raises(RebalanceValidationError):
            evaluate_buy_guard("NIFTYBEES.NS", q_bad, config=cfg)

    # Zero ask depth blocked even when min_ticket_value=0.0
    zero_ask_cfg = RebalanceConfig(min_ticket_value=0.0)
    zero_ask_depth = MarketDepth(
        best_bid=249.9,
        best_ask=250.0,
        spread_pct=0.0004,
        top5_ask_notional=0.0,
        bids=(),
        asks=(),
    )
    q_zero_ask = QuoteSnapshot(
        symbol="NIFTYBEES.NS",
        trading_symbol="NIFTYBEES-EQ",
        token="10576",
        ltp=250.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
        depth=zero_ask_depth,
    )
    assert evaluate_buy_guard(
        "NIFTYBEES.NS", q_zero_ask, config=zero_ask_cfg
    ).block_reason == "INSUFFICIENT_ASK_DEPTH"

    # Crossed direct MarketDepth (ask < bid) with spoofed spread rejected cleanly
    crossed_depth = MarketDepth(
        best_bid=251.0,
        best_ask=250.0,
        spread_pct=0.001,
        top5_ask_notional=50_000.0,
        bids=(),
        asks=(),
    )
    q_crossed = QuoteSnapshot(
        symbol="NIFTYBEES.NS",
        trading_symbol="NIFTYBEES-EQ",
        token="10576",
        ltp=250.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
        depth=crossed_depth,
    )
    with pytest.raises(RebalanceValidationError):
        evaluate_buy_guard("NIFTYBEES.NS", q_crossed, config=cfg)

    # Crafted MON100 iNAV without live timestamp or synthetic source fails closed
    bad_live_inav = INavSnapshot(
        symbol="MON100.NS", inav=200.0, timestamp_ist=None, source=INavSource.MOTILAL_LIVE
    )
    assert (
        evaluate_buy_guard(
            "MON100.NS", _quote("MON100.NS", 200.0), config=cfg, mon100_inav=bad_live_inav
        ).block_reason
        == "MON100_INAV_UNAVAILABLE"
    )
    crafted_inav = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=cast(INavSource, "SYNTHETIC"),
    )
    assert (
        evaluate_buy_guard(
            "MON100.NS", _quote("MON100.NS", 200.0), config=cfg, mon100_inav=crafted_inav
        ).block_reason
        == "MON100_INAV_UNAVAILABLE"
    )

    # Symbol wrapping and evaluate_all_guards weight validation
    with pytest.raises(RebalanceValidationError):
        evaluate_buy_guard("UNKNOWN_ETF", _quote("NIFTYBEES.NS", 250.0), config=cfg)
    with pytest.raises(RebalanceValidationError):
        evaluate_buy_guard(cast(str, 123), _quote("NIFTYBEES.NS", 250.0), config=cfg)
    with pytest.raises(RebalanceValidationError):
        evaluate_all_guards(
            {"NIFTY50_TRI": 1.0}, {"NIFTYBEES.NS": _quote("NIFTYBEES.NS", 250.0)}, config=cfg
        )
    with pytest.raises(RebalanceValidationError):
        evaluate_all_guards(
            {"niftybees": 0.5, "NIFTYBEES.NS": 0.5},
            {"NIFTYBEES.NS": _quote("NIFTYBEES.NS", 250.0)},
            config=cfg,
        )
    with pytest.raises(RebalanceValidationError):
        evaluate_all_guards(
            {"NIFTYBEES.NS": cast(float, True)},
            {"NIFTYBEES.NS": _quote("NIFTYBEES.NS", 250.0)},
            config=cfg,
        )


def test_evaluate_all_guards_covers_all_active_sleeves() -> None:
    weights = resolve_target_weights("default_liquidcase")
    quotes = {sym: _quote(sym, 200.0) for sym in weights}
    inav = INavSnapshot(
        symbol="MON100.NS",
        inav=198.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=INavSource.MOTILAL_LIVE,
    )
    guards = evaluate_all_guards(
        weights,
        quotes,
        config=RebalanceConfig(),
        mon100_inav=inav,
    )
    assert isinstance(guards, MappingProxyType)
    assert set(guards) == set(weights)
    assert all(g.allowed_to_buy for g in guards.values())


def test_mon100_missing_depth_is_never_masked_by_inav_failure() -> None:
    cfg = RebalanceConfig(
        require_live_quotes=True,
        require_mon100_inav=True,
        require_depth_check=True,
    )
    mon_no_depth = _quote("MON100.NS", 250.0, with_depth=False)
    unavail_inav = INavSnapshot(
        symbol="MON100.NS",
        inav=None,
        timestamp_ist=None,
        source=INavSource.UNAVAILABLE,
        error="blocked",
    )
    g1 = evaluate_buy_guard("MON100.NS", mon_no_depth, config=cfg, mon100_inav=unavail_inav)
    assert g1.allowed_to_buy is False
    assert g1.block_reason == "DEPTH_UNAVAILABLE"

    high_inav = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 14, 0, tzinfo=IST),
        source=INavSource.NSE_INAV_LIVE,
    )
    g2 = evaluate_buy_guard("MON100.NS", mon_no_depth, config=cfg, mon100_inav=high_inav)
    assert g2.allowed_to_buy is False
    assert g2.block_reason == "DEPTH_UNAVAILABLE"
