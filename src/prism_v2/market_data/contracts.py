"""Typed boundary contracts, enums, and structured errors for market-data."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
_IST_OFFSET = timedelta(hours=5, minutes=30)


class AssetClass(StrEnum):
    """Strategic portfolio sleeve classifications."""

    EQUITY = "EQUITY"
    PRECIOUS_METAL = "PRECIOUS_METAL"
    OVERSEAS_EQUITY = "OVERSEAS_EQUITY"
    FIXED_INCOME = "FIXED_INCOME"
    BENCHMARK_TRI = "BENCHMARK_TRI"


class TaxCategory(StrEnum):
    """Indian capital-gains tax category per Finance Act + Sec 112A / 50AA."""

    EQUITY_112A = "EQUITY_112A"
    PRECIOUS_METAL = "PRECIOUS_METAL"
    OVERSEAS_ETF = "OVERSEAS_ETF"
    DEBT_50AA = "DEBT_50AA"
    NONE = "NONE"


class QuoteSource(StrEnum):
    """Explicit per-symbol origin for live quote snapshots."""

    ANGEL_ONE_LIVE = "ANGEL_ONE_LIVE"
    LOCAL_FALLBACK_STALE = "LOCAL_FALLBACK_STALE"
    UNAVAILABLE = "UNAVAILABLE"


class INavSource(StrEnum):
    """Origin of MON100 iNAV reading (never synthetic)."""

    MOTILAL_LIVE = "MOTILAL_LIVE"
    NSE_INAV_LIVE = "NSE_INAV_LIVE"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    UNAVAILABLE = "UNAVAILABLE"


class HistoryOrigin(StrEnum):
    """Provenance tag for historical price/return series."""

    EXCHANGE_LIVE_ETF = "EXCHANGE_LIVE_ETF"
    EXCHANGE_OFFICIAL_TRI = "EXCHANGE_OFFICIAL_TRI"
    PROXY_HISTORY = "PROXY_HISTORY"


class MarketDataError(Exception):
    """Structured base exception for market-data boundary failures."""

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


class UnknownSymbolError(MarketDataError):
    """Raised when a requested symbol cannot be resolved in the canonical registry."""

    def __init__(self, symbol: str) -> None:
        super().__init__(
            code="UNKNOWN_SYMBOL",
            message=f"Unknown instrument symbol: {symbol}",
            details={"symbol": symbol},
        )


class CredentialConfigError(MarketDataError):
    """Raised when broker credential files or env vars are malformed."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="CREDENTIAL_CONFIG_ERROR", message=message, details=details)


