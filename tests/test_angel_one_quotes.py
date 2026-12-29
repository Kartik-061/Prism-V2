"""Tests for Angel One FULL depth quotes, partial fallbacks, candles, and ScripMaster (Task 4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import pyotp
import pytest

from prism_v2.market_data.angel_one import (
    AngelOneQuoteClient,
    parse_nse_eq_scrip_master,
)
from prism_v2.market_data.contracts import QuoteSource


def _write_creds(root: Path) -> None:
    cfg = root / "config" / "broker_angel_one.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps(
            {
                "API_KEY": "DUMMY_KEY",
                "CLIENT_CODE": "C1001",
                "PIN": "1234",
                "TOTP_KEY": pyotp.random_base32(),
            }
        ),
        encoding="utf-8",
    )


def test_batched_full_depth_and_partial_alt_token_plus_stale_fallback(tmp_path: Path) -> None:
    _write_creds(tmp_path)

    cache_dir = tmp_path / "data" / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "latest_closes.csv").write_text(
        "Date,NIFTYBEES.NS,JUNIORBEES.NS,MON100.NS,GOLDBEES.NS,SILVERBEES.NS,LIQUIDCASE.NS\n"
        "2026-12-24,270.0,700.0,180.0,62.0,90.0,108.5\n",
        encoding="utf-8",
    )
    (cache_dir / "scrip_master_nse.json").write_text(
        json.dumps(
            [
                {"exch_seg": "NSE", "symbol": "LIQUIDCASE-EQ", "token": "21750"},
            ]
        ),
        encoding="utf-8",
    )

    ltp_calls: list[tuple[str, str, str]] = []
    full_calls: list[list[str]] = []

    class FakeSession:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            return {"status": True, "data": {"jwtToken": "Bearer JWT_OK"}}

        def getfeedToken(self) -> str:
            return "FEED_OK"

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            assert mode == "FULL"
            tokens = exchangeTokens["NSE"]
            full_calls.append(list(tokens))
            return {
                "status": True,
                "data": {
                    "fetched": [
                        {
                            "tradingSymbol": "NIFTYBEES-EQ",
                            "symbolToken": "10576",
                            "ltp": 275.25,
                            "depth": {
                                "buy": [{"price": 275.10, "quantity": 100, "orders": 2}],
                                "sell": [{"price": 275.40, "quantity": 150, "orders": 3}],
                            },
                        },
                        {
                            "tradingSymbol": "LIQUIDCASE-EQ",
                            "symbolToken": "21750",
                            "ltp": 109.12,
                            "depth": {
                                "buy": [{"price": 109.11, "quantity": 5000, "orders": 4}],
                                "sell": [{"price": 109.13, "quantity": 6000, "orders": 5}],
                            },
                        },
                    ],
                    "unfetched": [{"symbolToken": "22739"}],
                },
            }

        def ltpData(self, exchange: str, tradingsymbol: str, symboltoken: str) -> dict[str, Any]:
            ltp_calls.append((exchange, tradingsymbol, symboltoken))
            if tradingsymbol == "MON100-EQ" and symboltoken == "14925":
                return {"status": True, "data": {"ltp": 182.75}}
            return {"status": False, "message": "Token unavailable"}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {
                "status": True,
                "data": [
                    ["2026-12-23T00:00:00+05:30", 274.0, 276.0, 273.5, 275.0, 12000],
                    ["2026-12-24T00:00:00+05:30", 275.0, 276.5, 274.5, 275.25, 14000],
                ],
            }

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=FakeSession,
        rate_limit_sleep=0.0,
    )
    quotes = client.get_all_quotes()
    assert "21750" in full_calls[0]

    assert quotes["NIFTYBEES.NS"].source == QuoteSource.ANGEL_ONE_LIVE
    assert quotes["NIFTYBEES.NS"].ltp == pytest.approx(275.25)
    assert quotes["NIFTYBEES.NS"].depth is not None
    assert quotes["NIFTYBEES.NS"].depth.spread_pct == pytest.approx(0.30 / 275.25)

    assert quotes["LIQUIDCASE.NS"].source == QuoteSource.ANGEL_ONE_LIVE
    assert quotes["LIQUIDCASE.NS"].token == "21750"

    # MON100 fell back from primary 22739 -> alt_token 14925 and stayed ANGEL_ONE_LIVE
    assert quotes["MON100.NS"].source == QuoteSource.ANGEL_ONE_LIVE
    assert quotes["MON100.NS"].token == "14925"
    assert quotes["MON100.NS"].ltp == pytest.approx(182.75)
    assert ("NSE", "MON100-EQ", "22739") in ltp_calls
    assert ("NSE", "MON100-EQ", "14925") in ltp_calls

    # GOLDBEES had neither FULL nor ltpData -> degraded strictly per-symbol to LOCAL_FALLBACK_STALE
    assert quotes["GOLDBEES.NS"].source == QuoteSource.LOCAL_FALLBACK_STALE
    assert quotes["GOLDBEES.NS"].ltp == pytest.approx(62.0)

    candles = client.get_historical_candles("NIFTYBEES", days=5)
    assert list(candles.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert isinstance(candles.index, pd.DatetimeIndex)
    assert candles.index.tz is None
    assert float(candles["Close"].iloc[-1]) == pytest.approx(275.25)

    single = client.get_quote("NIFTYBEES")
    assert single.source == QuoteSource.ANGEL_ONE_LIVE


def test_sibling_config_discovery_and_candle_error_when_offline(tmp_path: Path) -> None:
    codex_root = tmp_path / "CODEX"
    project_root = codex_root / "Prism-V2"
    sibling_cfg = codex_root / "Prism-Terminal" / "config" / "broker_angel_one.json"
    project_root.mkdir(parents=True)
    sibling_cfg.parent.mkdir(parents=True)
    sibling_cfg.write_text(
        json.dumps(
            {
                "API_KEY": "SIBLING_KEY",
                "CLIENT_CODE": "SIB1",
                "PIN": "2468",
                "TOTP_KEY": pyotp.random_base32(),
            }
        ),
        encoding="utf-8",
    )

    client = AngelOneQuoteClient(
        project_root=project_root,
        allow_sibling_config=True,
        auto_connect=False,
    )
    assert client.credentials is not None
    assert client.credentials.client_code == "SIB1"

    from prism_v2.market_data.contracts import HistoricalFetchError

    with pytest.raises(HistoricalFetchError):
        client.get_historical_candles("NIFTYBEES", days=5)


def test_cached_scrip_master_overrides_static_token_and_filters_zero_qty_depth(
    tmp_path: Path,
) -> None:
    _write_creds(tmp_path)
    cache_dir = tmp_path / "data" / "cache"
    cache_dir.mkdir(parents=True)
    # Override NIFTYBEES-EQ token from static 10576 -> 99111 via scrip_master_nse.json
    (cache_dir / "scrip_master_nse.json").write_text(
        json.dumps([{"exch_seg": "NSE", "symbol": "NIFTYBEES-EQ", "token": "99111"}]),
        encoding="utf-8",
    )

    seen_tokens: list[list[str]] = []

    class DepthFilterSession:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            return {"status": True, "data": {"jwtToken": "Bearer OK"}}

        def getfeedToken(self) -> str:
            return "FEED"

        def getMarketData(self, mode: str, exchangeTokens: dict[str, list[str]]) -> dict[str, Any]:
            seen_tokens.append(list(exchangeTokens["NSE"]))
            return {
                "status": True,
                "data": {
                    "fetched": [
                        {
                            "tradingSymbol": "NIFTYBEES-EQ",
                            "symbolToken": "99111",
                            "ltp": 280.0,
                            "depth": {
                                "buy": [
                                    {"price": 279.0, "quantity": 0, "orders": 0},
                                    {"price": 279.5, "quantity": 100, "orders": 2},
                                ],
                                "sell": [
                                    {"price": 280.5, "quantity": 0, "orders": 0},
                                    {"price": 280.2, "quantity": 200, "orders": 1},
                                ],
                            },
                        }
                    ]
                },
            }

        def ltpData(self, exchange: str, tradingsymbol: str, symboltoken: str) -> dict[str, Any]:
            if tradingsymbol == "GOLDBEES-EQ":
                return {"status": True, "data": {"ltp": 65.0}}
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {
                "status": True,
                "data": [
                    ["2026-12-24T09:15:00+05:30", 279.0, 280.0, 278.5, 279.5, 1000],
                    ["2026-12-24T09:30:00+05:30", 279.5, 281.0, 279.0, 280.5, 1500],
                ],
            }

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=DepthFilterSession,
        rate_limit_sleep=0.0,
    )
    quotes = client.get_all_quotes(["NIFTYBEES", "GOLDBEES"])
    assert "99111" in seen_tokens[0]
    assert quotes["NIFTYBEES.NS"].token == "99111"
    assert quotes["NIFTYBEES.NS"].depth is not None
    # Zero-qty level 0 filtered out -> real best bid/ask are 279.5 / 280.2
    assert quotes["NIFTYBEES.NS"].depth.best_bid == pytest.approx(279.5)
    assert quotes["NIFTYBEES.NS"].depth.best_ask == pytest.approx(280.2)
    # Primary-token ltpData fallback carries explicit depth=None warning
    assert quotes["GOLDBEES.NS"].warning is not None
    assert "depth=None" in quotes["GOLDBEES.NS"].warning

    intraday = client.get_historical_candles("NIFTYBEES", days=1, interval="FIFTEEN_MINUTE")
    assert len(intraday) == 2


def test_unsorted_and_malformed_fallback_csv_degrades_safely(tmp_path: Path) -> None:
    cache_dir = tmp_path / "data" / "cache"
    cache_dir.mkdir(parents=True)
    # Unsorted descending dates -> should sort ascending and return 2026-12-24 (275.0), not 200.0
    (cache_dir / "latest_closes.csv").write_text(
        "Date,NIFTYBEES.NS\n2026-12-24,275.0\n2026-01-01,200.0\n",
        encoding="utf-8",
    )
    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        auto_connect=False,
    )
    snap = client.get_quote("NIFTYBEES")
    assert snap.source == QuoteSource.LOCAL_FALLBACK_STALE
    assert snap.ltp == pytest.approx(275.0)

    # Integer-indexed CSV must not fabricate 1970-01-01
    (cache_dir / "latest_closes.csv").write_text("idx,NIFTYBEES.NS\n0,275.0\n1,280.0\n")
    snap_bad = client.get_quote("NIFTYBEES")
    assert snap_bad.source == QuoteSource.UNAVAILABLE


def test_day1_empty_cache_returns_unavailable_without_filenotfounderror(tmp_path: Path) -> None:
    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        auto_connect=False,
    )
    quotes = client.get_all_quotes()
    assert len(quotes) == 6
    for snap in quotes.values():
        assert snap.source == QuoteSource.UNAVAILABLE
        assert snap.ltp is None


def test_scrip_master_filters_strictly_nse_and_exact_eq_symbols(tmp_path: Path) -> None:
    raw_master: list[dict[str, object]] = [
        {"exch_seg": "BSE", "symbol": "LIQUIDCASE-EQ", "token": "999999"},
        {"exch_seg": "NSE", "symbol": "LIQUIDCASE-BL", "token": "888888"},
        {"exch_seg": "NSE", "symbol": "LIQUIDCASE-EQ", "token": "22473"},
        {"exch_seg": "NSE", "symbol": "GILT5YBEES-EQ", "token": "2937"},
        {"exch_seg": "NSE", "symbol": "MON100-EQ", "token": "14925"},
        {"exch_seg": "NSE", "symbol": "SILVERBEES-EQ", "token": "11736"},
        {"exch_seg": "NSE", "symbol": "RELIANCE-EQ", "token": "2885"},
    ]
    parsed = parse_nse_eq_scrip_master(
        raw_master,
        target_trading_symbols=("LIQUIDCASE-EQ", "GILT5YBEES-EQ", "MON100-EQ", "SILVERBEES-EQ"),
    )
    assert parsed == {
        "LIQUIDCASE-EQ": "22473",
        "GILT5YBEES-EQ": "2937",
        "MON100-EQ": "14925",
        "SILVERBEES-EQ": "11736",
    }

    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        auto_connect=False,
    )
    resolved = client.refresh_scrip_master(fetcher=lambda _url: raw_master)
    assert resolved["LIQUIDCASE-EQ"] == "22473"
    assert resolved["GILT5YBEES-EQ"] == "2937"
    assert (tmp_path / "data" / "cache" / "scrip_master_nse.json").exists()


def test_connect_records_redacted_last_connect_error_and_clears_on_success(
    tmp_path: Path,
) -> None:
    _write_creds(tmp_path)
    totp_val = ""
    cfg_data = json.loads((tmp_path / "config" / "broker_angel_one.json").read_text())
    totp_val = str(cfg_data["TOTP_KEY"])

    def raising_factory(api_key: str) -> Any:
        raise ModuleNotFoundError(
            f"No module named 'websocket' for api_key={api_key} pin=1234 totp={totp_val}"
        )

    client_exc = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=raising_factory,
        rate_limit_sleep=0.0,
        auto_connect=True,
    )
    assert client_exc.is_connected is False
    assert client_exc.last_connect_error is not None
    assert "ModuleNotFoundError" in client_exc.last_connect_error
    assert "DUMMY_KEY" not in client_exc.last_connect_error
    assert "1234" not in client_exc.last_connect_error
    assert totp_val not in client_exc.last_connect_error

    q = client_exc.get_quote("NIFTYBEES")
    assert q.source == QuoteSource.UNAVAILABLE
    assert q.warning is not None
    assert "ModuleNotFoundError" in q.warning

    calls = [0]

    class FlakyStatusSession:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            calls[0] += 1
            if calls[0] == 1:
                return {
                    "status": False,
                    "errorcode": "AB1007",
                    "message": "Invalid credentials for DUMMY_KEY pin=1234",
                }
            if calls[0] == 2:
                return {"status": True, "data": {}}
            return {"status": True, "data": {"jwtToken": "Bearer OK_JWT"}}

        def getfeedToken(self) -> str:
            return "FEED_OK"

        def ltpData(
            self, exchange: str, tradingsymbol: str, symboltoken: str
        ) -> dict[str, Any]:
            return {"status": False}

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    client_flaky = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=FlakyStatusSession,
        rate_limit_sleep=0.0,
        auto_connect=True,
    )
    assert client_flaky.is_connected is False
    assert client_flaky.last_connect_error is not None
    assert "AB1007" in client_flaky.last_connect_error
    assert "DUMMY_KEY" not in client_flaky.last_connect_error
    assert "1234" not in client_flaky.last_connect_error

    assert client_flaky.connect() is False
    assert client_flaky.last_connect_error is not None
    assert "jwtToken" in client_flaky.last_connect_error

    assert client_flaky.connect() is True
    assert client_flaky.last_connect_error is None


def test_post_connect_quote_errors_record_redacted_last_quote_error_and_reset_when_healthy(
    tmp_path: Path,
) -> None:
    _write_creds(tmp_path)
    calls = [0]

    class QuoteFailureSession:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            return {"status": True, "data": {"jwtToken": "Bearer OK_JWT"}}

        def getfeedToken(self) -> str:
            return "FEED_OK"

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            calls[0] += 1
            if calls[0] == 1:
                return {
                    "status": False,
                    "errorcode": "AB1004",
                    "message": "Rate limit exceeded for DUMMY_KEY pin=1234",
                }
            return {
                "status": True,
                "data": {
                    "fetched": [
                        {
                            "tradingSymbol": "NIFTYBEES-EQ",
                            "symbolToken": "10576",
                            "ltp": 287.60,
                            "depth": {
                                "buy": [{"price": 287.55, "quantity": 100, "orders": 1}],
                                "sell": [{"price": 287.65, "quantity": 100, "orders": 1}],
                            },
                        }
                    ]
                },
            }

        def ltpData(self, exchange: str, tradingsymbol: str, symboltoken: str) -> dict[str, Any]:
            if calls[0] == 1:
                return {
                    "status": False,
                    "errorcode": "AB2001",
                    "message": "Token blocked Bearer JWT_RAW_XYZ",
                }
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=QuoteFailureSession,
        rate_limit_sleep=0.0,
        auto_connect=True,
    )
    assert client.is_connected is True

    degraded = client.get_all_quotes(["NIFTYBEES"])
    snap_bad = degraded["NIFTYBEES.NS"]
    assert snap_bad.source == QuoteSource.UNAVAILABLE
    assert client.last_quote_error is not None
    assert "AB1004" in client.last_quote_error or "AB2001" in client.last_quote_error
    assert "DUMMY_KEY" not in client.last_quote_error
    assert "1234" not in client.last_quote_error
    assert "JWT_RAW_XYZ" not in client.last_quote_error
    assert snap_bad.warning is not None
    assert client.last_quote_error in snap_bad.warning

    healthy = client.get_all_quotes(["NIFTYBEES"])
    assert healthy["NIFTYBEES.NS"].source == QuoteSource.ANGEL_ONE_LIVE
    assert client.last_quote_error is None


def test_unconfigured_credentials_diagnostic_dict_redaction_and_per_symbol_isolation(
    tmp_path: Path,
) -> None:
    from prism_v2.market_data.angel_one import BrokerCredentials, _sanitize_broker_error

    # 1. Missing credentials under auto_connect=True populates last_connect_error
    no_creds = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        auto_connect=True,
    )
    assert no_creds.is_connected is False
    assert no_creds.last_connect_error == "Angel One credentials not configured"

    # 2. Dict/JSON-quoted secrets + active tokens redacted without splitting [REDACTED]
    creds = BrokerCredentials(
        api_key="SECRET_API_VAL",
        client_code="CL900",
        pin="0987",
        totp_key=pyotp.random_base32(),
    )
    raw_msg = (
        "{'refreshToken': 'REF_SECRET_999', 'feedToken': 'FEED_SEC_1', "
        "'X-PrivateKey': 'PRIV_ABC', \"password\": \"space pass\"} "
        "Bearer MY_LIVE_JWT_TOKEN extra=" + ("x" * 240)
    )
    sanitized = _sanitize_broker_error(
        raw_msg,
        creds,
        extra_secrets=("MY_LIVE_JWT_TOKEN", "FEED_SEC_1"),
    )
    for leaked in ("REF_SECRET_999", "FEED_SEC_1", "PRIV_ABC", "space pass", "MY_LIVE_JWT_TOKEN"):
        assert leaked not in sanitized
    assert not sanitized.endswith("[REDAC")

    # 3. Cross-symbol isolation + connect() clearing stale last_quote_error
    _write_creds(tmp_path)

    class PerSymSession:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            return {"status": True, "data": {"jwtToken": "Bearer OK_JWT"}}

        def getfeedToken(self) -> str:
            return "FEED_OK"

        def getMarketData(self, mode: str, exchangeTokens: dict[str, list[str]]) -> dict[str, Any]:
            return {"status": True, "data": {"fetched": []}}

        def ltpData(self, exchange: str, tradingsymbol: str, symboltoken: str) -> dict[str, Any]:
            if tradingsymbol == "MON100-EQ" and symboltoken == "22739":
                return {"status": False, "errorcode": "AB2001", "message": "MON_TRANSIENT"}
            if tradingsymbol == "MON100-EQ" and symboltoken == "14925":
                return {"status": True, "data": {"ltp": 280.0}}
            if tradingsymbol == "GOLDBEES-EQ":
                return {"status": False, "errorcode": "AB1018", "message": "Token unavailable"}
            return {"status": True, "data": None}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    p_client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=PerSymSession,
        rate_limit_sleep=0.0,
        auto_connect=True,
    )
    out = p_client.get_all_quotes(["MON100", "GOLDBEES", "NIFTYBEES"])
    assert out["MON100.NS"].source == QuoteSource.ANGEL_ONE_LIVE
    assert out["GOLDBEES.NS"].warning is not None
    assert "MON_TRANSIENT" not in out["GOLDBEES.NS"].warning
    assert "AB1018" in out["GOLDBEES.NS"].warning
    assert out["NIFTYBEES.NS"].warning is not None
    assert p_client.last_quote_error is not None
    assert "MON_TRANSIENT" not in p_client.last_quote_error

    # Reconnect clears stale last_quote_error
    assert p_client.connect() is True
    assert p_client.last_quote_error is None
