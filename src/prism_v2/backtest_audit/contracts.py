"""Typed boundary contracts and validated scenario models for backtest_audit."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from types import MappingProxyType
from typing import Literal

import pandas as pd

from prism_v2.market_data.contracts import HistoryOrigin
from prism_v2.rebalancer.contracts import (
    MAX_MONETARY_AMOUNT,
    RebalanceConfig,
    RebalanceValidationError,
    SleeveVariant,
    resolve_target_weights,
    validate_finite_float,
    validate_target_weights,
)
from prism_v2.tax_ledger.contracts import TaxPolicy

HistoryMode = Literal["live_only", "proxy_extended_2011"]
TaxSettlementMode = Literal["internal_cash", "external_tracked"]


class BacktestError(Exception):
    """Structured base exception for backtest-audit boundary failures."""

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


class BacktestValidationError(BacktestError):
    """Raised when backtest parameters, cashflows, or date ranges are invalid."""

    def __init__(self, message: str, details: Mapping[str, object] | None = None) -> None:
        super().__init__(code="BACKTEST_VALIDATION_ERROR", message=message, details=details)


class BacktestDataError(BacktestError):
    """Raised when historical market data cannot align cleanly for simulation."""

    def __init__(self, message: str, details: Mapping[str, object] | None = None) -> None:
        super().__init__(code="BACKTEST_DATA_ERROR", message=message, details=details)


def _check_finite(
    value: object, name: str, *, min_val: float = 0.0, max_val: float = 1e12
) -> float:
    try:
        return validate_finite_float(value, name, min_value=min_val, max_value=max_val)
    except RebalanceValidationError as exc:
        raise BacktestValidationError(exc.message, details=exc.details) from exc


def _check_exact_date(value: object, name: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise BacktestValidationError(f"{name} must be an exact date (not datetime)")
    return value


def _check_int_range(value: object, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or value > high:
        raise BacktestValidationError(f"{name} must be integer in [{low}, {high}], got {value!r}")
    return value


def _default_bt_rebalance_config() -> RebalanceConfig:
    return RebalanceConfig(
        require_live_quotes=False,
        require_mon100_inav=False,
        require_depth_check=False,
    )


@dataclass(frozen=True, slots=True)
class BacktestScenario:
    """Validated backtest configuration shared cleanly across A/B experiment variants."""

    name: str
    history_mode: HistoryMode = "live_only"
    variant: SleeveVariant = "default_liquidcase"
    custom_weights: Mapping[str, float] | None = None
    start_date: date | None = None
    end_date: date | None = None
    initial_seed: float = 0.0
    monthly_deposit: float = 20_000.0
    sip_day_of_month_bar: int = 1
    enable_ltcg_trim: bool = True
    enable_march_harvest: bool = True
    march_harvest_month: int = 3
    march_harvest_min_day: int = 15
    tax_policy: TaxPolicy = field(default_factory=TaxPolicy)
    external_ltcg_used: float = 0.0
    rebalance_config: RebalanceConfig = field(default_factory=_default_bt_rebalance_config)
    tax_settlement_mode: TaxSettlementMode = "internal_cash"
    risk_free_rate: float = 0.065

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise BacktestValidationError("BacktestScenario.name must be a non-empty string")
        if self.history_mode not in {"live_only", "proxy_extended_2011"}:
            raise BacktestValidationError(f"Invalid history_mode: {self.history_mode!r}")
        if self.tax_settlement_mode not in {"internal_cash", "external_tracked"}:
            raise BacktestValidationError(
                f"Invalid tax_settlement_mode: {self.tax_settlement_mode!r}"
            )

        if self.start_date is not None:
            _check_exact_date(self.start_date, "start_date")
        if self.end_date is not None:
            _check_exact_date(self.end_date, "end_date")
        if (
            self.start_date is not None
            and self.end_date is not None
            and self.start_date > self.end_date
        ):
            raise BacktestValidationError("start_date cannot exceed end_date")

        _check_finite(self.initial_seed, "initial_seed", max_val=MAX_MONETARY_AMOUNT)
        _check_finite(self.monthly_deposit, "monthly_deposit", max_val=MAX_MONETARY_AMOUNT)
        if self.initial_seed == 0.0 and self.monthly_deposit == 0.0:
            raise BacktestValidationError(
                "At least one of initial_seed or monthly_deposit must be > 0"
            )
        _check_finite(self.external_ltcg_used, "external_ltcg_used", max_val=MAX_MONETARY_AMOUNT)
        _check_finite(self.risk_free_rate, "risk_free_rate", min_val=0.0, max_val=1.0)
        _check_int_range(self.sip_day_of_month_bar, "sip_day_of_month_bar", 1, 25)
        _check_int_range(self.march_harvest_month, "march_harvest_month", 3, 3)
        _check_int_range(self.march_harvest_min_day, "march_harvest_min_day", 1, 31)

        if not isinstance(self.enable_ltcg_trim, bool):
            raise BacktestValidationError("enable_ltcg_trim must be a bool")
        if not isinstance(self.enable_march_harvest, bool):
            raise BacktestValidationError("enable_march_harvest must be a bool")

        if self.variant != "custom" and self.custom_weights is not None:
            raise BacktestValidationError(
                "custom_weights cannot be supplied unless variant == 'custom'"
            )
        if self.variant == "custom" and self.custom_weights is None:
            raise BacktestValidationError("custom_weights is required when variant == 'custom'")

        try:
            if self.custom_weights is not None:
                validated_w = validate_target_weights(self.custom_weights)
                object.__setattr__(self, "custom_weights", validated_w)
            else:
                resolve_target_weights(self.variant)
        except RebalanceValidationError as exc:
            raise BacktestValidationError(exc.message, details=exc.details) from exc

        synced_cfg = replace(
            self.rebalance_config,
            enable_ltcg_trim=self.enable_ltcg_trim,
            require_live_quotes=False,
            require_mon100_inav=False,
            require_depth_check=False,
        )
        object.__setattr__(self, "rebalance_config", synced_cfg)


@dataclass(frozen=True, slots=True)
class LiquidationAudit:
    """Terminal exit-tax and cash accounting reconciliation at backtest completion."""

    liquidation_date: date
    gross_liquidation_value: float
    total_contributed_capital: float
    interim_fy_taxes_paid: float
    unpaid_tax_liability: float
    terminal_exit_tax: float
    total_lifetime_tax: float
    net_after_tax_wealth: float


@dataclass(frozen=True, slots=True)
class StrategyMetrics:
    """Annualized money-weighted XIRR and cashflow-adjusted Daily TWR risk metrics."""

    pre_tax_xirr: float
    after_tax_xirr: float
    twr_cagr: float
    max_drawdown: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    turnover_ratio: float
    trading_days: int
    calendar_years: float


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    """Matched-cashflow TRI benchmark simulation outcome."""

    symbol: str
    origin: HistoryOrigin
    metrics: StrategyMetrics
    liquidation: LiquidationAudit


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Complete empirical output for a single BacktestScenario simulation run."""

    scenario: BacktestScenario
    start_date: date
    end_date: date
    history_origins: Mapping[str, HistoryOrigin]
    has_proxy_history: bool
    proxy_labels: tuple[str, ...]
    metrics: StrategyMetrics
    liquidation: LiquidationAudit
    benchmarks: Mapping[str, BenchmarkResult]
    daily_nav: pd.Series
    final_holdings: Mapping[str, int]
    final_cash_balance: float
    overnight_gap_adjustments: int
    harvest_events: int
    trim_events: int

    def __post_init__(self) -> None:
        if not isinstance(self.history_origins, MappingProxyType):
            object.__setattr__(
                self, "history_origins", MappingProxyType(dict(self.history_origins))
            )
        if not isinstance(self.benchmarks, MappingProxyType):
            object.__setattr__(self, "benchmarks", MappingProxyType(dict(self.benchmarks)))
        if not isinstance(self.final_holdings, MappingProxyType):
            object.__setattr__(
                self, "final_holdings", MappingProxyType(dict(self.final_holdings))
            )
        object.__setattr__(self, "daily_nav", self.daily_nav.copy())
