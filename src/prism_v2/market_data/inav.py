"""Fail-closed live MON100 iNAV client (never computes synthetic approximations)."""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from urllib.parse import quote, urlparse

import httpx

from prism_v2.market_data.contracts import (
    IST,
    ExternalPayloadError,
    INavSnapshot,
    INavSource,
)

MOTILAL_INAV_URL = "https://www.motilaloswalmf.com/inav"
NSE_ETF_LIST_URL = "https://www.nseindia.com/api/etf"
NSE_ETF_HOME_URL = "https://www.nseindia.com/market-data/exchange-traded-funds-etf"
_NSE_URL_SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,20}$")


def _validate_nse_url_symbol(symbol: str) -> str:
    if not isinstance(symbol, str):
        raise ExternalPayloadError(f"Expected string symbol, got {type(symbol).__name__}")
    cleaned = symbol.strip().upper()
    if (
        not cleaned
        or cleaned.endswith((".NS", "-EQ"))
        or not _NSE_URL_SYMBOL_RE.fullmatch(cleaned)
    ):
        raise ExternalPayloadError(
            f"Invalid validated NSE symbol for URL construction: {symbol!r}"
        )
    return cleaned


def _validate_timeout_seconds(timeout_seconds: float) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0.0
    ):
        raise ExternalPayloadError(
            f"timeout_seconds must be positive and finite, got {timeout_seconds!r}"
        )
    return float(timeout_seconds)


def build_nse_quote_warmup_url(symbol: str) -> str:
    """Return cookie-warmup page URL for a validated NSE symbol."""
    encoded = quote(_validate_nse_url_symbol(symbol), safe="")
    return f"https://www.nseindia.com/get-quotes/equity?symbol={encoded}"


def build_nse_quote_url(symbol: str) -> str:
    """Return NSE NextApi getSymbolData endpoint URL for a validated NSE symbol."""
    encoded = quote(_validate_nse_url_symbol(symbol), safe="")
    return (
        "https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
        f"?functionName=getSymbolData&marketType=N&series=EQ&symbol={encoded}"
    )


NSE_MON100_URL = build_nse_quote_url("MON100")
_NSE_HOME_URL = build_nse_quote_warmup_url("MON100")

