"""Offline TDD tests for prism_v2.etf_monitor (Task 1 contracts -> Task 4 CLI)."""

from __future__ import annotations

import ast
import csv
import json
import os
from datetime import datetime
from pathlib import Path
from typing import cast

import httpx
import pytest

from prism_v2.etf_monitor.analyzer import classify_etf_snapshot
from prism_v2.etf_monitor.client import (
    EtfMonitorClient,
    parse_nse_symbol_payload,
    screen_nse_etf_candidates,
)
from prism_v2.etf_monitor.contracts import (
    DEFAULT_MONITOR_UNIVERSE,
    EtfCategory,
    INavStatus,
    MonitorFetchError,
    MonitorReport,
    MonitorThresholds,
    MonitorValidationError,
    MonitorVerdict,
    classify_etf_category,
    normalize_nse_etf_symbol,
)
from prism_v2.etf_monitor.renderer import (
    append_monitor_csv,
    format_monitor_json,
    format_monitor_table,
    render_monitor_html,
    write_monitor_html,
)
from prism_v2.market_data.contracts import IST, DepthLevel, ExternalPayloadError, MarketDepth
from prism_v2.market_data.inav import (
    NSE_ETF_HOME_URL,
    NSE_ETF_LIST_URL,
    build_nse_quote_url,
)


def test_normalize_nse_etf_symbol_and_validation() -> None:
    assert normalize_nse_etf_symbol("MON100") == "MON100"
    assert normalize_nse_etf_symbol("  mon100.ns ") == "MON100"
    assert normalize_nse_etf_symbol("mafang-eq") == "MAFANG"
    assert normalize_nse_etf_symbol("M&M-EQ") == "M&M"
    assert normalize_nse_etf_symbol("NIFTY100") == "NIFTY100"

    for bad in ("", "   ", "MON100?a=1", "MON100/bar", "MON 100", "A" * 21, "MON100.NS-EQ"):
        with pytest.raises(MonitorValidationError):
            normalize_nse_etf_symbol(bad)


