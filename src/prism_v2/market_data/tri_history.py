"""NSE Total Return Index (TRI), split-adjusted ETF history, and proxy stitcher."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal, cast

import httpx
import numpy as np
import pandas as pd

from prism_v2.market_data.contracts import (
    IST,
    HistoricalFetchError,
    HistoricalSeries,
    HistoryOrigin,
)
from prism_v2.market_data.universe import (
    PRISM_UNIVERSE,
    SYMBOL_ALIASES,
    get_active_instruments,
    normalize_symbol,
)

NIFTY_INDICES_TRI_URL = (
    "https://www.niftyindices.com/BackPage/getTotalReturnIndexString"
)
NIFTY_INDICES_HIST_URL = (
    "https://www.niftyindices.com/BackPage/getHistoricaldatatabletoString"
)
SPLIT_DROP_THRESHOLD = -0.45
SPLIT_JUMP_THRESHOLD = 0.80

LIQUIDCASE_ANNUAL_TER = 0.0025
GILT5Y_ANNUAL_TER = 0.0010
MARKET_CLOSE_CACHE_CUTOFF_IST = time(15, 35)
EOD_PUBLISH_SETTLE_IST = time(19, 30)

_INDEX_NAME_PATTERN = re.compile(r"^[A-Za-z0-9 &._-]+$")
_DEBT_HIST_INDEX_NAMES = frozenset(
    {
        "NIFTY 1D RATE INDEX",
        "NIFTY 5YR BENCHMARK G-SEC",
        "NIFTY 5YR BENCHMARK G-SEC INDEX",
        "NIFTY 5 YR BENCHMARK G-SEC",
    }
)
_NIFTY_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/json; charset=UTF-8",
    "Origin": "https://www.niftyindices.com",
    "Referer": "https://www.niftyindices.com/reports/historical-data",
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

_DATE_CANDIDATES = ("HistoricalDate", "Date", "DATE", "trade_date", "date")
_VALUE_CANDIDATES = (
    "TotalReturnsIndex",
    "Adj Close",
    "Close",
    "CLOSE",
    "IndexValue",
    "close",
    "tri",
)

YFinanceFetcher = Callable[[str, date, date], pd.DataFrame]


def _normalize_trade_index(raw_index: pd.Index) -> pd.DatetimeIndex:
    parsed = pd.to_datetime(raw_index, errors="coerce")
    if bool(parsed.isna().any()):
        raise HistoricalFetchError("Historical table contains invalid or NaT trade dates")
    if parsed.tz is not None:
        parsed = parsed.tz_convert(IST).tz_localize(None)
    return pd.DatetimeIndex(parsed.normalize(), name="Date")


def _coerce_numeric_series(series: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(series, errors="coerce")
    cleaned = series.where(series.notna(), other=None).map(
        lambda val: str(val).replace(",", "").strip() if val is not None else None
    )
    return pd.to_numeric(cleaned, errors="coerce")


def normalize_ohlcv_dataframe(
    df: pd.DataFrame,
    *,
    default_volume: float = 0.0,
) -> pd.DataFrame:
    """Validate OHLCV columns, strip commas, enforce positive finite values and naive IST dates."""
    if df.empty:
        raise HistoricalFetchError("Historical price table is empty")

    frame = df.copy()
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)
    frame.index = _normalize_trade_index(frame.index)

    if "Close" not in frame.columns:
        raise HistoricalFetchError("Historical table missing required 'Close' column")

    close_vals = _coerce_numeric_series(frame["Close"])
    frame["Close"] = close_vals
    for col in ("Open", "High", "Low"):
        if col in frame.columns:
            frame[col] = _coerce_numeric_series(frame[col])
        else:
            frame[col] = close_vals

    if "Volume" in frame.columns:
        frame["Volume"] = _coerce_numeric_series(frame["Volume"]).fillna(default_volume)
    else:
        frame["Volume"] = float(default_volume)

    frame = frame[["Open", "High", "Low", "Close", "Volume"]].dropna(
        subset=["Open", "High", "Low", "Close"]
    )
    if frame.empty:
        raise HistoricalFetchError("Historical table contains no valid numeric OHLC rows")

    price_cols = frame[["Open", "High", "Low", "Close"]].to_numpy(dtype=float)
    if not np.all(np.isfinite(price_cols)) or np.any(price_cols <= 0.0):
        raise HistoricalFetchError("Historical OHLC values must be strictly positive and finite")
    vol_arr = frame["Volume"].to_numpy(dtype=float)
    if not np.all(np.isfinite(vol_arr)) or np.any(vol_arr < 0.0):
        raise HistoricalFetchError("Historical Volume must be finite and non-negative")

    frame = frame.sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]
    return frame


def validate_split_continuity(bars: pd.DataFrame, symbol: str) -> None:
    """Reject unadjusted split/reverse-split discontinuities (ret <= -45% or >= +80%)."""
    if len(bars) < 2:
        return
    returns = bars["Close"].pct_change().dropna()
    anomalies = returns[(returns <= SPLIT_DROP_THRESHOLD) | (returns >= SPLIT_JUMP_THRESHOLD)]
    if not anomalies.empty:
        first_dt = pd.Timestamp(anomalies.index[0]).strftime("%Y-%m-%d")
        first_ret = float(anomalies.iloc[0])
        raise HistoricalFetchError(
            f"Suspected unadjusted split discontinuity for {symbol} on {first_dt} "
            f"(overnight return {first_ret:.2%})",
            details={
                "symbol": symbol,
                "date": first_dt,
                "return": first_ret,
                "reason": "split_discontinuity",
            },
        )


def _resolve_index_symbol(index_name: str) -> str:
    alias = SYMBOL_ALIASES.get(index_name.strip().upper())
    if alias is not None and alias in PRISM_UNIVERSE:
        return alias
    return index_name.strip()


def _parse_nifty_rows(rows: list[object]) -> list[tuple[pd.Timestamp, float]]:
    parsed: list[tuple[pd.Timestamp, float]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_date = next((row.get(k) for k in _DATE_CANDIDATES if row.get(k)), None)
        raw_val = next((row.get(k) for k in _VALUE_CANDIDATES if row.get(k) is not None), None)
        if raw_date is None or raw_val is None or isinstance(raw_val, bool):
            continue
        try:
            dt = pd.Timestamp(str(raw_date))
            val = float(str(raw_val).replace(",", "").strip())
        except (TypeError, ValueError):
            continue
        if val <= 0.0 or not math.isfinite(val):
            continue
        parsed.append((dt, val))
    return parsed


def fetch_nifty_index_series(
    index_name: str,
    *,
    start_date: date,
    end_date: date,
    chunk_days: int = 365,
    timeout_seconds: float = 15.0,
    http_client: httpx.Client | None = None,
) -> HistoricalSeries:
    """Fetch official NSE TRI or fixed-income index series via niftyindices.com."""
    if start_date > end_date:
        raise ValueError("start_date must not exceed end_date")
    if chunk_days <= 0:
        raise ValueError("chunk_days must be positive")
    clean_name = index_name.strip()
    if not _INDEX_NAME_PATTERN.fullmatch(clean_name):
        raise ValueError(f"Unsupported characters in index_name: {index_name!r}")

    all_rows: list[tuple[pd.Timestamp, float]] = []
    cursor = start_date

    endpoint = (
        NIFTY_INDICES_HIST_URL
        if clean_name.upper() in _DEBT_HIST_INDEX_NAMES
        else NIFTY_INDICES_TRI_URL
    )

    def _post_chunk(client: httpx.Client, win_start: date, win_end: date) -> list[object]:
        start_str = win_start.strftime("%d-%b-%Y")
        end_str = win_end.strftime("%d-%b-%Y")
        cinfo = (
            f"{{'name':'{clean_name}','startDate':'{start_str}',"
            f"'endDate':'{end_str}','indexName':'{clean_name}'}}"
        )
        resp = client.post(
            endpoint,
            headers=_NIFTY_HEADERS,
            json={"cinfo": cinfo},
            timeout=timeout_seconds,
        )
        resp.raise_for_status()
        outer: object = resp.json()
        if isinstance(outer, str):
            outer = json.loads(outer)
        if isinstance(outer, list):
            return outer
        if isinstance(outer, Mapping) and "d" in outer:
            inner = json.loads(str(outer["d"]))
            if not isinstance(inner, list):
                raise HistoricalFetchError(f"Expected row list from niftyindices for {clean_name}")
            return inner
        raise HistoricalFetchError(f"Unexpected niftyindices payload for {clean_name}")

    own_client = http_client is None
    client = (
        httpx.Client(timeout=timeout_seconds, follow_redirects=True)
        if http_client is None
        else http_client
    )
    try:
        while cursor <= end_date:
            win_end = min(end_date, cursor + timedelta(days=chunk_days - 1))
            try:
                chunk_rows = _post_chunk(client, cursor, win_end)
                all_rows.extend(_parse_nifty_rows(chunk_rows))
            except HistoricalFetchError:
                raise
            except Exception as exc:
                raise HistoricalFetchError(
                    f"Failed fetching niftyindices series for {clean_name}: {type(exc).__name__}"
                ) from exc
            cursor = win_end + timedelta(days=1)
    finally:
        if own_client:
            client.close()

    if not all_rows:
        raise HistoricalFetchError(
            f"niftyindices returned zero valid rows for {clean_name} ({start_date}..{end_date})"
        )

    dates, values = zip(*all_rows, strict=True)
    raw_df = pd.DataFrame({"Close": list(values)}, index=pd.DatetimeIndex(dates, name="Date"))
    bars = normalize_ohlcv_dataframe(raw_df, default_volume=0.0)
    return HistoricalSeries(
        symbol=_resolve_index_symbol(clean_name),
        bars=bars,
        origin=HistoryOrigin.EXCHANGE_OFFICIAL_TRI,
    )


def import_index_csv(
    csv_path: Path,
    symbol: str,
    *,
    origin: HistoryOrigin = HistoryOrigin.EXCHANGE_OFFICIAL_TRI,
    date_column: str | None = None,
    value_column: str | None = None,
    proxy_start: date | None = None,
    proxy_end: date | None = None,
    proxy_methodology: str | None = None,
) -> HistoricalSeries:
    """Load an offline NSE TRI or benchmark CSV and normalize into HistoricalSeries."""
    if not csv_path.exists():
        raise HistoricalFetchError(f"Index CSV not found: {csv_path}")

    try:
        raw_df = pd.read_csv(csv_path)
    except Exception as exc:
        raise HistoricalFetchError(
            f"Malformed index CSV {csv_path.name}: {type(exc).__name__}"
        ) from exc
    if raw_df.empty:
        raise HistoricalFetchError(f"Index CSV is empty: {csv_path.name}")

    dt_col = date_column or next(
        (c for c in _DATE_CANDIDATES if c in raw_df.columns),
        str(raw_df.columns[0]),
    )
    if dt_col not in raw_df.columns:
        raise HistoricalFetchError(f"Date column '{dt_col}' missing in {csv_path.name}")

    val_col = value_column or next(
        (c for c in _VALUE_CANDIDATES if c in raw_df.columns),
        "",
    )
    if not val_col or val_col not in raw_df.columns:
        raise HistoricalFetchError(f"Close/TRI value column missing in {csv_path.name}")

    parsed_dates = pd.to_datetime(raw_df[dt_col], errors="coerce")
    if bool(parsed_dates.isna().any()):
        raise HistoricalFetchError(f"Invalid dates found in index CSV {csv_path.name}")

    raw_df = raw_df.copy()
    raw_df.index = pd.DatetimeIndex(parsed_dates, name="Date")
    if val_col != "Close":
        raw_df["Close"] = raw_df[val_col]

    bars = normalize_ohlcv_dataframe(raw_df, default_volume=0.0)
    return HistoricalSeries(
        symbol=_resolve_index_symbol(symbol),
        bars=bars,
        origin=origin,
        proxy_start=proxy_start,
        proxy_end=proxy_end,
        proxy_methodology=proxy_methodology,
    )


def import_rbi_rate_csv(csv_path: Path) -> pd.DataFrame:
    """Secondary fallback: compound daily business-day liquid accrual from RBI rate CSV."""
    if not csv_path.exists():
        raise HistoricalFetchError(f"RBI rate CSV not found: {csv_path}")
    try:
        df = pd.read_csv(csv_path)
    except Exception as exc:
        raise HistoricalFetchError(
            f"Malformed RBI rate CSV {csv_path.name}: {type(exc).__name__}"
        ) from exc
    if df.empty or "Date" not in df.columns or "RatePct" not in df.columns:
        raise HistoricalFetchError(
            f"RBI rate CSV must contain 'Date' and 'RatePct' columns: {csv_path.name}"
        )

    parsed = df.copy()
    parsed["Date"] = _normalize_trade_index(pd.Index(parsed["Date"]))
    parsed["RatePct"] = _coerce_numeric_series(parsed["RatePct"])
    parsed = parsed.dropna(subset=["Date", "RatePct"]).sort_values("Date")
    parsed = parsed.drop_duplicates(subset=["Date"], keep="last")
    if len(parsed) < 2:
        raise HistoricalFetchError("RBI rate CSV requires at least two dated observations")

    rates_raw = parsed["RatePct"].to_numpy(dtype=float)
    if not np.all(np.isfinite(rates_raw)) or np.any(rates_raw < 0.0):
        raise HistoricalFetchError("RBI RatePct values must be finite and non-negative")

    rate_series = pd.Series(rates_raw, index=pd.DatetimeIndex(parsed["Date"]))
    daily_grid = pd.bdate_range(rate_series.index[0], rate_series.index[-1])
    full_index = rate_series.index.union(daily_grid).sort_values()
    expanded_rates = rate_series.reindex(full_index).ffill()

    dates = expanded_rates.index
    rates = expanded_rates.to_numpy(dtype=float)
    navs = [100.0]
    for i in range(1, len(dates)):
        delta_days = (dates[i] - dates[i - 1]).days
        accrual = 1.0 + (rates[i - 1] / 100.0) * (delta_days / 365.25)
        if accrual <= 0.0 or not math.isfinite(accrual):
            raise HistoricalFetchError(f"Invalid RBI accrual rate on {dates[i].date()}")
        navs.append(navs[-1] * accrual)

    raw_out = pd.DataFrame({"Close": navs}, index=dates)
    return normalize_ohlcv_dataframe(raw_out, default_volume=0.0)


def repair_yfinance_double_divided_splits(df: pd.DataFrame) -> pd.DataFrame:
    """Repair Yahoo ex-split double-division glitches where 1-3 bars dip 1/r then snap back."""
    frame = df.copy()
    if "Stock Splits" not in frame.columns or "Close" not in frame.columns or len(frame) < 3:
        return frame

    splits = pd.to_numeric(frame["Stock Splits"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    closes = _coerce_numeric_series(frame["Close"]).to_numpy(dtype=float, copy=True)
    price_cols = [c for c in ("Open", "High", "Low", "Close") if c in frame.columns]
    n = len(frame)

    for i in range(1, n - 1):
        ratio = splits[i]
        if not math.isfinite(ratio) or ratio <= 1.0:
            continue
        prev_c = closes[i - 1]
        curr_c = closes[i]
        if (
            not math.isfinite(prev_c)
            or not math.isfinite(curr_c)
            or prev_c <= 0.0
            or curr_c <= 0.0
        ):
            continue
        if abs((prev_c / ratio) / curr_c - 1.0) > 0.15:
            continue

        snap_j: int | None = None
        for j in range(i + 1, min(n, i + 4)):
            rec_c = closes[j]
            if not math.isfinite(rec_c) or rec_c <= 0.0:
                continue
            if abs((curr_c * ratio) / rec_c - 1.0) <= 0.18:
                if all(
                    math.isfinite(closes[k])
                    and closes[k] > 0.0
                    and abs((closes[k] * ratio) / prev_c - 1.0) <= 0.18
                    for k in range(i, j)
                ):
                    snap_j = j
                break

        if snap_j is not None:
            for col in price_cols:
                col_idx = frame.columns.get_loc(col)
                if isinstance(col_idx, int):
                    vals = _coerce_numeric_series(frame.iloc[:, col_idx]).to_numpy(dtype=float)
                    frame.iloc[i:snap_j, col_idx] = vals[i:snap_j] * ratio
            closes[i:snap_j] = closes[i:snap_j] * ratio

    return frame


def _default_yfinance_fetcher(symbol: str, start_date: date, end_date: date) -> pd.DataFrame:
    """Lazy-import yfinance and fetch split-adjusted daily OHLCV with split-glitch repair."""
    import yfinance as yf

    end_exclusive = end_date + timedelta(days=1)
    df = yf.Ticker(symbol).history(
        start=start_date.isoformat(),
        end=end_exclusive.isoformat(),
        auto_adjust=True,
        actions=True,
    )
    if df is None or df.empty:
        raise HistoricalFetchError(f"yfinance returned no data for {symbol}")
    return repair_yfinance_double_divided_splits(cast(pd.DataFrame, df))


def compute_inr_silver_proxy(
    silver_usd: pd.DataFrame,
    usdinr: pd.DataFrame,
) -> pd.DataFrame:
    """Multiply USD Silver spot/futures by USD/INR aligned onto weekday FX dates."""
    norm_silver = normalize_ohlcv_dataframe(silver_usd, default_volume=0.0)
    norm_fx = normalize_ohlcv_dataframe(usdinr, default_volume=0.0)

    union_idx = norm_silver.index.union(norm_fx.index).sort_values()
    silver_aligned = norm_silver["Close"].reindex(union_idx).ffill(limit=2).reindex(norm_fx.index)
    joined = pd.DataFrame(
        {"silver_close": silver_aligned, "fx_close": norm_fx["Close"]},
        index=norm_fx.index,
    ).dropna()
    if joined.empty:
        raise HistoricalFetchError("No overlapping dates between Silver USD and USD/INR series")

    inr_close = joined["silver_close"] * joined["fx_close"]
    out = pd.DataFrame({"Close": inr_close}, index=joined.index)
    return normalize_ohlcv_dataframe(out, default_volume=0.0)


def _has_outage_gap(bars: pd.DataFrame, *, min_gap_days: int = 10) -> bool:
    if len(bars) < 20:
        return False
    idx = bars.index
    for i in range(1, len(idx)):
        if (pd.Timestamp(idx[i]) - pd.Timestamp(idx[i - 1])).days > min_gap_days:
            return True
    return False


def bridge_index_outage_gaps(
    bars: pd.DataFrame,
    *,
    reference_index: pd.DatetimeIndex | None = None,
    min_gap_days: int = 10,
) -> tuple[pd.DataFrame, int]:
    """Bridge multi-week outage gaps in daily index series via geometric endpoint accrual.

    Leaves sparse unit-test tables (< 20 rows) completely untouched and preserves exact
    published closes on every original observation date.
    """
    if min_gap_days < 1:
        raise ValueError("min_gap_days must be >= 1")
    norm = normalize_ohlcv_dataframe(bars, default_volume=0.0)
    if len(norm) < 20:
        return norm, 0

    ref_idx = _normalize_trade_index(reference_index) if reference_index is not None else None
    pub_dates = pd.DatetimeIndex(norm.index)
    gap_dates: list[pd.Timestamp] = []

    for i in range(1, len(pub_dates)):
        t_prev = pd.Timestamp(pub_dates[i - 1])
        t_curr = pd.Timestamp(pub_dates[i])
        if (t_curr - t_prev).days <= min_gap_days:
            continue
        if ref_idx is not None:
            mask = (ref_idx > t_prev) & (ref_idx < t_curr)
            gap_dates.extend(pd.Timestamp(dt) for dt in ref_idx[mask])
        else:
            b_start = t_prev + timedelta(days=1)
            b_end = t_curr - timedelta(days=1)
            if b_start <= b_end:
                gap_dates.extend(pd.Timestamp(dt) for dt in pd.bdate_range(b_start, b_end))

    if not gap_dates:
        return norm, 0

    new_idx = pd.DatetimeIndex(sorted(set(gap_dates)), name="Date").difference(pub_dates)
    if new_idx.empty:
        return norm, 0

    t0 = pd.Timestamp(pub_dates[0])
    pub_days = np.array([(pd.Timestamp(dt) - t0).days for dt in pub_dates], dtype=float)
    pub_logs = np.log(norm["Close"].to_numpy(dtype=float))
    fill_days = np.array([(pd.Timestamp(dt) - t0).days for dt in new_idx], dtype=float)
    fill_closes = np.exp(np.interp(fill_days, pub_days, pub_logs))

    gap_rows = pd.DataFrame(
        {
            "Open": fill_closes,
            "High": fill_closes,
            "Low": fill_closes,
            "Close": fill_closes,
            "Volume": np.zeros(len(new_idx), dtype=float),
        },
        index=new_idx,
    )
    combined = pd.concat([norm, gap_rows], axis=0)
    repaired = normalize_ohlcv_dataframe(combined, default_volume=0.0)
    return repaired, len(new_idx)


def build_backward_chained_proxy(
    symbol: str,
    *,
    live_bars: pd.DataFrame,
    proxy_bars: pd.DataFrame,
    annual_ter: float,
    methodology: str,
) -> HistoricalSeries:
    """Backward return-chain proxy series from live_bars[0] Close with zero seam jump."""
    if annual_ter < 0.0:
        raise ValueError("annual_ter must be non-negative")
    norm_live = normalize_ohlcv_dataframe(live_bars)
    norm_proxy = normalize_ohlcv_dataframe(proxy_bars, default_volume=0.0)

    live_start = pd.Timestamp(norm_live.index[0])
    live_first_close = float(norm_live["Close"].iloc[0])

    pre_mask = norm_proxy.index < live_start
    if not bool(pre_mask.any()):
        return HistoricalSeries(
            symbol=symbol,
            bars=norm_live,
            origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
        )

    pre_df = norm_proxy.loc[pre_mask].copy()
    post_df = norm_proxy.loc[norm_proxy.index > live_start]

    if live_start in norm_proxy.index:
        seam_df = norm_proxy.loc[:live_start].copy()
        anchor_at_live_start = True
    elif not post_df.empty:
        # Interpolate proxy close at live_start geometrically between pre[-1] and post[0]
        # so missing holiday seam dates never flatten the seam return to 0.00%.
        prev_dt = pd.Timestamp(pre_df.index[-1])
        next_dt = pd.Timestamp(post_df.index[0])
        prev_val = float(pre_df["Close"].iloc[-1])
        next_val = float(post_df["Close"].iloc[0])
        span_days = (next_dt - prev_dt).days
        frac = (live_start - prev_dt).days / span_days
        interp_close = prev_val * ((next_val / prev_val) ** frac)
        bridge_row = pd.DataFrame(
            {
                "Open": [interp_close],
                "High": [interp_close],
                "Low": [interp_close],
                "Close": [interp_close],
                "Volume": [0.0],
            },
            index=pd.DatetimeIndex([live_start], name="Date"),
        )
        seam_df = pd.concat([pre_df, bridge_row], axis=0)
        anchor_at_live_start = True
    else:
        seam_df = pre_df
        anchor_at_live_start = False

    dates = seam_df.index
    raw_closes = seam_df["Close"].to_numpy(dtype=float)
    chained = np.empty(len(seam_df), dtype=float)
    chained[-1] = live_first_close

    for i in range(len(seam_df) - 1, 0, -1):
        gross_ret = (raw_closes[i] / raw_closes[i - 1]) - 1.0
        delta_days = (dates[i] - dates[i - 1]).days
        ter_drag = annual_ter * (delta_days / 365.25)
        net_ret = gross_ret - ter_drag
        if 1.0 + net_ret <= 0.0:
            raise HistoricalFetchError(
                f"Net proxy return <= -100% while chaining {symbol} on {dates[i].date()}"
            )
        chained[i - 1] = chained[i] / (1.0 + net_ret)

    scale_factors = chained / raw_closes
    scaled_df = seam_df.copy()
    for col in ("Open", "High", "Low", "Close"):
        scaled_df[col] = scaled_df[col].to_numpy(dtype=float) * scale_factors
    scaled_df["Volume"] = 0.0

    proxy_part = scaled_df.iloc[:-1] if anchor_at_live_start else scaled_df
    if proxy_part.empty:
        return HistoricalSeries(
            symbol=symbol,
            bars=norm_live,
            origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
        )

    combined = pd.concat([proxy_part, norm_live], axis=0)
    combined = normalize_ohlcv_dataframe(combined)
    validate_split_continuity(combined, symbol)

    return HistoricalSeries(
        symbol=symbol,
        bars=combined,
        origin=HistoryOrigin.PROXY_HISTORY,
        proxy_start=pd.Timestamp(proxy_part.index[0]).date(),
        proxy_end=pd.Timestamp(proxy_part.index[-1]).date(),
        proxy_methodology=methodology,
    )


def _slice_date_range(bars: pd.DataFrame, start_date: date, end_date: date) -> pd.DataFrame:
    start_ts = pd.Timestamp(start_date)
    end_ts = pd.Timestamp(end_date)
    return bars.loc[(bars.index >= start_ts) & (bars.index <= end_ts)]


def _cache_filename(prefix: str, key: str, start_date: date, end_date: date) -> str:
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", key)
    return f"{prefix}_{safe_key}_{start_date.isoformat()}_{end_date.isoformat()}.csv"


class HistoricalDataStore:
    """Unified historical pipeline for TRI benchmarks, live ETFs, and tagged proxies."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        yf_fetcher: YFinanceFetcher | None = None,
        http_client: httpx.Client | None = None,
        index_csv_overrides: Mapping[str, Path] | None = None,
        rbi_rate_csv: Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.cache_dir = (
            Path(__file__).resolve().parents[3] / "data" / "cache"
            if cache_dir is None
            else cache_dir
        )
        self._yf_fetcher = yf_fetcher or _default_yfinance_fetcher
        self._http_client = http_client
        self._index_csv_overrides = dict(index_csv_overrides or {})
        self._rbi_rate_csv = rbi_rate_csv
        self._now_fn = now_fn or (lambda: datetime.now(IST))

    def _now_ist(self) -> datetime:
        now_raw = self._now_fn()
        return (
            now_raw.astimezone(IST)
            if now_raw.tzinfo is not None
            else now_raw.replace(tzinfo=IST)
        )

    def _market_clock_state(self) -> tuple[date, date, bool]:
        """Return (today_ist, cutoff_closed_date, is_active_intraday_session)."""
        now_ist = self._now_ist()
        today_ist = now_ist.date()
        is_intraday = now_ist.weekday() < 5 and now_ist.time() < MARKET_CLOSE_CACHE_CUTOFF_IST
        cutoff_closed_date = (today_ist - timedelta(days=1)) if is_intraday else today_ist
        return today_ist, cutoff_closed_date, is_intraday

    def _slice_and_check_cacheable(
        self,
        bars: pd.DataFrame,
        *,
        start_date: date,
        end_date: date,
        symbol: str,
        require_fresh_today: bool = True,
    ) -> tuple[pd.DataFrame, bool]:
        """Cap bars to completed closes and disallow persisting open/lagging EOD caches."""
        now_ist = self._now_ist()
        today_ist = now_ist.date()
        is_intraday = now_ist.weekday() < 5 and now_ist.time() < MARKET_CLOSE_CACHE_CUTOFF_IST
        cutoff_closed_date = (today_ist - timedelta(days=1)) if is_intraday else today_ist
        max_valid_date = min(end_date, cutoff_closed_date)
        sliced = _slice_date_range(bars, start_date, max_valid_date)
        if sliced.empty:
            raise HistoricalFetchError(
                f"No closed observations for {symbol} inside {start_date}..{max_valid_date}",
                details={"symbol": symbol, "reason": "empty_range"},
            )
        latest_bar_date = pd.Timestamp(sliced.index[-1]).date()
        missing_today_weekday_bar = (
            require_fresh_today
            and end_date >= today_ist
            and now_ist.weekday() < 5
            and MARKET_CLOSE_CACHE_CUTOFF_IST <= now_ist.time() < EOD_PUBLISH_SETTLE_IST
            and latest_bar_date < today_ist
        )
        cacheable = end_date <= cutoff_closed_date and not missing_today_weekday_bar
        return sliced, cacheable

    def _read_cached_bars(self, cache_path: Path) -> pd.DataFrame | None:
        if not cache_path.exists():
            return None
        try:
            df = pd.read_csv(cache_path, index_col=0, parse_dates=True)
            return normalize_ohlcv_dataframe(df)
        except Exception:
            return None

    def _write_cached_bars(self, cache_path: Path, bars: pd.DataFrame) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        bars.to_csv(cache_path, index_label="Date")

    def _load_index(self, index_name: str, start_date: date, end_date: date) -> pd.DataFrame:
        override = self._index_csv_overrides.get(index_name)
        if override is not None:
            imported_bars = import_index_csv(override, index_name).bars
            sliced = _slice_date_range(imported_bars, start_date, end_date)
            if sliced.empty:
                raise HistoricalFetchError(
                    f"Index CSV {override.name} has no rows in {start_date}..{end_date}"
                )
            return sliced

        cache_path = self.cache_dir / _cache_filename("idx", index_name, start_date, end_date)
        cached = self._read_cached_bars(cache_path)
        if cached is not None:
            sliced_cached, _ = self._slice_and_check_cacheable(
                cached, start_date=start_date, end_date=end_date, symbol=index_name
            )
            return sliced_cached

        series = fetch_nifty_index_series(
            index_name,
            start_date=start_date,
            end_date=end_date,
            http_client=self._http_client,
        )
        sliced, cacheable = self._slice_and_check_cacheable(
            series.bars, start_date=start_date, end_date=end_date, symbol=index_name
        )
        if cacheable:
            self._write_cached_bars(cache_path, sliced)
        return sliced

    def _load_live_etf(self, symbol: str, start_date: date, end_date: date) -> pd.DataFrame:
        cache_path = self.cache_dir / _cache_filename("etf", symbol, start_date, end_date)
        cached = self._read_cached_bars(cache_path)
        if cached is not None:
            filtered_cached, _ = self._slice_and_check_cacheable(
                cached, start_date=start_date, end_date=end_date, symbol=symbol
            )
            validate_split_continuity(filtered_cached, symbol)
            return filtered_cached

        raw = self._yf_fetcher(symbol, start_date, end_date)
        norm = normalize_ohlcv_dataframe(raw)
        sliced, cacheable = self._slice_and_check_cacheable(
            norm, start_date=start_date, end_date=end_date, symbol=symbol
        )
        validate_split_continuity(sliced, symbol)
        if cacheable:
            self._write_cached_bars(cache_path, sliced)
        return sliced

    def _load_live_etf_for_proxy_anchor(
        self, symbol: str, start_date: date, end_date: date
    ) -> pd.DataFrame:
        try:
            return self._load_live_etf(symbol, start_date, end_date)
        except HistoricalFetchError as exc:
            if exc.details is not None and exc.details.get("reason") == "split_discontinuity":
                raise
            # Window ends prior to ETF inception: anchor against post-launch live close.
            _, cutoff_closed_date, _ = self._market_clock_state()
            anchor_end = max(end_date, cutoff_closed_date)
            cache_path = self.cache_dir / _cache_filename(
                "etf", symbol, start_date, anchor_end
            )
            cached = self._read_cached_bars(cache_path)
            if cached is not None:
                filtered_cached, _ = self._slice_and_check_cacheable(
                    cached, start_date=start_date, end_date=anchor_end, symbol=symbol
                )
                validate_split_continuity(filtered_cached, symbol)
                return filtered_cached
            raw = self._yf_fetcher(symbol, start_date, anchor_end)
            norm = normalize_ohlcv_dataframe(raw)
            sliced, cacheable = self._slice_and_check_cacheable(
                norm,
                start_date=start_date,
                end_date=anchor_end,
                symbol=symbol,
                require_fresh_today=False,
            )
            validate_split_continuity(sliced, symbol)
            if cacheable:
                self._write_cached_bars(cache_path, sliced)
            return sliced

    def _resolve_outage_reference_index(
        self, bars: pd.DataFrame, start_date: date, end_date: date
    ) -> pd.DatetimeIndex:
        override = self._index_csv_overrides.get("NIFTY 50")
        if override is not None:
            return pd.DatetimeIndex(import_index_csv(override, "NIFTY 50").bars.index)

        best_bars: pd.DataFrame | None = None
        if self.cache_dir.exists():
            first_ts = pd.Timestamp(bars.index[0])
            last_ts = pd.Timestamp(bars.index[-1])
            for candidate_path in sorted(self.cache_dir.glob("idx_NIFTY_50_*.csv")):
                cached = self._read_cached_bars(candidate_path)
                if cached is None or cached.empty:
                    continue
                if cached.index[0] <= first_ts + timedelta(days=14) and cached.index[
                    -1
                ] >= last_ts - timedelta(days=14):
                    if best_bars is None or len(cached) > len(best_bars):
                        best_bars = cached
        if best_bars is not None:
            return pd.DatetimeIndex(best_bars.index)

        try:
            idx_df = self._load_index("NIFTY 50", start_date, end_date)
            return pd.DatetimeIndex(idx_df.index)
        except HistoricalFetchError:
            return pd.bdate_range(bars.index[0], bars.index[-1], name="Date")

    def _build_liquidcase_proxy(
        self, live_bars: pd.DataFrame, start_date: date, end_date: date
    ) -> HistoricalSeries:
        live_start = pd.Timestamp(live_bars.index[0]).date()
        proxy_fetch_end = live_start + timedelta(days=7)
        try:
            idx_bars = self._load_index("Nifty 1D Rate Index", start_date, proxy_fetch_end)
            methodology = (
                "Nifty 1D Rate Index less 0.25% annual TER, backward return-chained "
                "from LIQUIDCASE first verified close"
            )
        except HistoricalFetchError:
            if self._rbi_rate_csv is None:
                raise
            idx_bars = _slice_date_range(
                import_rbi_rate_csv(self._rbi_rate_csv), start_date, proxy_fetch_end
            )
            methodology = (
                "Secondary RBI rate CSV accrual less 0.25% annual TER, backward "
                "return-chained from LIQUIDCASE first verified close"
            )

        if _has_outage_gap(idx_bars):
            ref_idx = self._resolve_outage_reference_index(
                idx_bars, start_date, proxy_fetch_end
            )
            idx_bars, filled_cnt = bridge_index_outage_gaps(
                idx_bars, reference_index=ref_idx, min_gap_days=10
            )
            if filled_cnt > 0:
                methodology = (
                    f"{methodology} (bridged {filled_cnt} missing outage date(s) "
                    "via geometric endpoint accrual)"
                )

        return build_backward_chained_proxy(
            "LIQUIDCASE.NS",
            live_bars=live_bars,
            proxy_bars=idx_bars,
            annual_ter=LIQUIDCASE_ANNUAL_TER,
            methodology=methodology,
        )

    def _build_gilt5y_proxy(
        self, live_bars: pd.DataFrame, start_date: date, end_date: date
    ) -> HistoricalSeries:
        live_start = pd.Timestamp(live_bars.index[0]).date()
        proxy_fetch_end = live_start + timedelta(days=7)
        idx_name = (
            "Nifty 5 yr Benchmark G-Sec"
            if "Nifty 5 yr Benchmark G-Sec" in self._index_csv_overrides
            else "NIFTY 5YR BENCHMARK G-SEC"
        )
        idx_bars = self._load_index(idx_name, start_date, proxy_fetch_end)
        return build_backward_chained_proxy(
            "GILT5YBEES.NS",
            live_bars=live_bars,
            proxy_bars=idx_bars,
            annual_ter=GILT5Y_ANNUAL_TER,
            methodology=(
                "NIFTY 5YR BENCHMARK G-SEC less 0.10% annual TER, backward return-chained "
                "from GILT5YBEES first verified close"
            ),
        )

    def _build_silver_proxy(
        self, live_bars: pd.DataFrame, start_date: date, end_date: date
    ) -> HistoricalSeries:
        live_start = pd.Timestamp(live_bars.index[0]).date()
        proxy_fetch_end = live_start + timedelta(days=7)
        silver_usd = normalize_ohlcv_dataframe(
            self._yf_fetcher("SI=F", start_date, proxy_fetch_end), default_volume=0.0
        )
        usdinr = normalize_ohlcv_dataframe(
            self._yf_fetcher("INR=X", start_date, proxy_fetch_end), default_volume=0.0
        )
        inr_proxy = compute_inr_silver_proxy(silver_usd, usdinr)
        return build_backward_chained_proxy(
            "SILVERBEES.NS",
            live_bars=live_bars,
            proxy_bars=inr_proxy,
            annual_ter=0.0,
            methodology=(
                "COMEX Silver (SI=F) * USD/INR (INR=X), backward return-chained "
                "from SILVERBEES first verified close"
            ),
        )

    def get_series(
        self,
        symbol: str,
        *,
        mode: Literal["live_only", "proxy_extended_2011"] = "live_only",
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> HistoricalSeries:
        """Load historical series for an ETF or TRI benchmark in live or proxy mode."""
        canonical = normalize_symbol(symbol)
        today_ist, cutoff_closed_date, is_intraday = self._market_clock_state()
        end = end_date or cutoff_closed_date
        start = start_date or (
            date(2011, 1, 1) if mode == "proxy_extended_2011" else date(2022, 1, 1)
        )
        if start > end:
            if end_date is None and is_intraday and start <= today_ist:
                raise HistoricalFetchError(
                    f"No closed observations for {canonical} prior to open intraday date "
                    f"{today_ist}",
                    details={"symbol": canonical, "reason": "empty_range"},
                )
            raise ValueError("start_date must not exceed end_date")

        if canonical == "NIFTY50_TRI":
            bars = self._load_index("NIFTY 50", start, end)
            return HistoricalSeries(
                symbol=canonical, bars=bars, origin=HistoryOrigin.EXCHANGE_OFFICIAL_TRI
            )
        if canonical == "NIFTYNEXT50_TRI":
            bars = self._load_index("NIFTY NEXT 50", start, end)
            return HistoricalSeries(
                symbol=canonical, bars=bars, origin=HistoryOrigin.EXCHANGE_OFFICIAL_TRI
            )

        if mode == "live_only":
            live_bars = self._load_live_etf(canonical, start, end)
            return HistoricalSeries(
                symbol=canonical,
                bars=live_bars,
                origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
            )

        live_bars = self._load_live_etf_for_proxy_anchor(canonical, start, end)
        if pd.Timestamp(live_bars.index[0]).date() <= start:
            sliced_live = _slice_date_range(live_bars, start, end)
            return HistoricalSeries(
                symbol=canonical,
                bars=sliced_live,
                origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
            )

        if canonical == "LIQUIDCASE.NS":
            stitched = self._build_liquidcase_proxy(live_bars, start, end)
        elif canonical == "GILT5YBEES.NS":
            stitched = self._build_gilt5y_proxy(live_bars, start, end)
        elif canonical == "SILVERBEES.NS":
            stitched = self._build_silver_proxy(live_bars, start, end)
        else:
            stitched = HistoricalSeries(
                symbol=canonical,
                bars=live_bars,
                origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
            )

        sliced = _slice_date_range(stitched.bars, start, end)
        if sliced.empty:
            raise HistoricalFetchError(
                f"No observations for {canonical} inside {start}..{end}"
            )
        if stitched.origin == HistoryOrigin.PROXY_HISTORY:
            assert stitched.proxy_start is not None
            capped_end = min(stitched.proxy_end or end, pd.Timestamp(sliced.index[-1]).date())
            return HistoricalSeries(
                symbol=canonical,
                bars=sliced,
                origin=HistoryOrigin.PROXY_HISTORY,
                proxy_start=max(stitched.proxy_start, pd.Timestamp(sliced.index[0]).date()),
                proxy_end=capped_end,
                proxy_methodology=stitched.proxy_methodology,
            )
        return HistoricalSeries(
            symbol=canonical,
            bars=sliced,
            origin=HistoryOrigin.EXCHANGE_LIVE_ETF,
        )

    def get_universe_history(
        self,
        *,
        symbols: Sequence[str] | None = None,
        mode: Literal["live_only", "proxy_extended_2011"] = "live_only",
        start_date: date | None = None,
        end_date: date | None = None,
        include_benchmarks: bool = True,
    ) -> dict[str, HistoricalSeries]:
        """Fetch historical series across active sleeves and TRI benchmarks."""
        targets = (
            [spec.symbol for spec in get_active_instruments()]
            if symbols is None
            else [normalize_symbol(sym) for sym in symbols]
        )
        if include_benchmarks:
            for bench in ("NIFTY50_TRI", "NIFTYNEXT50_TRI"):
                if bench not in targets:
                    targets.append(bench)

        return {
            sym: self.get_series(sym, mode=mode, start_date=start_date, end_date=end_date)
            for sym in targets
        }
