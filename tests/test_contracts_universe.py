"""Contract and canonical universe tests for prism_v2.market_data (Task 2)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from prism_v2.market_data.contracts import (
    IST,
    AssetClass,
    DepthLevel,
    HistoricalSeries,
    HistoryOrigin,
    INavSnapshot,
    INavSource,
    MarketDataError,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
    TaxCategory,
    UnknownSymbolError,
)
from prism_v2.market_data.universe import (
    get_active_instruments,
    get_default_target_weights,
    get_instrument,
    normalize_symbol,
)


def test_active_universe_has_six_sleeves_summing_to_one() -> None:
    active = get_active_instruments()
    weights = get_default_target_weights()

    assert len(active) == 6
    assert set(weights) == {
        "NIFTYBEES.NS",
        "JUNIORBEES.NS",
        "MON100.NS",
        "GOLDBEES.NS",
        "SILVERBEES.NS",
        "LIQUIDCASE.NS",
    }
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-9)
    assert weights["LIQUIDCASE.NS"] == pytest.approx(0.25)
    assert weights["NIFTYBEES.NS"] == pytest.approx(0.25)
    assert weights["JUNIORBEES.NS"] == pytest.approx(0.15)
    assert weights["MON100.NS"] == pytest.approx(0.15)
    assert weights["GOLDBEES.NS"] == pytest.approx(0.125)
    assert weights["SILVERBEES.NS"] == pytest.approx(0.075)


def test_gilt5ybees_and_tri_benchmarks_present_as_inactive_defaults() -> None:
    gilt = get_instrument("GILT5YBEES")
    n50 = get_instrument("NIFTY50_TRI")
    nn50 = get_instrument("NIFTY NEXT 50")

    assert gilt.symbol == "GILT5YBEES.NS"
    assert gilt.isin == "INF204KC1030"
    assert gilt.asset_class == AssetClass.FIXED_INCOME
    assert gilt.tax_category == TaxCategory.DEBT_50AA
    assert gilt.default_target_weight == 0.0
    assert gilt.is_active_default is False

    assert n50.asset_class == AssetClass.BENCHMARK_TRI
    assert n50.tax_category == TaxCategory.NONE
    assert nn50.symbol == "NIFTYNEXT50_TRI"


def test_symbol_normalization_and_unknown_symbol_error() -> None:
    assert normalize_symbol("niftybees") == "NIFTYBEES.NS"
    assert normalize_symbol("MON100-EQ") == "MON100.NS"
    assert normalize_symbol("liquidcase.ns") == "LIQUIDCASE.NS"

    with pytest.raises(UnknownSymbolError) as exc_info:
        get_instrument("FAKEETF.NS")
    assert isinstance(exc_info.value, MarketDataError)
    assert exc_info.value.code == "UNKNOWN_SYMBOL"


def test_quote_snapshot_has_no_v1_mock_or_fallback_attributes() -> None:
    snap = QuoteSnapshot(
        symbol="NIFTYBEES.NS",
        trading_symbol="NIFTYBEES-EQ",
        token="10576",
        ltp=275.5,
        timestamp_ist=datetime(2026, 12, 26, 10, 15, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
    )
    assert not hasattr(snap, "is_mock")
    assert not hasattr(snap, "is_fallback")
    assert snap.source == QuoteSource.ANGEL_ONE_LIVE


def test_quote_and_inav_require_timezone_aware_ist_timestamps() -> None:
    with pytest.raises(ValueError, match="timezone"):
        QuoteSnapshot(
            symbol="NIFTYBEES.NS",
            trading_symbol="NIFTYBEES-EQ",
            token="10576",
            ltp=275.5,
            timestamp_ist=datetime(2026, 12, 26, 10, 15),
            source=QuoteSource.ANGEL_ONE_LIVE,
        )

    with pytest.raises(ValueError, match="IST"):
        QuoteSnapshot(
            symbol="NIFTYBEES.NS",
            trading_symbol="NIFTYBEES-EQ",
            token="10576",
            ltp=275.5,
            timestamp_ist=datetime(2026, 12, 26, 10, 15, tzinfo=ZoneInfo("UTC")),
            source=QuoteSource.ANGEL_ONE_LIVE,
        )

    with pytest.raises(ValueError, match="ANGEL_ONE_LIVE"):
        QuoteSnapshot(
            symbol="NIFTYBEES.NS",
            trading_symbol="NIFTYBEES-EQ",
            token="10576",
            ltp=None,
            timestamp_ist=datetime(2026, 12, 26, 10, 15, tzinfo=IST),
            source=QuoteSource.ANGEL_ONE_LIVE,
        )

    inav = INavSnapshot(
        symbol="MON100.NS",
        inav=None,
        timestamp_ist=None,
        source=INavSource.UNAVAILABLE,
        error="timeout",
    )
    assert inav.inav is None
    assert inav.source == INavSource.UNAVAILABLE

    with pytest.raises(ValueError, match="IST"):
        INavSnapshot(
            symbol="MON100.NS",
            inav=180.0,
            timestamp_ist=datetime(2026, 12, 26, 10, 15, tzinfo=ZoneInfo("UTC")),
            source=INavSource.MOTILAL_LIVE,
        )


def test_universe_is_immutable_and_rejects_nan_or_negative_weights() -> None:
    from typing import Any, cast

    from prism_v2.market_data.contracts import InstrumentSpec
    from prism_v2.market_data.universe import PRISM_UNIVERSE, validate_universe_weights

    with pytest.raises(TypeError):
        cast(dict[str, Any], PRISM_UNIVERSE)["FAKE"] = PRISM_UNIVERSE["NIFTYBEES.NS"]

    bad_neg = [
        InstrumentSpec(
            symbol="A",
            trading_symbol="A-EQ",
            nse_symbol="A",
            isin="1",
            token="1",
            alt_tokens=(),
            exchange="NSE",
            asset_class=AssetClass.EQUITY,
            tax_category=TaxCategory.EQUITY_112A,
            default_target_weight=-0.5,
            is_active_default=True,
            description="neg",
        ),
        InstrumentSpec(
            symbol="B",
            trading_symbol="B-EQ",
            nse_symbol="B",
            isin="2",
            token="2",
            alt_tokens=(),
            exchange="NSE",
            asset_class=AssetClass.EQUITY,
            tax_category=TaxCategory.EQUITY_112A,
            default_target_weight=1.5,
            is_active_default=True,
            description="over",
        ),
    ]
    with pytest.raises(ValueError):
        validate_universe_weights(bad_neg)

    bad_nan = [
        InstrumentSpec(
            symbol="C",
            trading_symbol="C-EQ",
            nse_symbol="C",
            isin="3",
            token="3",
            alt_tokens=(),
            exchange="NSE",
            asset_class=AssetClass.EQUITY,
            tax_category=TaxCategory.EQUITY_112A,
            default_target_weight=float("nan"),
            is_active_default=True,
            description="nan",
        ),
    ]
    with pytest.raises(ValueError):
        validate_universe_weights(bad_nan)


def test_market_depth_computes_spread_and_rejects_crossed_or_empty_books() -> None:
    depth = MarketDepth.from_levels(
        bids=[DepthLevel(price=100.0, quantity=500, orders=3)],
        asks=[
            DepthLevel(price=100.2, quantity=200, orders=2),
            DepthLevel(price=100.4, quantity=300, orders=1),
        ],
    )
    assert depth.best_bid == pytest.approx(100.0)
    assert depth.best_ask == pytest.approx(100.2)
    assert depth.spread_pct == pytest.approx(0.2 / 100.1)
    assert depth.top5_ask_notional == pytest.approx(100.2 * 200 + 100.4 * 300)

    crossed = MarketDepth.from_levels(
        bids=[DepthLevel(price=101.0, quantity=10, orders=1)],
        asks=[DepthLevel(price=100.5, quantity=10, orders=1)],
    )
    assert crossed.spread_pct is None
    assert crossed.top5_ask_notional == 0.0

    one_sided_ask = MarketDepth.from_levels(
        bids=[],
        asks=[DepthLevel(price=100.5, quantity=20, orders=1)],
    )
    assert one_sided_ask.spread_pct is None
    assert one_sided_ask.top5_ask_notional == pytest.approx(2010.0)

    empty = MarketDepth.from_levels(bids=[], asks=[])
    assert empty.best_bid is None
    assert empty.best_ask is None
    assert empty.spread_pct is None


def test_historical_series_rejects_empty_and_non_midnight_bars() -> None:
    empty_df = pd.DataFrame(
        columns=["Open", "High", "Low", "Close", "Volume"],
        index=pd.DatetimeIndex([], name="Date"),
    )
    with pytest.raises(ValueError, match="empty"):
        HistoricalSeries(
            symbol="NIFTYBEES.NS",
            bars=empty_df,
            origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
        )

    non_midnight = pd.DataFrame(
        {"Open": [10.0], "High": [11.0], "Low": [9.0], "Close": [10.5], "Volume": [100.0]},
        index=pd.to_datetime(["2024-01-01 09:15:00"]),
    )
    with pytest.raises(ValueError, match="midnight"):
        HistoricalSeries(
            symbol="NIFTYBEES.NS",
            bars=non_midnight,
            origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
        )


def test_historical_series_enforces_naive_index_and_proxy_metadata() -> None:
    naive_idx = pd.to_datetime(["2024-01-01", "2024-01-02"])
    df_ok = pd.DataFrame(
        {
            "Open": [100.0, 100.5],
            "High": [101.0, 101.5],
            "Low": [99.5, 100.0],
            "Close": [100.5, 101.0],
            "Volume": [1000.0, 1200.0],
        },
        index=naive_idx,
    )

    series = HistoricalSeries(
        symbol="LIQUIDCASE.NS",
        bars=df_ok,
        origin=HistoryOrigin.PROXY_HISTORY,
        proxy_start=date(2024, 1, 1),
        proxy_end=date(2024, 1, 2),
        proxy_methodology="Nifty 1D Rate Index less 0.25% TER",
    )
    assert isinstance(series.bars.index, pd.DatetimeIndex)
    assert series.bars.index.tz is None

    aware_idx = pd.to_datetime(["2024-01-01", "2024-01-02"]).tz_localize(ZoneInfo("Asia/Kolkata"))
    df_aware = df_ok.copy()
    df_aware.index = aware_idx
    with pytest.raises(ValueError, match="timezone-naive"):
        HistoricalSeries(
            symbol="NIFTYBEES.NS",
            bars=df_aware,
            origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
        )

    with pytest.raises(ValueError, match="proxy_methodology"):
        HistoricalSeries(
            symbol="LIQUIDCASE.NS",
            bars=df_ok,
            origin=HistoryOrigin.PROXY_HISTORY,
            proxy_start=date(2024, 1, 1),
            proxy_end=date(2024, 1, 2),
            proxy_methodology=None,
        )
