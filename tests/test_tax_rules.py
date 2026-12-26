"""Unit tests for Indian ETF tax rules, calendar anniversaries, and loss offsets (Task 1)."""

from __future__ import annotations

from datetime import date
from typing import cast

import pytest

from prism_v2.market_data.contracts import TaxCategory
from prism_v2.tax_ledger.contracts import (
    RealizedGainRecord,
    TaxPolicy,
    TaxValidationError,
)
from prism_v2.tax_ledger.tax_rules import (
    compute_fy_tax_summary,
    indian_fy,
    is_long_term,
)


def _rec(
    symbol: str,
    tax_category: TaxCategory,
    gross_gain: float,
    *,
    acquired: date = date(2024, 1, 10),
    sold: date = date(2026, 5, 10),
    long_term: bool = True,
) -> RealizedGainRecord:
    return RealizedGainRecord(
        sell_tx_id=1,
        lot_id=1,
        symbol=symbol,
        acquired_date=acquired,
        sold_date=sold,
        shares_sold=10,
        buy_unit_cost=100.0,
        sell_unit_net_price=100.0 + gross_gain / 10.0,
        gross_gain=gross_gain,
        is_long_term=long_term,
        tax_category=tax_category,
        financial_year=indian_fy(sold),
    )


def test_indian_financial_year_boundaries() -> None:
    assert indian_fy(date(2026, 3, 31)) == "FY2025-26"
    assert indian_fy(date(2026, 4, 1)) == "FY2026-27"
    assert indian_fy(date(2027, 3, 15)) == "FY2026-27"


def test_exact_calendar_anniversary_and_leap_year_holding_period() -> None:
    # Exact 1-year boundary: > 12 calendar months required (sold_date == +1y is still STCG)
    assert is_long_term(date(2025, 3, 15), date(2026, 3, 15)) is False
    assert is_long_term(date(2025, 3, 15), date(2026, 3, 16)) is True

    # Leap-year purchase on Feb 29, 2024 -> +1y is Feb 28, 2025
    assert is_long_term(date(2024, 2, 29), date(2025, 2, 28)) is False
    assert is_long_term(date(2024, 2, 29), date(2025, 3, 1)) is True

    with pytest.raises(TaxValidationError):
        is_long_term(date(2026, 5, 2), date(2026, 5, 1))


def test_four_asset_class_tax_matrix_and_cess() -> None:
    records = [
        _rec("NIFTYBEES.NS", TaxCategory.EQUITY_112A, 150_000.0, long_term=True),
        _rec("JUNIORBEES.NS", TaxCategory.EQUITY_112A, 10_000.0, long_term=False),
        _rec("GOLDBEES.NS", TaxCategory.PRECIOUS_METAL, 20_000.0, long_term=True),
        _rec("MON100.NS", TaxCategory.OVERSEAS_ETF, 10_000.0, long_term=False),
        # Even if held >12m, DEBT_50AA is ALWAYS taxed at slab rate!
        _rec("LIQUIDCASE.NS", TaxCategory.DEBT_50AA, 5_000.0, long_term=True),
    ]
    summary = compute_fy_tax_summary(records, "FY2026-27")

    # eq_112a_ltcg: 150k - 125k = 25k @ 12.5% = 3,125
    # eq_112a_stcg: 10k @ 20% = 2,000
    # other_ltcg (gold): 20k @ 12.5% = 2,500
    # slab (MON100 STCG 10k + LIQUIDCASE >12m 5k = 15k) @ 30% = 4,500
    expected_base = 3_125.0 + 2_000.0 + 2_500.0 + 4_500.0
    assert summary.taxable_eq_112a_ltcg == pytest.approx(25_000.0)
    assert summary.base_tax == pytest.approx(expected_base)
    assert summary.cess == pytest.approx(expected_base * 0.04)
    assert summary.total_tax == pytest.approx(expected_base * 1.04)


