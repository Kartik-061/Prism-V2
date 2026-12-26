"""Market-microstructure, quote-source, and MON100 iNAV guards for rebalancer."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from types import MappingProxyType

from prism_v2.market_data.contracts import (
    INavSnapshot,
    INavSource,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
)
from prism_v2.rebalancer.contracts import (
    MAX_TOP5_ASK_NOTIONAL,
    MAX_UNIT_PRICE,
    GuardStatus,
    QuoteSourceError,
    RebalanceConfig,
    RebalanceValidationError,
    normalize_symbol_safe,
    validate_finite_float,
    validate_target_weights,
)

_VALID_LIVE_OR_MANUAL_INAV_SOURCES = frozenset(
    {INavSource.MOTILAL_LIVE, INavSource.NSE_INAV_LIVE, INavSource.MANUAL_OVERRIDE}
)
_LIVE_INAV_SOURCES = frozenset({INavSource.MOTILAL_LIVE, INavSource.NSE_INAV_LIVE})


def normalize_and_validate_quotes(
    quotes: Mapping[str, QuoteSnapshot],
    required_symbols: Iterable[str],
    *,
    require_live_quotes: bool,
) -> Mapping[str, QuoteSnapshot]:
    """Validate canonical quote keys, positive LTPs, and ANGEL_ONE_LIVE source per symbol."""
    normalized: dict[str, QuoteSnapshot] = {}
    for raw_key, snap in quotes.items():
        canon_key = normalize_symbol_safe(raw_key, "quotes key")
        canon_snap = normalize_symbol_safe(snap.symbol, "QuoteSnapshot.symbol")
        if canon_snap != canon_key:
            raise RebalanceValidationError(
                f"Quote key '{canon_key}' disagrees with snapshot.symbol '{snap.symbol}'",
                details={"key": canon_key, "snapshot_symbol": snap.symbol},
            )
        if canon_key in normalized:
            raise RebalanceValidationError(
                f"Duplicate canonical symbol in quotes: {canon_key}"
            )
        if snap.ltp is not None:
            validate_finite_float(
                snap.ltp,
                f"quotes[{canon_key}].ltp",
                min_value=0.0,
                exclusive_min=True,
                max_value=MAX_UNIT_PRICE,
            )
        normalized[canon_key] = snap

    for raw_req in required_symbols:
        canon_req = normalize_symbol_safe(raw_req, "required_symbols item")
        req_snap = normalized.get(canon_req)
        if req_snap is None:
            raise RebalanceValidationError(
                f"Missing QuoteSnapshot for required symbol {canon_req}"
            )
        if require_live_quotes:
            if req_snap.source != QuoteSource.ANGEL_ONE_LIVE:
                raise QuoteSourceError(
                    f"Required ANGEL_ONE_LIVE quote for {canon_req}, "
                    f"got {req_snap.source.value}",
                    details={"symbol": canon_req, "source": req_snap.source.value},
                )
            if req_snap.ltp is None:
                raise QuoteSourceError(f"ANGEL_ONE_LIVE quote missing ltp for {canon_req}")
        elif req_snap.ltp is None:
            raise RebalanceValidationError(
                f"QuoteSnapshot for {canon_req} must carry positive ltp"
            )

    return MappingProxyType(normalized)


def _validate_depth_fields(
    canon: str,
    depth: MarketDepth | None,
) -> tuple[float | None, float | None, bool]:
    """Validate direct MarketDepth invariants, returning (spread_pct, top5_ask, is_crossed)."""
    if depth is None:
        return None, None, False

    if depth.best_bid is not None:
        validate_finite_float(
            depth.best_bid,
            f"depth[{canon}].best_bid",
            min_value=0.0,
            exclusive_min=True,
            max_value=MAX_UNIT_PRICE,
        )
    if depth.best_ask is not None:
        validate_finite_float(
            depth.best_ask,
            f"depth[{canon}].best_ask",
            min_value=0.0,
            exclusive_min=True,
            max_value=MAX_UNIT_PRICE,
        )

    is_crossed = (
        depth.best_bid is not None
        and depth.best_ask is not None
        and depth.best_ask < depth.best_bid
    )

    spread_pct: float | None = None
    if depth.spread_pct is not None:
        spread_pct = validate_finite_float(
            depth.spread_pct,
            f"depth[{canon}].spread_pct",
            min_value=0.0,
            max_value=2.0,
            exclusive_max=True,
        )
        if is_crossed:
            raise RebalanceValidationError(
                f"Crossed MarketDepth for {canon} cannot declare positive spread_pct"
            )

    top5_ask = validate_finite_float(
        depth.top5_ask_notional,
        f"depth[{canon}].top5_ask_notional",
        min_value=0.0,
        max_value=MAX_TOP5_ASK_NOTIONAL,
    )
    return spread_pct, top5_ask, is_crossed


def _evaluate_mon100_inav(
    ltp: float,
    spread_pct: float | None,
    top5_ask: float | None,
    config: RebalanceConfig,
    mon100_inav: INavSnapshot | None,
) -> tuple[float | None, GuardStatus | None]:
    """Validate MON100 iNAV source/timestamp/value and return (premium, optional_block)."""
    if (
        mon100_inav is None
        or mon100_inav.source not in _VALID_LIVE_OR_MANUAL_INAV_SOURCES
        or mon100_inav.inav is None
    ):
        return None, GuardStatus(
            symbol="MON100.NS",
            allowed_to_buy=False,
            block_reason="MON100_INAV_UNAVAILABLE",
            max_depth_capped_notional=None,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=None,
            detail="MON100 live iNAV unavailable; supply --mon100-inav or skip MON100",
        )

    if normalize_symbol_safe(mon100_inav.symbol, "mon100_inav.symbol") != "MON100.NS":
        raise RebalanceValidationError(
            f"mon100_inav.symbol must be MON100.NS, got {mon100_inav.symbol!r}"
        )

    if mon100_inav.source in _LIVE_INAV_SOURCES and mon100_inav.timestamp_ist is None:
        return None, GuardStatus(
            symbol="MON100.NS",
            allowed_to_buy=False,
            block_reason="MON100_INAV_UNAVAILABLE",
            max_depth_capped_notional=None,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=None,
            detail="MON100 live iNAV snapshot missing timestamp_ist",
        )

    raw_inav = mon100_inav.inav
    if isinstance(raw_inav, bool) or not math.isfinite(raw_inav) or raw_inav <= 0.0:
        return None, GuardStatus(
            symbol="MON100.NS",
            allowed_to_buy=False,
            block_reason="MON100_INAV_UNAVAILABLE",
            max_depth_capped_notional=None,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=None,
            detail=f"MON100 iNAV value invalid ({raw_inav!r})",
        )
    inav_val = validate_finite_float(
        raw_inav, "mon100_inav.inav", min_value=0.0, exclusive_min=True, max_value=MAX_UNIT_PRICE
    )
    prem = (ltp - inav_val) / inav_val
    if prem > config.max_mon100_premium:
        return prem, GuardStatus(
            symbol="MON100.NS",
            allowed_to_buy=False,
            block_reason="MON100_INAV_PREMIUM_EXCEEDED",
            max_depth_capped_notional=None,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=prem,
            detail=(
                f"MON100 iNAV premium {prem:+.2%} exceeds cap +{config.max_mon100_premium:.2%}"
            ),
        )
    return prem, None


def evaluate_buy_guard(
    symbol: str,
    quote: QuoteSnapshot,
    *,
    config: RebalanceConfig,
    mon100_inav: INavSnapshot | None = None,
) -> GuardStatus:
    """Evaluate quote liveness, MON100 iNAV ceiling, spread, and top-5 ask depth."""
    canon = normalize_symbol_safe(symbol, "symbol")
    if normalize_symbol_safe(quote.symbol, "quote.symbol") != canon:
        raise RebalanceValidationError(
            f"Quote symbol '{quote.symbol}' does not match '{canon}'"
        )

    if config.require_live_quotes:
        if quote.source != QuoteSource.ANGEL_ONE_LIVE:
            raise QuoteSourceError(
                f"Required ANGEL_ONE_LIVE quote for {canon}, got {quote.source.value}",
                details={"symbol": canon, "source": quote.source.value},
            )
        if quote.ltp is None:
            raise QuoteSourceError(f"ANGEL_ONE_LIVE quote missing ltp for {canon}")

    spread_pct, top5_ask, is_crossed = _validate_depth_fields(canon, quote.depth)

    if quote.ltp is None:
        return GuardStatus(
            symbol=canon,
            allowed_to_buy=False,
            block_reason="QUOTE_LTP_MISSING",
            max_depth_capped_notional=None,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=None,
            detail=f"No positive LTP available for {canon}",
        )
    ltp = validate_finite_float(
        quote.ltp, f"{canon}.ltp", min_value=0.0, exclusive_min=True, max_value=MAX_UNIT_PRICE
    )

    if config.require_depth_check and (
        quote.depth is None or spread_pct is None or top5_ask is None or is_crossed
    ):
        return GuardStatus(
            symbol=canon,
            allowed_to_buy=False,
            block_reason="DEPTH_UNAVAILABLE",
            max_depth_capped_notional=None,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=None,
            detail=(
                f"Full 5-level depth/spread unavailable for {canon}; "
                "pass --allow-missing-depth to override"
            ),
        )

    mon100_prem: float | None = None
    if canon == "MON100.NS" and config.require_mon100_inav:
        mon100_prem, inav_block = _evaluate_mon100_inav(
            ltp, spread_pct, top5_ask, config, mon100_inav
        )
        if inav_block is not None:
            return inav_block

    if config.require_depth_check:
        assert spread_pct is not None and top5_ask is not None
        if spread_pct > config.max_spread_pct:
            return GuardStatus(
                symbol=canon,
                allowed_to_buy=False,
                block_reason="SPREAD_TOO_WIDE",
                max_depth_capped_notional=None,
                spread_pct=spread_pct,
                top5_ask_notional=top5_ask,
                mon100_premium_pct=mon100_prem,
                detail=(
                    f"Bid-ask spread {spread_pct:.2%} exceeds cap {config.max_spread_pct:.2%}"
                ),
            )
        cap_notional = top5_ask / config.min_depth_multiple
        if top5_ask <= 0.0 or cap_notional < config.min_ticket_value:
            return GuardStatus(
                symbol=canon,
                allowed_to_buy=False,
                block_reason="INSUFFICIENT_ASK_DEPTH",
                max_depth_capped_notional=cap_notional,
                spread_pct=spread_pct,
                top5_ask_notional=top5_ask,
                mon100_premium_pct=mon100_prem,
                detail=(
                    f"Top-5 ask depth ₹{top5_ask:,.2f} / {config.min_depth_multiple:.1f}x "
                    f"= ₹{cap_notional:,.2f} < min ticket ₹{config.min_ticket_value:,.2f}"
                ),
            )
        return GuardStatus(
            symbol=canon,
            allowed_to_buy=True,
            block_reason=None,
            max_depth_capped_notional=cap_notional,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask,
            mon100_premium_pct=mon100_prem,
            detail=(
                f"Passed guards (spread {spread_pct:.2%}, max depth cap ₹{cap_notional:,.2f})"
            ),
        )

    return GuardStatus(
        symbol=canon,
        allowed_to_buy=True,
        block_reason=None,
        max_depth_capped_notional=None,
        spread_pct=spread_pct,
        top5_ask_notional=top5_ask,
        mon100_premium_pct=mon100_prem,
        detail="Passed guards (depth check disabled)",
    )


def evaluate_all_guards(
    target_weights: Mapping[str, float],
    quotes: Mapping[str, QuoteSnapshot],
    *,
    config: RebalanceConfig,
    mon100_inav: INavSnapshot | None = None,
) -> Mapping[str, GuardStatus]:
    """Evaluate buy guards across every validated active sleeve (target_weight > 0)."""
    norm_weights = validate_target_weights(target_weights)
    active_symbols = [sym for sym, weight in norm_weights.items() if weight > 0.0]
    norm_quotes = normalize_and_validate_quotes(
        quotes, active_symbols, require_live_quotes=config.require_live_quotes
    )
    results = {
        sym: evaluate_buy_guard(
            sym, norm_quotes[sym], config=config, mon100_inav=mon100_inav
        )
        for sym in active_symbols
    }
    return MappingProxyType(results)
