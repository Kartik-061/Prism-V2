"""Fail-closed unit tests for MON100 live iNAV fetcher (Task 5)."""

from __future__ import annotations

import json

import httpx
import pytest

from prism_v2.market_data.contracts import ExternalPayloadError, INavSource
from prism_v2.market_data.inav import (
    MOTILAL_INAV_URL,
    NSE_MON100_URL,
    Mon100InavClient,
    parse_motilal_inav_payload,
    parse_nse_inav_payload,
)


def test_manual_override_valid_and_invalid() -> None:
    client = Mon100InavClient()

    snap = client.fetch_inav(manual_override=184.25)
    assert snap.symbol == "MON100.NS"
    assert snap.inav == pytest.approx(184.25)
    assert snap.source == INavSource.MANUAL_OVERRIDE
    assert snap.timestamp_ist is not None

    with pytest.raises(ExternalPayloadError):
        client.fetch_inav(manual_override=0.0)
    with pytest.raises(ExternalPayloadError):
        client.fetch_inav(manual_override=-10.0)
    with pytest.raises(ExternalPayloadError):
        client.fetch_inav(manual_override=float("nan"))


def test_motilal_payload_parsers_support_json_list_and_html_table() -> None:
    assert parse_motilal_inav_payload(json.dumps({"symbol": "MON100", "inav": 180.5})) == 180.5
    # Valid JSON with null iNAV must NOT fall through to HTML regex and grab LTP
    assert (
        parse_motilal_inav_payload(json.dumps({"symbol": "MON100", "ltp": 195.0, "inav": None}))
        is None
    )
    payload_list = json.dumps(
        [{"symbol": "OTHER", "iNav": 99.0}, {"symbol": "MON100-EQ", "iNav": "183.2"}]
    )
    assert parse_motilal_inav_payload(payload_list) == pytest.approx(183.2)
    html = "<table><tr><td>MON100</td><td>iNAV: ₹1,185.75</td></tr></table>"
    assert parse_motilal_inav_payload(html) == pytest.approx(1185.75)
    # Bare currency numbers near MON100 without an explicit iNAV label must return None
    assert (
        parse_motilal_inav_payload("<table><tr><td>MON100</td><td>AUM ₹9,000 Cr</td></tr></table>")
        is None
    )
    # Stray numbers (Nasdaq 100 / ISIN) without explicit iNAV/currency marker must return None
    assert (
        parse_motilal_inav_payload("<table><tr><td>MON100</td><td>Nasdaq 100</td></tr></table>")
        is None
    )
    assert (
        parse_motilal_inav_payload("<table><tr><td>MON100</td><td>INF247L01AP3</td></tr></table>")
        is None
    )
    other_html = "<table><tr><td>NIFTYBEES</td><td>270</td></tr></table>"
    assert parse_motilal_inav_payload(other_html) is None


def test_nse_payload_parser_rejects_malformed_wrong_symbol_or_non_positive() -> None:
    assert parse_nse_inav_payload("not-json") is None
    assert parse_nse_inav_payload("[]") is None
    assert (
        parse_nse_inav_payload(
            json.dumps({"info": {"symbol": "MON100"}, "priceInfo": {"iNavValue": "-5.0"}})
        )
        is None
    )
    # Missing or wrong NSE symbol must be rejected
    assert parse_nse_inav_payload(json.dumps({"priceInfo": {"iNavValue": "182.10"}})) is None
    assert (
        parse_nse_inav_payload(
            json.dumps({"info": {"symbol": "NIFTYBEES"}, "priceInfo": {"iNavValue": "275.0"}})
        )
        is None
    )
    assert (
        parse_nse_inav_payload(
            json.dumps({"info": {"symbol": "MON100"}, "priceInfo": {"iNavValue": "179.95"}})
        )
        == pytest.approx(179.95)
    )