def test_stcl_priority_and_ltcl_cross_offset_without_touching_stcg() -> None:
    # STCL (-25k on MON100 STCG) offsets: slab(10k) -> eq_stcg(8k) -> other_ltcg(5k) -> eq_ltcg(2k)
    records = [
        _rec("LIQUIDCASE.NS", TaxCategory.DEBT_50AA, 10_000.0, long_term=True),
        _rec("NIFTYBEES.NS", TaxCategory.EQUITY_112A, 8_000.0, long_term=False),
        _rec("GOLDBEES.NS", TaxCategory.PRECIOUS_METAL, 5_000.0, long_term=True),
        _rec("JUNIORBEES.NS", TaxCategory.EQUITY_112A, 130_000.0, long_term=True),
        _rec("MON100.NS", TaxCategory.OVERSEAS_ETF, -25_000.0, long_term=False),
    ]
    s1 = compute_fy_tax_summary(records, "FY2026-27")
    assert s1.net_slab_gains == pytest.approx(0.0)
    assert s1.net_eq_112a_stcg == pytest.approx(0.0)
    assert s1.net_other_ltcg == pytest.approx(0.0)
    assert s1.net_eq_112a_ltcg == pytest.approx(128_000.0)
    assert s1.taxable_eq_112a_ltcg == pytest.approx(3_000.0)
    assert s1.carry_forward_stcl == pytest.approx(0.0)

    # LTCL (-30k on SILVERBEES) offsets GOLDBEES other_ltcg (20k) + eq_ltcg (10k), NEVER STCG!
    ltcl_records = [
        _rec("NIFTYBEES.NS", TaxCategory.EQUITY_112A, 10_000.0, long_term=False),
        _rec("GOLDBEES.NS", TaxCategory.PRECIOUS_METAL, 20_000.0, long_term=True),
        _rec("JUNIORBEES.NS", TaxCategory.EQUITY_112A, 5_000.0, long_term=True),
        _rec("SILVERBEES.NS", TaxCategory.PRECIOUS_METAL, -30_000.0, long_term=True),
    ]
    s2 = compute_fy_tax_summary(ltcl_records, "FY2026-27")
    assert s2.net_eq_112a_stcg == pytest.approx(10_000.0)
    assert s2.net_other_ltcg == pytest.approx(0.0)
    assert s2.net_eq_112a_ltcg == pytest.approx(0.0)
    assert s2.carry_forward_ltcl == pytest.approx(5_000.0)
    assert s2.total_tax == pytest.approx(10_000.0 * 0.20 * 1.04)


def test_external_ltcg_used_reduces_sec112a_exemption_and_validates_inputs() -> None:
    from datetime import datetime

    records = [_rec("NIFTYBEES.NS", TaxCategory.EQUITY_112A, 60_000.0, long_term=True)]
    summary = compute_fy_tax_summary(records, "FY2026-27", external_ltcg_used=100_000.0)
    # Remaining exemption = 25,000 -> taxable = 35,000 @ 13%
    assert summary.exemption_used == pytest.approx(25_000.0)
    assert summary.taxable_eq_112a_ltcg == pytest.approx(35_000.0)
    assert summary.total_tax == pytest.approx(35_000.0 * 0.125 * 1.04)

    with pytest.raises(TaxValidationError):
        compute_fy_tax_summary(records, "FY2026-27", external_ltcg_used=-1.0)
    with pytest.raises(TaxValidationError):
        compute_fy_tax_summary(records, "FY2026-27", external_ltcg_used=True)
    with pytest.raises(TaxValidationError):
        compute_fy_tax_summary(records, "2026-27")
    with pytest.raises(TaxValidationError):
        compute_fy_tax_summary(records, "FY2026-28")
    with pytest.raises(TaxValidationError):
        compute_fy_tax_summary(
            [_rec("NIFTYBEES.NS", TaxCategory.NONE, 1_000.0)],
            "FY2026-27",
        )
    with pytest.raises(TaxValidationError):
        compute_fy_tax_summary(
            [_rec("NIFTYBEES.NS", TaxCategory.EQUITY_112A, float("nan"))],
            "FY2026-27",
        )
    with pytest.raises(TaxValidationError):
        is_long_term(datetime(2025, 3, 15, 9, 15), date(2026, 5, 1))
    with pytest.raises(TaxValidationError):
        indian_fy(datetime(2026, 5, 1, 9, 15))
    with pytest.raises(ValueError):
        TaxPolicy(marginal_slab_rate=1.5)
    with pytest.raises(ValueError):
        TaxPolicy(cess_rate=cast(float, True))