def test_default_monitor_universe_and_category_classifier() -> None:
    expected = {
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
    assert set(DEFAULT_MONITOR_UNIVERSE.keys()) == set(expected.keys())
    for sym, cat in expected.items():
        assert DEFAULT_MONITOR_UNIVERSE[sym] == cat
        assert classify_etf_category(sym) == cat

    assert classify_etf_category("MASPTOP50", "S&P 500 Top 50 Index") == EtfCategory.OVERSEAS
    assert classify_etf_category("GOLDETF", "Domestic Gold Price") == EtfCategory.PRECIOUS_METAL
    assert classify_etf_category("SDL26", "Nifty SDL Plus Gilt") == EtfCategory.FIXED_INCOME
    assert classify_etf_category("ITBEES", "Nifty IT Index") == EtfCategory.INDIAN_EQUITY
    assert classify_etf_category("CUSTOMETF", "Unclassified Theme") == EtfCategory.OTHER


def test_monitor_thresholds_validation_and_enums() -> None:
    defaults = MonitorThresholds()
    assert defaults.max_premium_pct == pytest.approx(0.025)
    assert defaults.max_discount_pct == pytest.approx(0.025)
    assert defaults.max_spread_pct == pytest.approx(0.0035)
    assert defaults.order_size_inr == pytest.approx(20_000.0)
    assert defaults.min_depth_multiple == pytest.approx(2.0)
    assert defaults.min_turnover_inr == pytest.approx(50_000_000.0)
    assert defaults.max_impact_cost_pct == pytest.approx(0.0025)

    assert MonitorVerdict.FETCH_FAILED.value == "FETCH_FAILED"
    assert INavStatus.LIVE_INAV.value == "LIVE_INAV"

    with pytest.raises(MonitorValidationError):
        MonitorThresholds(max_premium_pct=0.0)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(max_premium_pct=float("nan"))
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(max_discount_pct=1.0)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(max_spread_pct=1.0)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(order_size_inr=-500.0)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(min_depth_multiple=0.5)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(min_turnover_inr=-1.0)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(max_impact_cost_pct=1.0)
    with pytest.raises(MonitorValidationError):
        MonitorThresholds(max_premium_pct=cast(float, True))


def _make_nextapi_payload(
    *,
    symbol: str,
    company_name: str,
    last_price: float | None,
    close_price: float | None = None,
    order_last_price: float | None = None,
    inav: float | None = None,
    is_inav: object = "True",
    nav: float | None = None,
    nav_date: str = "29-Dec-2026",
    impact_cost: float | None = 0.05,
    turnover_inr: float | None = 200_000_000.0,
    traded_volume: int | None = 1_000_000,
    order_book: dict[str, object] | None = None,
    last_update_time: str = "30-Dec-2026 15:30:00",
) -> str:
    ob = order_book
    if ob is not None and order_last_price is not None:
        ob = {**ob, "lastPrice": order_last_price}
    return json.dumps(
        {
            "equityResponse": [
                {
                    "metaData": {
                        "symbol": symbol,
                        "companyName": company_name,
                        "closePrice": close_price if close_price is not None else 0,
                    },
                    "priceInfo": {
                        "inav": inav if inav is not None else 0,
                        "isINav": is_inav,
                        "nav": nav if nav is not None else 0,
                        "navDate": nav_date,
                    },
                    "tradeInfo": {
                        "lastPrice": last_price,
                        "impactCost": impact_cost,
                        "totalTradedValue": turnover_inr,
                        "totalTradedVolume": traded_volume,
                    },
                    "orderBook": ob,
                    "lastUpdateTime": last_update_time,
                }
            ]
        }
    )


def test_parse_nse_symbol_payload_units_captured_2026_12_30_cases() -> None:
    thresholds = MonitorThresholds()

    # 1. MAFANG +35.90% overseas premium with one-sided closing auction ask book (post-close)
    mafang = parse_nse_symbol_payload(
        _make_nextapi_payload(
            symbol="MAFANG",
            company_name="Mirae Asset NYSE FANG+ ETF",
            last_price=220.50,
            close_price=219.62,
            inav=162.25,
            nav=162.067,
            impact_cost=0.09,
            turnover_inr=76_343_154.55,
            traded_volume=345_085,
            order_book={
                "buyPrice1": 0,
                "buyQuantity1": 0,
                "sellPrice1": 219.62,
                "sellQuantity1": 54,
            },
        ),
        expected_symbol="MAFANG",
        thresholds=thresholds,
    )
    assert mafang.verdict == MonitorVerdict.OVERPRICED_BLOCK
    assert mafang.inav_status == INavStatus.LIVE_INAV
    assert mafang.premium_pct == pytest.approx((220.50 - 162.25) / 162.25)
    assert mafang.impact_cost_pct == pytest.approx(0.0009)
    assert mafang.daily_turnover_inr == pytest.approx(76_343_154.55)
    assert mafang.depth is not None and mafang.depth.spread_pct is None
    assert any("PREMIUM_ABOVE_CAP" in r for r in mafang.reasons)
    # One-sided book with >= Rs.5 Cr turnover & <= 0.25% impact does NOT add turnover warning
    assert not any("TURNOVER_BELOW_MIN" in r or "ASK_DEPTH" in r for r in mafang.reasons)

    # 2. HNGSNGBEES: inav=0 despite isINav="True" + low turnover -> ILLIQUID_OR_WIDE
    hangseng = parse_nse_symbol_payload(
        _make_nextapi_payload(
            symbol="HNGSNGBEES",
            company_name="Nippon Hang Seng ETF",
            last_price=422.12,
            inav=0,
            is_inav="True",
            nav=401.2723,
            impact_cost=0.07,
            turnover_inr=17_286_590.31,
            traded_volume=40_829,
            order_book=None,
        ),
        expected_symbol="HNGSNGBEES",
        thresholds=thresholds,
    )
    assert hangseng.inav_status == INavStatus.STALE_T1_NAV_ONLY
    assert hangseng.live_inav is None
    assert hangseng.premium_pct is None
    assert hangseng.t1_nav == pytest.approx(401.2723)
    assert hangseng.t1_nav_premium_pct == pytest.approx((422.12 - 401.2723) / 401.2723)
    assert hangseng.verdict == MonitorVerdict.ILLIQUID_OR_WIDE
    assert "STALE_T1_NAV_ONLY" in hangseng.reasons
    assert any("TURNOVER_BELOW_MIN" in r for r in hangseng.reasons)

    # 3. NIFTYBEES: inav=0 but high Rs.279.6 Cr turnover -> UNVERIFIED_INAV
    nifty = parse_nse_symbol_payload(
        _make_nextapi_payload(
            symbol="NIFTYBEES",
            company_name="Nippon Nifty BeES",
            last_price=286.0,
            inav=0,
            nav=288.4637,
            impact_cost=0.02,
            turnover_inr=2_795_914_208.76,
            order_book=None,
        ),
        expected_symbol="NIFTYBEES",
        thresholds=thresholds,
    )
    assert nifty.verdict == MonitorVerdict.UNVERIFIED_INAV
    assert nifty.reasons == ("STALE_T1_NAV_ONLY",)

    # 4. LIQUIDCASE live fair & liquid + LTP fallback (tradeInfo None -> metaData closePrice)
    liq = parse_nse_symbol_payload(
        _make_nextapi_payload(
            symbol="LIQUIDCASE",
            company_name="Zerodha Liquid ETF",
            last_price=None,
            close_price=117.71,
            inav=117.71,
            nav=117.6928,
            impact_cost=0.01,
            turnover_inr=3_264_543_008.38,
            order_book={
                "buyPrice1": 117.70,
                "buyQuantity1": 500,
                "sellPrice1": 117.72,
                "sellQuantity1": 600,
            },
        ),
        expected_symbol="LIQUIDCASE",
        thresholds=thresholds,
    )
    assert liq.verdict == MonitorVerdict.FAIR_LIQUID
    assert liq.ltp == pytest.approx(117.71)
    assert liq.depth is not None and liq.depth.spread_pct == pytest.approx(0.02 / 117.71)

    # 5. Reject wrong symbol mismatch or missing LTP
    with pytest.raises(ExternalPayloadError):
        parse_nse_symbol_payload(
            _make_nextapi_payload(
                symbol="OTHER",
                company_name="Other",
                last_price=100.0,
                inav=100.0,
            ),
            expected_symbol="MON100",
        )
    with pytest.raises(ExternalPayloadError):
        parse_nse_symbol_payload(
            _make_nextapi_payload(
                symbol="MON100",
                company_name="Mon100",
                last_price=0.0,
                close_price=0.0,
                inav=250.0,
            ),
            expected_symbol="MON100",
        )


def test_verdict_precedence_crossed_book_discount_and_active_depth_vs_post_close() -> None:
    now = datetime.now(IST)
    t = MonitorThresholds()

    # Crossed live book + discount (-5%) -> DISCOUNT_ALERT wins precedence, BOTH reasons captured
    crossed_depth = MarketDepth.from_levels(
        [DepthLevel(price=101.0, quantity=100, orders=1)],
        [DepthLevel(price=100.0, quantity=100, orders=1)],
    )
    assert crossed_depth.spread_pct is None
    crossed_discount = classify_etf_snapshot(
        symbol="GOLDBEES",
        asset_description="Gold",
        category=EtfCategory.PRECIOUS_METAL,
        ltp=95.0,
        live_inav=100.0,
        t1_nav=100.0,
        t1_nav_date="29-Dec-2026",
        depth=crossed_depth,
        impact_cost_pct=0.0002,
        daily_turnover_inr=200_000_000.0,
        traded_volume=100_000,
        exchange_timestamp_raw="30-Dec-2026 14:00:00",
        fetched_at_ist=now,
        thresholds=t,
    )
    assert crossed_discount.verdict == MonitorVerdict.DISCOUNT_ALERT
    assert any("DISCOUNT_BELOW_FLOOR" in r for r in crossed_discount.reasons)
    assert any("CROSSED_ORDER_BOOK" in r for r in crossed_discount.reasons)

    # Two-sided wide + shallow ask depth ignores post-close turnover heuristic
    two_sided_wide = MarketDepth.from_levels(
        [DepthLevel(price=100.0, quantity=100, orders=1)],
        [DepthLevel(price=101.0, quantity=100, orders=1)],
    )
    wide_snap = classify_etf_snapshot(
        symbol="GILT5YBEES",
        asset_description="Gilt",
        category=EtfCategory.FIXED_INCOME,
        ltp=100.5,
        live_inav=100.5,
        t1_nav=100.4,
        t1_nav_date="29-Dec-2026",
        depth=two_sided_wide,
        impact_cost_pct=0.005,
        daily_turnover_inr=10_000_000.0,
        traded_volume=10_000,
        exchange_timestamp_raw="30-Dec-2026 14:00:00",
        fetched_at_ist=now,
        thresholds=t,
    )
    assert wide_snap.verdict == MonitorVerdict.ILLIQUID_OR_WIDE
    assert any("SPREAD_ABOVE_MAX" in r for r in wide_snap.reasons)
    assert any("ASK_DEPTH_BELOW_MIN" in r for r in wide_snap.reasons)
    assert not any("TURNOVER_BELOW_MIN" in r or "IMPACT_COST" in r for r in wide_snap.reasons)

    # High impact cost on closed book -> ILLIQUID_OR_WIDE even if turnover is high
    high_impact = classify_etf_snapshot(
        symbol="TESTETF",
        asset_description="Test",
        category=EtfCategory.OTHER,
        ltp=100.0,
        live_inav=100.0,
        t1_nav=100.0,
        t1_nav_date="29-Dec-2026",
        depth=None,
        impact_cost_pct=0.004,  # 0.40% > 0.25%
        daily_turnover_inr=100_000_000.0,
        traded_volume=100_000,
        exchange_timestamp_raw="30-Dec-2026 16:00:00",
        fetched_at_ist=now,
        thresholds=t,
    )
    assert high_impact.verdict == MonitorVerdict.ILLIQUID_OR_WIDE
    assert any("IMPACT_COST_ABOVE_MAX" in r for r in high_impact.reasons)


def test_screen_nse_etf_candidates_deterministic_and_client_isolation() -> None:
    etf_list_payload = json.dumps(
        {
            "data": [
                {
                    "symbol": "LOWVOL",
                    "assets": "Nasdaq",
                    "ltP": "200",
                    "nav": "100",
                    "trdVal": "1000",
                },
                {
                    "symbol": "NONAV",
                    "assets": "Gold ETF",
                    "ltP": "100",
                    "nav": "0",
                    "trdVal": "90000000",
                },
                {
                    "symbol": "MON100",
                    "assets": "Nasdaq100",
                    "ltP": "278.25",
                    "nav": "253.93",
                    "trdVal": "201922549",
                },
                {
                    "symbol": "MAFANG",
                    "assets": "NYSE FANG+",
                    "ltP": "220.50",
                    "nav": "162.07",
                    "trdVal": "76343154",
                },
                {
                    "symbol": "BAD?SYM",
                    "assets": "Nasdaq",
                    "ltP": "100",
                    "nav": "90",
                    "trdVal": "50000000",
                },
                {
                    "symbol": "GOLDBEES",
                    "assets": "Gold",
                    "ltP": "101.07",
                    "nav": "102.42",
                    "trdVal": "2938997936",
                },
            ]
        }
    )
    candidates = screen_nse_etf_candidates(etf_list_payload, top_n=5)
    assert [sym for sym, _, _ in candidates] == ["MAFANG", "MON100", "GOLDBEES", "NONAV"]

    overseas_only = screen_nse_etf_candidates(
        etf_list_payload, top_n=5, category=EtfCategory.OVERSEAS
    )
    assert [sym for sym, _, _ in overseas_only] == ["MAFANG", "MON100"]

    with pytest.raises(MonitorValidationError):
        screen_nse_etf_candidates(etf_list_payload, top_n=26)

    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == NSE_ETF_HOME_URL or url.startswith("https://www.nseindia.com/get-quotes/equity"):
            return httpx.Response(200, text="cookie-ok")
        if url == NSE_ETF_LIST_URL:
            return httpx.Response(200, text=etf_list_payload)
        if url == build_nse_quote_url("MAFANG"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="MAFANG",
                    company_name="Mirae NYSE FANG+",
                    last_price=220.5,
                    inav=162.25,
                    nav=162.07,
                    turnover_inr=76_343_154.0,
                ),
            )
        if url == build_nse_quote_url("MON100"):
            return httpx.Response(500, text="server error")
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = EtfMonitorClient(
            request_delay_seconds=0.1,
            http_client=http_client,
            sleep_fn=sleeps.append,
        )
        report = client.discover_and_monitor(top_n=2, category=EtfCategory.OVERSEAS)

    assert report.mode == "discover_top"
    assert [s.symbol for s in report.snapshots] == ["MAFANG", "MON100"]
    assert report.snapshots[0].verdict == MonitorVerdict.OVERPRICED_BLOCK
    # Single-symbol HTTP 500 degrades ONLY MON100 to FETCH_FAILED
    assert report.snapshots[1].verdict == MonitorVerdict.FETCH_FAILED
    assert report.snapshots[1].error is not None
    assert sleeps == [0.1]

    def fail_etf_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="blocked")

    with httpx.Client(transport=httpx.MockTransport(fail_etf_handler)) as fail_http:
        fail_client = EtfMonitorClient(request_delay_seconds=0.0, http_client=fail_http)
        with pytest.raises(MonitorFetchError):
            fail_client.discover_and_monitor(top_n=5)


