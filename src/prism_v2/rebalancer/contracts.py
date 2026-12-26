"""Typed boundary contracts, config validation, and target variants for rebalancer."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Literal

from prism_v2.market_data.contracts import TaxCategory, UnknownSymbolError
from prism_v2.market_data.universe import (
    get_default_target_weights,
    get_instrument,
    normalize_symbol,
)

SleeveVariant = Literal["default_liquidcase", "gilt_split_10", "custom"]

MAX_UNIT_PRICE = 1e9
MAX_MONETARY_AMOUNT = 1e12
MAX_TOP5_ASK_NOTIONAL = 1e13
MAX_SHARE_COUNT = 10**9

_GILT_SPLIT_10_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {
        "NIFTYBEES.NS": 0.250,
        "JUNIORBEES.NS": 0.150,
        "MON100.NS": 0.150,
        "GOLDBEES.NS": 0.125,
        "SILVERBEES.NS": 0.075,
        "LIQUIDCASE.NS": 0.150,
        "GILT5YBEES.NS": 0.100,
    }
)


class RebalanceError(Exception):
    """Structured base exception for rebalancer boundary failures."""

    def __init__(
        self,
        code: str,
        message: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details: Mapping[str, object] | None = (
            MappingProxyType(dict(details)) if details is not None else None
        )


class RebalanceValidationError(RebalanceError):
    """Raised when rebalance inputs, weights, dates, or config thresholds are invalid."""

    def __init__(self, message: str, details: Mapping[str, object] | None = None) -> None:
        super().__init__(code="REBALANCE_VALIDATION_ERROR", message=message, details=details)


class QuoteSourceError(RebalanceError):
    """Raised when live quote validation detects missing or non-ANGEL_ONE_LIVE quotes."""

    def __init__(self, message: str, details: Mapping[str, object] | None = None) -> None:
        super().__init__(code="QUOTE_SOURCE_ERROR", message=message, details=details)


def normalize_symbol_safe(raw_symbol: object, field_name: str = "symbol") -> str:
    """Resolve symbol strings safely, wrapping type errors and unknown symbols."""
    if not isinstance(raw_symbol, str):
        raise RebalanceValidationError(
            f"{field_name} must be a str, got {type(raw_symbol).__name__}"
        )
    try:
        return normalize_symbol(raw_symbol)
    except UnknownSymbolError as exc:
        raise RebalanceValidationError(exc.message, details=exc.details) from exc


def validate_finite_float(
    value: object,
    name: str,
    *,
    min_value: float | None = None,
    exclusive_min: bool = False,
    max_value: float | None = None,
    exclusive_max: bool = False,
) -> float:
    """Validate that value is a non-boolean finite float satisfying optional bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RebalanceValidationError(
            f"{name} must be a finite number, got {type(value).__name__}"
        )
    num = float(value)
    if not math.isfinite(num):
        raise RebalanceValidationError(f"{name} must be finite, got {value!r}")
    if min_value is not None and (num <= min_value if exclusive_min else num < min_value):
        op = ">" if exclusive_min else ">="
        raise RebalanceValidationError(f"{name} must be {op} {min_value}, got {num}")
    if max_value is not None and (num >= max_value if exclusive_max else num > max_value):
        op = "<" if exclusive_max else "<="
        raise RebalanceValidationError(f"{name} must be {op} {max_value}, got {num}")
    return num


