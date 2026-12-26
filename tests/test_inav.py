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


def test_fallback_to_nse_inav_when_motilal_fails() -> None:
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
