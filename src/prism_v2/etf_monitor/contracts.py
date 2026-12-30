"""Typed contracts, watchlist, symbol validation, and enums for etf_monitor."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from prism_v2.market_data.contracts import MarketDepth

MAX_DISCOVER_SYMBOLS = 25
_NSE_SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,20}$")
_IST_OFFSET = timedelta(hours=5, minutes=30)
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_PRECIOUS_METAL_RE = re.compile(r"\b(?:GOLD|GOLDBEES|SILVER|SILVERBEES|BULLION|COMMODITY)\b")
_OVERSEAS_SP_RE = re.compile(r"\bS&P\s*(?:500|US|GLOBAL|SELECT)\b")


class MonitorError(Exception):
    """Base typed exception for NSE ETF monitor validation and network boundaries."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class MonitorValidationError(MonitorError):
    """Raised when symbols, CLI inputs, or threshold configs fail boundary checks."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="MONITOR_VALIDATION_ERROR", message=message, details=details)


class MonitorFetchError(MonitorError):
    """Raised when a batch NSE discovery or fetch boundary fails completely."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code="MONITOR_FETCH_ERROR", message=message, details=details)


class EtfCategory(StrEnum):
    """Canonical asset-exposure bucket for NSE ETF classification."""

    OVERSEAS = "OVERSEAS"
    PRECIOUS_METAL = "PRECIOUS_METAL"
    FIXED_INCOME = "FIXED_INCOME"
    INDIAN_EQUITY = "INDIAN_EQUITY"
    OTHER = "OTHER"


class INavStatus(StrEnum):
    """Explicit separation between live NSE iNAV and prior-day AMC NAV."""

    LIVE_INAV = "LIVE_INAV"
    STALE_T1_NAV_ONLY = "STALE_T1_NAV_ONLY"
    UNAVAILABLE = "UNAVAILABLE"


class MonitorVerdict(StrEnum):
    """Deterministic monitor verdict sorted by strict operational precedence."""

    FETCH_FAILED = "FETCH_FAILED"
    OVERPRICED_BLOCK = "OVERPRICED_BLOCK"
    DISCOUNT_ALERT = "DISCOUNT_ALERT"
    ILLIQUID_OR_WIDE = "ILLIQUID_OR_WIDE"
    UNVERIFIED_INAV = "UNVERIFIED_INAV"
    FAIR_LIQUID = "FAIR_LIQUID"


VERDICT_PRECEDENCE: tuple[MonitorVerdict, ...] = (
    MonitorVerdict.FETCH_FAILED,
    MonitorVerdict.OVERPRICED_BLOCK,
    MonitorVerdict.DISCOUNT_ALERT,
    MonitorVerdict.ILLIQUID_OR_WIDE,
    MonitorVerdict.UNVERIFIED_INAV,
    MonitorVerdict.FAIR_LIQUID,
)


DEFAULT_MONITOR_UNIVERSE: Mapping[str, EtfCategory] = MappingProxyType(
    {
        "MON100": EtfCategory.OVERSEAS,
        "MAFANG": EtfCategory.OVERSEAS,
        "HNGSNGBEES": EtfCategory.OVERSEAS,
        "GOLDBEES": EtfCategory.PRECIOUS_METAL,
        "SILVERBEES": EtfCategory.PRECIOUS_METAL,
        "LIQUIDCASE": EtfCategory.FIXED_INCOME,
        "GILT5YBEES": EtfCategory.FIXED_INCOME,
        "NIFTYBEES": EtfCategory.INDIAN_EQUITY,
        "JUNIORBEES": EtfCategory.INDIAN_EQUITY,
    }
)


def sanitize_terminal_text(raw: object, *, max_len: int = 200) -> str:
    """Strip ANSI escape sequences and control chars from untrusted external text."""
    text = "" if raw is None else str(raw)
    no_ansi = _ANSI_RE.sub("", text)
    cleaned_chars = [ch if (ord(ch) >= 32 and ord(ch) != 127) else " " for ch in no_ansi]
    collapsed = " ".join("".join(cleaned_chars).split())
    return collapsed[:max_len]


