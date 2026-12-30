"""Pure deterministic ETF valuation and liquidity verdict classifier."""

from __future__ import annotations

from datetime import datetime

from prism_v2.etf_monitor.contracts import (
    VERDICT_PRECEDENCE,
    EtfCategory,
    EtfSnapshot,
    INavStatus,
    MonitorThresholds,
    MonitorVerdict,
    normalize_nse_etf_symbol,
    sanitize_terminal_text,
    validate_depth_contract,
    validate_ist_datetime,
    validate_optional_finite_float,
    validate_optional_non_negative_int,
)
from prism_v2.market_data.contracts import MarketDepth


def _evaluate_inav_status(
    *,
    ltp: float,
    live_inav: float | None,
    t1_nav: float | None,
    inav_flag_inactive: bool,
) -> tuple[INavStatus, float | None, float | None]:
    t1_nav_premium_pct = (
        (ltp - t1_nav) / t1_nav if t1_nav is not None and t1_nav > 0.0 else None
    )
    if not inav_flag_inactive and live_inav is not None and live_inav > 0.0:
        return INavStatus.LIVE_INAV, (ltp - live_inav) / live_inav, t1_nav_premium_pct
    if t1_nav is not None and t1_nav > 0.0:
        return INavStatus.STALE_T1_NAV_ONLY, None, t1_nav_premium_pct
    return INavStatus.UNAVAILABLE, None, None


def _is_crossed_book(depth: MarketDepth | None) -> bool:
    return (
        depth is not None
        and depth.best_bid is not None
        and depth.best_ask is not None
        and depth.best_ask < depth.best_bid
    )


def _evaluate_liquidity_reasons(
    *,
    depth: MarketDepth | None,
    impact_cost_pct: float | None,
    daily_turnover_inr: float | None,
    thresholds: MonitorThresholds,
) -> list[str]:
    reasons: list[str] = []
    if _is_crossed_book(depth):
        assert depth is not None and depth.best_bid is not None and depth.best_ask is not None
        reasons.append(
            f"CROSSED_ORDER_BOOK (bid ₹{depth.best_bid:,.2f} > ask ₹{depth.best_ask:,.2f})"
        )
        return reasons

    if depth is not None and depth.spread_pct is not None:
        if depth.spread_pct > thresholds.max_spread_pct:
            reasons.append(
                f"SPREAD_ABOVE_MAX ({depth.spread_pct * 100.0:.2f}% > "
                f"{thresholds.max_spread_pct * 100.0:.2f}%)"
            )
        min_ask_required = thresholds.order_size_inr * thresholds.min_depth_multiple
        if depth.top5_ask_notional < min_ask_required:
            reasons.append(
                f"ASK_DEPTH_BELOW_MIN (₹{depth.top5_ask_notional:,.0f} < ₹{min_ask_required:,.0f})"
            )
        return reasons

    # Post-close or one-sided order book: evaluate daily turnover and NSE impact cost.
    if daily_turnover_inr is None:
        reasons.append("TURNOVER_MISSING")
    elif daily_turnover_inr < thresholds.min_turnover_inr:
        reasons.append(
            f"TURNOVER_BELOW_MIN (₹{daily_turnover_inr / 1e7:.2f} Cr < "
            f"₹{thresholds.min_turnover_inr / 1e7:.2f} Cr)"
        )
    if impact_cost_pct is not None and impact_cost_pct > thresholds.max_impact_cost_pct:
        reasons.append(
            f"IMPACT_COST_ABOVE_MAX ({impact_cost_pct * 100.0:.2f}% > "
            f"{thresholds.max_impact_cost_pct * 100.0:.2f}%)"
        )
    return reasons