BROWSER_HEADERS: Mapping[str, str] = MappingProxyType(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
)
HTML_WARMUP_HEADERS: Mapping[str, str] = MappingProxyType(
    {
        **BROWSER_HEADERS,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
)
_VALID_MON100_SYMBOLS = {"MON100", "MON100-EQ"}


def _parse_positive_inav(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    cleaned = str(raw).replace(",", "").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value <= 0.0 or not math.isfinite(value):
        return None
    return value


def _extract_from_mapping(obj: Mapping[str, object]) -> float | None:
    for key in ("iNav", "inav", "iNavValue", "inavValue", "INAV"):
        if key in obj:
            parsed = _parse_positive_inav(obj[key])
            if parsed is not None:
                return parsed
    return None


def _find_mon100_in_entries(entries: Sequence[object]) -> float | None:
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        sym = str(
            entry.get("symbol") or entry.get("nseSymbol") or entry.get("schemeCode") or ""
        )
        if sym.strip().upper() in _VALID_MON100_SYMBOLS:
            return _extract_from_mapping(entry)
    return None


def parse_motilal_inav_payload(raw_text: str) -> float | None:
    """Parse MON100 iNAV from Motilal Oswal JSON or explicitly marked HTML rows."""
    try:
        parsed_json = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed_json = None

    # Valid JSON must NEVER fall through into HTML regex scanning.
    if parsed_json is not None:
        if isinstance(parsed_json, Mapping):
            if str(parsed_json.get("symbol", "")).strip().upper() in _VALID_MON100_SYMBOLS:
                return _extract_from_mapping(parsed_json)
            data = parsed_json.get("data")
            if isinstance(data, list):
                return _find_mon100_in_entries(data)
            return None
        if isinstance(parsed_json, list):
            return _find_mon100_in_entries(parsed_json)
        return None

    for row_match in re.finditer(
        r"MON100(?:-EQ)?\b(.*?)(?:</tr>|</div>|$)",
        raw_text,
        re.IGNORECASE | re.DOTALL,
    ):
        segment = row_match.group(1)[:200]
        labeled = re.search(
            r"iNAV\s*[:=]?\s*(?:₹|INR)?\s*([0-9][0-9,]*(?:\.\d+)?)",
            segment,
            re.IGNORECASE,
        )
        if labeled:
            parsed = _parse_positive_inav(labeled.group(1))
            if parsed is not None:
                return parsed
    return None


def extract_nse_symbol(payload: Mapping[str, object]) -> str | None:
    """Extract normalized uppercase NSE ticker from NextApi or legacy payloads."""
    for section_key in ("info", "metaData", "metadata"):
        section = payload.get(section_key)
        if isinstance(section, Mapping):
            sym = section.get("symbol")
            if isinstance(sym, str) and sym.strip():
                return sym.strip().upper()
    top_sym = payload.get("symbol")
    if isinstance(top_sym, str) and top_sym.strip():
        return top_sym.strip().upper()
    return None


def is_inav_flag_active(section: Mapping[str, object]) -> bool:
    """Return True unless an explicit isINav/isInav flag indicates inactive iNAV."""
    for flag_key in ("isINav", "isInav"):
        if flag_key in section:
            raw_flag = section[flag_key]
            if isinstance(raw_flag, bool):
                return raw_flag
            if isinstance(raw_flag, str):
                return raw_flag.strip().lower() in {"true", "1", "yes"}
            return False
    return True


def parse_nse_inav_payload(raw_text: str) -> float | None:
    """Parse MON100 iNAV from NSE NextApi or legacy quote-equity JSON cleanly."""
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping):
        return None

    target: Mapping[str, object]
    if "equityResponse" in payload:
        eq_resp = payload.get("equityResponse")
        if not isinstance(eq_resp, list) or not eq_resp or not isinstance(eq_resp[0], Mapping):
            return None
        target = eq_resp[0]
    else:
        target = payload

    sym = extract_nse_symbol(target)
    if sym not in _VALID_MON100_SYMBOLS:
        return None
    if not is_inav_flag_active(target):
        return None

    for sec_key in ("metaData", "metadata", "info"):
        sec = target.get(sec_key)
        if isinstance(sec, Mapping) and not is_inav_flag_active(sec):
            return None

    price_info = target.get("priceInfo")
    if isinstance(price_info, Mapping):
        if not is_inav_flag_active(price_info):
            return None
        val = _extract_from_mapping(price_info)
        if val is not None:
            return val

    for section_key in ("metaData", "metadata"):
        section = target.get(section_key)
        if isinstance(section, Mapping):
            val = _extract_from_mapping(section)
            if val is not None:
                return val
    return _extract_from_mapping(target)


class NseCookieSession:
    """Cookie-warmed synchronous HTTP text client shared across NSE endpoints."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 5.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)
        self._http_client = http_client
        self._warmed_origins: set[str] = set()
        self._lock = threading.Lock()

    def _warmup_url_for(self, target_url: str, fallback_warmup: str | None) -> str:
        if fallback_warmup is not None:
            return fallback_warmup
        if target_url == NSE_MON100_URL:
            return _NSE_HOME_URL
        parsed = urlparse(target_url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/"
        return _NSE_HOME_URL

    def _warm_cookies(
        self,
        client: httpx.Client,
        warmup_url: str,
        deadline: float,
        *,
        pass_timeout_kwarg: bool,
    ) -> bool:
        remaining = max(0.1, deadline - time.monotonic())
        warmup_headers = dict(HTML_WARMUP_HEADERS)
        try:
            if pass_timeout_kwarg:
                resp = client.get(
                    warmup_url,
                    headers=warmup_headers,
                    timeout=remaining,
                    follow_redirects=True,
                )
            else:
                resp = client.get(warmup_url, headers=warmup_headers, timeout=remaining)
        except httpx.TimeoutException:
            raise
        except httpx.HTTPError:
            return False
        return resp.status_code < 400

    def _fetch_with_client(
        self,
        client: httpx.Client,
        url: str,
        headers: dict[str, str],
        deadline: float,
        warmup_url: str,
        *,
        warm_cookies: bool,
        is_pooled: bool,
    ) -> str:
        origin = urlparse(warmup_url).netloc.lower() or "default"
        with self._lock:
            needs_warmup = warm_cookies and not (is_pooled and origin in self._warmed_origins)
        if needs_warmup:
            warmed_ok = self._warm_cookies(
                client, warmup_url, deadline, pass_timeout_kwarg=is_pooled
            )
            if is_pooled and warmed_ok:
                with self._lock:
                    self._warmed_origins.add(origin)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise httpx.ReadTimeout("NSE HTTP total timeout budget exhausted")
        if is_pooled:
            resp = client.get(url, headers=headers, timeout=remaining, follow_redirects=True)
        else:
            resp = client.get(url, headers=headers, timeout=remaining)
        resp.raise_for_status()
        return resp.text

    def get_text(
        self,
        url: str,
        *,
        referer: str | None = None,
        warmup_url: str | None = None,
        warm_cookies: bool = True,
    ) -> str:
        """Fetch response text cleanly with optional cookie warmup and shared deadline."""
        headers = dict(BROWSER_HEADERS)
        if referer is not None:
            headers["Referer"] = referer

        deadline = time.monotonic() + max(0.1, self.timeout_seconds)
        resolved_warmup = self._warmup_url_for(url, warmup_url)

        if self._http_client is not None:
            return self._fetch_with_client(
                self._http_client,
                url,
                headers,
                deadline,
                resolved_warmup,
                warm_cookies=warm_cookies,
                is_pooled=True,
            )

        with httpx.Client(timeout=self.timeout_seconds, follow_redirects=True) as client:
            return self._fetch_with_client(
                client,
                url,
                headers,
                deadline,
                resolved_warmup,
                warm_cookies=warm_cookies,
                is_pooled=False,
            )


class Mon100InavClient:
    """Live MON100 iNAV validator failing closed to UNAVAILABLE on fetch errors."""

    def __init__(
        self,
        *,
        motilal_url: str = MOTILAL_INAV_URL,
        nse_url: str = NSE_MON100_URL,
        timeout_seconds: float = 5.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.motilal_url = motilal_url
        self.nse_url = nse_url
        self.timeout_seconds = _validate_timeout_seconds(timeout_seconds)
        self._http_client = http_client
        self._session = NseCookieSession(
            timeout_seconds=self.timeout_seconds,
            http_client=http_client,
        )

    def _get_text(
        self,
        url: str,
        *,
        referer: str | None = None,
        warm_nse_cookies: bool = False,
    ) -> str:
        return self._session.get_text(
            url,
            referer=referer,
            warmup_url=_NSE_HOME_URL if url == NSE_MON100_URL else None,
            warm_cookies=warm_nse_cookies,
        )

    def fetch_inav(self, manual_override: float | None = None) -> INavSnapshot:
        """Fetch MON100 iNAV from manual override or live Motilal/NSE endpoints."""
        if manual_override is not None:
            if (
                isinstance(manual_override, bool)
                or not isinstance(manual_override, (int, float))
                or manual_override <= 0.0
                or not math.isfinite(manual_override)
            ):
                raise ExternalPayloadError(
                    "MON100 manual iNAV override must be positive and finite",
                    details={"manual_override": str(manual_override)},
                )
            return INavSnapshot(
                symbol="MON100.NS",
                inav=float(manual_override),
                timestamp_ist=datetime.now(IST),
                source=INavSource.MANUAL_OVERRIDE,
            )

        errors: list[str] = []

        try:
            nse_text = self._get_text(
                self.nse_url,
                referer=_NSE_HOME_URL,
                warm_nse_cookies=True,
            )
            nse_inav = parse_nse_inav_payload(nse_text)
            if nse_inav is not None:
                return INavSnapshot(
                    symbol="MON100.NS",
                    inav=nse_inav,
                    timestamp_ist=datetime.now(IST),
                    source=INavSource.NSE_INAV_LIVE,
                )
            errors.append("NSE payload did not contain valid MON100 iNavValue")
        except Exception as exc:
            errors.append(f"NSE fetch failed: {type(exc).__name__}")

        try:
            motilal_text = self._get_text(self.motilal_url)
            inav_val = parse_motilal_inav_payload(motilal_text)
            if inav_val is not None:
                return INavSnapshot(
                    symbol="MON100.NS",
                    inav=inav_val,
                    timestamp_ist=datetime.now(IST),
                    source=INavSource.MOTILAL_LIVE,
                )
            errors.append("Motilal payload did not contain valid MON100 iNAV")
        except Exception as exc:
            errors.append(f"Motilal fetch failed: {type(exc).__name__}")

        return INavSnapshot(
            symbol="MON100.NS",
            inav=None,
            timestamp_ist=None,
            source=INavSource.UNAVAILABLE,
            error="; ".join(errors),
        )