def normalize_nse_etf_symbol(raw: object) -> str:
    """Validate and canonicalize an NSE ETF ticker symbol symmetrically."""
    if not isinstance(raw, str):
        raise MonitorValidationError(f"Expected symbol string, got {type(raw).__name__}")
    cleaned = raw.strip().upper()
    if cleaned.endswith(".NS"):
        cleaned = cleaned[:-3]
    elif cleaned.endswith("-EQ"):
        cleaned = cleaned[:-3]
    if cleaned.endswith((".NS", "-EQ")) or not _NSE_SYMBOL_RE.fullmatch(cleaned):
        raise MonitorValidationError(
            f"Invalid NSE symbol {raw!r}: must match ^[A-Z0-9&-]{'{1,20}'}$"
        )
    return cleaned


def classify_etf_category(symbol: str, asset_description: str = "") -> EtfCategory:
    """Map curated NSE symbols or asset descriptions into an EtfCategory."""
    canonical = normalize_nse_etf_symbol(symbol)
    if canonical in DEFAULT_MONITOR_UNIVERSE:
        return DEFAULT_MONITOR_UNIVERSE[canonical]

    desc = sanitize_terminal_text(asset_description, max_len=250).upper()
    if _PRECIOUS_METAL_RE.search(desc) and not any(x in desc for x in ("WORLD", "GLOBAL")):
        return EtfCategory.PRECIOUS_METAL

    if any(
        kw in desc
        for kw in (
            "LIQUID",
            "GILT",
            "G-SEC",
            "1D RATE",
            "DEBT",
            "BOND",
            "SDL",
            "TREASURY",
            "OVERNIGHT",
        )
    ):
        return EtfCategory.FIXED_INCOME

    if (
        "SENSEX" in desc
        or "S&P BSE" in desc
        or "BSE " in desc
        or "NIFTY" in desc
        or "MIDCAP" in desc
        or "SMALLCAP" in desc
        or "NEXT 50" in desc
        or "BANKEX" in desc
        or "BHARAT" in desc
    ) and not any(x in desc for x in ("NASDAQ", "NYSE", "FANG", "HANG SENG", "WORLD", "GLOBAL")):
        return EtfCategory.INDIAN_EQUITY

    if _OVERSEAS_SP_RE.search(desc) or any(
        kw in desc
        for kw in (
            "NASDAQ",
            "NYSE",
            "FANG",
            "HANG SENG",
            "GLOBAL",
            "WORLD",
            "MSCI",
            "US EQUITY",
            "CHINA",
            "JAPAN",
        )
    ):
        return EtfCategory.OVERSEAS

    if any(
        kw in desc
        for kw in (
            "SENSEX",
            "BANK",
            "PSU",
            "IT INDEX",
            "PHARMA",
            "AUTO",
            "MOMENTUM",
            "VALUE",
            "ALPHA",
        )
    ):
        return EtfCategory.INDIAN_EQUITY
    return EtfCategory.OTHER


