"""Typed boundary contracts and exception hierarchy for prism_v2.tax_ledger."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Literal

from prism_v2.market_data.contracts import TaxCategory


class TaxLedgerError(Exception):
    """Structured base exception for tax-ledger boundary failures."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details


class TaxValidationError(TaxLedgerError):
    """Raised when dates, quantities, prices, or tax parameters are invalid."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="TAX_VALIDATION_ERROR", message=message, details=details)


class InsufficientHoldingsError(TaxLedgerError):
    """Raised when a SELL fill exceeds open FIFO shares for a symbol."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="INSUFFICIENT_HOLDINGS", message=message, details=details)


class InsufficientCashError(TaxLedgerError):
    """Raised when a BUY fill exceeds available ledger cash balance."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="INSUFFICIENT_CASH", message=message, details=details)


class ChronologicalOrderError(TaxLedgerError):
    """Raised when a SELL fill attempts to consume a lot acquired after trade_date."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="CHRONOLOGICAL_ORDER_ERROR", message=message, details=details)


class IdempotencyConflictError(TaxLedgerError):
    """Raised when an external_ref is reused with a mismatched operation or payload."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="IDEMPOTENCY_CONFLICT", message=message, details=details)


@dataclass(frozen=True, slots=True)
class TaxLot:
    """Open or historical FIFO tax lot stored in SQLite."""

    lot_id: int
    symbol: str
    acquired_date: date
    original_shares: int
    remaining_shares: int
    unit_cost: float
    tax_category: TaxCategory


@dataclass(frozen=True, slots=True)
class RealizedGainRecord:
    """FIFO realized capital gain/loss row emitted per consumed lot on SELL."""

    sell_tx_id: int
    lot_id: int
    symbol: str
    acquired_date: date
    sold_date: date
    shares_sold: int
    buy_unit_cost: float
    sell_unit_net_price: float
    gross_gain: float
    is_long_term: bool
    tax_category: TaxCategory
    financial_year: str


@dataclass(frozen=True, slots=True)
class PortfolioState:
    """Atomic snapshot of holdings, cash balance, open lots, and FY equity LTCG."""

    holdings: Mapping[str, int]
    cash_balance: float
    open_lots: tuple[TaxLot, ...]
    fy_realized_eq_ltcg: Mapping[str, float]

    def __post_init__(self) -> None:
        if not isinstance(self.holdings, MappingProxyType):
            object.__setattr__(self, "holdings", MappingProxyType(dict(self.holdings)))
        if not isinstance(self.fy_realized_eq_ltcg, MappingProxyType):
            object.__setattr__(
                self, "fy_realized_eq_ltcg", MappingProxyType(dict(self.fy_realized_eq_ltcg))
            )


@dataclass(frozen=True, slots=True)
class FillRequest:
    """Confirmed execution fill (BUY or SELL) recorded into SqliteTaxLedger."""

    trade_date: date
    symbol: str
    side: Literal["BUY", "SELL"]
    shares: int
    fill_price: float
    statutory_cost: float = 0.0
    external_ref: str | None = None
    notes: str = ""


@dataclass(frozen=True, slots=True)
class DematLotImport:
    """Pre-existing Demat lot for onboarding into SQLite FIFO ledger."""

    symbol: str
    acquired_date: date
    shares: int
    unit_cost: float
    notes: str = ""


@dataclass(frozen=True, slots=True)
class TaxPolicy:
    """Indian Finance Act capital-gains rate parameters (+4% cess default)."""

    marginal_slab_rate: float = 0.30
    cess_rate: float = 0.04
    equity_stcg_rate: float = 0.20
    ltcg_rate: float = 0.125
    sec112a_annual_exemption: float = 125_000.0

    def __post_init__(self) -> None:
        for name, val in (
            ("marginal_slab_rate", self.marginal_slab_rate),
            ("cess_rate", self.cess_rate),
            ("equity_stcg_rate", self.equity_stcg_rate),
            ("ltcg_rate", self.ltcg_rate),
        ):
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(val)
                or val < 0.0
                or val > 1.0
            ):
                raise ValueError(f"{name} must be finite and within [0.0, 1.0], got {val!r}")
        if (
            isinstance(self.sec112a_annual_exemption, bool)
            or not isinstance(self.sec112a_annual_exemption, (int, float))
            or not math.isfinite(self.sec112a_annual_exemption)
            or self.sec112a_annual_exemption < 0.0
        ):
            raise ValueError("sec112a_annual_exemption must be finite and non-negative")


@dataclass(frozen=True, slots=True)
class FyTaxSummary:
    """Financial-year capital gains, intra-year loss offsets, exemption, and tax due."""

    financial_year: str
    raw_eq_112a_ltcg: float
    raw_eq_112a_stcg: float
    raw_other_ltcg: float
    raw_slab_gains: float
    net_eq_112a_ltcg: float
    net_eq_112a_stcg: float
    net_other_ltcg: float
    net_slab_gains: float
    external_ltcg_used: float
    exemption_used: float
    taxable_eq_112a_ltcg: float
    base_tax: float
    cess: float
    total_tax: float
    carry_forward_stcl: float
    carry_forward_ltcl: float


@dataclass(frozen=True, slots=True)
class HarvestLeg:
    """Single manual CNC LIMIT ticket for T+1 Section 112A harvesting."""

    symbol: str
    action: Literal["SELL", "REBUY"]
    scheduled_date: date
    shares: int
    limit_price: float
    estimated_proceeds_or_cost: float
    estimated_ltcg: float


@dataclass(frozen=True, slots=True)
class HarvestPlan:
    """Two-day T+1 Section 112A harvest plan (zero same-day same-ISIN netting)."""

    financial_year: str
    trigger_date: date
    rebuy_date: date
    headroom_remaining: float
    expected_ltcg_harvested: float
    legs: tuple[HarvestLeg, ...]
    warnings: tuple[str, ...]
