"""Read-only Angel One SmartAPI adapter with pre-import & post-init log suppression."""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from os import environ
from pathlib import Path
from typing import Any, Protocol, cast

import httpx
import numpy as np
import pandas as pd
import pyotp

from prism_v2.market_data.contracts import (
    IST,
    CredentialConfigError,
    DepthLevel,
    ExternalPayloadError,
    HistoricalFetchError,
    InstrumentSpec,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
)
from prism_v2.market_data.universe import (
    PRISM_UNIVERSE,
    get_active_instruments,
    get_instrument,
    normalize_symbol,
)

DEFAULT_RATE_LIMIT_SECONDS = 0.35
SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
)
_SIBLING_REPOS = ("Prism-Terminal", "Sector-Terminal", "Omni-Terminal")
_BROKER_LOGGERS = (
    "SmartApi",
    "SmartApi.smartConnect",
    "SmartApi.smartConnectV2",
    "SmartApi.smartApiWebsocket",
    "smartConnect",
    "urllib3",
    "urllib3.connectionpool",
    "requests",
    "logzero",
    "logzero_default",
)
_LOGGER_PREFIXES = ("SmartApi", "smartConnect", "urllib3", "requests", "logzero")
_ERR_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
)
_ERR_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9+/=._-]+")
_ERR_KEY_NAMES = (
    r"api_key|apikey|ANGEL_API_KEY|ANGEL_TOTP_KEY|ANGEL_PIN|ANGEL_CLIENT_CODE|"
    r"password|pin|totp|totp_key|totp_secret|jwtToken|refreshToken|"
    r"feedToken|client_code|clientcode|X-PrivateKey|Authorization"
)
_ERR_KV_QUOTED_RE = re.compile(
    rf"""(?i)(["']?(?:{_ERR_KEY_NAMES})["']?\s*[:=]\s*)(["'])([^"']+)\2"""
)
_ERR_KV_BARE_RE = re.compile(
    rf"""(?i)(["']?(?:{_ERR_KEY_NAMES})["']?\s*[:=]\s*)([^\s,;'"}}]+)"""
)


def _truncate_safe(text: str, limit: int = 220) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    cutoff = compact.rfind(" ", 0, limit - 3)
    if cutoff <= 0:
        cutoff = limit - 3
    open_bracket = compact.rfind("[", 0, cutoff)
    if open_bracket != -1 and "]" not in compact[open_bracket:cutoff]:
        cutoff = open_bracket
    return f"{compact[:cutoff].rstrip()}..."


def _sanitize_broker_error(
    raw_msg: str,
    creds: BrokerCredentials | None = None,
    *,
    extra_secrets: Sequence[str] = (),
) -> str:
    """Redact credentials, JWTs, Bearer tokens, and keys cleanly without mid-token splits."""
    cleaned = _ERR_JWT_RE.sub("[REDACTED]", raw_msg)
    cleaned = _ERR_BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _ERR_KV_QUOTED_RE.sub(r"\1\2[REDACTED]\2", cleaned)
    cleaned = _ERR_KV_BARE_RE.sub(r"\1[REDACTED]", cleaned)

    secrets_pool: list[str] = []
    if creds is not None:
        secrets_pool.extend([creds.api_key, creds.client_code, creds.pin, creds.totp_key])
    for val in extra_secrets:
        if val:
            secrets_pool.append(val)
            if val.lower().startswith("bearer "):
                bare = val.split(None, 1)[1].strip()
                if bare:
                    secrets_pool.append(bare)

    for secret in sorted(set(secrets_pool), key=len, reverse=True):
        if len(secret) >= 2:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return _truncate_safe(cleaned)