class ExternalPayloadError(MarketDataError):
    """Raised when external API or manual boundary inputs fail schema validation."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="EXTERNAL_PAYLOAD_ERROR", message=message, details=details)


class HistoricalFetchError(MarketDataError):
    """Raised when historical TRI or ETF bars cannot be loaded or fail integrity checks."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="HISTORICAL_FETCH_ERROR", message=message, details=details)


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Canonical instrument metadata and tax/weight classification."""

    symbol: str
    trading_symbol: str
    nse_symbol: str
    isin: str
    token: str
    alt_tokens: tuple[str, ...]
    exchange: Literal["NSE"]
    asset_class: AssetClass
    tax_category: TaxCategory
    default_target_weight: float
    is_active_default: bool
    description: str


@dataclass(frozen=True, slots=True)
class DepthLevel:
    """Single bid or ask order-book level."""

    price: float
    quantity: int
    orders: int


@dataclass(frozen=True, slots=True)
class MarketDepth:
    """Validated 5-level NSE order book summary."""

    best_bid: float | None
    best_ask: float | None
    spread_pct: float | None
    top5_ask_notional: float
    bids: tuple[DepthLevel, ...]
    asks: tuple[DepthLevel, ...]

    @classmethod
    def from_levels(
        cls,
        bids: Sequence[DepthLevel],
        asks: Sequence[DepthLevel],
    ) -> MarketDepth:
        """Compute validated spread and top-5 ask notional from valid non-zero levels."""
        bids_t = tuple(
            lvl for lvl in bids if lvl.price > 0.0 and math.isfinite(lvl.price) and lvl.quantity > 0
        )[:5]
        asks_t = tuple(
            lvl for lvl in asks if lvl.price > 0.0 and math.isfinite(lvl.price) and lvl.quantity > 0
        )[:5]

        best_bid = bids_t[0].price if bids_t else None
        best_ask = asks_t[0].price if asks_t else None

        if best_bid is not None and best_ask is not None and best_ask < best_bid:
            return cls(
                best_bid=best_bid,
                best_ask=best_ask,
                spread_pct=None,
                top5_ask_notional=0.0,
                bids=bids_t,
                asks=asks_t,
            )

        top5_ask_notional = sum(lvl.price * lvl.quantity for lvl in asks_t)
        if best_bid is None or best_ask is None:
            return cls(
                best_bid=best_bid,
                best_ask=best_ask,
                spread_pct=None,
                top5_ask_notional=top5_ask_notional,
                bids=bids_t,
                asks=asks_t,
            )

        mid = (best_ask + best_bid) / 2.0
        spread_pct = (best_ask - best_bid) / mid
        return cls(
            best_bid=best_bid,
            best_ask=best_ask,
            spread_pct=spread_pct,
            top5_ask_notional=top5_ask_notional,
            bids=bids_t,
            asks=asks_t,
        )


def _assert_ist_aware(ts: datetime, field_name: str) -> None:
    if ts.tzinfo is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    if ts.utcoffset() != _IST_OFFSET:
        raise ValueError(f"{field_name} must use IST (+05:30) timezone")


@dataclass(frozen=True, slots=True)
class QuoteSnapshot:
    """Per-symbol quote snapshot; consumers must verify source == ANGEL_ONE_LIVE."""

    symbol: str
    trading_symbol: str
    token: str
    ltp: float | None
    timestamp_ist: datetime
    source: QuoteSource
    depth: MarketDepth | None = None
    warning: str | None = None

    def __post_init__(self) -> None:
        _assert_ist_aware(self.timestamp_ist, "QuoteSnapshot timestamp_ist")
        if self.source == QuoteSource.ANGEL_ONE_LIVE and self.ltp is None:
            raise ValueError("ANGEL_ONE_LIVE QuoteSnapshot requires positive ltp")
        if self.ltp is not None and (self.ltp <= 0.0 or not math.isfinite(self.ltp)):
            raise ValueError(f"QuoteSnapshot ltp must be positive and finite, got {self.ltp}")


@dataclass(frozen=True, slots=True)
class INavSnapshot:
    """MON100 live or manually overridden iNAV snapshot (fail-closed, never synthetic)."""

    symbol: str
    inav: float | None
    timestamp_ist: datetime | None
    source: INavSource
    error: str | None = None

    def __post_init__(self) -> None:
        if self.timestamp_ist is not None:
            _assert_ist_aware(self.timestamp_ist, "INavSnapshot timestamp_ist")
        if self.inav is not None and (self.inav <= 0.0 or not math.isfinite(self.inav)):
            raise ValueError(f"INavSnapshot inav must be positive and finite, got {self.inav}")


@dataclass(frozen=True, slots=True)
class HistoricalSeries:
    """Daily OHLCV / TRI series with naive IST trade dates and explicit provenance."""

    symbol: str
    bars: pd.DataFrame
    origin: HistoryOrigin
    proxy_start: date | None = None
    proxy_end: date | None = None
    proxy_methodology: str | None = None

    def __post_init__(self) -> None:
        if self.bars.empty:
            raise ValueError("HistoricalSeries bars must not be empty")
        if not isinstance(self.bars.index, pd.DatetimeIndex):
            raise ValueError("HistoricalSeries bars must use a pd.DatetimeIndex")
        object.__setattr__(self, "bars", self.bars.copy(deep=True))
        if self.bars.index.tz is not None:
            raise ValueError("HistoricalSeries bars index must be timezone-naive IST trade dates")
        if bool(self.bars.index.isna().any()):
            raise ValueError("HistoricalSeries bars index must not contain NaT")
        is_midnight = (
            (self.bars.index.hour == 0)
            & (self.bars.index.minute == 0)
            & (self.bars.index.second == 0)
            & (self.bars.index.microsecond == 0)
        )
        if not bool(is_midnight.all()):
            raise ValueError("HistoricalSeries bars index timestamps must be midnight trade dates")
        if not self.bars.index.is_monotonic_increasing:
            raise ValueError("HistoricalSeries bars index must be strictly sorted ascending")
        if not self.bars.index.is_unique:
            raise ValueError("HistoricalSeries bars index must not contain duplicate dates")

        required_cols = {"Open", "High", "Low", "Close", "Volume"}
        missing = required_cols.difference(self.bars.columns)
        if missing:
            raise ValueError(f"HistoricalSeries missing required columns: {sorted(missing)}")

        ohlc = self.bars[["Open", "High", "Low", "Close"]].to_numpy(dtype=float)
        if not np.all(np.isfinite(ohlc)) or np.any(ohlc <= 0.0):
            raise ValueError("HistoricalSeries OHLC values must be strictly positive and finite")
        vols = self.bars["Volume"].to_numpy(dtype=float)
        if not np.all(np.isfinite(vols)) or np.any(vols < 0.0):
            raise ValueError("HistoricalSeries Volume must be non-negative and finite")

        if self.origin == HistoryOrigin.PROXY_HISTORY:
            if (
                self.proxy_start is None
                or self.proxy_end is None
                or not self.proxy_methodology
                or not self.proxy_methodology.strip()
            ):
                raise ValueError(
                    "PROXY_HISTORY requires proxy_start, proxy_end, and non-empty proxy_methodology"
                )
            if self.proxy_start > self.proxy_end:
                raise ValueError("PROXY_HISTORY proxy_start must not exceed proxy_end")
        elif (
            self.proxy_start is not None
            or self.proxy_end is not None
            or self.proxy_methodology is not None
        ):
            raise ValueError("Non-proxy HistoricalSeries must not define proxy metadata")