def test_live_motilal_json_inav_parse() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == MOTILAL_INAV_URL:
            return httpx.Response(
                200,
                json={"data": [{"symbol": "MON100", "iNav": "181.45"}]},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = Mon100InavClient(http_client=http_client)
        snap = client.fetch_inav()

    assert snap.symbol == "MON100.NS"
    assert snap.inav == pytest.approx(181.45)
    assert snap.source == INavSource.MOTILAL_LIVE
    assert snap.timestamp_ist is not None


def test_live_nse_legacy_schema_primary_inav_parse() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == MOTILAL_INAV_URL:
            return httpx.Response(403, text="Forbidden")
        if url == NSE_MON100_URL:
            return httpx.Response(
                200,
                json={"info": {"symbol": "MON100"}, "priceInfo": {"iNavValue": "182.10"}},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = Mon100InavClient(http_client=http_client)
        snap = client.fetch_inav()

    assert snap.inav == pytest.approx(182.10)
    assert snap.source == INavSource.NSE_INAV_LIVE


def test_fallback_to_motilal_when_nse_fails_and_inav_flag_checks() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://www.nseindia.com/get-quotes/equity?symbol=MON100":
            return httpx.Response(200, text="ok")
        if url == NSE_MON100_URL:
            return httpx.Response(403, text="Forbidden")
        if url == MOTILAL_INAV_URL:
            return httpx.Response(
                200,
                json={"data": [{"symbol": "MON100", "iNav": "182.10"}]},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = Mon100InavClient(http_client=http_client)
        snap = client.fetch_inav()

    assert snap.inav == pytest.approx(182.10)
    assert snap.source == INavSource.MOTILAL_LIVE

    # Reject isINav: "False" inside metaData or top-level target as well as priceInfo
    meta_inactive = json.dumps(
        {
            "equityResponse": [
                {
                    "metaData": {"symbol": "MON100", "isINav": "False"},
                    "priceInfo": {"inav": 254.79},
                }
            ]
        }
    )
    assert parse_nse_inav_payload(meta_inactive) is None


def test_fail_closed_unavailable_never_synthesizes_inav() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == MOTILAL_INAV_URL:
            return httpx.Response(200, text=json.dumps({"unexpected": "shape"}))
        raise httpx.ReadTimeout("timed out", request=request)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = Mon100InavClient(http_client=http_client)
        snap = client.fetch_inav()

    assert snap.symbol == "MON100.NS"
    assert snap.inav is None
    assert snap.timestamp_ist is None
    assert snap.source == INavSource.UNAVAILABLE
    assert snap.error is not None


def test_updated_live_inav_urls_and_nse_next_api_schema() -> None:
    assert MOTILAL_INAV_URL == "https://www.motilaloswalmf.com/inav"
    assert (
        NSE_MON100_URL
        == "https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
        "?functionName=getSymbolData&marketType=N&series=EQ&symbol=MON100"
    )

    next_api_valid = json.dumps(
        {
            "equityResponse": [
                {
                    "metaData": {"symbol": "MON100", "series": "EQ"},
                    "priceInfo": {
                        "inav": 254.79,
                        "isINav": "True",
                        "nav": 254.4609,
                        "navDate": "24-Dec-2026",
                    },
                }
            ]
        }
    )
    assert parse_nse_inav_payload(next_api_valid) == pytest.approx(254.79)

    next_api_lowercase_meta = json.dumps(
        {
            "equityResponse": [
                {
                    "metadata": {"symbol": "MON100-EQ"},
                    "priceInfo": {"inav": "255.10", "isINav": True},
                }
            ]
        }
    )
    assert parse_nse_inav_payload(next_api_lowercase_meta) == pytest.approx(255.10)

    # Reject inactive iNAV flag ("False" / False), stale nav fallback, or wrong symbol
    next_api_inactive = json.dumps(
        {
            "equityResponse": [
                {
                    "metaData": {"symbol": "MON100"},
                    "priceInfo": {"inav": 254.79, "isINav": "False", "nav": 254.4609},
                }
            ]
        }
    )
    assert parse_nse_inav_payload(next_api_inactive) is None

    next_api_stale_nav_only = json.dumps(
        {
            "equityResponse": [
                {
                    "metaData": {"symbol": "MON100"},
                    "priceInfo": {"isINav": "True", "nav": 254.4609},
                }
            ]
        }
    )
    assert parse_nse_inav_payload(next_api_stale_nav_only) is None

    next_api_wrong_sym = json.dumps(
        {
            "equityResponse": [
                {
                    "metaData": {"symbol": "NIFTYBEES"},
                    "priceInfo": {"inav": 288.5, "isINav": "True"},
                }
            ]
        }
    )
    assert parse_nse_inav_payload(next_api_wrong_sym) is None
    assert parse_nse_inav_payload(json.dumps({"equityResponse": []})) is None


def test_live_nse_next_api_fallback_and_cookie_warmup_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_requests: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_requests.append(
            (url, request.headers.get("referer"), request.headers.get("accept-language"))
        )
        if url == MOTILAL_INAV_URL:
            return httpx.Response(200, text="<html><body>AEM error shell</body></html>")
        if url == "https://www.nseindia.com/get-quotes/equity?symbol=MON100":
            return httpx.Response(200, text="ok")
        if url == NSE_MON100_URL:
            return httpx.Response(
                200,
                json={
                    "equityResponse": [
                        {
                            "metaData": {"symbol": "MON100"},
                            "priceInfo": {"inav": 254.79, "isINav": "True", "nav": 254.4609},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_client_cls = httpx.Client

    def patched_client(
        timeout: httpx.Timeout | float = 5.0,
        follow_redirects: bool = False,
    ) -> httpx.Client:
        return orig_client_cls(
            timeout=timeout,
            follow_redirects=follow_redirects,
            transport=transport,
        )

    monkeypatch.setattr(httpx, "Client", patched_client)
    client = Mon100InavClient()
    snap = client.fetch_inav()

    assert snap.source == INavSource.NSE_INAV_LIVE
    assert snap.inav == pytest.approx(254.79)
    assert (
        "https://www.nseindia.com/get-quotes/equity?symbol=MON100",
        None,
        "en-US,en;q=0.9",
    ) in seen_requests
    assert (
        NSE_MON100_URL,
        "https://www.nseindia.com/get-quotes/equity?symbol=MON100",
        "en-US,en;q=0.9",
    ) in seen_requests
    # NSE NextApi primary should resolve without wasting a roundtrip to Motilal SPA
    assert not any(url == MOTILAL_INAV_URL for url, _, _ in seen_requests)


def test_pooled_http_client_still_warms_nse_cookies() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if url == "https://www.nseindia.com/get-quotes/equity?symbol=MON100":
            return httpx.Response(200, text="cookie-ok")
        if url == NSE_MON100_URL:
            assert request.headers.get("referer") == (
                "https://www.nseindia.com/get-quotes/equity?symbol=MON100"
            )
            return httpx.Response(
                200,
                json={
                    "equityResponse": [
                        {
                            "metaData": {"symbol": "MON100"},
                            "priceInfo": {"inav": 254.90, "isINav": "True"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as pooled:
        pooled_client = Mon100InavClient(http_client=pooled)
        snap = pooled_client.fetch_inav()
        snap2 = pooled_client.fetch_inav()

    assert snap.source == INavSource.NSE_INAV_LIVE
    assert snap2.source == INavSource.NSE_INAV_LIVE
    assert snap.inav == pytest.approx(254.90)
    # Pooled client warms NSE cookies only once across repeated fetch_inav calls
    assert seen_urls == [
        "https://www.nseindia.com/get-quotes/equity?symbol=MON100",
        NSE_MON100_URL,
        NSE_MON100_URL,
    ]


def test_warmup_timeout_aborts_nse_immediately_before_second_wait() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url == "https://www.nseindia.com/get-quotes/equity?symbol=MON100":
            raise httpx.ReadTimeout("warmup timeout", request=request)
        if url == NSE_MON100_URL:
            raise AssertionError("Should not fire un-cookied NSE request after warmup timeout")
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as pooled:
        snap = Mon100InavClient(http_client=pooled, timeout_seconds=5.0).fetch_inav()

    assert snap.source == INavSource.UNAVAILABLE
    assert calls == [
        "https://www.nseindia.com/get-quotes/equity?symbol=MON100",
        MOTILAL_INAV_URL,
    ]


def test_public_nse_helpers_and_exports_in_market_data() -> None:
    from prism_v2.market_data import (
        BROWSER_HEADERS,
        HTML_WARMUP_HEADERS,
        NSE_ETF_HOME_URL,
        NSE_ETF_LIST_URL,
        NseCookieSession,
        build_nse_quote_url,
        build_nse_quote_warmup_url,
        extract_nse_symbol,
        is_inav_flag_active,
    )

    assert "Accept-Language" in BROWSER_HEADERS
    assert "text/html" in HTML_WARMUP_HEADERS["Accept"]
    assert NSE_ETF_LIST_URL == "https://www.nseindia.com/api/etf"
    assert NSE_ETF_HOME_URL == "https://www.nseindia.com/market-data/exchange-traded-funds-etf"
    assert build_nse_quote_url("MON100") == NSE_MON100_URL
    assert (
        build_nse_quote_url("M&M")
        == "https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
        "?functionName=getSymbolData&marketType=N&series=EQ&symbol=M%26M"
    )
    assert (
        build_nse_quote_warmup_url("MAFANG")
        == "https://www.nseindia.com/get-quotes/equity?symbol=MAFANG"
    )

    assert extract_nse_symbol({"metaData": {"symbol": " mafang "}}) == "MAFANG"
    assert extract_nse_symbol({"metadata": {"symbol": "goldbees-eq"}}) == "GOLDBEES-EQ"
    assert extract_nse_symbol({"info": {"symbol": "MON100"}}) == "MON100"
    assert extract_nse_symbol({"symbol": "LIQUIDCASE"}) == "LIQUIDCASE"
    assert extract_nse_symbol({}) is None

    assert is_inav_flag_active({}) is True
    assert is_inav_flag_active({"isINav": True}) is True
    assert is_inav_flag_active({"isINav": "True"}) is True
    assert is_inav_flag_active({"isInav": "yes"}) is True
    assert is_inav_flag_active({"isINav": "False"}) is False
    assert is_inav_flag_active({"isINav": 1}) is False

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="ok")

    with httpx.Client(transport=httpx.MockTransport(handler)) as pooled:
        session = NseCookieSession(http_client=pooled, timeout_seconds=5.0)
        assert (
            session.get_text(
                build_nse_quote_url("MAFANG"),
                referer=build_nse_quote_warmup_url("MAFANG"),
                warmup_url=build_nse_quote_warmup_url("MAFANG"),
            )
            == "ok"
        )
        assert (
            session.get_text(
                NSE_ETF_LIST_URL,
                referer=NSE_ETF_HOME_URL,
                warmup_url=NSE_ETF_HOME_URL,
            )
            == "ok"
        )

    assert seen == [
        "https://www.nseindia.com/get-quotes/equity?symbol=MAFANG",
        "https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
        "?functionName=getSymbolData&marketType=N&series=EQ&symbol=MAFANG",
        NSE_ETF_LIST_URL,
    ]


def test_nse_cookie_session_validation_warmup_retry_and_per_origin_isolation() -> None:
    from prism_v2.market_data import (
        NseCookieSession,
        build_nse_quote_url,
        build_nse_quote_warmup_url,
    )

    for bad_timeout in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ExternalPayloadError):
            NseCookieSession(timeout_seconds=bad_timeout)

    for bad_sym in ("", "   ", "MON100.NS", "MON100-EQ", "MON100?x=1", "A" * 21):
        with pytest.raises(ExternalPayloadError):
            build_nse_quote_url(bad_sym)
        with pytest.raises(ExternalPayloadError):
            build_nse_quote_warmup_url(bad_sym)

    warmup_calls: list[str] = []
    attempt = [0]

    def retry_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "get-quotes" in url:
            warmup_calls.append(url)
            attempt[0] += 1
            if attempt[0] == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(200, text="warm-ok")
        if url.startswith("https://example.org/warm"):
            warmup_calls.append(url)
            return httpx.Response(200, text="other-origin")
        return httpx.Response(200, text="api-ok")

    with httpx.Client(transport=httpx.MockTransport(retry_handler)) as pooled:
        sess = NseCookieSession(http_client=pooled, timeout_seconds=5.0)
        # First call fails warmup (503) -> must NOT mark nseindia.com as warmed
        assert (
            sess.get_text(
                build_nse_quote_url("MON100"),
                warmup_url=build_nse_quote_warmup_url("MON100"),
            )
            == "api-ok"
        )
        # Second call to same origin retries warmup and succeeds
        assert (
            sess.get_text(
                build_nse_quote_url("MON100"),
                warmup_url=build_nse_quote_warmup_url("MON100"),
            )
            == "api-ok"
        )
        # Third call skips already-warmed nseindia.com, then different origin warms separately
        assert (
            sess.get_text(
                build_nse_quote_url("MAFANG"),
                warmup_url=build_nse_quote_warmup_url("MAFANG"),
            )
            == "api-ok"
        )
        assert (
            sess.get_text(
                "https://example.org/data",
                warmup_url="https://example.org/warm",
            )
            == "api-ok"
        )

    assert warmup_calls == [
        "https://www.nseindia.com/get-quotes/equity?symbol=MON100",
        "https://www.nseindia.com/get-quotes/equity?symbol=MON100",
        "https://example.org/warm",
    ]