def _format_smartapi_error(
    prefix: str,
    resp_obj: object,
    creds: BrokerCredentials | None,
    *,
    extra_secrets: Sequence[str] = (),
) -> str:
    """Build sanitized diagnostic message for a failed or malformed SmartAPI response."""
    if not isinstance(resp_obj, dict):
        return f"{prefix} returned non-dict response"
    err_code = str(resp_obj.get("errorcode") or "").strip()
    err_msg = str(resp_obj.get("message") or "").strip()
    summary = (
        f"{err_code}: {err_msg}"
        if err_code and err_msg
        else err_code or err_msg or "status=False"
    )
    return _sanitize_broker_error(
        f"{prefix} failed ({summary})", creds, extra_secrets=extra_secrets
    )


class SmartApiSession(Protocol):
    """Minimal read-only SmartConnect protocol (mutating order methods omitted)."""

    def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
        """Authenticate user session via client code, PIN, and TOTP."""

    def getfeedToken(self) -> str:
        """Return session feed token."""

    def ltpData(self, exchange: str, tradingsymbol: str, symboltoken: str) -> dict[str, Any]:
        """Fetch read-only LTP for a single NSE instrument."""

    def getMarketData(
        self, mode: str, exchangeTokens: dict[str, list[str]]
    ) -> dict[str, Any]:
        """Fetch batched LTP / FULL 5-level market depth."""

    def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
        """Fetch historical OHLCV candles."""

    def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
        """Search NSE instrument tokens."""


@dataclass(frozen=True, slots=True)
class BrokerCredentials:
    """Angel One SmartAPI credentials with redacted repr/str output."""

    api_key: str = field(repr=False)
    client_code: str
    pin: str = field(repr=False)
    totp_key: str = field(repr=False)

    def __str__(self) -> str:
        return f"BrokerCredentials(client_code={self.client_code!r}, secrets='[REDACTED]')"


def _close_and_disable_logger(target: logging.Logger) -> None:
    for handler in list(target.handlers):
        with contextlib.suppress(OSError, ValueError):
            handler.close()
        target.removeHandler(handler)
    target.propagate = False
    target.disabled = True
    target.setLevel(logging.CRITICAL + 50)


def suppress_broker_loggers() -> None:
    """Disable logzero and SmartApi/HTTP loggers both pre-import and post-init."""
    import logzero

    logzero.logfile(None, disableStderrLogger=True)
    _close_and_disable_logger(logzero.logger)

    for logger_name in _BROKER_LOGGERS:
        _close_and_disable_logger(logging.getLogger(logger_name))

    for existing_name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and existing_name.startswith(_LOGGER_PREFIXES):
            _close_and_disable_logger(obj)


def _create_smart_connect(api_key: str) -> SmartApiSession:
    """Lazy-import and instantiate SmartConnect, neutralizing logzero before AND after init."""
    suppress_broker_loggers()
    from SmartApi import SmartConnect

    suppress_broker_loggers()
    session = SmartConnect(api_key=api_key)
    suppress_broker_loggers()
    return cast(SmartApiSession, session)


def _default_scrip_master_fetcher(url: str) -> list[dict[str, object]]:
    """Fetch Angel One OpenAPIScripMaster.json read-only over HTTPS."""
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
    if not isinstance(payload, list):
        raise ExternalPayloadError("OpenAPIScripMaster payload must be a JSON array")
    return [row for row in payload if isinstance(row, dict)]


def parse_nse_eq_scrip_master(
    rows: Sequence[Mapping[str, object]],
    *,
    target_trading_symbols: Sequence[str] | None = None,
) -> dict[str, str]:
    """Filter Angel One ScripMaster strictly to exch_seg=='NSE' and exact '-EQ' symbols."""
    target_set = (
        {sym.strip().upper() for sym in target_trading_symbols}
        if target_trading_symbols is not None
        else None
    )
    resolved: dict[str, str] = {}
    for row in rows:
        if str(row.get("exch_seg", "")).strip().upper() != "NSE":
            continue
        trading_symbol = str(row.get("symbol", "")).strip().upper()
        if not trading_symbol.endswith("-EQ"):
            continue
        if target_set is not None and trading_symbol not in target_set:
            continue
        token = str(row.get("token", "")).strip()
        if token:
            resolved[trading_symbol] = token
    return resolved


