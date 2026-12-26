"""Mid-March Section 112A T+1 tax-gain harvest planner (zero same-day netting)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta

from prism_v2.market_data.contracts import QuoteSnapshot, QuoteSource, TaxCategory
from prism_v2.market_data.universe import normalize_symbol
from prism_v2.tax_ledger.contracts import (
    HarvestLeg,
    HarvestPlan,
    TaxLot,
    TaxPolicy,
    TaxValidationError,
)
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger
from prism_v2.tax_ledger.tax_rules import indian_fy, is_long_term, validate_exact_date


def _next_weekday(trigger_date: date) -> date:
    candidate = trigger_date + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def _validate_non_negative_param(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaxValidationError(f"{name} must be a finite non-negative number")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise TaxValidationError(f"{name} must be finite and non-negative, got {value!r}")
    return num


def _normalize_quote_map(
    quotes: Mapping[str, QuoteSnapshot],
) -> dict[str, QuoteSnapshot]:
    normalized: dict[str, QuoteSnapshot] = {}
    for sym, snap in quotes.items():
        canon_key = normalize_symbol(sym)
        canon_snap = normalize_symbol(snap.symbol)
        if canon_snap != canon_key:
            raise TaxValidationError(
                f"Quote key/symbol mismatch: key '{canon_key}' != snapshot.symbol '{snap.symbol}'"
            )
        existing = normalized.get(canon_key)
        if existing is not None and existing != snap:
            raise TaxValidationError(
                f"Conflicting quote entries supplied for canonical symbol {canon_key}"
            )
        normalized[canon_key] = snap
    return normalized


def _deduct_planned_fifo_shares(
    equity_lots: list[TaxLot],
    planned_shares_by_sym: Mapping[str, int],
) -> list[TaxLot]:
    """Consume active PLANNED harvest share commitments from each symbol's oldest FIFO lots."""
    remaining_commit = dict(planned_shares_by_sym)
    adjusted: list[TaxLot] = []
    for lot in sorted(equity_lots, key=lambda item: (item.acquired_date, item.lot_id)):
        commit = remaining_commit.get(lot.symbol, 0)
        if commit <= 0:
            adjusted.append(lot)
            continue
        if commit >= lot.remaining_shares:
            remaining_commit[lot.symbol] = commit - lot.remaining_shares
            continue
        remaining_commit[lot.symbol] = 0
        adjusted.append(replace(lot, remaining_shares=lot.remaining_shares - commit))
    adjusted.sort(key=lambda item: (item.acquired_date, item.symbol, item.lot_id))
    return adjusted


def _allocate_fifo_pass(
    effective_lots: list[TaxLot],
    norm_quotes: Mapping[str, QuoteSnapshot],
    as_of_dt: date,
    headroom_budget: float,
    excluded_symbols: set[str],
) -> tuple[dict[str, int], dict[str, float]]:
    """Allocate harvest headroom across open equity lots without jumping a symbol's FIFO."""
    remaining = headroom_budget
    exhausted = set(excluded_symbols)
    planned_shares: dict[str, int] = {}
    planned_ltcg: dict[str, float] = {}

    for lot in effective_lots:
        if lot.symbol in exhausted:
            continue
        if not is_long_term(lot.acquired_date, as_of_dt):
            exhausted.add(lot.symbol)
            continue
        snap = norm_quotes[lot.symbol]
        assert snap.ltp is not None
        per_share_gain = snap.ltp - lot.unit_cost
        if per_share_gain <= 0.0:
            exhausted.add(lot.symbol)
            continue
        max_affordable = math.floor(remaining / per_share_gain)
        if max_affordable <= 0:
            exhausted.add(lot.symbol)
            continue
        take = min(lot.remaining_shares, max_affordable)
        gain_piece = take * per_share_gain
        planned_shares[lot.symbol] = planned_shares.get(lot.symbol, 0) + take
        planned_ltcg[lot.symbol] = planned_ltcg.get(lot.symbol, 0.0) + gain_piece
        remaining = max(0.0, remaining - gain_piece)
        if take < lot.remaining_shares:
            exhausted.add(lot.symbol)

    return planned_shares, planned_ltcg


