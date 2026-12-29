"""Unit tests for split-adjusted ETF history and backward-chained proxies (Task 7)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pandas as pd
import pytest

from prism_v2.market_data.contracts import HistoricalFetchError, HistoryOrigin
from prism_v2.market_data.tri_history import (
    HistoricalDataStore,
    bridge_index_outage_gaps,
    build_backward_chained_proxy,
    compute_inr_silver_proxy,
    import_rbi_rate_csv,
    repair_yfinance_double_divided_splits,
    validate_split_continuity,
)


def _make_ohlcv(dates: list[str], closes: list[float]) -> pd.DataFrame:
    idx = pd.to_datetime(dates)
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c * 1.01 for c in closes],
            "Low": [c * 0.99 for c in closes],
            "Close": closes,
            "Volume": [10000.0] * len(closes),
        },
        index=idx,
    )


def test_split_continuity_guard_catches_symmetric_split_jumps() -> None:
    ok = _make_ohlcv(["2024-01-01", "2024-01-02", "2024-01-03"], [100.0, 102.0, 98.0])
    validate_split_continuity(ok, "NIFTYBEES.NS")

    # 2:1 unadjusted split drop (-50%) -> caught by ret <= -0.45
    split_2_for_1 = _make_ohlcv(["2024-01-01", "2024-01-02"], [200.0, 100.0])
    with pytest.raises(HistoricalFetchError, match="split"):
        validate_split_continuity(split_2_for_1, "NIFTYBEES.NS")

    # Reverse split / 2x unadjusted jump (+100%) -> caught by ret >= 0.80
    reverse_split = _make_ohlcv(["2024-01-01", "2024-01-02"], [100.0, 185.0])
    with pytest.raises(HistoricalFetchError, match="split"):
        validate_split_continuity(reverse_split, "GOLDBEES.NS")


def test_backward_chained_proxy_eliminates_seam_jump_and_applies_ter() -> None:
    # Live SILVERBEES starts on 2022-02-24 at ₹62.50/unit
    live_bars = _make_ohlcv(["2022-02-24", "2022-02-25"], [62.50, 63.10])

    # Proxy raw in COMEX USD/oz * USD/INR (~1900 INR/oz, completely different unit scale!)
    silver_usd = _make_ohlcv(
        ["2022-02-22", "2022-02-23", "2022-02-24"],
        [24.00, 24.48, 24.9696],  # +2.0% each day
    )
    usdinr = _make_ohlcv(
        ["2022-02-22", "2022-02-23", "2022-02-24"],
        [75.0, 75.0, 75.0],
    )
    inr_silver_proxy = compute_inr_silver_proxy(silver_usd, usdinr)

    stitched = build_backward_chained_proxy(
        symbol="SILVERBEES.NS",
        live_bars=live_bars,
        proxy_bars=inr_silver_proxy,
        annual_ter=0.0,
        methodology="COMEX SI=F * USD/INR backward return-chained from SILVERBEES launch",
    )

    assert stitched.origin == HistoryOrigin.PROXY_HISTORY
    assert stitched.proxy_start == date(2022, 2, 22)
    assert stitched.proxy_end == date(2022, 2, 23)
    assert isinstance(stitched.bars.index, pd.DatetimeIndex)
    assert stitched.bars.index.tz is None
    assert len(stitched.bars) == 4
    # Seam return from 2022-02-23 -> 2022-02-24 matches +2.0% exactly (no scaling jump!)
    seam_ret = (
        float(stitched.bars.loc[pd.Timestamp("2022-02-24"), "Close"])
        / float(stitched.bars.loc[pd.Timestamp("2022-02-23"), "Close"])
        - 1.0
    )
    assert seam_ret == pytest.approx(0.02, rel=1e-6)
    assert float(stitched.bars.loc[pd.Timestamp("2022-02-24"), "Close"]) == pytest.approx(62.50)


def test_fixed_income_proxy_deducts_ter_and_store_distinguishes_live_vs_proxy(
    tmp_path: Path,
) -> None:
    # Live LIQUIDCASE starts 2024-02-01 at ₹100.00
    def fake_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        if symbol == "LIQUIDCASE.NS":
            return _make_ohlcv(["2024-02-01", "2024-02-02"], [100.00, 100.02])
        if symbol == "NIFTYBEES.NS":
            return _make_ohlcv(["2024-01-01", "2024-02-02"], [240.00, 245.00])
        raise AssertionError(f"Unexpected yf symbol {symbol}")

    # Cache Nifty 1D Rate Index CSV (rising 10% over 365.25 days or exact 1-day test)
    rate_csv = tmp_path / "nifty_1d_rate.csv"
    rate_csv.write_text(
        "Date,Close\n2023-02-01,2000.0\n2024-02-01,2140.0\n",
        encoding="utf-8",
    )

    store = HistoricalDataStore(
        cache_dir=tmp_path / "cache",
        yf_fetcher=fake_yf,
        index_csv_overrides={"Nifty 1D Rate Index": rate_csv},
    )

    live_only = store.get_series(
        "LIQUIDCASE",
        mode="live_only",
        start_date=date(2023, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert live_only.origin == HistoryOrigin.EXCHANGE_LIVE_ETF
    assert live_only.proxy_start is None
    assert live_only.proxy_end is None
    assert len(live_only.bars) == 2

    proxied = store.get_series(
        "LIQUIDCASE",
        mode="proxy_extended_2011",
        start_date=date(2023, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert proxied.origin == HistoryOrigin.PROXY_HISTORY
    assert proxied.proxy_start == date(2023, 2, 1)
    assert proxied.proxy_end == date(2023, 2, 1)
    assert proxied.proxy_methodology is not None
    assert "Nifty 1D Rate Index" in proxied.proxy_methodology
    assert "0.25%" in proxied.proxy_methodology

    # Gross 1-year return = +7.00%, minus 0.25% TER = +6.75% net -> 100 / 1.0675
    prev_close = float(proxied.bars.loc[pd.Timestamp("2023-02-01"), "Close"])
    expected_net = 100.00 / (1.0 + (0.07 - 0.0025))
    assert prev_close == pytest.approx(expected_net, rel=1e-4)

    # Non-proxied NIFTYBEES stays EXCHANGE_LIVE_ETF even under proxy_extended_2011
    nb = store.get_series(
        "NIFTYBEES",
        mode="proxy_extended_2011",
        start_date=date(2024, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert nb.origin == HistoryOrigin.EXCHANGE_LIVE_ETF


def test_rbi_rate_csv_secondary_fallback_parser(tmp_path: Path) -> None:
    rbi_csv = tmp_path / "rbi_rates.csv"
    rbi_csv.write_text(
        "Date,RatePct\n2023-01-01,6.00\n2023-07-02,6.50\n2024-01-01,6.50\n",
        encoding="utf-8",
    )
    df = import_rbi_rate_csv(rbi_csv)
    assert isinstance(df.index, pd.DatetimeIndex)
    assert df.index.tz is None
    assert float(df["Close"].iloc[0]) == pytest.approx(100.0)
    assert float(df["Close"].iloc[-1]) > 106.0


def test_store_gilt_silver_rbi_fallback_and_universe_history(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    rbi_csv = tmp_path / "rbi.csv"
    rbi_csv.write_text(
        "Date,RatePct\n2023-01-01,6.25\n2024-01-01,6.50\n2024-02-01,6.50\n",
        encoding="utf-8",
    )
    gilt_csv = tmp_path / "gilt5y.csv"
    gilt_csv.write_text(
        "Date,Close\n2020-07-01,4000.0\n2021-07-01,4200.0\n",
        encoding="utf-8",
    )
    n50_csv = tmp_path / "n50_tri.csv"
    n50_csv.write_text("Date,TotalReturnsIndex\n2024-01-01,28000.0\n2024-02-02,28500.0\n")
    nn50_csv = tmp_path / "nn50_tri.csv"
    nn50_csv.write_text("Date,TotalReturnsIndex\n2024-01-01,64000.0\n2024-02-02,65000.0\n")

    def fake_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        mapping = {
            "NIFTYBEES.NS": _make_ohlcv(
                ["2011-01-01", "2016-01-01", "2020-01-01", "2024-02-02"],
                [50.0, 82.0, 140.0, 245.0],
            ),
            "JUNIORBEES.NS": _make_ohlcv(
                ["2011-01-01", "2016-01-01", "2020-01-01", "2024-02-02"],
                [100.0, 175.0, 310.0, 520.0],
            ),
            "MON100.NS": _make_ohlcv(
                ["2011-01-01", "2016-01-01", "2020-01-01", "2024-02-02"],
                [20.0, 35.0, 62.0, 108.0],
            ),
            "GOLDBEES.NS": _make_ohlcv(
                ["2011-01-01", "2016-01-01", "2020-01-01", "2024-02-02"],
                [25.0, 32.0, 42.0, 55.0],
            ),
            "SILVERBEES.NS": _make_ohlcv(["2022-02-24", "2024-02-02"], [62.5, 74.0]),
            "LIQUIDCASE.NS": _make_ohlcv(["2024-02-01", "2024-02-02"], [100.0, 100.02]),
            "GILT5YBEES.NS": _make_ohlcv(["2021-07-01", "2024-02-02"], [50.0, 56.0]),
            "SI=F": _make_ohlcv(["2021-02-24", "2022-02-24"], [26.0, 24.5]),
            "INR=X": _make_ohlcv(["2021-02-24", "2022-02-24"], [73.0, 75.0]),
        }
        return mapping[symbol]

    offline_http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(503)))
    request.addfinalizer(offline_http.close)
    store = HistoricalDataStore(
        cache_dir=tmp_path / "cache",
        yf_fetcher=fake_yf,
        http_client=offline_http,
        index_csv_overrides={
            "Nifty 5 yr Benchmark G-Sec": gilt_csv,
            "NIFTY 50": n50_csv,
            "NIFTY NEXT 50": nn50_csv,
        },
        rbi_rate_csv=rbi_csv,
    )

    gilt_series = store.get_series(
        "GILT5YBEES",
        mode="proxy_extended_2011",
        start_date=date(2020, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert gilt_series.origin == HistoryOrigin.PROXY_HISTORY
    assert "0.10%" in (gilt_series.proxy_methodology or "")
    expected_gilt_prev = 50.0 / (1.0 + (0.05 - 0.0010))
    assert float(gilt_series.bars.loc[pd.Timestamp("2020-07-01"), "Close"]) == pytest.approx(
        expected_gilt_prev, rel=1e-4
    )

    # LIQUIDCASE uses secondary RBI rate CSV when offline httpx fails on Nifty 1D Rate Index
    liq_series = store.get_series(
        "LIQUIDCASE",
        mode="proxy_extended_2011",
        start_date=date(2022, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert liq_series.origin == HistoryOrigin.PROXY_HISTORY
    assert "RBI rate CSV" in (liq_series.proxy_methodology or "")

    # Full universe fetch returns 6 active sleeves + 2 TRI benchmarks
    bundle = store.get_universe_history(
        mode="proxy_extended_2011",
        start_date=date(2020, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert set(bundle) == {
        "NIFTYBEES.NS",
        "JUNIORBEES.NS",
        "MON100.NS",
        "GOLDBEES.NS",
        "SILVERBEES.NS",
        "LIQUIDCASE.NS",
        "NIFTY50_TRI",
        "NIFTYNEXT50_TRI",
    }
    assert bundle["SILVERBEES.NS"].origin == HistoryOrigin.PROXY_HISTORY
    assert bundle["NIFTY50_TRI"].origin == HistoryOrigin.EXCHANGE_OFFICIAL_TRI


def test_comma_csv_values_pre_listing_window_and_rbi_business_day_expansion(
    tmp_path: Path,
) -> None:
    from prism_v2.market_data.tri_history import import_index_csv

    comma_csv = tmp_path / "comma_tri.csv"
    comma_csv.write_text(
        'Date,TotalReturnsIndex\n2023-12-29,"998.50"\n2024-01-01,"1,002.50"\n',
        encoding="utf-8",
    )
    imported = import_index_csv(comma_csv, "NIFTY50_TRI")
    assert len(imported.bars) == 2
    assert float(imported.bars["Close"].iloc[-1]) == pytest.approx(1002.50)

    # Sparse RBI policy dates expand onto business days
    rbi_csv = tmp_path / "rbi_sparse.csv"
    rbi_csv.write_text("Date,RatePct\n2023-01-02,6.00\n2023-01-06,6.50\n", encoding="utf-8")
    rbi_df = import_rbi_rate_csv(rbi_csv)
    assert len(rbi_df) == 5  # Mon Jan 2 .. Fri Jan 6

    # Proxy-extended window ending BEFORE ETF launch (e.g. 2015..2023 for 2024 LIQUIDCASE)
    def fake_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        if symbol == "LIQUIDCASE.NS" and end >= date(2024, 2, 1):
            return _make_ohlcv(["2024-02-01", "2024-02-02"], [100.0, 100.02])
        raise HistoricalFetchError("No data before listing")

    rate_csv = tmp_path / "nifty_1d_pre.csv"
    rate_csv.write_text(
        "Date,Close\n2022-01-03,1900.0\n2023-12-29,2100.0\n2024-02-01,2115.0\n",
        encoding="utf-8",
    )
    cache_dir = tmp_path / "cache"
    store = HistoricalDataStore(
        cache_dir=cache_dir,
        yf_fetcher=fake_yf,
        index_csv_overrides={"Nifty 1D Rate Index": rate_csv},
    )
    pre_only = store.get_series(
        "LIQUIDCASE",
        mode="proxy_extended_2011",
        start_date=date(2022, 1, 3),
        end_date=date(2023, 12, 29),
    )
    assert pre_only.origin == HistoryOrigin.PROXY_HISTORY
    assert pre_only.bars.index[-1] <= pd.Timestamp("2023-12-29")
    assert any(cache_dir.glob("*.csv"))


def test_missing_live_start_bridges_return_without_zero_flattening() -> None:
    live_bars = _make_ohlcv(["2022-02-24", "2022-02-25"], [62.50, 63.00])
    # Proxy missing 2022-02-24 (e.g., holiday), has 2022-02-22 -> 2022-02-26 (+4% over 4 days)
    proxy_bars = _make_ohlcv(["2022-02-22", "2022-02-26"], [100.0, 104.0])
    stitched = build_backward_chained_proxy(
        symbol="SILVERBEES.NS",
        live_bars=live_bars,
        proxy_bars=proxy_bars,
        annual_ter=0.0,
        methodology="Interpolated bridge test",
    )
    # 2022-02-22 -> 2022-02-24 is 2/4 of 4-day +4% move -> sqrt(1.04) - 1, not 0%
    p_22 = float(stitched.bars.loc[pd.Timestamp("2022-02-22"), "Close"])
    expected_p_22 = 62.50 / (104.0 / 100.0) ** 0.5
    assert p_22 == pytest.approx(expected_p_22, rel=1e-4)


def test_repair_yfinance_double_divided_splits_fixes_exdate_glitch_only() -> None:
    dates = pd.to_datetime(["2019-12-18", "2019-12-19", "2019-12-20", "2019-12-23"])
    glitched = pd.DataFrame(
        {
            "Open": [129.00, 12.92, 13.49, 131.20],
            "High": [129.50, 13.05, 13.55, 131.50],
            "Low": [128.50, 12.88, 13.00, 129.50],
            "Close": [129.25, 13.02, 13.034, 129.93],
            "Volume": [1000.0, 2000.0, 2000.0, 1500.0],
            "Stock Splits": [0.0, 10.0, 0.0, 0.0],
        },
        index=dates,
    )
    repaired = repair_yfinance_double_divided_splits(glitched)
    validate_split_continuity(repaired, "NIFTYBEES.NS")
    assert float(repaired.loc[pd.Timestamp("2019-12-19"), "Close"]) == pytest.approx(130.20)
    assert float(repaired.loc[pd.Timestamp("2019-12-20"), "Close"]) == pytest.approx(130.34)

    # True unadjusted split that does NOT snap back stays broken & fails validate_split_continuity!
    permanent_unadjusted = pd.DataFrame(
        {
            "Open": [1290.0, 129.2, 130.0, 131.0],
            "High": [1295.0, 130.5, 131.0, 132.0],
            "Low": [1285.0, 128.8, 129.0, 130.0],
            "Close": [1292.5, 130.2, 130.34, 129.93],
            "Volume": [1000.0, 2000.0, 2000.0, 1500.0],
            "Stock Splits": [0.0, 10.0, 0.0, 0.0],
        },
        index=dates,
    )
    untouched = repair_yfinance_double_divided_splits(permanent_unadjusted)
    with pytest.raises(HistoricalFetchError, match="split"):
        validate_split_continuity(untouched, "NIFTYBEES.NS")


def test_bridge_index_outage_gaps_restores_covid_hole_and_spares_sparse_inputs(
    tmp_path: Path,
) -> None:
    # 1. Sparse (<20 rows) inputs with wide gaps must stay completely untouched
    sparse = _make_ohlcv(
        ["2020-01-01", "2020-01-02", "2020-06-01", "2020-06-02"],
        [100.0, 100.02, 102.0, 102.02],
    )
    unchanged, filled_sparse = bridge_index_outage_gaps(sparse, min_gap_days=10)
    assert filled_sparse == 0
    assert len(unchanged) == 4

    # 2. Realistic daily series (>=20 rows) with a 199-day COVID outage restores missing dates
    all_bdays = pd.bdate_range("2020-01-01", "2020-09-30")
    ref_closes = [12_000.0 + i for i in range(len(all_bdays))]
    ref_df = _make_ohlcv([ts.strftime("%Y-%m-%d") for ts in all_bdays], ref_closes)

    outage_mask = (all_bdays > pd.Timestamp("2020-01-27")) & (
        all_bdays < pd.Timestamp("2020-08-13")
    )
    pub_bdays = all_bdays[~outage_mask]
    start_ts = pub_bdays[0]
    pub_vals = [1800.0 * (1.04 ** ((ts - start_ts).days / 365.25)) for ts in pub_bdays]
    pub_df = _make_ohlcv([ts.strftime("%Y-%m-%d") for ts in pub_bdays], pub_vals)

    repaired, filled_cnt = bridge_index_outage_gaps(
        pub_df,
        reference_index=pd.DatetimeIndex(ref_df.index),
        min_gap_days=10,
    )
    expected_gap_cnt = int(outage_mask.sum())
    assert filled_cnt == expected_gap_cnt
    assert len(repaired) == len(all_bdays)
    # Exact geometric endpoint accrual across bridged outage & exact published closes preserved
    assert float(repaired.loc[pd.Timestamp("2020-01-27"), "Close"]) == pytest.approx(
        float(pub_df.loc[pd.Timestamp("2020-01-27"), "Close"]), rel=1e-12
    )
    mid_ts = pd.Timestamp("2020-05-04")
    expected_mid = 1800.0 * (1.04 ** ((mid_ts - start_ts).days / 365.25))
    assert float(repaired.loc[mid_ts, "Close"]) == pytest.approx(expected_mid, rel=1e-9)

    # 3. HistoricalDataStore._build_liquidcase_proxy bridges NSE gap automatically vs NIFTY 50
    rate_csv = tmp_path / "nifty_1d_outage.csv"
    rate_rows = ["Date,Close"] + [
        f"{ts.strftime('%Y-%m-%d')},{val:.6f}" for ts, val in zip(pub_bdays, pub_vals, strict=True)
    ]
    rate_rows.append("2024-02-01,2100.000000")
    rate_csv.write_text("\n".join(rate_rows) + "\n", encoding="utf-8")

    n50_csv = tmp_path / "nifty50_ref.csv"
    n50_rows = ["Date,TotalReturnsIndex"] + [
        f"{ts.strftime('%Y-%m-%d')},{val:.2f}"
        for ts, val in zip(all_bdays, ref_closes, strict=True)
    ]
    n50_rows.append("2024-02-01,25000.00")
    n50_csv.write_text("\n".join(n50_rows) + "\n", encoding="utf-8")

    def fake_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        if symbol == "LIQUIDCASE.NS":
            return _make_ohlcv(["2024-02-01", "2024-02-02"], [100.0, 100.02])
        raise HistoricalFetchError("Unused")

    store = HistoricalDataStore(
        cache_dir=tmp_path / "cache",
        yf_fetcher=fake_yf,
        index_csv_overrides={"Nifty 1D Rate Index": rate_csv, "NIFTY 50": n50_csv},
    )
    stitched = store.get_series(
        "LIQUIDCASE.NS",
        mode="proxy_extended_2011",
        start_date=date(2020, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert stitched.origin == HistoryOrigin.PROXY_HISTORY
    assert mid_ts in stitched.bars.index
    assert "bridged" in (stitched.proxy_methodology or "").lower()

    # 4. Validate min_gap_days, no-gap fast-path, reference_index=None, cache, and bdate fallback
    with pytest.raises(ValueError, match="min_gap_days"):
        bridge_index_outage_gaps(pub_df, min_gap_days=0)

    clean_series, zero_filled = bridge_index_outage_gaps(repaired, min_gap_days=10)
    assert zero_filled == 0
    assert len(clean_series) == len(repaired)

    # Empty fill when reference_index only covers dates outside outage
    outside_ref = pd.DatetimeIndex(pub_df.index)
    still_same, zero_new = bridge_index_outage_gaps(
        pub_df, reference_index=outside_ref, min_gap_days=10
    )
    assert zero_new == 0
    assert len(still_same) == len(pub_df)

    # reference_index=None bridges via business dates
    bdate_repaired, bdate_cnt = bridge_index_outage_gaps(pub_df, min_gap_days=10)
    assert bdate_cnt == expected_gap_cnt
    assert mid_ts in bdate_repaired.index

    # Cached idx_NIFTY_50_*.csv discovery (no NIFTY 50 override needed)
    cache_dir_2 = tmp_path / "cache_with_n50"
    cache_dir_2.mkdir(parents=True, exist_ok=True)
    cached_n50_df = ref_df.copy()
    cached_n50_df.loc[pd.Timestamp("2024-02-01")] = [25000.0, 25000.0, 25000.0, 25000.0, 0.0]
    cached_n50_df.to_csv(cache_dir_2 / "idx_NIFTY_50_2020-01-01_2024-02-10.csv", index_label="Date")
    store_cached_n50 = HistoricalDataStore(
        cache_dir=cache_dir_2,
        yf_fetcher=fake_yf,
        index_csv_overrides={"Nifty 1D Rate Index": rate_csv},
    )
    stitched_cached = store_cached_n50.get_series(
        "LIQUIDCASE.NS",
        mode="proxy_extended_2011",
        start_date=date(2020, 1, 1),
        end_date=date(2024, 2, 2),
    )
    assert mid_ts in stitched_cached.bars.index

    # Offline fallback when no NIFTY 50 cache/override exists and HTTP fails -> bdate_range
    offline_client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(503, text="offline"))
    )
    try:
        store_bdate = HistoricalDataStore(
            cache_dir=tmp_path / "cache_no_n50",
            yf_fetcher=fake_yf,
            http_client=offline_client,
            index_csv_overrides={"Nifty 1D Rate Index": rate_csv},
        )
        stitched_bdate = store_bdate.get_series(
            "LIQUIDCASE.NS",
            mode="proxy_extended_2011",
            start_date=date(2020, 1, 1),
            end_date=date(2024, 2, 2),
        )
        assert mid_ts in stitched_bdate.bars.index
    finally:
        offline_client.close()


def test_intraday_market_hours_strips_unclosed_bar_and_skips_incomplete_disk_cache(
    tmp_path: Path,
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    yf_calls: list[tuple[date, date]] = []

    def fake_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        yf_calls.append((start, end))
        if end >= date(2026, 12, 28):
            return _make_ohlcv(
                ["2026-12-23", "2026-12-24", "2026-12-28"],
                [290.38, 288.53, 288.05],
            )
        return _make_ohlcv(["2026-12-23", "2026-12-24"], [290.38, 288.53])

    cache_dir = tmp_path / "cache"
    store_intraday = HistoricalDataStore(
        cache_dir=cache_dir,
        yf_fetcher=fake_yf,
        now_fn=lambda: datetime(2026, 12, 28, 10, 15, tzinfo=ist),
    )

    # 1. Explicit today's end_date before 15:35 IST strips unclosed bar & refuses to cache it
    explicit_today = store_intraday.get_series(
        "NIFTYBEES",
        mode="live_only",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 28),
    )
    assert explicit_today.bars.index[-1] == pd.Timestamp("2026-12-24")
    assert not (cache_dir / "etf_NIFTYBEES.NS_2026-12-01_2026-12-28.csv").exists()

    # 2. Default end_date=None before 15:35 IST resolves to completed previous day cleanly
    default_today = store_intraday.get_series(
        "NIFTYBEES",
        mode="live_only",
        start_date=date(2026, 12, 1),
    )
    assert default_today.bars.index[-1] == pd.Timestamp("2026-12-24")
    assert not (cache_dir / "etf_NIFTYBEES.NS_2026-12-01_2026-12-28.csv").exists()

    # 3. Pre-existing poisoned cache file dated 2026-12-28 must still drop today's unclosed bar
    cache_dir.mkdir(parents=True, exist_ok=True)
    poisoned_path = cache_dir / "etf_NIFTYBEES.NS_2026-12-01_2026-12-28.csv"
    _make_ohlcv(
        ["2026-12-23", "2026-12-24", "2026-12-28"], [290.38, 288.53, 288.05]
    ).to_csv(poisoned_path, index_label="Date")
    from_poisoned = store_intraday.get_series(
        "NIFTYBEES",
        mode="live_only",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 28),
    )
    assert from_poisoned.bars.index[-1] == pd.Timestamp("2026-12-24")

    # 4. After 15:35 IST close, today's EOD close IS kept and cached cleanly
    poisoned_path.unlink()
    store_post_close = HistoricalDataStore(
        cache_dir=cache_dir,
        yf_fetcher=fake_yf,
        now_fn=lambda: datetime(2026, 12, 28, 16, 0, tzinfo=ist),
    )
    closed_today = store_post_close.get_series(
        "NIFTYBEES",
        mode="live_only",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 28),
    )
    assert closed_today.bars.index[-1] == pd.Timestamp("2026-12-28")
    assert poisoned_path.exists()
    assert len(yf_calls) == 3

    # 5. Future end_date after close (> today_ist) does not persist an incomplete cache file
    future_s = store_post_close.get_series(
        "NIFTYBEES",
        mode="live_only",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 31),
    )
    assert future_s.bars.index[-1] == pd.Timestamp("2026-12-28")
    assert not (cache_dir / "etf_NIFTYBEES.NS_2026-12-01_2026-12-31.csv").exists()

    # 6. start_date == today_ist with end_date=None before 15:35 IST raises HistoricalFetchError
    with pytest.raises(HistoricalFetchError):
        store_intraday.get_series("NIFTYBEES", start_date=date(2026, 12, 28))

    # 7. _load_live_etf_for_proxy_anchor strips unclosed today_ist & skips future-cache leaks
    anchor_calls = [0]

    def anchor_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        anchor_calls[0] += 1
        return _make_ohlcv(
            ["2024-02-01", "2026-12-24", "2026-12-28"],
            [100.0, 117.66, 117.68],
        )

    rate_pre_csv = tmp_path / "rate_pre.csv"
    rate_pre_csv.write_text(
        "Date,Close\n2023-01-02,2000.0\n2024-02-01,2100.0\n",
        encoding="utf-8",
    )
    store_anchor = HistoricalDataStore(
        cache_dir=tmp_path / "cache_anchor",
        yf_fetcher=anchor_yf,
        index_csv_overrides={"Nifty 1D Rate Index": rate_pre_csv},
        now_fn=lambda: datetime(2026, 12, 28, 10, 15, tzinfo=ist),
    )
    pre_liq = store_anchor.get_series(
        "LIQUIDCASE",
        mode="proxy_extended_2011",
        start_date=date(2023, 1, 2),
        end_date=date(2023, 12, 29),
    )
    assert pre_liq.origin == HistoryOrigin.PROXY_HISTORY
    assert anchor_calls[0] == 2
    anchor_cache = tmp_path / "cache_anchor" / "etf_LIQUIDCASE.NS_2023-01-02_2026-12-27.csv"
    assert anchor_cache.exists()
    cached_df = pd.read_csv(anchor_cache, index_col=0, parse_dates=True)
    assert pd.Timestamp("2026-12-28") not in cached_df.index

    # 8. Split discontinuity inside proxy_extended_2011 fails immediately without redundant refetch
    split_calls = [0]

    def split_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        split_calls[0] += 1
        return _make_ohlcv(["2024-01-01", "2024-01-02"], [200.0, 90.0])

    store_split = HistoricalDataStore(
        cache_dir=tmp_path / "cache_split",
        yf_fetcher=split_yf,
        now_fn=lambda: datetime(2026, 12, 28, 16, 0, tzinfo=ist),
    )
    with pytest.raises(HistoricalFetchError, match="split"):
        store_split.get_series(
            "NIFTYBEES",
            mode="proxy_extended_2011",
            start_date=date(2023, 1, 1),
            end_date=date(2024, 1, 5),
        )
    assert split_calls[0] == 1

    # 9. Post-close upstream EOD publish lag (15:45 IST weekday before provider posts bar)
    #    must NOT lock a T-1 slice into an *_today_ist.csv cache file
    lag_published = [False]

    def lag_yf(symbol: str, start: date, end: date) -> pd.DataFrame:
        if not lag_published[0]:
            return _make_ohlcv(["2026-12-23", "2026-12-24"], [290.38, 288.53])
        return _make_ohlcv(
            ["2026-12-23", "2026-12-24", "2026-12-28"],
            [290.38, 288.53, 289.10],
        )

    lag_cache = tmp_path / "cache_lag"
    store_lag = HistoricalDataStore(
        cache_dir=lag_cache,
        yf_fetcher=lag_yf,
        now_fn=lambda: datetime(2026, 12, 28, 15, 45, tzinfo=ist),
    )
    lag_first = store_lag.get_series("NIFTYBEES", mode="live_only", start_date=date(2026, 12, 1))
    assert lag_first.bars.index[-1] == pd.Timestamp("2026-12-24")
    lag_cache_file = lag_cache / "etf_NIFTYBEES.NS_2026-12-01_2026-12-28.csv"
    assert not lag_cache_file.exists()

    lag_published[0] = True
    lag_second = store_lag.get_series("NIFTYBEES", mode="live_only", start_date=date(2026, 12, 1))
    assert lag_second.bars.index[-1] == pd.Timestamp("2026-12-28")
    assert lag_cache_file.exists()