def _parse_positive_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if val <= 0.0 or not math.isfinite(val):
        return None
    return val


def _parse_depth_side(raw_levels: object) -> tuple[DepthLevel, ...]:
    if not isinstance(raw_levels, list):
        return ()
    parsed: list[DepthLevel] = []
    for entry in raw_levels:
        if len(parsed) >= 5:
            break
        if not isinstance(entry, Mapping):
            continue
        price = _parse_positive_float(entry.get("price"))
        raw_qty = entry.get("quantity", 0)
        raw_orders = entry.get("orders", 0)
        if price is None or isinstance(raw_qty, bool) or isinstance(raw_orders, bool):
            continue
        try:
            qty = int(raw_qty)
            orders = int(raw_orders)
        except (TypeError, ValueError):
            continue
        if qty > 0 and orders >= 0:
            parsed.append(DepthLevel(price=price, quantity=qty, orders=orders))
    return tuple(parsed)


def _require_string_field(raw: Mapping[str, object], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in raw and raw[key] is not None:
            val = raw[key]
            if not isinstance(val, str):
                raise CredentialConfigError(
                    f"Credential field '{key}' must be a string (preserves leading zeroes)"
                )
            cleaned = val.strip()
            if cleaned:
                return cleaned
    return ""


def _validate_totp_secret(totp_key: str, source_label: str) -> None:
    normalized = totp_key.replace(" ", "").upper()
    padded = normalized + ("=" * ((8 - len(normalized) % 8) % 8))
    try:
        decoded = base64.b32decode(padded, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise CredentialConfigError(
            f"Invalid base32 TOTP secret in {source_label}"
        ) from exc
    if not decoded:
        raise CredentialConfigError(f"Empty base32 TOTP secret in {source_label}")


def _parse_credentials_mapping(raw: Mapping[str, object], source_label: str) -> BrokerCredentials:
    """Validate strict string credential fields and base32 TOTP secret."""
    api_key = _require_string_field(raw, ("API_KEY", "api_key"))
    client_code = _require_string_field(raw, ("CLIENT_CODE", "client_code"))
    pin = _require_string_field(raw, ("PIN", "pin"))
    totp_key = _require_string_field(raw, ("TOTP_KEY", "totp_key", "totp_secret"))

    missing = [
        name
        for name, val in (
            ("api_key", api_key),
            ("client_code", client_code),
            ("pin", pin),
            ("totp_key", totp_key),
        )
        if not val
    ]
    if missing:
        raise CredentialConfigError(
            f"Incomplete Angel One credentials in {source_label}",
            details={"missing_fields": missing},
        )
    _validate_totp_secret(totp_key, source_label)
    return BrokerCredentials(
        api_key=api_key,
        client_code=client_code,
        pin=pin,
        totp_key=totp_key,
    )


def _load_json_credentials(path: Path) -> BrokerCredentials:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CredentialConfigError(
            f"Malformed Angel One credential file: {path.name}",
            details={"path": str(path)},
        ) from exc
    if not isinstance(loaded, dict):
        raise CredentialConfigError(
            f"Credential file must contain a JSON object: {path.name}",
            details={"path": str(path)},
        )
    return _parse_credentials_mapping(loaded, path.name)


class AngelOneQuoteClient:
    """Read-only Angel One SmartAPI adapter with 0.35s pacing and secret log suppression."""

    def __init__(
        self,
        *,
        project_root: Path | None = None,
        config_path: Path | None = None,
        allow_sibling_config: bool = True,
        auto_connect: bool = True,
        rate_limit_sleep: float = DEFAULT_RATE_LIMIT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        smart_connect_factory: Callable[[str], SmartApiSession] | None = None,
    ) -> None:
        if rate_limit_sleep < 0.0:
            raise ValueError("rate_limit_sleep must be non-negative")
        self.project_root = (
            Path(__file__).resolve().parents[3] if project_root is None else project_root
        )
        self.cache_dir = self.project_root / "data" / "cache"
        self.config_path = config_path
        self.allow_sibling_config = allow_sibling_config
        self.rate_limit_sleep = rate_limit_sleep
        self._clock = clock
        self._sleeper = sleeper
        self._smart_connect_factory = smart_connect_factory or _create_smart_connect
        self._last_request_time: float | None = None
        self._scrip_tokens_cache: dict[str, str] | None = None

        self.smart_api: SmartApiSession | None = None
        self.is_connected: bool = False
        self.auth_token: str | None = None
        self.feed_token: str | None = None
        self.last_connect_error: str | None = None
        self.last_quote_error: str | None = None

        self.credentials = self._discover_credentials()
        if auto_connect:
            if self.credentials is not None:
                self.connect()
            else:
                self.last_connect_error = "Angel One credentials not configured"

    def _discover_credentials(self) -> BrokerCredentials | None:
        if self.config_path is not None:
            if not self.config_path.exists():
                raise CredentialConfigError(
                    f"Explicit credential file not found: {self.config_path.name}",
                    details={"path": str(self.config_path)},
                )
            return _load_json_credentials(self.config_path)

        local_candidates = (
            self.project_root / "config" / "broker_angel_one.json",
            self.project_root / "config" / "angel_one_config.json",
        )
        for path in local_candidates:
            if path.exists():
                return _load_json_credentials(path)

        env_values: dict[str, str] = {}
        for key, env_var in (
            ("API_KEY", "ANGEL_API_KEY"),
            ("CLIENT_CODE", "ANGEL_CLIENT_CODE"),
            ("PIN", "ANGEL_PIN"),
            ("TOTP_KEY", "ANGEL_TOTP_KEY"),
        ):
            val = environ.get(env_var)
            if val is not None and val.strip():
                env_values[key] = val.strip()
        if env_values:
            return _parse_credentials_mapping(env_values, "environment variables")

        if self.allow_sibling_config:
            codex_root = self.project_root.parent
            for sibling in _SIBLING_REPOS:
                sibling_path = codex_root / sibling / "config" / "broker_angel_one.json"
                if sibling_path.exists():
                    return _load_json_credentials(sibling_path)

        return None

    def pace_request(self) -> None:
        """Enforce >= 0.35s monotonic spacing between consecutive SmartAPI requests."""
        now = self._clock()
        if self._last_request_time is not None:
            elapsed = now - self._last_request_time
            if elapsed < self.rate_limit_sleep:
                self._sleeper(self.rate_limit_sleep - elapsed)
                now = self._clock()
        self._last_request_time = now

    def _clear_session_state(self) -> None:
        self.smart_api = None
        self.is_connected = False
        self.auth_token = None
        self.feed_token = None

    def _active_session_secrets(self) -> tuple[str, ...]:
        return tuple(tok for tok in (self.auth_token, self.feed_token) if tok)

    def connect(self) -> bool:
        """Authenticate a single read-only SmartConnect session via RFC 6238 TOTP."""
        self.last_connect_error = None
        self.last_quote_error = None
        self._clear_session_state()
        if self.credentials is None:
            self.last_connect_error = "Angel One credentials not configured"
            return False

        suppress_broker_loggers()
        try:
            session = self._smart_connect_factory(self.credentials.api_key)
            suppress_broker_loggers()
            totp = pyotp.TOTP(self.credentials.totp_key).now()
            self.pace_request()
            resp_obj: object = session.generateSession(
                clientCode=self.credentials.client_code,
                password=self.credentials.pin,
                totp=totp,
            )
            if isinstance(resp_obj, dict):
                data = resp_obj.get("data")
                if resp_obj.get("status") is True and isinstance(data, dict):
                    jwt_token = str(data.get("jwtToken") or "").strip()
                    if jwt_token:
                        self.smart_api = session
                        self.auth_token = jwt_token
                        self.feed_token = session.getfeedToken()
                        self.is_connected = True
                        self.last_connect_error = None
                        return True
                    self.last_connect_error = (
                        "Angel One generateSession returned empty jwtToken"
                    )
                else:
                    self.last_connect_error = _format_smartapi_error(
                        "generateSession", resp_obj, self.credentials
                    )
            else:
                self.last_connect_error = _format_smartapi_error(
                    "Angel One generateSession", resp_obj, self.credentials
                )
        except Exception as exc:
            self.last_connect_error = _sanitize_broker_error(
                f"{type(exc).__name__}: {exc}", self.credentials
            )
            self._clear_session_state()
            return False

        self._clear_session_state()
        return False

    def refresh_scrip_master(
        self,
        *,
        fetcher: Callable[[str], list[dict[str, object]]] | None = None,
        target_trading_symbols: Sequence[str] | None = None,
    ) -> dict[str, str]:
        """Download OpenAPIScripMaster.json, cache filtered NSE -EQ rows, and return token map."""
        fetch_fn = fetcher or _default_scrip_master_fetcher
        raw_rows = fetch_fn(SCRIP_MASTER_URL)
        nse_eq_rows = [
            row
            for row in raw_rows
            if str(row.get("exch_seg", "")).strip().upper() == "NSE"
            and str(row.get("symbol", "")).strip().upper().endswith("-EQ")
        ]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self.cache_dir / "scrip_master_nse.json"
        cache_path.write_text(json.dumps(nse_eq_rows, indent=2), encoding="utf-8")
        self._scrip_tokens_cache = parse_nse_eq_scrip_master(nse_eq_rows)

        targets = target_trading_symbols or tuple(
            spec.trading_symbol
            for spec in PRISM_UNIVERSE.values()
            if spec.trading_symbol.endswith("-EQ")
        )
        return parse_nse_eq_scrip_master(nse_eq_rows, target_trading_symbols=targets)

    def _cached_scrip_tokens(self) -> dict[str, str]:
        if self._scrip_tokens_cache is not None:
            return self._scrip_tokens_cache
        cache_path = self.cache_dir / "scrip_master_nse.json"
        if not cache_path.exists():
            self._scrip_tokens_cache = {}
            return self._scrip_tokens_cache
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._scrip_tokens_cache = {}
            return self._scrip_tokens_cache
        if not isinstance(loaded, list):
            self._scrip_tokens_cache = {}
            return self._scrip_tokens_cache
        rows = [row for row in loaded if isinstance(row, Mapping)]
        self._scrip_tokens_cache = parse_nse_eq_scrip_master(rows)
        return self._scrip_tokens_cache

    def _resolve_primary_token(
        self, spec: InstrumentSpec, cached_tokens: Mapping[str, str]
    ) -> str:
        """Prefer fresh cached ScripMaster token over static fallback spec.token."""
        fresh = cached_tokens.get(spec.trading_symbol.upper(), "").strip()
        return fresh or spec.token

    def _fetch_batch_market_data(
        self,
        specs: Sequence[InstrumentSpec],
        token_by_symbol: Mapping[str, str],
        *,
        include_depth: bool,
    ) -> tuple[dict[str, QuoteSnapshot], str | None]:
        if not (self.is_connected and self.smart_api):
            return {}, None

        tokens = [token_by_symbol[s.symbol] for s in specs if token_by_symbol.get(s.symbol)]
        if not tokens:
            return {}, None

        mode = "FULL" if include_depth else "LTP"
        by_trading_sym = {s.trading_symbol.upper(): s for s in specs}
        by_token = {token_by_symbol[s.symbol]: s for s in specs if token_by_symbol.get(s.symbol)}
        results: dict[str, QuoteSnapshot] = {}
        batch_errors: list[str] = []
        extra = self._active_session_secrets()

        for start in range(0, len(tokens), 50):
            chunk = tokens[start : start + 50]
            try:
                self.pace_request()
                resp_obj: object = self.smart_api.getMarketData(mode, {"NSE": chunk})
            except Exception as exc:
                batch_errors.append(
                    _sanitize_broker_error(
                        f"getMarketData {type(exc).__name__}: {exc}",
                        self.credentials,
                        extra_secrets=extra,
                    )
                )
                continue
            if not isinstance(resp_obj, dict) or resp_obj.get("status") is not True:
                batch_errors.append(
                    _format_smartapi_error(
                        "getMarketData", resp_obj, self.credentials, extra_secrets=extra
                    )
                )
                continue
            data = resp_obj.get("data")
            if not isinstance(data, dict):
                batch_errors.append("getMarketData returned non-dict data payload")
                continue
            fetched = data.get("fetched")
            if not isinstance(fetched, list):
                batch_errors.append("getMarketData missing fetched list")
                continue

            now_ist = datetime.now(IST)
            for item in fetched:
                if not isinstance(item, Mapping):
                    continue
                item_sym = str(item.get("tradingSymbol") or "").strip().upper()
                item_tok = str(item.get("symbolToken") or "").strip()
                spec = by_trading_sym.get(item_sym) or by_token.get(item_tok)
                if spec is None:
                    continue
                ltp = _parse_positive_float(item.get("ltp"))
                if ltp is None:
                    continue

                depth: MarketDepth | None = None
                if include_depth and isinstance(item.get("depth"), Mapping):
                    raw_depth = cast(Mapping[str, object], item["depth"])
                    bids = _parse_depth_side(raw_depth.get("buy"))
                    asks = _parse_depth_side(raw_depth.get("sell"))
                    depth = MarketDepth.from_levels(bids=bids, asks=asks)

                results[spec.symbol] = QuoteSnapshot(
                    symbol=spec.symbol,
                    trading_symbol=spec.trading_symbol,
                    token=item_tok or token_by_symbol.get(spec.symbol, spec.token),
                    ltp=ltp,
                    timestamp_ist=now_ist,
                    source=QuoteSource.ANGEL_ONE_LIVE,
                    depth=depth,
                )
        batch_diag = (
            _truncate_safe("; ".join(dict.fromkeys(batch_errors))) if batch_errors else None
        )
        return results, batch_diag

    def _fetch_ltp_with_alt_tokens(
        self, spec: InstrumentSpec, primary_token: str
    ) -> tuple[QuoteSnapshot | None, str | None]:
        if not (self.is_connected and self.smart_api):
            return None, None

        candidates: list[str] = []
        for tok in (primary_token, spec.token, *spec.alt_tokens):
            clean = tok.strip()
            if clean and clean not in candidates:
                candidates.append(clean)

        sym_errors: list[str] = []
        extra = self._active_session_secrets()
        for tok in candidates:
            try:
                self.pace_request()
                resp_obj: object = self.smart_api.ltpData(
                    spec.exchange, spec.trading_symbol, tok
                )
            except Exception as exc:
                sym_errors.append(
                    _sanitize_broker_error(
                        f"ltpData {type(exc).__name__}: {exc}",
                        self.credentials,
                        extra_secrets=extra,
                    )
                )
                continue
            if not isinstance(resp_obj, dict) or resp_obj.get("status") is not True:
                sym_errors.append(
                    _format_smartapi_error(
                        "ltpData", resp_obj, self.credentials, extra_secrets=extra
                    )
                )
                continue
            data = resp_obj.get("data")
            if not isinstance(data, Mapping):
                sym_errors.append(f"ltpData({tok}) returned invalid data")
                continue
            ltp = _parse_positive_float(data.get("ltp"))
            if ltp is None:
                sym_errors.append(f"ltpData({tok}) returned invalid ltp")
                continue
            warning = (
                "Resolved via ltpData fallback (depth=None)"
                if tok == primary_token
                else f"Resolved via ltpData alt_token {tok} (depth=None)"
            )
            return (
                QuoteSnapshot(
                    symbol=spec.symbol,
                    trading_symbol=spec.trading_symbol,
                    token=tok,
                    ltp=ltp,
                    timestamp_ist=datetime.now(IST),
                    source=QuoteSource.ANGEL_ONE_LIVE,
                    depth=None,
                    warning=warning,
                ),
                None,
            )
        sym_diag = _truncate_safe("; ".join(dict.fromkeys(sym_errors))) if sym_errors else None
        return None, sym_diag

    def _local_fallback_quote(
        self,
        spec: InstrumentSpec,
        primary_token: str,
        *,
        error_detail: str | None = None,
    ) -> QuoteSnapshot:
        now_ist = datetime.now(IST)
        diag_reason = self.last_connect_error or error_detail or self.last_quote_error
        for filename in ("latest_closes.csv", "etf_daily_closes.csv"):
            csv_path = self.cache_dir / filename
            if not csv_path.exists():
                continue
            try:
                df = pd.read_csv(csv_path, index_col=0)
                if df.empty or pd.api.types.is_numeric_dtype(df.index):
                    continue
                parsed_idx = pd.to_datetime(df.index, errors="coerce")
                valid_mask = pd.Series(parsed_idx).notna().to_numpy()
                if not bool(valid_mask.any()):
                    continue
                df = df.loc[valid_mask].copy()
                df.index = pd.DatetimeIndex(parsed_idx[valid_mask])
                df = df.sort_index()
                for col in (spec.symbol, spec.nse_symbol):
                    if col not in df.columns:
                        continue
                    cleaned_col = df[col].astype(str).str.replace(",", "", regex=False)
                    series = pd.to_numeric(cleaned_col, errors="coerce").dropna()
                    if series.empty:
                        continue
                    ltp = _parse_positive_float(float(series.iloc[-1]))
                    if ltp is None:
                        continue
                    last_ts = pd.Timestamp(series.index[-1])
                    if pd.isna(last_ts):
                        continue
                    ts_ist = datetime(
                        last_ts.year, last_ts.month, last_ts.day, 15, 30, tzinfo=IST
                    )
                    diag_suffix = f" ({diag_reason})" if diag_reason else ""
                    return QuoteSnapshot(
                        symbol=spec.symbol,
                        trading_symbol=spec.trading_symbol,
                        token=primary_token,
                        ltp=ltp,
                        timestamp_ist=ts_ist,
                        source=QuoteSource.LOCAL_FALLBACK_STALE,
                        depth=None,
                        warning=f"Using cached EOD close from {filename}{diag_suffix}",
                    )
            except Exception:
                continue

        unavail_warn = (
            f"Live quote unavailable and local cache empty ({diag_reason})"
            if diag_reason
            else "Live quote unavailable and local cache empty"
        )
        return QuoteSnapshot(
            symbol=spec.symbol,
            trading_symbol=spec.trading_symbol,
            token=primary_token,
            ltp=None,
            timestamp_ist=now_ist,
            source=QuoteSource.UNAVAILABLE,
            depth=None,
            warning=unavail_warn,
        )

    def get_all_quotes(
        self,
        symbols: Sequence[str] | None = None,
        *,
        include_depth: bool = True,
    ) -> dict[str, QuoteSnapshot]:
        """Fetch per-symbol verified quotes using batched FULL depth + ltpData fallback."""
        self.last_quote_error = None
        specs = (
            list(get_active_instruments())
            if symbols is None
            else [get_instrument(sym) for sym in symbols]
        )
        cached_tokens = self._cached_scrip_tokens()
        token_by_symbol = {
            spec.symbol: self._resolve_primary_token(spec, cached_tokens) for spec in specs
        }

        quotes, batch_diag = self._fetch_batch_market_data(
            specs, token_by_symbol, include_depth=include_depth
        )
        degraded_errors: list[str] = []
        for spec in specs:
            if spec.symbol in quotes:
                continue
            ltp_snap, sym_diag = self._fetch_ltp_with_alt_tokens(
                spec, token_by_symbol[spec.symbol]
            )
            if ltp_snap is not None:
                quotes[spec.symbol] = ltp_snap
                continue
            combined_sym = "; ".join(
                part for part in dict.fromkeys((batch_diag, sym_diag)) if part
            )
            effective_err = _truncate_safe(combined_sym) if combined_sym else None
            if effective_err:
                degraded_errors.append(effective_err)
            quotes[spec.symbol] = self._local_fallback_quote(
                spec, token_by_symbol[spec.symbol], error_detail=effective_err
            )
        if degraded_errors:
            self.last_quote_error = _truncate_safe("; ".join(dict.fromkeys(degraded_errors)))
        else:
            self.last_quote_error = None
        return quotes

    def get_quote(self, symbol: str, *, include_depth: bool = True) -> QuoteSnapshot:
        """Fetch single-symbol QuoteSnapshot."""
        norm = normalize_symbol(symbol)
        return self.get_all_quotes([norm], include_depth=include_depth)[norm]

    def get_historical_candles(
        self,
        symbol: str,
        *,
        days: int = 400,
        interval: str = "ONE_DAY",
    ) -> pd.DataFrame:
        """Fetch read-only historical OHLCV candles from Angel One SmartAPI."""
        if days <= 0:
            raise ValueError("days must be positive")
        spec = get_instrument(symbol)
        cached_tokens = self._cached_scrip_tokens()
        token = self._resolve_primary_token(spec, cached_tokens)

        if not (self.is_connected and self.smart_api and token):
            raise HistoricalFetchError(
                f"Angel One session or NSE token unavailable for {spec.symbol}"
            )

        to_dt = datetime.now(IST)
        from_dt = to_dt - timedelta(days=days)
        payload = {
            "exchange": spec.exchange,
            "symboltoken": token,
            "interval": interval,
            "fromdate": from_dt.strftime("%Y-%m-%d 09:15"),
            "todate": to_dt.strftime("%Y-%m-%d 15:30"),
        }
        try:
            self.pace_request()
            resp = self.smart_api.getCandleData(payload)
            if not isinstance(resp, dict) or resp.get("status") is not True:
                raise HistoricalFetchError(f"Angel One candle request failed for {spec.symbol}")
            raw_candles = resp.get("data")
            if not isinstance(raw_candles, list) or not raw_candles:
                raise HistoricalFetchError(
                    f"Angel One returned empty candle list for {spec.symbol}"
                )

            df = pd.DataFrame(
                raw_candles, columns=["Date", "Open", "High", "Low", "Close", "Volume"]
            )
            parsed_dates = pd.to_datetime(df["Date"])
            if parsed_dates.dt.tz is not None:
                parsed_dates = parsed_dates.dt.tz_convert(IST).dt.tz_localize(None)
            if interval == "ONE_DAY":
                parsed_dates = parsed_dates.dt.normalize()
            df["Date"] = parsed_dates
            df = df.dropna(subset=["Date"]).set_index("Date")
            for col in ("Open", "High", "Low", "Close", "Volume"):
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).sort_index()
            df = df[~df.index.duplicated(keep="last")]
            if df.empty:
                raise HistoricalFetchError(
                    f"Angel One candle response had zero valid rows for {spec.symbol}"
                )
            ohlc = df[["Open", "High", "Low", "Close"]].to_numpy(dtype=float)
            vols = df["Volume"].to_numpy(dtype=float)
            if not np.all(np.isfinite(ohlc)) or np.any(ohlc <= 0.0):
                raise HistoricalFetchError(
                    f"Angel One candles contain non-positive or non-finite OHLC for {spec.symbol}"
                )
            if not np.all(np.isfinite(vols)) or np.any(vols < 0.0):
                raise HistoricalFetchError(
                    f"Angel One candles contain invalid Volume for {spec.symbol}"
                )
            return df[["Open", "High", "Low", "Close", "Volume"]]
        except HistoricalFetchError:
            raise
        except Exception as exc:
            raise HistoricalFetchError(
                f"Failed parsing Angel One candles for {spec.symbol}: {type(exc).__name__}"
            ) from exc