def classify_etf_snapshot(
    *,
    symbol: str,
    asset_description: str,
    category: EtfCategory,
    ltp: float | None,
    live_inav: float | None,
    t1_nav: float | None,
    t1_nav_date: str | None,
    depth: MarketDepth | None,
    impact_cost_pct: float | None,
    daily_turnover_inr: float | None,
    traded_volume: int | None,
    exchange_timestamp_raw: str | None,
    fetched_at_ist: datetime,
    thresholds: MonitorThresholds,
    inav_flag_inactive: bool = False,
    error: str | None = None,
) -> EtfSnapshot:
    """Classify verified market fields into an immutable verdict with exhaustive reasons."""
    canonical = normalize_nse_etf_symbol(symbol)
    clean_desc = sanitize_terminal_text(asset_description) or canonical
    clean_err = sanitize_terminal_text(error) if error is not None else None
    clean_nav_date = sanitize_terminal_text(t1_nav_date, max_len=40) if t1_nav_date else None
    clean_exch_ts = (
        sanitize_terminal_text(exchange_timestamp_raw, max_len=40)
        if exchange_timestamp_raw
        else None
    )

    checked_ts = validate_ist_datetime(fetched_at_ist, "fetched_at_ist")
    checked_ltp = validate_optional_finite_float(ltp, "ltp", strictly_positive=True)
    checked_inav = validate_optional_finite_float(live_inav, "live_inav", non_negative=True)
    checked_t1 = validate_optional_finite_float(t1_nav, "t1_nav", non_negative=True)
    checked_impact = validate_optional_finite_float(
        impact_cost_pct, "impact_cost_pct", non_negative=True
    )
    checked_turnover = validate_optional_finite_float(
        daily_turnover_inr, "daily_turnover_inr", non_negative=True
    )
    checked_vol = validate_optional_non_negative_int(traded_volume, "traded_volume")
    validate_depth_contract(depth)

    pos_live_inav = checked_inav if checked_inav is not None and checked_inav > 0.0 else None
    pos_t1_nav = checked_t1 if checked_t1 is not None and checked_t1 > 0.0 else None

    if clean_err is not None or checked_ltp is None:
        return EtfSnapshot(
            symbol=canonical,
            asset_description=clean_desc,
            category=category,
            ltp=None,
            live_inav=None,
            inav_status=INavStatus.UNAVAILABLE,
            premium_pct=None,
            t1_nav=pos_t1_nav,
            t1_nav_date=clean_nav_date,
            t1_nav_premium_pct=None,
            depth=depth,
            impact_cost_pct=checked_impact,
            daily_turnover_inr=checked_turnover,
            traded_volume=checked_vol,
            exchange_timestamp_raw=clean_exch_ts,
            fetched_at_ist=checked_ts,
            verdict=MonitorVerdict.FETCH_FAILED,
            reasons=("FETCH_ERROR",),
            error=clean_err or "Missing valid positive LTP",
        )

    inav_status, premium_pct, t1_nav_premium_pct = _evaluate_inav_status(
        ltp=checked_ltp,
        live_inav=pos_live_inav,
        t1_nav=pos_t1_nav,
        inav_flag_inactive=inav_flag_inactive,
    )

    triggered: set[MonitorVerdict] = set()
    reasons: list[str] = []

    if inav_status == INavStatus.LIVE_INAV and premium_pct is not None:
        if premium_pct > thresholds.max_premium_pct:
            triggered.add(MonitorVerdict.OVERPRICED_BLOCK)
            reasons.append(
                f"PREMIUM_ABOVE_CAP ({premium_pct:+.2%} > +{thresholds.max_premium_pct:.2%})"
            )
        elif premium_pct < -thresholds.max_discount_pct:
            triggered.add(MonitorVerdict.DISCOUNT_ALERT)
            reasons.append(
                f"DISCOUNT_BELOW_FLOOR ({premium_pct:+.2%} < -{thresholds.max_discount_pct:.2%})"
            )
    else:
        triggered.add(MonitorVerdict.UNVERIFIED_INAV)
        reasons.append(
            "STALE_T1_NAV_ONLY"
            if inav_status == INavStatus.STALE_T1_NAV_ONLY
            else "INAV_UNAVAILABLE"
        )

    liq_reasons = _evaluate_liquidity_reasons(
        depth=depth,
        impact_cost_pct=checked_impact,
        daily_turnover_inr=checked_turnover,
        thresholds=thresholds,
    )
    if liq_reasons:
        triggered.add(MonitorVerdict.ILLIQUID_OR_WIDE)
        reasons.extend(liq_reasons)

    verdict = MonitorVerdict.FAIR_LIQUID
    for candidate in VERDICT_PRECEDENCE:
        if candidate in triggered:
            verdict = candidate
            break

    if not reasons:
        reasons.append("OK_LIVE_INAV_AND_LIQUID")

    return EtfSnapshot(
        symbol=canonical,
        asset_description=clean_desc,
        category=category,
        ltp=checked_ltp,
        live_inav=pos_live_inav if inav_status == INavStatus.LIVE_INAV else None,
        inav_status=inav_status,
        premium_pct=premium_pct,
        t1_nav=pos_t1_nav,
        t1_nav_date=clean_nav_date,
        t1_nav_premium_pct=t1_nav_premium_pct,
        depth=depth,
        impact_cost_pct=checked_impact,
        daily_turnover_inr=checked_turnover,
        traded_volume=checked_vol,
        exchange_timestamp_raw=clean_exch_ts,
        fetched_at_ist=checked_ts,
        verdict=verdict,
        reasons=tuple(reasons),
        error=None,
    )