def test_renderer_table_json_formula_safe_csv_and_xss_safe_html(tmp_path: Path) -> None:
    now = datetime.now(IST)
    t = MonitorThresholds()

    overpriced = classify_etf_snapshot(
        symbol="MAFANG",
        asset_description="=CMD('calc') <script>alert(1)</script> NYSE FANG+",
        category=EtfCategory.OVERSEAS,
        ltp=220.50,
        live_inav=162.25,
        t1_nav=162.07,
        t1_nav_date="29-Dec-2026",
        depth=None,
        impact_cost_pct=0.0009,
        daily_turnover_inr=76_343_154.55,
        traded_volume=345_085,
        exchange_timestamp_raw="30-Dec-2026 15:30:00",
        fetched_at_ist=now,
        thresholds=t,
    )
    stale_nav_only = classify_etf_snapshot(
        symbol="HNGSNGBEES",
        asset_description="Hang Seng ETF",
        category=EtfCategory.OVERSEAS,
        ltp=422.12,
        live_inav=None,
        t1_nav=401.2723,
        t1_nav_date="29-Dec-2026",
        depth=None,
        impact_cost_pct=0.0007,
        daily_turnover_inr=17_286_590.31,
        traded_volume=40_829,
        exchange_timestamp_raw="30-Dec-2026 15:30:00",
        fetched_at_ist=now,
        thresholds=t,
    )
    fair = classify_etf_snapshot(
        symbol="LIQUIDCASE",
        asset_description="Zerodha Liquid ETF",
        category=EtfCategory.FIXED_INCOME,
        ltp=117.71,
        live_inav=117.71,
        t1_nav=117.69,
        t1_nav_date="29-Dec-2026",
        depth=MarketDepth.from_levels(
            [DepthLevel(price=117.70, quantity=1000, orders=1)],
            [DepthLevel(price=117.72, quantity=1000, orders=1)],
        ),
        impact_cost_pct=0.0001,
        daily_turnover_inr=3_264_543_008.38,
        traded_volume=27_733_778,
        exchange_timestamp_raw="30-Dec-2026 15:30:00",
        fetched_at_ist=now,
        thresholds=t,
    )
    report = MonitorReport(
        fetched_at_ist=now,
        snapshots=(fair, stale_nav_only, overpriced),
        warnings=(),
        mode="watchlist",
    )

    table = format_monitor_table(report, sort_by="verdict")
    assert "MAFANG" in table
    assert "OVERPRICED_BLOCK" in table
    assert table.index("MAFANG") < table.index("LIQUIDCASE")
    assert "HNGSNGBEES" in table
    assert "[T-1 NAV]" in table

    parsed_json = json.loads(format_monitor_json(report, sort_by="turnover"))
    assert parsed_json["mode"] == "watchlist"
    assert [row["symbol"] for row in parsed_json["snapshots"]] == [
        "LIQUIDCASE",
        "MAFANG",
        "HNGSNGBEES",
    ]

    csv_path = tmp_path / "logs" / "etf_history.csv"
    assert append_monitor_csv(report, csv_path) == 3
    assert append_monitor_csv(report, csv_path) == 3
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert len(rows) == 7  # 1 header + 3 rows appended twice
    mafang_row = next(r for r in rows[1:] if r[2] == "MAFANG")
    assert mafang_row[3].startswith("'=CMD(")

    # Empty path rejected cleanly
    with pytest.raises(MonitorValidationError):
        append_monitor_csv(report, tmp_path)

    html_path = tmp_path / "monitor.html"
    html_text = render_monitor_html(report)
    write_monitor_html(report, html_path)
    assert html_path.is_file()
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "https://cdn." not in html_text
    assert "innerHTML" not in html_text
    assert "classList.toggle" in html_text


