"""Canonical Prism-V2 instrument universe, weights, and symbol normalization."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from types import MappingProxyType

from prism_v2.market_data.contracts import (
    AssetClass,
    InstrumentSpec,
    TaxCategory,
    UnknownSymbolError,
)

_RAW_UNIVERSE: dict[str, InstrumentSpec] = {
    "NIFTYBEES.NS": InstrumentSpec(
        symbol="NIFTYBEES.NS",
        trading_symbol="NIFTYBEES-EQ",
        nse_symbol="NIFTYBEES",
        isin="INF204KB14I2",
        token="10576",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.EQUITY,
        tax_category=TaxCategory.EQUITY_112A,
        default_target_weight=0.250,
        is_active_default=True,
        description="Large-Cap Indian Equities (Nifty 50)",
    ),
    "JUNIORBEES.NS": InstrumentSpec(
        symbol="JUNIORBEES.NS",
        trading_symbol="JUNIORBEES-EQ",
        nse_symbol="JUNIORBEES",
        isin="INF732E01045",
        token="10939",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.EQUITY,
        tax_category=TaxCategory.EQUITY_112A,
        default_target_weight=0.150,
        is_active_default=True,
        description="Next-50 Indian Equities (Nifty Next 50)",
    ),
    "MON100.NS": InstrumentSpec(
        symbol="MON100.NS",
        trading_symbol="MON100-EQ",
        nse_symbol="MON100",
        isin="INF247L01AP3",
        token="22739",
        alt_tokens=("14925",),
        exchange="NSE",
        asset_class=AssetClass.OVERSEAS_EQUITY,
        tax_category=TaxCategory.OVERSEAS_ETF,
        default_target_weight=0.150,
        is_active_default=True,
        description="Global US Tech Equities (Nasdaq 100)",
    ),
    "GOLDBEES.NS": InstrumentSpec(
        symbol="GOLDBEES.NS",
        trading_symbol="GOLDBEES-EQ",
        nse_symbol="GOLDBEES",
        isin="INF204KB17I5",
        token="14428",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.PRECIOUS_METAL,
        tax_category=TaxCategory.PRECIOUS_METAL,
        default_target_weight=0.125,
        is_active_default=True,
        description="Precious Metals - Gold (Gold BeES)",
    ),
    "SILVERBEES.NS": InstrumentSpec(
        symbol="SILVERBEES.NS",
        trading_symbol="SILVERBEES-EQ",
        nse_symbol="SILVERBEES",
        isin="INF204KC1402",
        token="8080",
        alt_tokens=("11736",),
        exchange="NSE",
        asset_class=AssetClass.PRECIOUS_METAL,
        tax_category=TaxCategory.PRECIOUS_METAL,
        default_target_weight=0.075,
        is_active_default=True,
        description="Precious Metals - Silver (Silver BeES)",
    ),
    "LIQUIDCASE.NS": InstrumentSpec(
        symbol="LIQUIDCASE.NS",
        trading_symbol="LIQUIDCASE-EQ",
        nse_symbol="LIQUIDCASE",
        isin="INF0R8F01034",
        token="21750",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.FIXED_INCOME,
        tax_category=TaxCategory.DEBT_50AA,
        default_target_weight=0.250,
        is_active_default=True,
        description="Growth-NAV Overnight Fixed Income (Zerodha Liquid ETF)",
    ),
    "GILT5YBEES.NS": InstrumentSpec(
        symbol="GILT5YBEES.NS",
        trading_symbol="GILT5YBEES-EQ",
        nse_symbol="GILT5YBEES",
        isin="INF204KC1030",
        token="3172",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.FIXED_INCOME,
        tax_category=TaxCategory.DEBT_50AA,
        default_target_weight=0.000,
        is_active_default=False,
        description="5-Year G-Sec Candidate Sleeve (Nippon India 5Y Gilt)",
    ),
    "NIFTY50_TRI": InstrumentSpec(
        symbol="NIFTY50_TRI",
        trading_symbol="NIFTY 50",
        nse_symbol="NIFTY 50",
        isin="",
        token="",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.BENCHMARK_TRI,
        tax_category=TaxCategory.NONE,
        default_target_weight=0.000,
        is_active_default=False,
        description="Official Nifty 50 Total Return Index (TRI)",
    ),
    "NIFTYNEXT50_TRI": InstrumentSpec(
        symbol="NIFTYNEXT50_TRI",
        trading_symbol="NIFTY NEXT 50",
        nse_symbol="NIFTY NEXT 50",
        isin="",
        token="",
        alt_tokens=(),
        exchange="NSE",
        asset_class=AssetClass.BENCHMARK_TRI,
        tax_category=TaxCategory.NONE,
        default_target_weight=0.000,
        is_active_default=False,
        description="Official Nifty Next 50 Total Return Index (TRI)",
    ),
}

_RAW_ALIASES: dict[str, str] = {}
for _canonical, _spec in _RAW_UNIVERSE.items():
    _RAW_ALIASES[_canonical.upper()] = _canonical
    _RAW_ALIASES[_spec.trading_symbol.upper()] = _canonical
    _RAW_ALIASES[_spec.nse_symbol.upper()] = _canonical
_RAW_ALIASES["NIFTY 50 TRI"] = "NIFTY50_TRI"
_RAW_ALIASES["NIFTY NEXT 50 TRI"] = "NIFTYNEXT50_TRI"

PRISM_UNIVERSE: Mapping[str, InstrumentSpec] = MappingProxyType(_RAW_UNIVERSE)
SYMBOL_ALIASES: Mapping[str, str] = MappingProxyType(_RAW_ALIASES)


def normalize_symbol(symbol: str) -> str:
    """Resolve user/broker symbol variants into canonical Prism-V2 identifiers."""
    key = symbol.strip().upper()
    canonical = SYMBOL_ALIASES.get(key)
    if canonical is None:
        raise UnknownSymbolError(symbol)
    return canonical


def get_instrument(symbol: str) -> InstrumentSpec:
    """Return canonical InstrumentSpec for any recognized symbol or alias."""
    return PRISM_UNIVERSE[normalize_symbol(symbol)]


def get_active_instruments() -> tuple[InstrumentSpec, ...]:
    """Return active default sleeves in canonical registry order."""
    return tuple(spec for spec in PRISM_UNIVERSE.values() if spec.is_active_default)


def get_default_target_weights() -> dict[str, float]:
    """Return validated target weights for active default sleeves."""
    active = get_active_instruments()
    validate_universe_weights(active)
    return {spec.symbol: spec.default_target_weight for spec in active}


def validate_universe_weights(instruments: Sequence[InstrumentSpec] | None = None) -> None:
    """Ensure active sleeve weights are finite, non-negative, and sum to 1.0."""
    target_set = get_active_instruments() if instruments is None else instruments
    for spec in target_set:
        w = spec.default_target_weight
        if not math.isfinite(w) or w < 0.0:
            raise ValueError(
                f"Invalid weight {w!r} for {spec.symbol}: must be finite and non-negative"
            )
    total = sum(spec.default_target_weight for spec in target_set)
    if not math.isfinite(total) or abs(total - 1.0) > 1e-9:
        raise ValueError(f"Active target weights must sum to 1.0, got {total:.12f}")
