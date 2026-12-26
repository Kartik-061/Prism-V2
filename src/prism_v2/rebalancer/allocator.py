"""Passive threshold cash-flow allocator, LTCG-only trim, and greedy water-fill chunker."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Literal

from prism_v2.market_data.contracts import INavSnapshot, QuoteSnapshot, TaxCategory
from prism_v2.market_data.universe import get_instrument
from prism_v2.rebalancer.contracts import (
    MAX_MONETARY_AMOUNT,
    MAX_SHARE_COUNT,
    MAX_UNIT_PRICE,
    GuardStatus,
    RebalanceConfig,
    RebalancePlan,
    RebalanceTicket,
    RebalanceValidationError,
    SleeveDiagnostics,
    normalize_symbol_safe,
    resolve_target_weights,
    validate_finite_float,
    validate_target_weights,
)
from prism_v2.rebalancer.guards import evaluate_all_guards, normalize_and_validate_quotes
from prism_v2.tax_ledger.contracts import PortfolioState, TaxLot, TaxValidationError
from prism_v2.tax_ledger.tax_rules import is_long_term, validate_exact_date

_StatusLiteral = Literal[
    "UNDERWEIGHT",
    "IN_BAND",
    "FROZEN_OVERWEIGHT",
    "TRIM_ELIGIBLE",
    "GUARD_BLOCKED",
]


def compute_buy_limit_price(ltp: float, slippage_bps: float) -> float:
    """Compute discrete 2-decimal CNC buy limit price preserving >= 0.01 tick."""
    clean_ltp = validate_finite_float(
        ltp, "ltp", min_value=0.0, exclusive_min=True, max_value=MAX_UNIT_PRICE
    )
    clean_bps = validate_finite_float(
        slippage_bps, "buy_slippage_bps", min_value=0.0, max_value=5_000.0
    )
    return max(0.01, round(clean_ltp * (1.0 + clean_bps / 10_000.0), 2))


def compute_sell_limit_price(ltp: float, slippage_bps: float) -> float:
    """Compute discrete 2-decimal CNC sell limit price preserving >= 0.01 tick."""
    clean_ltp = validate_finite_float(
        ltp, "ltp", min_value=0.0, exclusive_min=True, max_value=MAX_UNIT_PRICE
    )
    clean_bps = validate_finite_float(
        slippage_bps,
        "sell_slippage_bps",
        min_value=0.0,
        max_value=10_000.0,
        exclusive_max=True,
    )
    return max(0.01, round(clean_ltp * (1.0 - clean_bps / 10_000.0), 2))


def _validate_rebalance_date(value: object, name: str) -> date:
    try:
        return validate_exact_date(value, name)
    except TaxValidationError as exc:
        raise RebalanceValidationError(exc.message, details=exc.details) from exc


def _normalize_holdings(holdings: Mapping[str, int]) -> dict[str, int]:
    clean: dict[str, int] = {}
    for raw_sym, raw_shares in holdings.items():
        canonical = normalize_symbol_safe(raw_sym, "holdings key")
        if canonical in clean:
            raise RebalanceValidationError(f"Duplicate canonical symbol in holdings: {canonical}")
        spec = get_instrument(canonical)
        if spec.tax_category == TaxCategory.NONE:
            raise RebalanceValidationError(
                f"Benchmark/non-investable symbol {canonical} cannot exist in holdings"
            )
        if (
            isinstance(raw_shares, bool)
            or not isinstance(raw_shares, int)
            or raw_shares < 0
            or raw_shares > MAX_SHARE_COUNT
        ):
            raise RebalanceValidationError(
                f"Holdings share count for {canonical} must be an integer in "
                f"[0, {MAX_SHARE_COUNT}], got {raw_shares!r}"
            )
        clean[canonical] = raw_shares
    return clean


def _validate_open_lots(open_lots: Sequence[TaxLot], as_of_dt: date) -> dict[str, list[TaxLot]]:
    lots_by_sym: dict[str, list[TaxLot]] = {}
    for lot in open_lots:
        sym = normalize_symbol_safe(lot.symbol, "TaxLot.symbol")
        spec = get_instrument(sym)
        if spec.tax_category == TaxCategory.NONE or lot.tax_category != spec.tax_category:
            raise RebalanceValidationError(
                f"TaxLot #{lot.lot_id} for {sym} has invalid/mismatched tax_category "
                f"{lot.tax_category!r} (expected {spec.tax_category!r})"
            )
        acq_dt = _validate_rebalance_date(lot.acquired_date, "TaxLot.acquired_date")
        if acq_dt > as_of_dt:
            raise RebalanceValidationError(
                f"TaxLot #{lot.lot_id} for {sym} has acquired_date {acq_dt} > {as_of_dt}"
            )
        if (
            isinstance(lot.remaining_shares, bool)
            or not isinstance(lot.remaining_shares, int)
            or lot.remaining_shares < 0
            or lot.remaining_shares > MAX_SHARE_COUNT
        ):
            raise RebalanceValidationError(
                f"TaxLot #{lot.lot_id} remaining_shares invalid: {lot.remaining_shares!r}"
            )
        validate_finite_float(
            lot.unit_cost,
            f"TaxLot[{lot.lot_id}].unit_cost",
            min_value=0.0,
            exclusive_min=True,
            max_value=MAX_UNIT_PRICE,
        )
        if lot.remaining_shares > 0:
            lots_by_sym.setdefault(sym, []).append(lot)
    for sym_list in lots_by_sym.values():
        sym_list.sort(key=lambda item: (item.acquired_date, item.lot_id))
    return lots_by_sym


def _consecutive_ltcg_prefix_lots(
    sym_lots: Sequence[TaxLot],
    symbol: str,
    as_of_dt: date,
) -> list[TaxLot]:
    """Return consecutive oldest FIFO lots exceeding 12m (>1y); exclude DEBT_50AA/NONE."""
    spec = get_instrument(symbol)
    if spec.tax_category in {TaxCategory.DEBT_50AA, TaxCategory.NONE}:
        return []
    prefix: list[TaxLot] = []
    for lot in sym_lots:
        try:
            lt = is_long_term(lot.acquired_date, as_of_dt)
        except TaxValidationError as exc:
            raise RebalanceValidationError(exc.message, details=exc.details) from exc
        if not lt:
            break
        prefix.append(lot)
    return prefix


def _estimate_fifo_trim_ltcg(
    prefix_lots: Sequence[TaxLot],
    shares_to_sell: int,
    sell_limit_price: float,
    est_stat_cost: float,
) -> float:
    """Compute exact 1:1 SqliteTaxLedger-parity expected LTCG across FIFO prefix lots."""
    sell_unit_net = (shares_to_sell * sell_limit_price - est_stat_cost) / shares_to_sell
    remaining = shares_to_sell
    total_ltcg = 0.0
    for lot in prefix_lots:
        if remaining == 0:
            break
        take = min(remaining, lot.remaining_shares)
        total_ltcg += (sell_unit_net - lot.unit_cost) * take
        remaining -= take
    return total_ltcg


def _plan_trims(
    all_symbols: Sequence[str],
    norm_weights: Mapping[str, float],
    pre_shares: Mapping[str, int],
    pre_value: Mapping[str, float],
    ltp_map: Mapping[str, float],
    post_deposit_nav: float,
    lots_by_sym: Mapping[str, list[TaxLot]],
    as_of_dt: date,
    config: RebalanceConfig,
) -> tuple[tuple[RebalanceTicket, ...], dict[str, int], set[str], list[str]]:
    trim_tickets: list[RebalanceTicket] = []
    trim_shares_by_sym: dict[str, int] = {}
    over_trim_cap: set[str] = set()
    warnings: list[str] = []

    if not config.enable_ltcg_trim or post_deposit_nav <= 0.0:
        return (), trim_shares_by_sym, over_trim_cap, warnings

    for sym in all_symbols:
        target_w = norm_weights.get(sym, 0.0)
        post_deposit_w = pre_value[sym] / post_deposit_nav
        if post_deposit_w <= target_w + config.trim_trigger_width:
            continue

        over_trim_cap.add(sym)
        ltp = ltp_map[sym]
        prefix_lots = _consecutive_ltcg_prefix_lots(lots_by_sym.get(sym, ()), sym, as_of_dt)
        consec_shares = min(
            pre_shares.get(sym, 0), sum(lot.remaining_shares for lot in prefix_lots)
        )
        trim_target_w = 0.0 if target_w == 0.0 else target_w + config.band_half_width
        excess_inr = max(0.0, pre_value[sym] - trim_target_w * post_deposit_nav)
        desired_shares = min(consec_shares, int(excess_inr // ltp))

        if consec_shares < 1:
            warnings.append(
                f"STCG/Debt trim skipped for {sym} (post-deposit weight {post_deposit_w:.2%} > "
                f"{target_w + config.trim_trigger_width:.2%}; no consecutive >12m FIFO LTCG lots) "
                "— buy freeze active"
            )
            continue
        if desired_shares < 1:
            warnings.append(
                f"Trim skipped for {sym} (excess ₹{excess_inr:,.2f} < 1 whole share @ "
                f"₹{ltp:,.2f}) — buy freeze active"
            )
            continue

        limit_price = compute_sell_limit_price(ltp, config.sell_slippage_bps)
        trade_notional = desired_shares * limit_price
        est_stat_cost = round(
            trade_notional * (config.sell_statutory_bps / 10_000.0) + config.sell_dp_fee, 2
        )
        if trade_notional < config.min_ticket_value or trade_notional <= est_stat_cost:
            warnings.append(
                f"Trim skipped for {sym} (notional ₹{trade_notional:,.2f} below ticket gate "
                f"or net proceeds non-positive) — buy freeze active"
            )
            continue

        exp_ltcg = _estimate_fifo_trim_ltcg(prefix_lots, desired_shares, limit_price, est_stat_cost)
        net_proceeds = trade_notional - est_stat_cost
        trim_shares_by_sym[sym] = desired_shares
        trim_tickets.append(
            RebalanceTicket(
                symbol=sym,
                action="SELL",
                shares=desired_shares,
                ltp=ltp,
                limit_price=limit_price,
                trade_notional=trade_notional,
                estimated_statutory_cost=est_stat_cost,
                total_cash_impact=net_proceeds,
                reason=(
                    f"Post-deposit weight {post_deposit_w:.2%} > hard cap "
                    f"{target_w + config.trim_trigger_width:.2%}; LTCG-only trim toward "
                    f"{trim_target_w:.2%}"
                ),
                expected_ltcg=exp_ltcg,
            )
        )

    return tuple(trim_tickets), trim_shares_by_sym, over_trim_cap, warnings


def _waterfill_allocations(
    candidates: Sequence[str],
    deficits: Mapping[str, float],
    caps: Mapping[str, float],
    budget: float,
) -> dict[str, float]:
    """Iteratively split budget proportionally by deficit, redistributing capped surplus."""
    alloc = {sym: 0.0 for sym in candidates}
    remaining_cash = budget
    active = [sym for sym in candidates if caps[sym] > 0.0]

    while active and remaining_cash > 1e-9:
        total_def = sum(deficits[sym] for sym in active)
        if total_def <= 0.0:
            break
        hit_cap = False
        next_active: list[str] = []
        used_this_round = 0.0
        for sym in active:
            room = caps[sym] - alloc[sym]
            provisional = remaining_cash * (deficits[sym] / total_def)
            if provisional >= room - 1e-9:
                alloc[sym] = caps[sym]
                used_this_round += max(0.0, room)
                hit_cap = True
            else:
                next_active.append(sym)
        if not hit_cap:
            for sym in active:
                alloc[sym] += remaining_cash * (deficits[sym] / total_def)
            break
        remaining_cash = max(0.0, remaining_cash - used_this_round)
        active = next_active

    return alloc


def _prefilter_depth_feasible(
    ranked_candidates: Sequence[str],
    ltp_map: Mapping[str, float],
    guards: Mapping[str, GuardStatus],
    config: RebalanceConfig,
) -> tuple[list[str], dict[str, float], dict[str, float], dict[str, int | None], list[str]]:
    """Filter out permanently depth-cap-infeasible candidates before budget chunking."""
    stat_mult = config.buy_statutory_bps / 10_000.0
    pool: list[str] = []
    limit_prices: dict[str, float] = {}
    eff_units: dict[str, float] = {}
    depth_share_caps: dict[str, int | None] = {}
    warnings: list[str] = []

    for sym in ranked_candidates:
        lp = compute_buy_limit_price(ltp_map[sym], config.buy_slippage_bps)
        eff = lp * (1.0 + stat_mult)
        limit_prices[sym] = lp
        eff_units[sym] = eff
        depth_cap = guards[sym].max_depth_capped_notional
        if depth_cap is not None:
            max_d_sh = math.floor((depth_cap + 1e-9) / lp)
            if max_d_sh < 1 or max_d_sh * lp < config.min_ticket_value:
                warnings.append(
                    f"Skipped {sym} buy (depth cap discretizes to "
                    f"₹{max_d_sh * lp:,.2f} < ₹{config.min_ticket_value:,.2f}); "
                    "promoting next candidate"
                )
                continue
            depth_share_caps[sym] = max_d_sh
        else:
            depth_share_caps[sym] = None
        pool.append(sym)

    return pool, limit_prices, eff_units, depth_share_caps, warnings


def _select_buy_tickets(
    ranked_candidates: Sequence[str],
    deficits: Mapping[str, float],
    remaining_value: Mapping[str, float],
    ltp_map: Mapping[str, float],
    norm_weights: Mapping[str, float],
    guards: Mapping[str, GuardStatus],
    target_nav_post: float,
    total_assets_before: float,
    buy_budget: float,
    config: RebalanceConfig,
) -> tuple[tuple[RebalanceTicket, ...], dict[str, int], float, list[str]]:
    pool, limit_prices, eff_units, depth_share_caps, warnings = _prefilter_depth_feasible(
        ranked_candidates, ltp_map, guards, config
    )
    if not pool or buy_budget < config.min_ticket_value or buy_budget <= 0.0:
        return (), {}, buy_budget, warnings

    stat_mult = config.buy_statutory_bps / 10_000.0
    use_band_cap_threshold = (
        total_assets_before >= 4.0 * config.min_ticket_value
        or (config.min_ticket_value > 0.0 and buy_budget >= 20.0 * config.min_ticket_value)
    )
    band_rooms = {
        sym: max(
            0.0,
            (norm_weights[sym] + config.band_half_width) * target_nav_post - remaining_value[sym],
        )
        for sym in pool
    }
    max_k = (
        int(buy_budget // config.min_ticket_value)
        if config.min_ticket_value > 0.0
        else len(pool)
    )
    k = min(config.max_tickets_per_cycle, len(pool), max_k)

    while k >= 1 and pool:
        k = min(k, len(pool))
        cands = pool[:k]
        apply_band_caps = use_band_cap_threshold and any(
            band_rooms[sym] >= config.min_ticket_value for sym in cands
        )

        # Compute integer caps and skip/promote any band-cap-infeasible candidate cleanly.
        max_shares_cap: dict[str, int | None] = {}
        continuous_caps: dict[str, float] = {}
        band_dropped = False
        for sym in cands:
            lp = limit_prices[sym]
            eff = eff_units[sym]
            cap_sh = depth_share_caps[sym]
            if apply_band_caps:
                max_b_sh = math.floor((band_rooms[sym] + 1e-9) / ltp_map[sym])
                cap_sh = max_b_sh if cap_sh is None else min(cap_sh, max_b_sh)
                if cap_sh < 1 or cap_sh * lp < config.min_ticket_value:
                    warnings.append(
                        f"Skipped {sym} buy (band cap discretizes to "
                        f"₹{cap_sh * lp:,.2f} < ₹{config.min_ticket_value:,.2f}); "
                        "promoting next candidate"
                    )
                    pool.remove(sym)
                    band_dropped = True
                    break
            max_shares_cap[sym] = cap_sh
            continuous_caps[sym] = (
                cap_sh * eff if cap_sh is not None else math.inf
            )
        if band_dropped:
            continue

        alloc = _waterfill_allocations(cands, deficits, continuous_caps, buy_budget)

        tickets: list[RebalanceTicket] = []
        buy_shares: dict[str, int] = {}
        remaining_cash = buy_budget
        valid_group = True

        for sym in cands:
            lp = limit_prices[sym]
            eff = eff_units[sym]
            raw_shares = math.floor((alloc[sym] + 1e-9) / eff)
            sh_cap = max_shares_cap[sym]
            shares = min(raw_shares, sh_cap) if sh_cap is not None else raw_shares

            while shares > 0:
                notional = shares * lp
                est_stat = round(notional * stat_mult, 2)
                impact = notional + est_stat
                if impact <= remaining_cash:
                    break
                shares -= 1

            notional = shares * lp
            if shares < 1 or notional < config.min_ticket_value:
                valid_group = False
                break
            est_stat = round(notional * stat_mult, 2)
            impact = notional + est_stat
            remaining_cash -= impact
            buy_shares[sym] = shares
            tickets.append(
                RebalanceTicket(
                    symbol=sym,
                    action="BUY",
                    shares=shares,
                    ltp=ltp_map[sym],
                    limit_price=lp,
                    trade_notional=notional,
                    estimated_statutory_cost=est_stat,
                    total_cash_impact=impact,
                    reason=(
                        f"Underweight by ₹{deficits[sym]:,.2f} "
                        f"(target {norm_weights[sym]:.2%})"
                    ),
                    expected_ltcg=0.0,
                )
            )

        if valid_group:
            return tuple(tickets), buy_shares, remaining_cash, warnings
        k -= 1

    return (), {}, buy_budget, warnings


def plan_rebalance(
    state: PortfolioState,
    quotes: Mapping[str, QuoteSnapshot],
    as_of_date: date,
    *,
    deposit_amount: float = 20_000.0,
    target_weights: Mapping[str, float] | None = None,
    mon100_inav: INavSnapshot | None = None,
    config: RebalanceConfig | None = None,
) -> RebalancePlan:
    """Compute passive ±5% threshold buy/trim tickets shared 1:1 by CLI and backtest."""
    as_of_dt = _validate_rebalance_date(as_of_date, "as_of_date")
    deposit = validate_finite_float(
        deposit_amount, "deposit_amount", min_value=0.0, max_value=MAX_MONETARY_AMOUNT
    )
    cash_before = validate_finite_float(
        state.cash_balance, "state.cash_balance", min_value=0.0, max_value=MAX_MONETARY_AMOUNT
    )
    cfg = config or RebalanceConfig()
    norm_weights = (
        resolve_target_weights("default_liquidcase")
        if target_weights is None
        else validate_target_weights(target_weights)
    )
    norm_holdings = _normalize_holdings(state.holdings)
    lots_by_sym = _validate_open_lots(state.open_lots, as_of_dt)

    active_syms = [sym for sym, w in norm_weights.items() if w > 0.0]
    held_extra_syms = sorted(
        sym for sym, sh in norm_holdings.items() if sh > 0 and sym not in active_syms
    )
    all_symbols = [*active_syms, *held_extra_syms]

    norm_quotes = normalize_and_validate_quotes(
        quotes, all_symbols, require_live_quotes=cfg.require_live_quotes
    )
    ltp_map: dict[str, float] = {}
    for sym in all_symbols:
        ltp_val = norm_quotes[sym].ltp
        assert ltp_val is not None
        ltp_map[sym] = validate_finite_float(
            ltp_val, f"{sym}.ltp", min_value=0.0, exclusive_min=True, max_value=MAX_UNIT_PRICE
        )

    guards = evaluate_all_guards(
        norm_weights, norm_quotes, config=cfg, mon100_inav=mon100_inav
    )
    warnings = [guard.detail for guard in guards.values() if not guard.allowed_to_buy]

    pre_shares = {sym: norm_holdings.get(sym, 0) for sym in all_symbols}
    pre_value = {sym: pre_shares[sym] * ltp_map[sym] for sym in all_symbols}
    total_assets_before = sum(pre_value.values())
    total_nav_before = total_assets_before + cash_before

    if total_nav_before == 0.0 and deposit == 0.0:
        zero_diags = {
            sym: SleeveDiagnostics(
                symbol=sym,
                target_weight=norm_weights.get(sym, 0.0),
                pre_shares=0,
                post_shares=0,
                ltp=ltp_map[sym],
                pre_value=0.0,
                post_value=0.0,
                pre_weight=0.0,
                post_weight=0.0,
                deficit_inr=0.0,
                status="IN_BAND",
            )
            for sym in all_symbols
        }
        return RebalancePlan(
            as_of_date=as_of_dt,
            target_weights=norm_weights,
            total_nav_before=0.0,
            cash_before=0.0,
            deposit_amount=0.0,
            expected_cash_after=0.0,
            pending_settlement_cash=0.0,
            expected_post_nav=0.0,
            buy_tickets=(),
            trim_tickets=(),
            diagnostics=zero_diags,
            guards=guards,
            warnings=tuple(warnings),
        )

    pre_weight = {
        sym: (pre_value[sym] / total_nav_before if total_nav_before > 0.0 else 0.0)
        for sym in all_symbols
    }
    buy_budget = cash_before + deposit
    post_deposit_nav = total_nav_before + deposit

    trim_tickets, trim_shares_by_sym, _over_trim_cap, trim_warnings = _plan_trims(
        all_symbols,
        norm_weights,
        pre_shares,
        pre_value,
        ltp_map,
        post_deposit_nav,
        lots_by_sym,
        as_of_dt,
        cfg,
    )
    warnings.extend(trim_warnings)

    trimmed_syms = set(trim_shares_by_sym)
    trim_gross_removed = sum(t.shares * t.ltp for t in trim_tickets)
    pending_settlement_cash = sum(t.total_cash_impact for t in trim_tickets)
    target_nav_post = (
        (total_assets_before - trim_gross_removed) + buy_budget + pending_settlement_cash
    )

    remaining_value = {
        sym: pre_value[sym] - trim_shares_by_sym.get(sym, 0) * ltp_map[sym]
        for sym in all_symbols
    }
    deficits: dict[str, float] = {}
    frozen_syms: set[str] = set()
    for sym in all_symbols:
        t_weight = norm_weights.get(sym, 0.0)
        rem_w = remaining_value[sym] / target_nav_post if target_nav_post > 0.0 else 0.0
        is_legacy_held = t_weight == 0.0 and pre_shares[sym] > 0
        is_diluted_overweight = (
            pre_weight[sym] > t_weight + cfg.band_half_width and rem_w > t_weight
        )
        is_above_band = rem_w > t_weight + cfg.band_half_width
        if sym in trimmed_syms or is_legacy_held or is_diluted_overweight or is_above_band:
            frozen_syms.add(sym)
            deficits[sym] = 0.0
        else:
            deficits[sym] = max(0.0, t_weight * target_nav_post - remaining_value[sym])

    ranked = sorted(
        (
            sym
            for sym in active_syms
            if sym not in frozen_syms
            and sym not in trimmed_syms
            and deficits[sym] > 0.0
            and guards[sym].allowed_to_buy
        ),
        key=lambda sym: (-deficits[sym], -norm_weights[sym], sym),
    )

    buy_tickets, buy_shares_by_sym, expected_cash_after, select_warnings = _select_buy_tickets(
        ranked,
        deficits,
        remaining_value,
        ltp_map,
        norm_weights,
        guards,
        target_nav_post,
        total_assets_before,
        buy_budget,
        cfg,
    )
    warnings.extend(select_warnings)

    post_shares = {
        sym: pre_shares[sym] - trim_shares_by_sym.get(sym, 0) + buy_shares_by_sym.get(sym, 0)
        for sym in all_symbols
    }
    post_value = {sym: post_shares[sym] * ltp_map[sym] for sym in all_symbols}
    expected_post_nav = (
        sum(post_value.values()) + expected_cash_after + pending_settlement_cash
    )

    diagnostics: dict[str, SleeveDiagnostics] = {}
    for sym in all_symbols:
        t_weight = norm_weights.get(sym, 0.0)
        post_w = post_value[sym] / expected_post_nav if expected_post_nav > 0.0 else 0.0
        deficit_val = deficits.get(sym, 0.0)

        status: _StatusLiteral
        if sym in trimmed_syms:
            status = "TRIM_ELIGIBLE"
        elif sym in frozen_syms:
            status = "FROZEN_OVERWEIGHT"
        elif t_weight > 0.0 and not guards[sym].allowed_to_buy and deficit_val > 0.0:
            status = "GUARD_BLOCKED"
        elif deficit_val > 0.0:
            status = "UNDERWEIGHT"
        else:
            status = "IN_BAND"

        diagnostics[sym] = SleeveDiagnostics(
            symbol=sym,
            target_weight=t_weight,
            pre_shares=pre_shares[sym],
            post_shares=post_shares[sym],
            ltp=ltp_map[sym],
            pre_value=pre_value[sym],
            post_value=post_value[sym],
            pre_weight=pre_weight[sym],
            post_weight=post_w,
            deficit_inr=deficit_val,
            status=status,
        )

    return RebalancePlan(
        as_of_date=as_of_dt,
        target_weights=norm_weights,
        total_nav_before=total_nav_before,
        cash_before=cash_before,
        deposit_amount=deposit,
        expected_cash_after=expected_cash_after,
        pending_settlement_cash=pending_settlement_cash,
        expected_post_nav=expected_post_nav,
        buy_tickets=buy_tickets,
        trim_tickets=trim_tickets,
        diagnostics=diagnostics,
        guards=guards,
        warnings=tuple(warnings),
    )