def validate_optional_finite_float(
    val: object,
    name: str,
    *,
    strictly_positive: bool = False,
    non_negative: bool = False,
) -> float | None:
    """Validate optional float field rejecting bools, NaN, inf, and negative/zero violations."""
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise MonitorValidationError(f"{name} must be finite numeric, got {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise MonitorValidationError(f"{name} must be finite, got {val!r}")
    if strictly_positive and num <= 0.0:
        raise MonitorValidationError(f"{name} must be > 0, got {num!r}")
    if non_negative and num < 0.0:
        raise MonitorValidationError(f"{name} must be >= 0, got {num!r}")
    return num


def validate_optional_non_negative_int(val: object, name: str) -> int | None:
    """Validate optional integer count rejecting booleans and negative numbers."""
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise MonitorValidationError(f"{name} must be non-negative int, got {val!r}")
    return val


def validate_ist_datetime(ts: object, name: str) -> datetime:
    """Ensure timestamp is timezone-aware IST (+05:30)."""
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() != _IST_OFFSET:
        raise MonitorValidationError(f"{name} must be timezone-aware IST datetime, got {ts!r}")
    return ts


def validate_depth_contract(depth: MarketDepth | None) -> None:
    """Reject corrupted MarketDepth fields (bools, NaN, inf, or negative metrics)."""
    if depth is None:
        return
    validate_optional_finite_float(depth.best_bid, "depth.best_bid", strictly_positive=True)
    validate_optional_finite_float(depth.best_ask, "depth.best_ask", strictly_positive=True)
    validate_optional_finite_float(depth.spread_pct, "depth.spread_pct", non_negative=True)
    validate_optional_finite_float(
        depth.top5_ask_notional, "depth.top5_ask_notional", non_negative=True
    )


def _require_bounded_float(
    val: object,
    name: str,
    *,
    min_val: float,
    max_val: float,
    min_inclusive: bool = False,
    max_inclusive: bool = False,
) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise MonitorValidationError(f"{name} must be finite numeric, got {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise MonitorValidationError(f"{name} must be finite, got {val!r}")
    if (min_inclusive and num < min_val) or (not min_inclusive and num <= min_val):
        raise MonitorValidationError(f"{name} out of lower bound: {num!r}")
    if (max_inclusive and num > max_val) or (not max_inclusive and num >= max_val):
        raise MonitorValidationError(f"{name} out of upper bound: {num!r}")
    return num


@dataclass(frozen=True, slots=True)
class MonitorThresholds:
    """Validated alert and liquidity thresholds for ETF evaluation."""

    max_premium_pct: float = 0.025
    max_discount_pct: float = 0.025
    max_spread_pct: float = 0.0035
    order_size_inr: float = 20_000.0
    min_depth_multiple: float = 2.0
    min_turnover_inr: float = 50_000_000.0
    max_impact_cost_pct: float = 0.0025

    def __post_init__(self) -> None:
        _require_bounded_float(
            self.max_premium_pct, "max_premium_pct", min_val=0.0, max_val=10.0
        )
        _require_bounded_float(
            self.max_discount_pct, "max_discount_pct", min_val=0.0, max_val=1.0
        )
        _require_bounded_float(
            self.max_spread_pct, "max_spread_pct", min_val=0.0, max_val=1.0
        )
        _require_bounded_float(
            self.order_size_inr, "order_size_inr", min_val=0.0, max_val=1e12
        )
        _require_bounded_float(
            self.min_depth_multiple,
            "min_depth_multiple",
            min_val=1.0,
            max_val=1_000.0,
            min_inclusive=True,
            max_inclusive=True,
        )
        _require_bounded_float(
            self.min_turnover_inr,
            "min_turnover_inr",
            min_val=0.0,
            max_val=1e14,
            min_inclusive=True,
            max_inclusive=True,
        )
        _require_bounded_float(
            self.max_impact_cost_pct, "max_impact_cost_pct", min_val=0.0, max_val=1.0
        )


@dataclass(frozen=True, slots=True)
class EtfSnapshot:
    """Validated NSE ETF valuation and liquidity snapshot."""

    symbol: str
    asset_description: str
    category: EtfCategory
    ltp: float | None
    live_inav: float | None
    inav_status: INavStatus
    premium_pct: float | None
    t1_nav: float | None
    t1_nav_date: str | None
    t1_nav_premium_pct: float | None
    depth: MarketDepth | None
    impact_cost_pct: float | None
    daily_turnover_inr: float | None
    traded_volume: int | None
    exchange_timestamp_raw: str | None
    fetched_at_ist: datetime
    verdict: MonitorVerdict
    reasons: tuple[str, ...]
    error: str | None = None

    def __post_init__(self) -> None:
        normalize_nse_etf_symbol(self.symbol)
        validate_ist_datetime(self.fetched_at_ist, "fetched_at_ist")
        validate_optional_finite_float(self.ltp, "ltp", strictly_positive=True)
        validate_optional_finite_float(self.live_inav, "live_inav", strictly_positive=True)
        validate_optional_finite_float(self.premium_pct, "premium_pct")
        validate_optional_finite_float(self.t1_nav, "t1_nav", strictly_positive=True)
        validate_optional_finite_float(self.t1_nav_premium_pct, "t1_nav_premium_pct")
        validate_depth_contract(self.depth)
        validate_optional_finite_float(self.impact_cost_pct, "impact_cost_pct", non_negative=True)
        validate_optional_finite_float(
            self.daily_turnover_inr, "daily_turnover_inr", non_negative=True
        )
        validate_optional_non_negative_int(self.traded_volume, "traded_volume")


@dataclass(frozen=True, slots=True)
class MonitorReport:
    """Immutable batch monitor result across evaluated NSE ETF symbols."""

    fetched_at_ist: datetime
    snapshots: tuple[EtfSnapshot, ...]
    warnings: tuple[str, ...]
    mode: Literal["watchlist", "custom", "discover_top"]

    def __post_init__(self) -> None:
        validate_ist_datetime(self.fetched_at_ist, "fetched_at_ist")