def plan_march_harvest(
    ledger: SqliteTaxLedger,
    quotes: Mapping[str, QuoteSnapshot],
    as_of_date: date,
    *,
    external_ltcg_used: float = 0.0,
    min_ticket_value: float = 5000.0,
    min_tax_saved: float = 50.0,
    allow_small_harvest: bool = False,
    require_live_quotes: bool = True,
    next_trading_date: date | None = None,
    policy: TaxPolicy | None = None,
) -> HarvestPlan:
    """Plan allocation-neutral T+1 Sec 112A harvest tickets up to ₹1.25L headroom."""
    as_of_dt = validate_exact_date(as_of_date, "as_of_date")
    clean_external_used = _validate_non_negative_param(external_ltcg_used, "external_ltcg_used")
    clean_min_ticket = _validate_non_negative_param(min_ticket_value, "min_ticket_value")
    clean_min_tax = _validate_non_negative_param(min_tax_saved, "min_tax_saved")

    warnings: list[str] = []
    if next_trading_date is not None:
        rebuy_date = validate_exact_date(next_trading_date, "next_trading_date")
        if rebuy_date <= as_of_dt:
            raise TaxValidationError(
                f"next_trading_date ({rebuy_date}) must be strictly after {as_of_dt}"
            )
    else:
        rebuy_date = _next_weekday(as_of_dt)
        warnings.append(
            f"rebuy_date defaulted to next weekday ({rebuy_date.isoformat()}); "
            "verify NSE trading holiday calendar before placing T+1 CNC rebuy"
        )

    active_policy = policy or TaxPolicy()
    effective_ltcg_rate = active_policy.ltcg_rate * (1.0 + active_policy.cess_rate)

    state = ledger.get_portfolio_state()
    fy = indian_fy(as_of_dt)
    realized_eq_ltcg = state.fy_realized_eq_ltcg.get(fy, 0.0)

    # Deduct ONLY same-FY PLANNED harvest commitments; warn on stale prior-FY PLANNED rows.
    active_planned = ledger.list_harvest_plans(status="PLANNED")
    committed_ltcg = 0.0
    planned_shares_by_sym: dict[str, int] = {}
    stale_prior_count = 0
    for row in active_planned:
        row_sym = str(row["symbol"])
        raw_shares = row["shares"]
        raw_ltcg = row["estimated_ltcg"]
        if not isinstance(raw_shares, int) or isinstance(raw_shares, bool):
            raise TaxValidationError(f"Invalid shares in harvest_plans row: {raw_shares!r}")
        if (
            isinstance(raw_ltcg, bool)
            or not isinstance(raw_ltcg, (int, float))
            or not math.isfinite(float(raw_ltcg))
        ):
            raise TaxValidationError(
                f"Invalid estimated_ltcg in harvest_plans row: {raw_ltcg!r}"
            )
        if str(row["financial_year"]) == fy:
            planned_shares_by_sym[row_sym] = planned_shares_by_sym.get(row_sym, 0) + raw_shares
            committed_ltcg += float(raw_ltcg)
        else:
            stale_prior_count += 1

    if stale_prior_count > 0:
        warnings.append(
            f"Ignored {stale_prior_count} uncancelled PLANNED harvest plan row(s) from prior FY; "
            "cancel stale plans to tidy ledger"
        )

    initial_headroom = max(
        0.0,
        active_policy.sec112a_annual_exemption
        - clean_external_used
        - max(0.0, realized_eq_ltcg)
        - committed_ltcg,
    )

    norm_quotes = _normalize_quote_map(quotes)
    equity_lots = [
        lot
        for lot in state.open_lots
        if lot.tax_category == TaxCategory.EQUITY_112A and lot.acquired_date <= as_of_dt
    ]
    effective_lots = _deduct_planned_fifo_shares(equity_lots, planned_shares_by_sym)

    held_eq_symbols = sorted({lot.symbol for lot in equity_lots})
    for sym in held_eq_symbols:
        snap = norm_quotes.get(sym)
        if (
            snap is None
            or snap.ltp is None
            or isinstance(snap.ltp, bool)
            or not math.isfinite(snap.ltp)
            or snap.ltp <= 0.0
        ):
            raise TaxValidationError(f"Missing finite positive market quote for held equity {sym}")
        if require_live_quotes and snap.source != QuoteSource.ANGEL_ONE_LIVE:
            raise TaxValidationError(
                f"Live ANGEL_ONE_LIVE quote required for harvesting {sym}, got {snap.source.value}"
            )

    skipped_symbols: set[str] = set()
    planned_shares: dict[str, int] = {}
    planned_ltcg: dict[str, float] = {}

    for _ in range(len(held_eq_symbols) + 1):
        planned_shares, planned_ltcg = _allocate_fifo_pass(
            effective_lots,
            norm_quotes,
            as_of_dt,
            initial_headroom,
            skipped_symbols,
        )
        skipped_this_pass = False
        for sym, shares in planned_shares.items():
            snap = norm_quotes[sym]
            assert snap.ltp is not None
            notional = shares * snap.ltp
            est_ltcg = planned_ltcg[sym]
            est_tax_saved = est_ltcg * effective_ltcg_rate

            if not allow_small_harvest and notional < clean_min_ticket:
                warnings.append(
                    f"Skipped {sym} harvest (₹{notional:,.2f} < "
                    f"₹{clean_min_ticket:,.2f} minimum gate)"
                )
                skipped_symbols.add(sym)
                skipped_this_pass = True
                break
            if est_tax_saved < clean_min_tax:
                warnings.append(
                    f"Skipped {sym} harvest (tax benefit ₹{est_tax_saved:,.2f} "
                    f"< ₹{clean_min_tax:,.2f} minimum)"
                )
                skipped_symbols.add(sym)
                skipped_this_pass = True
                break
        if not skipped_this_pass:
            break

    sell_legs: list[HarvestLeg] = []
    rebuy_legs: list[HarvestLeg] = []
    total_harvested = 0.0

    for sym, shares in planned_shares.items():
        snap = norm_quotes[sym]
        assert snap.ltp is not None
        ltp = snap.ltp
        notional = shares * ltp
        est_ltcg = planned_ltcg[sym]
        total_harvested += est_ltcg
        sell_legs.append(
            HarvestLeg(
                symbol=sym,
                action="SELL",
                scheduled_date=as_of_dt,
                shares=shares,
                limit_price=ltp,
                estimated_proceeds_or_cost=notional,
                estimated_ltcg=est_ltcg,
            )
        )
        rebuy_legs.append(
            HarvestLeg(
                symbol=sym,
                action="REBUY",
                scheduled_date=rebuy_date,
                shares=shares,
                limit_price=ltp,
                estimated_proceeds_or_cost=notional,
                estimated_ltcg=0.0,
            )
        )

    if sell_legs:
        est_buffer = sum(leg.estimated_proceeds_or_cost * 0.002 + 25.0 for leg in sell_legs)
        if state.cash_balance < est_buffer:
            warnings.append(
                f"T+1 CNC rebuy requires an estimated ₹{est_buffer:,.2f} cash buffer "
                "for statutory/DP friction above net sell proceeds; current ledger cash is "
                f"₹{state.cash_balance:,.2f}"
            )

    return HarvestPlan(
        financial_year=fy,
        trigger_date=as_of_dt,
        rebuy_date=rebuy_date,
        headroom_remaining=max(0.0, initial_headroom - total_harvested),
        expected_ltcg_harvested=total_harvested,
        legs=tuple([*sell_legs, *rebuy_legs]),
        warnings=tuple(warnings),
    )