def test_cli_entrypoints_zero_credential_forwarding_and_architecture_boundary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prism_v2 import etf_monitor
    from prism_v2.etf_monitor.cli import main as monitor_main
    from prism_v2.handoff_cli import cli as handoff_cli

    # Public __init__ surface sanity
    assert "EtfMonitorClient" in etf_monitor.__all__

    # Architectural isolation: etf_monitor never imports broker, ledger, rebalancer, or handoff_cli
    pkg_dir = Path("src/prism_v2/etf_monitor")
    for py_file in pkg_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "angel_one" not in alias.name
                    assert "tax_ledger" not in alias.name
                    assert "rebalancer" not in alias.name
                    assert "handoff_cli" not in alias.name
                    assert "SmartApi" not in alias.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert "angel_one" not in node.module
                assert "tax_ledger" not in node.module
                assert "rebalancer" not in node.module
                assert "handoff_cli" not in node.module
                assert "SmartApi" not in node.module

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == NSE_ETF_HOME_URL or url.startswith("https://www.nseindia.com/get-quotes/equity"):
            return httpx.Response(200, text="ok")
        if url == NSE_ETF_LIST_URL:
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "data": [
                            {
                                "symbol": "MON100",
                                "assets": "Nasdaq100",
                                "ltP": "278.25",
                                "nav": "253.93",
                                "trdVal": "201922549",
                            }
                        ]
                    }
                ),
            )
        if url == build_nse_quote_url("MON100"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="MON100",
                    company_name="Motilal Nasdaq 100",
                    last_price=278.25,
                    inav=254.10,
                    nav=253.93,
                    turnover_inr=201_922_549.0,
                ),
            )
        if url == build_nse_quote_url("LIQUIDCASE"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="LIQUIDCASE",
                    company_name="Zerodha Liquid ETF",
                    last_price=117.71,
                    inav=117.71,
                    nav=117.69,
                    turnover_inr=3_264_543_008.0,
                ),
            )
        return httpx.Response(500, text="fail")

    csv_out = tmp_path / "hist.csv"
    html_out = tmp_path / "snap.html"
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        code = monitor_main(
            [
                "--symbols",
                "MON100,LIQUIDCASE",
                "--json",
                "--log-csv",
                str(csv_out),
                "--html-out",
                str(html_out),
                "--delay",
                "0",
            ],
            http_client=http_client,
        )
        assert code == 0
        out = json.loads(capsys.readouterr().out)
        assert [row["symbol"] for row in out["snapshots"]] == ["MON100", "LIQUIDCASE"]
        assert csv_out.is_file()
        assert html_out.is_file()

        code_disc = monitor_main(
            ["--discover-top", "1", "--category", "overseas", "--delay", "0"],
            http_client=http_client,
        )
        assert code_disc == 0
        assert "MON100" in capsys.readouterr().out

        # Invalid arguments return exit 1
        assert monitor_main(["--symbols", "BAD?SYM", "--delay", "0"], http_client=http_client) == 1
        capsys.readouterr()
        assert monitor_main(["--discover-top", "99"], http_client=http_client) == 1
        capsys.readouterr()

    # All-failed batch exits 2 cleanly
    def all_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="down")

    with httpx.Client(transport=httpx.MockTransport(all_fail)) as fail_client:
        assert (
            monitor_main(
                ["--symbols", "MON100", "--delay", "0"],
                http_client=fail_client,
            )
            == 2
        )
        capsys.readouterr()

    # Guard #3: `prism monitor` forwards strictly BEFORE broker secret scan or DB lookup
    def forbid_secrets(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("Should not scan broker configs for `prism monitor`")

    monkeypatch.setattr(handoff_cli, "extract_config_file_secrets", forbid_secrets)
    forwarded: list[list[str]] = []

    def fake_monitor_main(argv: list[str] | None = None) -> int:
        forwarded.append(list(argv or ()))
        return 0

    monkeypatch.setattr(handoff_cli, "etf_monitor_main", fake_monitor_main)
    assert handoff_cli.main(["monitor", "--symbols", "MON100", "--json"]) == 0
    assert forwarded == [["--symbols", "MON100", "--json"]]
    parsed = handoff_cli.build_parser().parse_args(["monitor", "--symbols", "MON100"])
    assert parsed.command == "monitor"
    assert parsed.symbols == "MON100"


def test_reconciliation_regressions_validation_pooling_classification_and_security(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from prism_v2.etf_monitor import __init__ as etf_init
    from prism_v2.etf_monitor.cli import main as monitor_main
    from prism_v2.etf_monitor.contracts import EtfSnapshot

    # 0. Importing prism_v2.etf_monitor must NOT load prism_v2.etf_monitor.__main__
    assert etf_init is not None
    assert "prism_v2.etf_monitor.__main__" not in sys.modules

    # 3/8. Double-suffix symmetry and Sensex / Goldman category fixes
    for bad_sym in ("MON100-EQ.NS", "MON100.NS-EQ", "MON100.NS.NS", "MON100-EQ-EQ"):
        with pytest.raises(MonitorValidationError):
            normalize_nse_etf_symbol(bad_sym)

    assert (
        classify_etf_category("SENSEXIETF", "ICICI Prudential S&P BSE Sensex ETF")
        == EtfCategory.INDIAN_EQUITY
    )
    assert (
        classify_etf_category("GSNIFTY", "Goldman Sachs Nifty BeES")
        == EtfCategory.INDIAN_EQUITY
    )

    # Category hint honored cleanly when NextApi description lacks clear keywords
    parsed_hinted = parse_nse_symbol_payload(
        _make_nextapi_payload(
            symbol="MYETF",
            company_name="Custom Mutual Fund Scheme",
            last_price=100.0,
            inav=100.0,
            turnover_inr=80_000_000.0,
        ),
        expected_symbol="MYETF",
        category_hint=EtfCategory.OVERSEAS,
    )
    assert parsed_hinted.category == EtfCategory.OVERSEAS

    # 6. Finiteness, bool, MarketDepth NaN, and naive datetime rejection
    now = datetime.now(IST)
    naive_now = datetime(2026, 12, 30, 15, 0)
    bad_depth_nan = MarketDepth(
        best_bid=100.0,
        best_ask=100.2,
        spread_pct=float("nan"),
        top5_ask_notional=100_000.0,
        bids=(),
        asks=(),
    )
    with pytest.raises(MonitorValidationError):
        classify_etf_snapshot(
            symbol="GOLDBEES",
            asset_description="Gold",
            category=EtfCategory.PRECIOUS_METAL,
            ltp=100.0,
            live_inav=100.0,
            t1_nav=None,
            t1_nav_date=None,
            depth=bad_depth_nan,
            impact_cost_pct=0.0001,
            daily_turnover_inr=100_000_000.0,
            traded_volume=1000,
            exchange_timestamp_raw=None,
            fetched_at_ist=now,
            thresholds=MonitorThresholds(),
        )
    with pytest.raises(MonitorValidationError):
        classify_etf_snapshot(
            symbol="GOLDBEES",
            asset_description="Gold",
            category=EtfCategory.PRECIOUS_METAL,
            ltp=cast(float, True),
            live_inav=100.0,
            t1_nav=None,
            t1_nav_date=None,
            depth=None,
            impact_cost_pct=float("nan"),
            daily_turnover_inr=100_000_000.0,
            traded_volume=1000,
            exchange_timestamp_raw=None,
            fetched_at_ist=naive_now,
            thresholds=MonitorThresholds(),
        )
    with pytest.raises(MonitorValidationError):
        EtfSnapshot(
            symbol="GOLDBEES",
            asset_description="Gold",
            category=EtfCategory.PRECIOUS_METAL,
            ltp=100.0,
            live_inav=100.0,
            inav_status=INavStatus.LIVE_INAV,
            premium_pct=0.0,
            t1_nav=None,
            t1_nav_date=None,
            t1_nav_premium_pct=None,
            depth=None,
            impact_cost_pct=float("inf"),
            daily_turnover_inr=100_000_000.0,
            traded_volume=1000,
            exchange_timestamp_raw=None,
            fetched_at_ist=now,
            verdict=MonitorVerdict.FAIR_LIQUID,
            reasons=("OK",),
        )

    # 7. EtfMonitorClient timeout check, bare str guard, pooling, ANSI stripping
    with pytest.raises(MonitorValidationError):
        EtfMonitorClient(timeout_seconds=float("nan"))
    client_val = EtfMonitorClient(request_delay_seconds=0.0)
    with pytest.raises(MonitorValidationError):
        client_val.monitor_symbols("MON100")

    warmups = 0

    def pooled_batch_handler(request: httpx.Request) -> httpx.Response:
        nonlocal warmups
        url = str(request.url)
        if "get-quotes" in url:
            warmups += 1
            return httpx.Response(200, text="ok")
        if url == build_nse_quote_url("MON100"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="MON100",
                    company_name="Motilal\x1b[31m\n\tNasdaq 100",
                    last_price=278.25,
                    inav=254.10,
                    turnover_inr=200_000_000.0,
                ),
            )
        return httpx.Response(
            200,
            text=_make_nextapi_payload(
                symbol="GOLDBEES",
                company_name="Gold BeES",
                last_price=101.07,
                inav=101.22,
                turnover_inr=200_000_000.0,
            ),
        )

    transport = httpx.MockTransport(pooled_batch_handler)
    orig_cls = httpx.Client

    def patched_httpx_client(
        timeout: httpx.Timeout | float = 8.0,
        follow_redirects: bool = False,
    ) -> httpx.Client:
        return orig_cls(timeout=timeout, follow_redirects=follow_redirects, transport=transport)

    monkeypatch.setattr(httpx, "Client", patched_httpx_client)
    batch_report = EtfMonitorClient(request_delay_seconds=0.0).monitor_symbols(
        ["MON100", "GOLDBEES"]
    )
    assert warmups == 1
    assert "\x1b" not in batch_report.snapshots[0].asset_description
    assert "\n" not in batch_report.snapshots[0].asset_description

    # 3/2/9. Whitespace-leading formula injection, empty path, ancestor symlinks, & all 6 HTML cards
    standalone_discount = classify_etf_snapshot(
        symbol="GOLDBEES",
        asset_description="\n\v\f\xa0=CMD('calc')",
        category=EtfCategory.PRECIOUS_METAL,
        ltp=95.0,
        live_inav=100.0,
        t1_nav=None,
        t1_nav_date=None,
        depth=MarketDepth.from_levels([DepthLevel(price=95.0, quantity=500, orders=1)], []),
        impact_cost_pct=0.0001,
        daily_turnover_inr=None,  # triggers TURNOVER_MISSING on bid-only one-sided book
        traded_volume=None,
        exchange_timestamp_raw=None,
        fetched_at_ist=now,
        thresholds=MonitorThresholds(),
    )
    assert standalone_discount.verdict == MonitorVerdict.DISCOUNT_ALERT
    assert "TURNOVER_MISSING" in standalone_discount.reasons

    failed_snap = classify_etf_snapshot(
        symbol="BROKEN",
        asset_description="Broken",
        category=EtfCategory.OTHER,
        ltp=None,
        live_inav=None,
        t1_nav=None,
        t1_nav_date=None,
        depth=None,
        impact_cost_pct=None,
        daily_turnover_inr=None,
        traded_volume=None,
        exchange_timestamp_raw=None,
        fetched_at_ist=now,
        thresholds=MonitorThresholds(),
        error="HTTP 500",
    )
    rep2 = MonitorReport(
        fetched_at_ist=now,
        snapshots=(standalone_discount, failed_snap),
        warnings=("BROKEN: HTTP 500",),
        mode="custom",
    )
    html2 = render_monitor_html(rep2)
    assert "Discount Alert" in html2
    assert "Fetch Failed" in html2

    csv_safe_target = tmp_path / "safe.csv"
    assert append_monitor_csv(rep2, csv_safe_target) == 2
    with csv_safe_target.open("r", encoding="utf-8", newline="") as fh:
        rows2 = list(csv.reader(fh))
    assert rows2[1][3].startswith("'")

    for bad_path in (Path(""), Path("."), Path("   "), Path(" out.csv ")):
        with pytest.raises(MonitorValidationError):
            append_monitor_csv(rep2, bad_path)

    real_dir = tmp_path / "real_target"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_ancestor"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        # Windows without Developer Mode raises WinError 1314; test ancestor symlink via fake below.
        assert isinstance(exc, (OSError, NotImplementedError))
    else:
        with pytest.raises(MonitorValidationError):
            append_monitor_csv(rep2, sym_dir / "nested" / "out.csv")
        with pytest.raises(MonitorValidationError):
            write_monitor_html(rep2, sym_dir / "nested" / "out.html")

    # Deterministic ancestor-symlink mock guaranteeing coverage on all OS permission levels
    fake_sym_parent = tmp_path / "mock_sym" / "nested"
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda p: True if p.name == "mock_sym" else orig_is_symlink(p),
    )
    with pytest.raises(MonitorValidationError):
        append_monitor_csv(rep2, fake_sym_parent / "out.csv")
    with pytest.raises(MonitorValidationError):
        write_monitor_html(rep2, fake_sym_parent / "out.html")
    monkeypatch.undo()

    # 5. CLI validates output path BEFORE hitting network, applies --category, exits 2 on FetchError
    hits = 0
    quote_hits = 0

    def counting_handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits, quote_hits
        hits += 1
        url = str(request.url)
        if "GetQuoteApi" in url:
            quote_hits += 1
        if url == NSE_ETF_LIST_URL:
            return httpx.Response(500, text="etf feed down")
        if url == build_nse_quote_url("MON100"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="MON100",
                    company_name="Motilal Nasdaq 100",
                    last_price=278.25,
                    inav=254.10,
                    turnover_inr=200_000_000.0,
                ),
            )
        if url == build_nse_quote_url("MAFANG"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="MAFANG",
                    company_name="Mirae NYSE FANG+",
                    last_price=220.50,
                    inav=162.25,
                    turnover_inr=80_000_000.0,
                ),
            )
        if url == build_nse_quote_url("HNGSNGBEES"):
            return httpx.Response(
                200,
                text=_make_nextapi_payload(
                    symbol="HNGSNGBEES",
                    company_name="Nippon Hang Seng",
                    last_price=422.12,
                    inav=0,
                    nav=401.27,
                    turnover_inr=17_000_000.0,
                ),
            )
        return httpx.Response(200, text="ok")

    with httpx.Client(transport=httpx.MockTransport(counting_handler)) as cli_http:
        # Empty --log-csv rejected BEFORE network calls (hits remains 0)
        assert monitor_main(["--log-csv", "   "], http_client=cli_http) == 1
        capsys.readouterr()
        assert hits == 0

        # --discover-top MonitorFetchError exits 2 cleanly
        assert monitor_main(["--discover-top", "5", "--delay", "0"], http_client=cli_http) == 2
        capsys.readouterr()

        # --category filters watchlist to overseas symbols only (3 quotes, not 9)
        quote_before = quote_hits
        assert (
            monitor_main(
                ["--category", "overseas", "--json", "--delay", "0"],
                http_client=cli_http,
            )
            == 0
        )
        cat_out = json.loads(capsys.readouterr().out)
        assert {r["symbol"] for r in cat_out["snapshots"]} == {
            "MON100",
            "MAFANG",
            "HNGSNGBEES",
        }
        assert quote_hits - quote_before == 3




