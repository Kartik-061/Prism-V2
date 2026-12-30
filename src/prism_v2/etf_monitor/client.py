"""Zero-credential NSE public ETF NextApi and screener client."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Literal

import httpx

from prism_v2.etf_monitor.analyzer import classify_etf_snapshot
from prism_v2.etf_monitor.contracts import (
    DEFAULT_MONITOR_UNIVERSE,
    MAX_DISCOVER_SYMBOLS,
    EtfCategory,
    EtfSnapshot,
    MonitorFetchError,
    MonitorReport,
    MonitorThresholds,
    MonitorValidationError,
    classify_etf_category,
    normalize_nse_etf_symbol,
    sanitize_terminal_text,
)
from prism_v2.market_data.contracts import (
    IST,
    DepthLevel,
    ExternalPayloadError,
    MarketDepth,
)
from prism_v2.market_data.inav import (
    NSE_ETF_HOME_URL,
    NSE_ETF_LIST_URL,
    NseCookieSession,
    build_nse_quote_url,
    build_nse_quote_warmup_url,
    extract_nse_symbol,
    is_inav_flag_active,
)


def _parse_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    cleaned = str(raw).replace(",", "").strip()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value


def _parse_positive_float(raw: object) -> float | None:
    value = _parse_float(raw)
    if value is None or value <= 0.0:
        return None
    return value


def _parse_non_negative_float(raw: object) -> float | None:
    value = _parse_float(raw)
    if value is None or value < 0.0:
        return None
    return value


def _parse_non_negative_int(raw: object) -> int | None:
    value = _parse_non_negative_float(raw)
    if value is None:
        return None
    return round(value)


def _first_positive_float(*candidates: object) -> float | None:
    for item in candidates:
        parsed = _parse_positive_float(item)
        if parsed is not None:
            return parsed
    return None


def _parse_book_side(
    raw_book: Mapping[str, object],
    price_prefix: str,
    qty_prefix: str,
) -> list[DepthLevel]:
    levels: list[DepthLevel] = []
    for idx in range(1, 6):
        px = _parse_positive_float(raw_book.get(f"{price_prefix}{idx}"))
        qty = _parse_non_negative_int(raw_book.get(f"{qty_prefix}{idx}"))
        if px is not None and qty is not None and qty > 0:
            levels.append(DepthLevel(price=px, quantity=qty, orders=1))
    return levels


def parse_nse_order_book(raw_book: object) -> MarketDepth | None:
    """Parse 5-level NSE NextApi orderBook mapping into MarketDepth when levels exist."""
    if not isinstance(raw_book, Mapping):
        return None
    bids = _parse_book_side(raw_book, "buyPrice", "buyQuantity")
    asks = _parse_book_side(raw_book, "sellPrice", "sellQuantity")
    if not bids and not asks:
        return None
    return MarketDepth.from_levels(bids, asks)


def _extract_inav_from_mapping(section: Mapping[str, object]) -> float | None:
    for key in ("inav", "iNav", "iNavValue", "inavValue", "INAV"):
        if key in section:
            parsed = _parse_positive_float(section[key])
            if parsed is not None:
                return parsed
    return None


def parse_nse_symbol_payload(
    raw_text: str,
    *,
    expected_symbol: str,
    asset_hint: str = "",
    category_hint: EtfCategory | None = None,
    thresholds: MonitorThresholds | None = None,
    fetched_at_ist: datetime | None = None,
) -> EtfSnapshot:
    """Validate untrusted NSE NextApi JSON into a classified EtfSnapshot."""
    canonical = normalize_nse_etf_symbol(expected_symbol)
    active_thresholds = thresholds or MonitorThresholds()
    now_ist = fetched_at_ist or datetime.now(IST)

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExternalPayloadError(f"Invalid NSE JSON for {canonical}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ExternalPayloadError(f"Expected JSON object for {canonical}")

    target: Mapping[str, object]
    if "equityResponse" in payload:
        eq_resp = payload.get("equityResponse")
        if not isinstance(eq_resp, list) or not eq_resp or not isinstance(eq_resp[0], Mapping):
            raise ExternalPayloadError(f"Missing equityResponse entry for {canonical}")
        target = eq_resp[0]
    else:
        target = payload

    extracted_sym = extract_nse_symbol(target)
    if extracted_sym is None:
        raise ExternalPayloadError(f"Missing NSE symbol identifier for {canonical}")
    try:
        normalized_extracted = normalize_nse_etf_symbol(extracted_sym)
    except MonitorValidationError as exc:
        raise ExternalPayloadError(f"Malformed NSE symbol {extracted_sym!r}") from exc
    if normalized_extracted != canonical:
        raise ExternalPayloadError(
            f"NSE symbol mismatch: expected {canonical}, got {normalized_extracted}"
        )

    meta_raw = target.get("metaData") if "metaData" in target else target.get("metadata")
    meta_map: Mapping[str, object] = meta_raw if isinstance(meta_raw, Mapping) else {}
    info_raw = target.get("info")
    info_map: Mapping[str, object] = info_raw if isinstance(info_raw, Mapping) else {}
    sec_raw = target.get("secInfo")
    sec_map: Mapping[str, object] = sec_raw if isinstance(sec_raw, Mapping) else {}
    price_raw = target.get("priceInfo")
    price_map: Mapping[str, object] = price_raw if isinstance(price_raw, Mapping) else {}
    trade_raw = target.get("tradeInfo")
    trade_map: Mapping[str, object] = trade_raw if isinstance(trade_raw, Mapping) else {}
    ob_raw = target.get("orderBook")
    ob_map: Mapping[str, object] = ob_raw if isinstance(ob_raw, Mapping) else {}

    ltp = _first_positive_float(
        trade_map.get("lastPrice"),
        ob_map.get("lastPrice"),
        meta_map.get("closePrice"),
    )
    if ltp is None:
        raise ExternalPayloadError(f"Missing positive LTP for {canonical}")

    raw_desc = (
        meta_map.get("companyName")
        or sec_map.get("issueDesc")
        or asset_hint
        or canonical
    )
    asset_description = (
        sanitize_terminal_text(raw_desc)
        or sanitize_terminal_text(asset_hint)
        or canonical
    )
    category = classify_etf_category(canonical, asset_description)
    if category == EtfCategory.OTHER and asset_hint:
        category = classify_etf_category(canonical, asset_hint)
    if category == EtfCategory.OTHER and category_hint is not None:
        category = category_hint

    inav_active = (
        is_inav_flag_active(target)
        and is_inav_flag_active(meta_map)
        and is_inav_flag_active(info_map)
        and is_inav_flag_active(price_map)
    )
    live_inav: float | None = None
    if inav_active:
        live_inav = _extract_inav_from_mapping(price_map) or _extract_inav_from_mapping(meta_map)

    t1_nav = _parse_positive_float(price_map.get("nav"))
    raw_nav_date = price_map.get("navDate")
    t1_nav_date = sanitize_terminal_text(raw_nav_date, max_len=40) or None

    depth = parse_nse_order_book(ob_raw)
    # Verified unit contract: tradeInfo.totalTradedValue is raw INR rupees;
    # tradeInfo.impactCost is percentage points (e.g. 0.06 -> 0.0006 decimal ratio).
    daily_turnover_inr = _parse_non_negative_float(trade_map.get("totalTradedValue"))
    impact_raw = _parse_non_negative_float(trade_map.get("impactCost"))
    impact_cost_pct = (impact_raw / 100.0) if impact_raw is not None else None
    traded_volume = _parse_non_negative_int(trade_map.get("totalTradedVolume"))

    exchange_ts = sanitize_terminal_text(target.get("lastUpdateTime"), max_len=40) or None

    return classify_etf_snapshot(
        symbol=canonical,
        asset_description=asset_description,
        category=category,
        ltp=ltp,
        live_inav=live_inav,
        t1_nav=t1_nav,
        t1_nav_date=t1_nav_date,
        depth=depth,
        impact_cost_pct=impact_cost_pct,
        daily_turnover_inr=daily_turnover_inr,
        traded_volume=traded_volume,
        exchange_timestamp_raw=exchange_ts,
        fetched_at_ist=now_ist,
        thresholds=active_thresholds,
        inav_flag_inactive=not inav_active,
        error=None,
    )


def screen_nse_etf_candidates(
    raw_text: str,
    *,
    top_n: int = 10,
    category: EtfCategory | None = None,
    min_screen_turnover_inr: float = 1_000_000.0,
) -> tuple[tuple[str, EtfCategory, str], ...]:
    """Deterministically screen /api/etf rows by |LTP vs T-1 NAV| dislocation and turnover."""
    if (
        isinstance(top_n, bool)
        or not isinstance(top_n, int)
        or not (1 <= top_n <= MAX_DISCOVER_SYMBOLS)
    ):
        raise MonitorValidationError(
            f"top_n must be an integer between 1 and {MAX_DISCOVER_SYMBOLS}, got {top_n!r}"
        )
    if (
        isinstance(min_screen_turnover_inr, bool)
        or not isinstance(min_screen_turnover_inr, (int, float))
        or not math.isfinite(min_screen_turnover_inr)
        or min_screen_turnover_inr < 0.0
    ):
        raise MonitorValidationError("min_screen_turnover_inr must be finite and >= 0")

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise MonitorFetchError(f"Invalid NSE /api/etf JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise MonitorFetchError("Expected JSON object from NSE /api/etf")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise MonitorFetchError("Missing 'data' list in NSE /api/etf response")

    scored: dict[str, tuple[tuple[float, float, str], str, EtfCategory, str]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_sym = row.get("symbol")
        try:
            sym = normalize_nse_etf_symbol(raw_sym)
        except MonitorValidationError:
            continue
        ltp = _parse_positive_float(row.get("ltP"))
        if ltp is None:
            continue
        trd_val = _parse_non_negative_float(row.get("trdVal")) or 0.0
        if trd_val < min_screen_turnover_inr:
            continue
        assets_str = sanitize_terminal_text(row.get("assets")) or sym
        row_cat = classify_etf_category(sym, assets_str)
        if category is not None and row_cat != category:
            continue

        t1_nav = _parse_positive_float(row.get("nav"))
        # Rank computable T-1 dislocations first (-abs_prem <= 0); missing T-1 NAV sorts last (+1).
        prem_key = -abs((ltp - t1_nav) / t1_nav) if t1_nav is not None else 1.0
        sort_key = (prem_key, -trd_val, sym)
        prev = scored.get(sym)
        if prev is None or sort_key < prev[0]:
            scored[sym] = (sort_key, sym, row_cat, assets_str)

    ranked = sorted(scored.values(), key=lambda item: item[0])[:top_n]
    return tuple((sym, cat, desc) for _, sym, cat, desc in ranked)


class EtfMonitorClient:
    """Zero-credential NSE ETF monitor client with pooled batches and fault isolation."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 8.0,
        request_delay_seconds: float = 0.25,
        thresholds: MonitorThresholds | None = None,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0.0
        ):
            raise MonitorValidationError("timeout_seconds must be finite and > 0")
        if (
            isinstance(request_delay_seconds, bool)
            or not isinstance(request_delay_seconds, (int, float))
            or not math.isfinite(request_delay_seconds)
            or request_delay_seconds < 0.0
        ):
            raise MonitorValidationError("request_delay_seconds must be finite and >= 0")
        self.timeout_seconds = float(timeout_seconds)
        self.request_delay_seconds = float(request_delay_seconds)
        self.thresholds = thresholds or MonitorThresholds()
        self._sleep_fn = sleep_fn
        self._http_client = http_client
        self._session = NseCookieSession(
            timeout_seconds=self.timeout_seconds,
            http_client=http_client,
        )

    @contextmanager
    def _scoped_session(self) -> Iterator[NseCookieSession]:
        if self._http_client is not None:
            yield self._session
            return
        with httpx.Client(timeout=self.timeout_seconds, follow_redirects=True) as batch_client:
            yield NseCookieSession(
                timeout_seconds=self.timeout_seconds,
                http_client=batch_client,
            )

    def _fetch_with_session(
        self,
        session: NseCookieSession,
        symbol: str,
        *,
        asset_hint: str = "",
        category_hint: EtfCategory | None = None,
    ) -> EtfSnapshot:
        canonical = normalize_nse_etf_symbol(symbol)
        fallback_cat = category_hint or classify_etf_category(canonical, asset_hint)
        now_ist = datetime.now(IST)
        quote_url = build_nse_quote_url(canonical)
        warmup_url = build_nse_quote_warmup_url(canonical)

        try:
            raw_text = session.get_text(
                quote_url,
                referer=warmup_url,
                warmup_url=warmup_url,
                warm_cookies=True,
            )
            return parse_nse_symbol_payload(
                raw_text,
                expected_symbol=canonical,
                asset_hint=asset_hint,
                category_hint=fallback_cat,
                thresholds=self.thresholds,
                fetched_at_ist=now_ist,
            )
        except (httpx.HTTPError, ExternalPayloadError, ValueError, RuntimeError) as exc:
            err_msg = sanitize_terminal_text(f"{type(exc).__name__}: {exc}", max_len=160)
            return classify_etf_snapshot(
                symbol=canonical,
                asset_description=asset_hint or canonical,
                category=fallback_cat,
                ltp=None,
                live_inav=None,
                t1_nav=None,
                t1_nav_date=None,
                depth=None,
                impact_cost_pct=None,
                daily_turnover_inr=None,
                traded_volume=None,
                exchange_timestamp_raw=None,
                fetched_at_ist=now_ist,
                thresholds=self.thresholds,
                error=err_msg,
            )

    def fetch_symbol(
        self,
        symbol: str,
        *,
        asset_hint: str = "",
        category_hint: EtfCategory | None = None,
    ) -> EtfSnapshot:
        """Fetch and classify one NSE ETF, converting fetch/parse errors to FETCH_FAILED."""
        return self._fetch_with_session(
            self._session,
            symbol,
            asset_hint=asset_hint,
            category_hint=category_hint,
        )

    def _collect_symbols(
        self,
        entries: Sequence[tuple[str, EtfCategory | None, str]],
        *,
        mode: Literal["watchlist", "custom", "discover_top"],
        category_filter: EtfCategory | None = None,
        session: NseCookieSession | None = None,
    ) -> MonitorReport:
        if not entries:
            return MonitorReport(
                fetched_at_ist=datetime.now(IST),
                snapshots=(),
                warnings=("No NSE ETF symbols matched filter criteria",),
                mode=mode,
            )

        snapshots: list[EtfSnapshot] = []
        warnings: list[str] = []

        def _run_with(active_sess: NseCookieSession) -> None:
            for idx, (sym, cat_hint, desc_hint) in enumerate(entries):
                if idx > 0 and self.request_delay_seconds > 0.0:
                    self._sleep_fn(self.request_delay_seconds)
                snap = self._fetch_with_session(
                    active_sess,
                    sym,
                    asset_hint=desc_hint,
                    category_hint=cat_hint,
                )
                if category_filter is not None and snap.category != category_filter:
                    continue
                snapshots.append(snap)
                if snap.error is not None:
                    warnings.append(f"{snap.symbol}: {snap.error}")

        if session is not None:
            _run_with(session)
        else:
            with self._scoped_session() as batch_sess:
                _run_with(batch_sess)

        if category_filter is not None and not snapshots and not warnings:
            warnings.append(f"No NSE ETF symbols matched category {category_filter.value}")

        return MonitorReport(
            fetched_at_ist=datetime.now(IST),
            snapshots=tuple(snapshots),
            warnings=tuple(warnings),
            mode=mode,
        )

    def monitor_symbols(
        self,
        symbols: Sequence[str],
        *,
        category: EtfCategory | None = None,
        mode: Literal["watchlist", "custom"] = "custom",
    ) -> MonitorReport:
        """Fetch live valuation and liquidity snapshots for normalized deduplicated symbols."""
        if isinstance(symbols, (str, bytes)) or not symbols:
            raise MonitorValidationError(
                "symbols must be a non-empty sequence of tickers, not a bare string"
            )
        seen: set[str] = set()
        entries: list[tuple[str, EtfCategory | None, str]] = []
        for raw_sym in symbols:
            canonical = normalize_nse_etf_symbol(raw_sym)
            if canonical in seen:
                continue
            seen.add(canonical)
            known_cat = DEFAULT_MONITOR_UNIVERSE.get(canonical)
            if category is not None and known_cat is not None and known_cat != category:
                continue
            entries.append((canonical, known_cat, ""))
        return self._collect_symbols(entries, mode=mode, category_filter=category)

    def monitor_watchlist(
        self,
        *,
        category: EtfCategory | None = None,
    ) -> MonitorReport:
        """Run the curated default 9-ETF NSE monitor scan (optionally filtered by category)."""
        return self.monitor_symbols(
            tuple(DEFAULT_MONITOR_UNIVERSE.keys()),
            category=category,
            mode="watchlist",
        )

    def discover_and_monitor(
        self,
        *,
        top_n: int = 10,
        category: EtfCategory | None = None,
        min_screen_turnover_inr: float = 1_000_000.0,
    ) -> MonitorReport:
        """Screen NSE /api/etf and fetch live NextApi iNAV/orderBook for top-N candidates."""
        if (
            isinstance(top_n, bool)
            or not isinstance(top_n, int)
            or not (1 <= top_n <= MAX_DISCOVER_SYMBOLS)
        ):
            raise MonitorValidationError(
                f"top_n must be between 1 and {MAX_DISCOVER_SYMBOLS}, got {top_n!r}"
            )
        with self._scoped_session() as batch_sess:
            try:
                list_text = batch_sess.get_text(
                    NSE_ETF_LIST_URL,
                    referer=NSE_ETF_HOME_URL,
                    warmup_url=NSE_ETF_HOME_URL,
                    warm_cookies=True,
                )
            except httpx.HTTPError as exc:
                raise MonitorFetchError(
                    f"Failed to fetch NSE ETF discovery feed: {type(exc).__name__}"
                ) from exc

            candidates = screen_nse_etf_candidates(
                list_text,
                top_n=top_n,
                category=category,
                min_screen_turnover_inr=min_screen_turnover_inr,
            )
            if not candidates:
                return MonitorReport(
                    fetched_at_ist=datetime.now(IST),
                    snapshots=(),
                    warnings=("No NSE ETF candidates matched discovery filter criteria",),
                    mode="discover_top",
                )
            entries = [(sym, cat, desc) for sym, cat, desc in candidates]
            return self._collect_symbols(entries, mode="discover_top", session=batch_sess)