@dataclass(frozen=True, slots=True)
class RebalanceConfig:
    """Validated parameters controlling threshold bands, trims, execution costs, and guards."""

    min_ticket_value: float = 5_000.0
    max_tickets_per_cycle: int = 3
    band_half_width: float = 0.05
    trim_trigger_width: float = 0.10
    enable_ltcg_trim: bool = True
    max_mon100_premium: float = 0.025
    max_spread_pct: float = 0.0035
    min_depth_multiple: float = 2.0
    buy_slippage_bps: float = 10.0
    buy_statutory_bps: float = 1.5
    sell_slippage_bps: float = 10.0
    sell_statutory_bps: float = 12.0
    sell_dp_fee: float = 15.93
    require_live_quotes: bool = True
    require_mon100_inav: bool = True
    require_depth_check: bool = True

    def __post_init__(self) -> None:
        validate_finite_float(
            self.min_ticket_value, "min_ticket_value", min_value=0.0, max_value=MAX_UNIT_PRICE
        )
        if isinstance(self.max_tickets_per_cycle, bool) or not isinstance(
            self.max_tickets_per_cycle, int
        ):
            raise RebalanceValidationError("max_tickets_per_cycle must be an integer in [1, 50]")
        if self.max_tickets_per_cycle < 1 or self.max_tickets_per_cycle > 50:
            raise RebalanceValidationError(
                f"max_tickets_per_cycle must be in [1, 50], got {self.max_tickets_per_cycle}"
            )
        band = validate_finite_float(
            self.band_half_width,
            "band_half_width",
            min_value=0.0,
            exclusive_min=True,
            max_value=1.0,
            exclusive_max=True,
        )
        validate_finite_float(
            self.trim_trigger_width,
            "trim_trigger_width",
            min_value=band,
            exclusive_min=True,
            max_value=1.0,
            exclusive_max=True,
        )
        validate_finite_float(
            self.max_mon100_premium, "max_mon100_premium", min_value=0.0, max_value=2.0
        )
        validate_finite_float(
            self.max_spread_pct,
            "max_spread_pct",
            min_value=0.0,
            max_value=2.0,
            exclusive_max=True,
        )
        validate_finite_float(
            self.min_depth_multiple, "min_depth_multiple", min_value=1.0, max_value=100.0
        )
        validate_finite_float(
            self.buy_slippage_bps, "buy_slippage_bps", min_value=0.0, max_value=5_000.0
        )
        validate_finite_float(
            self.buy_statutory_bps, "buy_statutory_bps", min_value=0.0, max_value=5_000.0
        )
        validate_finite_float(
            self.sell_slippage_bps,
            "sell_slippage_bps",
            min_value=0.0,
            max_value=10_000.0,
            exclusive_max=True,
        )
        validate_finite_float(
            self.sell_statutory_bps,
            "sell_statutory_bps",
            min_value=0.0,
            max_value=10_000.0,
            exclusive_max=True,
        )
        validate_finite_float(self.sell_dp_fee, "sell_dp_fee", min_value=0.0, max_value=10_000.0)
        for flag_name, flag_val in (
            ("enable_ltcg_trim", self.enable_ltcg_trim),
            ("require_live_quotes", self.require_live_quotes),
            ("require_mon100_inav", self.require_mon100_inav),
            ("require_depth_check", self.require_depth_check),
        ):
            if not isinstance(flag_val, bool):
                raise RebalanceValidationError(f"{flag_name} must be a bool")


@dataclass(frozen=True, slots=True)
class GuardStatus:
    """Market-microstructure and MON100 iNAV guard outcome for an active sleeve."""

    symbol: str
    allowed_to_buy: bool
    block_reason: str | None
    max_depth_capped_notional: float | None
    spread_pct: float | None
    top5_ask_notional: float | None
    mon100_premium_pct: float | None
    detail: str


@dataclass(frozen=True, slots=True)
class SleeveDiagnostics:
    """Per-sleeve valuation, drift band state, and pre/post weights."""

    symbol: str
    target_weight: float
    pre_shares: int
    post_shares: int
    ltp: float
    pre_value: float
    post_value: float
    pre_weight: float
    post_weight: float
    deficit_inr: float
    status: Literal[
        "UNDERWEIGHT",
        "IN_BAND",
        "FROZEN_OVERWEIGHT",
        "TRIM_ELIGIBLE",
        "GUARD_BLOCKED",
    ]


