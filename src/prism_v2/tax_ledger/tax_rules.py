"""Indian Finance Act holding-period and multi-asset FY capital-gains computation."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import date, datetime

from dateutil.relativedelta import relativedelta

from prism_v2.market_data.contracts import TaxCategory
from prism_v2.tax_ledger.contracts import (
    FyTaxSummary,
    RealizedGainRecord,
    TaxPolicy,
    TaxValidationError,
)

_FY_PATTERN = re.compile(r"^FY(\d{4})-(\d{2})$")


def validate_exact_date(value: object, name: str) -> date:
    """Ensure value is strictly a calendar date (not a datetime subclass or other type)."""
    if not isinstance(value, date) or isinstance(value, datetime):
        raise TaxValidationError(
            f"{name} must be an exact datetime.date (not datetime), got {type(value).__name__}"
        )
    return value


def validate_financial_year(financial_year: str) -> str:
    """Validate Indian Financial Year strings of form 'FYYYYY-YY' (consecutive years)."""
    if not isinstance(financial_year, str):
        raise TaxValidationError(
            f"financial_year must be a string, got {type(financial_year).__name__}"
        )
    match = _FY_PATTERN.fullmatch(financial_year)
    if match is None:
        raise TaxValidationError(
            f"Invalid Indian FY format '{financial_year}'; expected 'FYYYYY-YY'"
        )
    start_year = int(match.group(1))
    end_short = int(match.group(2))
    if end_short != (start_year + 1) % 100:
        raise TaxValidationError(
            f"Non-sequential Indian FY '{financial_year}'; expected end suffix "
            f"{(start_year + 1) % 100:02d}"
        )
    return financial_year


def indian_fy(trade_date: date) -> str:
    """Return Indian Financial Year label (April 1 - March 31), e.g. 'FY2026-27'."""
    clean_date = validate_exact_date(trade_date, "trade_date")
    start_year = clean_date.year if clean_date.month >= 4 else clean_date.year - 1
    end_short = (start_year + 1) % 100
    return f"FY{start_year}-{end_short:02d}"


def is_long_term(acquired_date: date, sold_date: date) -> bool:
    """Return True strictly when holding exceeds 12 calendar months (> 1 year)."""
    acq = validate_exact_date(acquired_date, "acquired_date")
    sold = validate_exact_date(sold_date, "sold_date")
    if sold < acq:
        raise TaxValidationError(
            f"sold_date ({sold}) cannot precede acquired_date ({acq})",
            details={"acquired_date": str(acq), "sold_date": str(sold)},
        )
    return sold > (acq + relativedelta(years=1))


def _absorb_from_pool(pool: float, gain: float) -> tuple[float, float]:
    """Offset positive gain from a non-negative loss pool, returning (new_pool, new_gain)."""
    if pool <= 0.0 or gain <= 0.0:
        return pool, gain
    used = min(pool, gain)
    return pool - used, gain - used


def compute_fy_tax_summary(
    records: Sequence[RealizedGainRecord],
    financial_year: str,
    *,
    policy: TaxPolicy | None = None,
    external_ltcg_used: float = 0.0,
    prior_carry_forward_stcl: float = 0.0,
    prior_carry_forward_ltcl: float = 0.0,
) -> FyTaxSummary:
    """Compute Indian FY tax liability with deterministic STCL/LTCL offset ordering."""
    fy = validate_financial_year(financial_year)
    for val, label in (
        (external_ltcg_used, "external_ltcg_used"),
        (prior_carry_forward_stcl, "prior_carry_forward_stcl"),
        (prior_carry_forward_ltcl, "prior_carry_forward_ltcl"),
    ):
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or val < 0.0
        ):
            raise TaxValidationError(f"{label} must be finite and non-negative, got {val!r}")

    active_policy = policy or TaxPolicy()
    raw_eq_ltcg = 0.0
    raw_eq_stcg = 0.0
    raw_other_ltcg = 0.0
    raw_slab_gains = 0.0

    for rec in records:
        if rec.tax_category == TaxCategory.NONE:
            raise TaxValidationError(
                f"Benchmark/non-investable symbol {rec.symbol} has TaxCategory.NONE "
                "and cannot be taxed"
            )
        if isinstance(rec.gross_gain, bool) or not math.isfinite(rec.gross_gain):
            raise TaxValidationError(
                f"RealizedGainRecord for {rec.symbol} has non-finite gross_gain: "
                f"{rec.gross_gain!r}"
            )
        validate_financial_year(rec.financial_year)
        if rec.financial_year != fy:
            continue
        if rec.tax_category == TaxCategory.DEBT_50AA:
            raw_slab_gains += rec.gross_gain
        elif rec.tax_category == TaxCategory.EQUITY_112A:
            if rec.is_long_term:
                raw_eq_ltcg += rec.gross_gain
            else:
                raw_eq_stcg += rec.gross_gain
        elif rec.tax_category in {TaxCategory.PRECIOUS_METAL, TaxCategory.OVERSEAS_ETF}:
            if rec.is_long_term:
                raw_other_ltcg += rec.gross_gain
            else:
                raw_slab_gains += rec.gross_gain
        else:
            raise TaxValidationError(f"Unsupported tax_category: {rec.tax_category!r}")

    net_slab = raw_slab_gains
    net_eq_stcg = raw_eq_stcg
    net_other_ltcg = raw_other_ltcg
    net_eq_ltcg = raw_eq_ltcg

    # 1. Collect STCL pool (prior carried-forward + current FY) and offset descending:
    #    slab_gains (30%) -> eq_112a_stcg (20%) -> other_ltcg (12.5%) -> eq_112a_ltcg (12.5% 112A)
    stcl_pool = float(prior_carry_forward_stcl)
    if net_slab < 0.0:
        stcl_pool += -net_slab
        net_slab = 0.0
    if net_eq_stcg < 0.0:
        stcl_pool += -net_eq_stcg
        net_eq_stcg = 0.0

    stcl_pool, net_slab = _absorb_from_pool(stcl_pool, net_slab)
    stcl_pool, net_eq_stcg = _absorb_from_pool(stcl_pool, net_eq_stcg)
    stcl_pool, net_other_ltcg = _absorb_from_pool(stcl_pool, net_other_ltcg)
    stcl_pool, net_eq_ltcg = _absorb_from_pool(stcl_pool, net_eq_ltcg)
    carry_forward_stcl = stcl_pool

    # 2. Collect LTCL pool (prior + current FY) and cross-offset strictly within LTCG.
    ltcl_pool = float(prior_carry_forward_ltcl)
    if net_other_ltcg < 0.0:
        ltcl_pool += -net_other_ltcg
        net_other_ltcg = 0.0
    if net_eq_ltcg < 0.0:
        ltcl_pool += -net_eq_ltcg
        net_eq_ltcg = 0.0

    ltcl_pool, net_other_ltcg = _absorb_from_pool(ltcl_pool, net_other_ltcg)
    ltcl_pool, net_eq_ltcg = _absorb_from_pool(ltcl_pool, net_eq_ltcg)
    carry_forward_ltcl = ltcl_pool

    # 3. Apply shared Section 112A annual exemption (net of external_ltcg_used) & 4% cess.
    remaining_exemption = max(0.0, active_policy.sec112a_annual_exemption - external_ltcg_used)
    exemption_used = min(net_eq_ltcg, remaining_exemption)
    taxable_eq_ltcg = max(0.0, net_eq_ltcg - exemption_used)

    base_tax = (
        net_slab * active_policy.marginal_slab_rate
        + net_eq_stcg * active_policy.equity_stcg_rate
        + (net_other_ltcg + taxable_eq_ltcg) * active_policy.ltcg_rate
    )
    cess = base_tax * active_policy.cess_rate
    total_tax = base_tax + cess

    return FyTaxSummary(
        financial_year=financial_year,
        raw_eq_112a_ltcg=raw_eq_ltcg,
        raw_eq_112a_stcg=raw_eq_stcg,
        raw_other_ltcg=raw_other_ltcg,
        raw_slab_gains=raw_slab_gains,
        net_eq_112a_ltcg=net_eq_ltcg,
        net_eq_112a_stcg=net_eq_stcg,
        net_other_ltcg=net_other_ltcg,
        net_slab_gains=net_slab,
        external_ltcg_used=external_ltcg_used,
        exemption_used=exemption_used,
        taxable_eq_112a_ltcg=taxable_eq_ltcg,
        base_tax=base_tax,
        cess=cess,
        total_tax=total_tax,
        carry_forward_stcl=carry_forward_stcl,
        carry_forward_ltcl=carry_forward_ltcl,
    )
