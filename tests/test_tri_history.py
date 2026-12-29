"""Unit tests for Nifty 50 / Next 50 TRI and NSE Fixed-Income index fetcher (Task 6)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pandas as pd
import pytest

from prism_v2.market_data.contracts import HistoricalFetchError, HistoryOrigin
from prism_v2.market_data.tri_history import (
    NIFTY_INDICES_HIST_URL,
    NIFTY_INDICES_TRI_URL,
    fetch_nifty_index_series,
    import_index_csv,
)


def test_fetch_nifty_tri_chunks_multi_year_range_and_normalizes_dates() -> None:
    seen_payloads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == NIFTY_INDICES_TRI_URL
        body = json.loads(request.content.decode("utf-8"))
        cinfo = body["cinfo"]
        seen_payloads.append(cinfo)

        if "2024" in cinfo and "2025" not in cinfo:
            rows = [
                {"HistoricalDate": "02-Jan-2024", "TotalReturnsIndex": "28000.50"},
                {"HistoricalDate": "01-Jan-2024", "TotalReturnsIndex": "27950.00"},
            ]
        else:
            rows = [
                {"HistoricalDate": "01-Jan-2025", "TotalReturnsIndex": "31000.00"},
                {"HistoricalDate": "02-Jan-2025", "TotalReturnsIndex": "31125.25"},
            ]
        return httpx.Response(200, json={"d": json.dumps(rows)})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        series = fetch_nifty_index_series(
            "NIFTY 50",
            start_date=date(2024, 1, 1),
            end_date=date(2025, 1, 15),
            chunk_days=365,
            http_client=client,
        )

    assert len(seen_payloads) == 2
    assert series.symbol == "NIFTY50_TRI"
    assert series.origin == HistoryOrigin.EXCHANGE_OFFICIAL_TRI
    assert isinstance(series.bars.index, pd.DatetimeIndex)
    assert series.bars.index.tz is None
    assert series.bars.index.is_monotonic_increasing
    assert len(series.bars) == 4
    assert float(series.bars["Close"].iloc[0]) == pytest.approx(27950.00)
    assert float(series.bars["Close"].iloc[-1]) == pytest.approx(31125.25)


def test_fetch_nifty_index_supports_fixed_income_indices_and_rejects_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if "Nifty 1D Rate Index" in body["cinfo"]:
            return httpx.Response(
                200,
                json={
                    "d": json.dumps(
                        [
                            {"HistoricalDate": "01-Jan-2024", "CLOSE": "2200.10"},
                            {"HistoricalDate": "02-Jan-2024", "CLOSE": "2200.50"},
                        ]
                    )
                },
            )
        return httpx.Response(200, json={"d": "[]"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        rate_series = fetch_nifty_index_series(
            "Nifty 1D Rate Index",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 5),
            http_client=client,
        )
        assert float(rate_series.bars["Close"].iloc[-1]) == pytest.approx(2200.50)

        with pytest.raises(HistoricalFetchError):
            fetch_nifty_index_series(
                "Nifty 5 yr Benchmark G-Sec",
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 5),
                http_client=client,
            )


def test_import_index_csv_handles_2col_and_rejects_invalid_prices(tmp_path: Path) -> None:
    good_csv = tmp_path / "nifty_next50_tri.csv"
    good_csv.write_text(
        "Date,TotalReturnsIndex\n"
        "2024-01-02,65000.0\n"
        "2024-01-01,64800.0\n"
        "2024-01-02,65010.0\n",
        encoding="utf-8",
    )
    series = import_index_csv(good_csv, "NIFTYNEXT50_TRI")
    assert series.symbol == "NIFTYNEXT50_TRI"
    assert series.origin == HistoryOrigin.EXCHANGE_OFFICIAL_TRI
    assert len(series.bars) == 2
    assert float(series.bars["Close"].iloc[-1]) == pytest.approx(65010.0)

    bad_csv = tmp_path / "bad_tri.csv"
    bad_csv.write_text("Date,Close\n2024-01-01,-10.0\n", encoding="utf-8")
    with pytest.raises(HistoricalFetchError):
        import_index_csv(bad_csv, "NIFTY50_TRI")


def test_fetch_nifty_direct_list_payload_and_debt_backpage_routing() -> None:
    seen_urls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        cinfo = body["cinfo"]
        seen_urls.append((str(request.url), cinfo))
        if str(request.url) == NIFTY_INDICES_TRI_URL:
            if "NIFTY 50" in cinfo:
                return httpx.Response(
                    200,
                    json=[{"Date": "10 Jan 2025", "TotalReturnsIndex": "34,838.66"}],
                )
            return httpx.Response(200, json=[])
        if str(request.url) == NIFTY_INDICES_HIST_URL:
            return httpx.Response(
                200,
                json=[{"HistoricalDate": "10 Jan 2025", "CLOSE": "5,929.13"}],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        eq = fetch_nifty_index_series(
            "NIFTY 50",
            start_date=date(2025, 1, 1),
            end_date=date(2025, 1, 15),
            http_client=client,
        )
        assert float(eq.bars["Close"].iloc[0]) == pytest.approx(34_838.66)

        gilt = fetch_nifty_index_series(
            "NIFTY 5YR BENCHMARK G-SEC",
            start_date=date(2025, 1, 1),
            end_date=date(2025, 1, 15),
            http_client=client,
        )
        assert float(gilt.bars["Close"].iloc[0]) == pytest.approx(5_929.13)

    assert any(u == NIFTY_INDICES_HIST_URL for u, _ in seen_urls)
    assert all(u == NIFTY_INDICES_TRI_URL for u, c in seen_urls if "NIFTY 50" in c)


def test_load_index_enforces_intraday_cutoff_and_blocks_future_cache(tmp_path: Path) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import pandas as pd

    from prism_v2.market_data.tri_history import HistoricalDataStore

    ist = ZoneInfo("Asia/Kolkata")
    idx_calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        idx_calls[0] += 1
        return httpx.Response(
            200,
            json=[
                {"Date": "24 Dec 2026", "TotalReturnsIndex": "34,800.00"},
                {"Date": "28 Dec 2026", "TotalReturnsIndex": "34,750.00"},
            ],
        )

    transport = httpx.MockTransport(handler)
    cache_dir = tmp_path / "idx_cache"
    with httpx.Client(transport=transport) as client:
        store_intraday = HistoricalDataStore(
            cache_dir=cache_dir,
            http_client=client,
            now_fn=lambda: datetime(2026, 12, 28, 10, 15, tzinfo=ist),
        )
        tri = store_intraday.get_series(
            "NIFTY50_TRI",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 28),
        )
        assert tri.bars.index[-1] == pd.Timestamp("2026-12-24")
        assert not (cache_dir / "idx_NIFTY_50_2026-12-01_2026-12-28.csv").exists()

        # Future end_date after close must also NOT freeze an incomplete future cache
        store_after = HistoricalDataStore(
            cache_dir=cache_dir,
            http_client=client,
            now_fn=lambda: datetime(2026, 12, 28, 16, 0, tzinfo=ist),
        )
        tri_future = store_after.get_series(
            "NIFTY50_TRI",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        assert tri_future.bars.index[-1] == pd.Timestamp("2026-12-28")
        assert not (cache_dir / "idx_NIFTY_50_2026-12-01_2026-12-31.csv").exists()