@dataclass(frozen=True, slots=True)
class RebalanceTicket:
    """Manual CNC LIMIT order ticket (shared 1:1 with backtest-audit execution)."""

    symbol: str
    action: Literal["BUY", "SELL"]
    shares: int
    ltp: float
    limit_price: float
    trade_notional: float
    estimated_statutory_cost: float
    total_cash_impact: float
    reason: str
    expected_ltcg: float = 0.0


@dataclass(frozen=True, slots=True)
class RebalancePlan:
    """Complete immutable output of a passive threshold rebalance cycle."""

    as_of_date: date
    target_weights: Mapping[str, float]
    total_nav_before: float
    cash_before: float
    deposit_amount: float
    expected_cash_after: float
    pending_settlement_cash: float
    expected_post_nav: float
    buy_tickets: tuple[RebalanceTicket, ...]
    trim_tickets: tuple[RebalanceTicket, ...]
    diagnostics: Mapping[str, SleeveDiagnostics]
    guards: Mapping[str, GuardStatus]
    warnings: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.as_of_date, date) or isinstance(self.as_of_date, datetime):
            raise RebalanceValidationError("RebalancePlan.as_of_date must be an exact date")
        if not isinstance(self.target_weights, MappingProxyType):
            object.__setattr__(
                self, "target_weights", MappingProxyType(dict(self.target_weights))
            )
        if not isinstance(self.diagnostics, MappingProxyType):
            object.__setattr__(self, "diagnostics", MappingProxyType(dict(self.diagnostics)))
        if not isinstance(self.guards, MappingProxyType):
            object.__setattr__(self, "guards", MappingProxyType(dict(self.guards)))
        object.__setattr__(self, "buy_tickets", tuple(self.buy_tickets))
        object.__setattr__(self, "trim_tickets", tuple(self.trim_tickets))
        object.__setattr__(self, "warnings", tuple(self.warnings))


def validate_target_weights(weights: Mapping[str, float]) -> Mapping[str, float]:
    """Normalize and validate investable portfolio target weights summing to 1.0."""
    if not weights:
        raise RebalanceValidationError("target_weights cannot be empty")
    normalized: dict[str, float] = {}
    for raw_sym, raw_weight in weights.items():
        canonical = normalize_symbol_safe(raw_sym, "target_weights key")
        if canonical in normalized:
            raise RebalanceValidationError(
                f"Duplicate canonical symbol in target_weights: {canonical}"
            )
        spec = get_instrument(canonical)
        if spec.tax_category == TaxCategory.NONE:
            raise RebalanceValidationError(
                f"Benchmark/non-investable symbol {canonical} cannot hold target weight"
            )
        normalized[canonical] = validate_finite_float(
            raw_weight, f"target_weights[{canonical}]", min_value=0.0, max_value=1.0
        )

    total = sum(normalized.values())
    if not math.isfinite(total) or abs(total - 1.0) > 1e-6:
        raise RebalanceValidationError(
            f"target_weights must sum to 1.0 (+/- 1e-6), got {total:.9f}"
        )
    return MappingProxyType(normalized)


def resolve_target_weights(
    variant: SleeveVariant = "default_liquidcase",
    custom_weights: Mapping[str, float] | None = None,
) -> Mapping[str, float]:
    """Resolve strategic sleeve weights for default, gilt_split_10, or custom variants."""
    if variant == "default_liquidcase":
        if custom_weights is not None:
            raise RebalanceValidationError(
                "custom_weights cannot be provided when variant='default_liquidcase'"
            )
        return MappingProxyType(get_default_target_weights())
    if variant == "gilt_split_10":
        if custom_weights is not None:
            raise RebalanceValidationError(
                "custom_weights cannot be provided when variant='gilt_split_10'"
            )
        return _GILT_SPLIT_10_WEIGHTS
    if variant == "custom":
        if custom_weights is None:
            raise RebalanceValidationError(
                "custom_weights must be supplied when variant='custom'"
            )
        return validate_target_weights(custom_weights)
    raise RebalanceValidationError(f"Unsupported sleeve variant: {variant!r}")
