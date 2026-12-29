# Spec: market-data — V1

**Capability Map Ref:** [capability-map.md](file:///e:/Project%20CODEX/Prism-V2/spec/capability-map.md) (`market-data`)  
**Status:** Approved (Phase 1 Spec Approved — Ready for Phase 2/3 Plan & Tasks)

## Objective

Provide the single, authoritative market-data and instrument-taxonomy boundary for Prism-V2 so downstream modules (`tax-ledger`, `rebalancer`, `handoff-cli`, `backtest-audit`) share verified NSE ETF definitions, strictly typed quote/depth/iNAV snapshots, and Total Return Index (`TRI`) historical series.

This module explicitly eliminates four Prism-V1 defects:
1. Duplicated `MACRO_ASSETS` and tax-classification tables scattered across five V1 files.
2. Phantom fallback detection (`is_mock` / `is_fallback` checks in V1 `prism_runner.py:44`) that masked partial symbol fallbacks; V2 enforces explicit per-symbol `QuoteSource` verification (`ANGEL_ONE_LIVE` vs `LOCAL_FALLBACK_STALE` vs `UNAVAILABLE`).
3. Credential exposure in `SmartApi.smartConnect` (`logzero.logger.error` dumping `self.requestHeaders()` and `params` on failed API calls, plus import-time `api.ipify.org` noise).
4. Comparing equity ETFs against Price Return `^NSEI` instead of Nifty 50 **TRI** / Nifty Next 50 **TRI**, and unlabelled synthetic proxies in backtests.

## Tech Stack

- **Language:** Python 3.13+ (`3.13.4` verified)
- **Dependency / Env Manager:** `uv` (`pyproject.toml` + isolated `.venv`)
- **Runtime Dependencies:** `smartapi-python>=1.5.5`, `websocket-client>=1.8.0`, `pyotp>=2.10.0`, `logzero>=1.7.0`, `requests>=2.31.0`, `httpx>=0.28.1`, `pandas>=2.3.2`, `numpy>=2.2.6`, `yfinance>=1.7.0`, `python-dateutil>=2.9.0`
- **Quality & Test Tooling:** `pytest>=9.2.0`, `pytest-cov`, `ruff`, `mypy`, `types-requests`, `pandas-stubs`

## Commands

*(Will become runnable once Phase 2/4 creates `pyproject.toml` and `.venv`.)*

```powershell
# Sync environment
uv sync --extra dev

# Lint and strict static type checks
uv run ruff check src tests
uv run mypy --strict src

# Module unit, contract, and security tests (offline, tmp_path-isolated)
uv run pytest tests/test_market_data.py tests/test_security_logging.py --cov=src/prism_v2/market_data --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/prism_v2/
  __init__.py
  market_data/
    __init__.py         # Public interface exports only
    contracts.py        # Enums, frozen dataclasses, typed MarketDataError hierarchy
    universe.py         # Canonical 6-sleeve + GILT5YBEES candidate + TRI benchmark registry
    angel_one.py        # Read-only SmartAPI client, log suppression, 0.35s pacing, ScripMaster resolver
    inav.py             # MON100 live iNAV fetcher (Motilal Oswal / NSE; fail-closed, zero synthetic fallback)
    tri_history.py      # Nifty 50 TRI, Nifty Next 50 TRI, ETF historical loader/cache, proxy labeller
tests/
  conftest.py           # tmp_path fixtures and fake SmartConnect/HTTP transports
  test_market_data.py
  test_security_logging.py
```

## Public Boundary Contracts

All downstream modules import contracts from `prism_v2.market_data`. Third-party broker/exchange/web payloads are treated as untrusted and validated strictly inside `market-data` before constructing boundary types.

### 1. Canonical Universe & Taxonomy (`universe.py`)

| Symbol | Trading Symbol | ISIN | Default Token (Alt) | Asset Class | Tax Category | Default Target Weight | Active Default |
|---|---|---|---|---|---|---|---|
| `NIFTYBEES.NS` | `NIFTYBEES-EQ` | `INF204KB14I2` | `10576` | `EQUITY` | `EQUITY_112A` | `0.250` | Yes |
| `JUNIORBEES.NS` | `JUNIORBEES-EQ` | `INF732E01045` | `10939` | `EQUITY` | `EQUITY_112A` | `0.150` | Yes |
| `MON100.NS` | `MON100-EQ` | `INF247L01AP3` | `22739` (`14925`) | `OVERSEAS_EQUITY` | `OVERSEAS_ETF` | `0.150` | Yes |
| `GOLDBEES.NS` | `GOLDBEES-EQ` | `INF204KB17I5` | `14428` | `PRECIOUS_METAL` | `PRECIOUS_METAL` | `0.125` | Yes |
| `SILVERBEES.NS` | `SILVERBEES-EQ` | `INF204KC1402` | `8080` (`11736`) | `PRECIOUS_METAL` | `PRECIOUS_METAL` | `0.075` | Yes |
| `LIQUIDCASE.NS` | `LIQUIDCASE-EQ` | `INF0R8F01034` | `21750` | `FIXED_INCOME` | `DEBT_50AA` | `0.250` | Yes |
| `GILT5YBEES.NS` | `GILT5YBEES-EQ` | `INF204KC1030` | `3172` | `FIXED_INCOME` | `DEBT_50AA` | `0.000` | Candidate (`backtest-audit` / optional) |
| `NIFTY50_TRI` | `NIFTY 50` | — | — | `BENCHMARK_TRI` | `NONE` | `0.000` | Benchmark |
| `NIFTYNEXT50_TRI` | `NIFTY NEXT 50` | — | — | `BENCHMARK_TRI` | `NONE` | `0.000` | Benchmark |

- Active default target weights sum strictly to `1.000` (`0.25 + 0.15 + 0.15 + 0.125 + 0.075 + 0.25 = 1.00`).
- `GILT5YBEES` is included in the canonical registry with `is_active_default=False` so `backtest-audit` can benchmark the `15% LIQUIDCASE + 10% GILT5YBEES` variant using the exact same `InstrumentSpec` lookup.
- Exact Angel One numeric tokens for `LIQUIDCASE-EQ` and `GILT5YBEES-EQ` (plus verification of `alt_tokens` for `MON100-EQ` / `SILVERBEES-EQ`) MUST be resolved and verified against Angel One's `OpenAPIScripMaster.json` (cached in gitignored `data/cache/scrip_master_nse.json`) or `searchScrip` rather than guessing unverified token integers.

### 2. Typed Data Contracts (`contracts.py`)

```python
class AssetClass(StrEnum):
    EQUITY = "EQUITY"
    PRECIOUS_METAL = "PRECIOUS_METAL"
    OVERSEAS_EQUITY = "OVERSEAS_EQUITY"
    FIXED_INCOME = "FIXED_INCOME"
    BENCHMARK_TRI = "BENCHMARK_TRI"

class TaxCategory(StrEnum):
    EQUITY_112A = "EQUITY_112A"
    PRECIOUS_METAL = "PRECIOUS_METAL"
    OVERSEAS_ETF = "OVERSEAS_ETF"
    DEBT_50AA = "DEBT_50AA"
    NONE = "NONE"

class QuoteSource(StrEnum):
    ANGEL_ONE_LIVE = "ANGEL_ONE_LIVE"
    LOCAL_FALLBACK_STALE = "LOCAL_FALLBACK_STALE"
    UNAVAILABLE = "UNAVAILABLE"

class INavSource(StrEnum):
    MOTILAL_LIVE = "MOTILAL_LIVE"
    NSE_INAV_LIVE = "NSE_INAV_LIVE"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    UNAVAILABLE = "UNAVAILABLE"

class HistoryOrigin(StrEnum):
    EXCHANGE_LIVE_ETF = "EXCHANGE_LIVE_ETF"
    EXCHANGE_OFFICIAL_TRI = "EXCHANGE_OFFICIAL_TRI"
    PROXY_HISTORY = "PROXY_HISTORY"
```

- `DepthLevel(price: float, quantity: int, orders: int)` (`frozen=True, slots=True`)
- `MarketDepth(best_bid: float | None, best_ask: float | None, spread_pct: float | None, top5_ask_notional: float, bids: tuple[DepthLevel, ...], asks: tuple[DepthLevel, ...])`:
  - `spread_pct = (best_ask - best_bid) / ((best_ask + best_bid) / 2.0)` when `best_bid > 0` and `best_ask >= best_bid`; crossed/zero books invalidate depth (`spread_pct = None` and rejected by guard).
  - `top5_ask_notional = sum(level.price * level.quantity for level in asks[:5])`.
- `QuoteSnapshot(symbol: str, trading_symbol: str, token: str, ltp: float | None, timestamp_ist: datetime, source: QuoteSource, depth: MarketDepth | None = None, warning: str | None = None)`:
  - **Contract invariant:** No `is_mock` or `is_fallback` fields exist. Live execution readiness requires `quote.source == QuoteSource.ANGEL_ONE_LIVE` and `quote.ltp is not None and quote.ltp > 0` **per symbol**.
- `INavSnapshot(symbol: str, inav: float | None, timestamp_ist: datetime | None, source: INavSource, error: str | None = None)`:
  - **Fail-closed invariant:** Never synthesizes iNAV from Nasdaq-100 futures or USD/INR. On fetch failure without manual `--mon100-inav`, returns `inav=None, source=INavSource.UNAVAILABLE`.
- `HistoricalSeries(symbol: str, bars: pd.DataFrame, origin: HistoryOrigin, proxy_start: date | None = None, proxy_end: date | None = None, proxy_methodology: str | None = None)`:
  - `bars` indexed by timezone-naive IST trade `date` (`pd.DatetimeIndex`, strictly increasing, duplicate-free), required float columns `Open, High, Low, Close, Volume` (or `Close` + `Volume=0` for TRI indices).

### 3. Provider Interfaces & Error Semantics

- `MarketDataError(Exception)` base class with `code: str`, `message: str`, `details: dict[str, object] | None`:
  - `UnknownSymbolError(code="UNKNOWN_SYMBOL")`
  - `CredentialConfigError(code="CREDENTIAL_CONFIG_ERROR")`
  - `ExternalPayloadError(code="EXTERNAL_PAYLOAD_ERROR")`
  - `HistoricalFetchError(code="HISTORICAL_FETCH_ERROR")`
- **Angel One Adapter (`AngelOneQuoteClient`):**
  - **Credential Lookup Order:** explicit `config_path` -> `Prism-V2/config/broker_angel_one.json` / `config/angel_one_config.json` -> env vars (`ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_KEY`) -> optional read-only sibling fallback (`../Prism-Terminal/config/broker_angel_one.json`, `../Sector-Terminal/config/broker_angel_one.json`, `../Omni-Terminal/config/broker_angel_one.json` when `allow_sibling_config=True`).
  - **Pre-Import Log Suppression (Lazy Import):** `SmartConnect` MUST be lazy-imported inside a dedicated session-builder helper *only after* disabling `logzero.logger` (`handlers.clear()`, `disabled = True`, `setLevel(logging.CRITICAL + 50)`) and setting `logging.CRITICAL` on `SmartApi`, `SmartApi.smartConnect`, `smartConnect`, and `urllib3`. This keeps Ruff `E402` clean without `# noqa`, ensures offline `pytest` imports never trigger `api.ipify.org`, and prevents `SmartConnect._request()` from logging `self.requestHeaders()` + login PIN/TOTP payloads.
  - **Rate Pacing & Read-Only Calls:** `time.monotonic()` pacing `>= 0.35s` between HTTP/SmartAPI calls. Uses `getMarketData("FULL", {"NSE": tokens})` to capture LTP + 5-level bid/ask depth in one batched call, falling back per missing/unfetched symbol to `ltpData` across `[token, *alt_tokens]`, and finally to `LOCAL_FALLBACK_STALE` (from cached local EOD closes) or `UNAVAILABLE` (including Day-1 empty `data/cache/` without raising `FileNotFoundError`).
  - **ScripMaster Exact Filtering:** When parsing `OpenAPIScripMaster.json`, filter strictly on `exch_seg == "NSE"` and exact `-EQ` trading symbols (`LIQUIDCASE-EQ`, `GILT5YBEES-EQ`, `MON100-EQ`, `SILVERBEES-EQ`, etc.).
  - **Single-Session & Redacted Connect/Quote Diagnostics:** Never spawns background refresh loops or concurrent sessions (Angel One 1-static-IP-per-App constraint). On `connect()` or quote-fetch failure (`getMarketData` / `ltpData` exception or `status: False`), clears invalid session state when connecting and stores sanitized `last_connect_error` / `last_quote_error` diagnostics (zero credentials/headers/tokens) surfaced safely by `handoff-cli` when any quote degrades.
- **MON100 iNAV Client (`Mon100InavClient`):**
  - Queries NSE `NextApi` (`https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData&marketType=N&series=EQ&symbol=MON100`, warmed via `https://www.nseindia.com/get-quotes/equity?symbol=MON100` for both pooled and unpooled `httpx.Client` transports with explicit `Referer` and `Accept-Language` headers, timeout `<= 5s`) first, with fail-closed fallback to Motilal Oswal (`https://www.motilaloswalmf.com/inav`).
  - Supports `equityResponse[0]` (`metaData` / `metadata`) and legacy `quote-equity` schemas, enforces `priceInfo.isINav` truthy when present (failing closed on `"False"`), and never falls back to stale T-1 `nav`.
  - Accepts optional `manual_override: float | None` (`manual_override > 0` returns `INavSource.MANUAL_OVERRIDE`).
  - Never returns synthetic approximations; failures return `INavSnapshot(..., inav=None, source=INavSource.UNAVAILABLE, error=...)`.
- **Historical & TRI Pipeline (`HistoricalDataStore`):**
  - Fetches **NIFTY 50 TRI** (`NIFTY 50`) and **NIFTY NEXT 50 TRI** (`NIFTY NEXT 50`) from `niftyindices.com/Backpage.aspx/getTotalReturnIndexString` (chunked safely if date range is large, with browser headers + timeout) and supports explicit local CSV ingestion (`import_tri_csv`).
  - Fetches split-adjusted ETF daily OHLCV from `yfinance` (cross-checked against recent Angel One `getCandleData` bars where connected), validating no zero/negative prices or unadjusted split discontinuities (`ret <= -0.45` or `ret >= 0.80` overnight jumps, catching 2:1, 3:1, 10:1, and reverse splits).
  - **Market-Close Intraday Cache Guard:** During active weekday NSE market hours (`weekday < 5` and IST time `< 15:35`), strips unclosed `today_ist` bars from `yfinance` fetches and refuses to persist incomplete `end_date >= today_ist` EOD CSV caches so mid-session prices are never frozen as closing bars. Even during the weekday post-close EOD publish-lag window (`15:35–19:30 IST`), an `end_date >= today_ist` live/index fetch is not persisted to disk if upstream EOD data has not yet published `today_ist` (`latest_bar_date < today_ist`).
  - Supports **two explicit dataset modes** for `backtest-audit`:
    1. `live_only`: unproxied post-inception ETF data only (`origin=EXCHANGE_LIVE_ETF`).
    2. `proxy_extended_2011`: 2011–present series explicitly stitching documented proxies prior to ETF listing — pre-2024 `LIQUIDCASE` derived from official NSE **`Nifty 1D Rate Index`** less `0.25%` annual TER (via `niftyindices.com` / CSV fallback, with deterministic RBI rate CSV parser only as secondary fallback), pre-Jul-2021 `GILT5YBEES` derived from official NSE **`Nifty 5 yr Benchmark G-Sec`** less `0.10%` annual TER, and pre-Feb-2022 `SILVERBEES` from Silver spot/COMEX * USD/INR — backward return-chained from each ETF's first verified `EXCHANGE_LIVE_ETF` close so there is zero seam price-jump (e.g., USD/troy-oz vs INR/unit scaling on Silver), strictly tagged `origin=PROXY_HISTORY` with exact `proxy_start`/`proxy_end`/`proxy_methodology` metadata. **Explicitly prohibited:** importing V1's flat `6.50%` synthetic `LIQUIDBEES` ramp from `Prism-Terminal`.
  - **Date Normalization Contract:** `HistoricalSeries.bars` MUST normalize its `pd.DatetimeIndex` to timezone-naive IST trade dates (`YYYY-MM-DD`, midnight naive timestamps) so downstream `tax-ledger` `relativedelta(years=1)` boundary arithmetic never hits mixed tz-aware/naive errors, while `QuoteSnapshot` and `INavSnapshot` retain timezone-aware `ZoneInfo("Asia/Kolkata")` timestamps.

## Code Style

```python
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _parse_positive_float(raw: object, field_name: str) -> float:
    """Validate untrusted numeric boundary fields before domain construction."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ExternalPayloadError(
            code="EXTERNAL_PAYLOAD_ERROR",
            message=f"Invalid numeric type for {field_name}",
        )
    value = float(raw)
    if value <= 0.0 or not math.isfinite(value):
        raise ExternalPayloadError(
            code="EXTERNAL_PAYLOAD_ERROR",
            message=f"Non-positive or non-finite {field_name}: {value}",
        )
    return value
```

- Mandatory `from __future__ import annotations`, full strict typing (`mypy --strict`), frozen boundary dataclasses, docstrings on all public classes/functions, explicit IST timezone handling (`ZoneInfo("Asia/Kolkata")`).

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline/deterministic using injected fake `SmartConnect` / `httpx.MockTransport` / `yfinance` stubs and `tmp_path` caches.
- **Test Levels:**
  1. **Contract & Taxonomy Tests:** Verify default active weights sum to `1.0`, every active ETF has valid `TaxCategory`, and `QuoteSnapshot` never exposes `is_mock`/`is_fallback`.
  2. **Angel One Adapter & Partial Fallback Tests:** Simulate `getMarketData("FULL")` returning 5 valid symbols + 1 `unfetched` symbol where `ltpData` succeeds on `alt_tokens`, and another case where 1 symbol degrades to `LOCAL_FALLBACK_STALE` while the remaining 5 remain `ANGEL_ONE_LIVE`. Verify `>= 0.35s` monotonic pacing.
  3. **Depth & Spread Calculation Tests:** Valid 5-level book, crossed/empty bid-ask book (`spread_pct=None`), non-finite/negative payload rejection.
  4. **iNAV Fail-Closed Tests:** Valid live JSON/HTML parse, HTTP 403/timeout returning `UNAVAILABLE` (never synthetic), valid positive `--mon100-inav` returning `MANUAL_OVERRIDE`.
  5. **TRI & Proxy Labelling Tests:** Validate `niftyindices` payload parsing, CSV fallback, split-continuity check, and explicit `HistoryOrigin.PROXY_HISTORY` attribution vs `EXCHANGE_LIVE_ETF`.
  6. **Security & Log Suppression Tests:** Capture `logging`, `caplog`, stdout/stderr while forcing a failed `SmartConnect.generateSession` and failed `ltpData`/`getMarketData`; assert zero occurrences of dummy API key, client code, PIN, TOTP secret, or JWT in logs/outputs/exception messages.

## Boundaries

- **Always:** Validate all external payloads at the adapter boundary; suppress `logzero`/`SmartApi` before import; enforce `0.35s` request pacing; isolate all cache/file tests with `tmp_path`; verify per-symbol `source == ANGEL_ONE_LIVE`.
- **Ask first:** Adding any new broker provider (`Fyers`, `Kite`) beyond Angel One; altering default strategic asset weights or adding/removing active sleeves; changing cache formats or external data endpoints.
- **Never:** Import/call `placeOrder`, `modifyOrder`, `cancelOrder`, or GTT mutation APIs; synthesize `MON100` iNAV; log credentials/headers; commit `.env`, `*broker*.json`, or cache files; write tests that touch real config or `E:\Project CODEX` sibling files during `pytest` runs.

## Success Criteria

1. `market-data` resolves all 6 default sleeves + `GILT5YBEES` candidate + 2 TRI benchmarks from a single registry in `universe.py`, with active weights summing to `1.000 ± 1e-9`.
2. Importing and running `AngelOneQuoteClient` against a mocked failed SmartAPI response produces **0 bytes** of credential/header/PIN/TOTP output across `stdout`, `stderr`, `caplog`, and `logzero`.
3. Partial broker failure on 1 of 6 symbols cleanly marks that symbol `LOCAL_FALLBACK_STALE` (or `UNAVAILABLE`) while preserving `ANGEL_ONE_LIVE` on healthy symbols, with `0.35s` spacing verified across sequential calls.
4. `getMarketData("FULL")` accurately computes `spread_pct` and `top5_ask_notional` from 5-level NSE depth, rejecting crossed/zero spreads.
5. `Mon100InavClient` fails closed (`INavSource.UNAVAILABLE`, `inav=None`) on endpoint failure and accepts positive `manual_override` (`MANUAL_OVERRIDE`).
6. `HistoricalDataStore` ingests Nifty 50 TRI & Nifty Next 50 TRI and distinguishes `EXCHANGE_LIVE_ETF` from `PROXY_HISTORY` with non-empty `proxy_methodology` and bounded proxy dates.
7. `ruff check`, `mypy --strict`, `pytest` (`>= 80%` branch coverage on `market_data`, `<= 30s` runtime), and `floor_guard` all pass cleanly.

## Out of Scope (Deferred)

- WebSocket tick streaming / persistent background quote daemon (Prism-V2 is strictly zero-daemon CLI).
- Multi-broker fallback (`fyers_apiv3` / Zerodha Kite) — deferred to a future delta spec if Angel One read-only proves insufficient.
- Synthetic `MON100` iNAV estimation — explicitly prohibited by design decision #4.
- Live Angel One `OpenAPIScripMaster.json` token lookup for non-NSE derivatives/MCX (NSE ETFs only).

## Open Questions

*(All Phase 1 open questions resolved 2026-12-26:)*
1. **ScripMaster Token Verification:** Resolved — perform a single read-only fetch of `OpenAPIScripMaster.json` (cached in gitignored `data/cache/scrip_master_nse.json`) once `.venv` is ready to resolve and verify numeric NSE tokens for `LIQUIDCASE-EQ` and `GILT5YBEES-EQ` and cross-check `alt_tokens`.
2. **Pre-Inception Fixed-Income Proxy Series:** Resolved — derive pre-2024 `LIQUIDCASE` from `Nifty 1D Rate Index` less `0.25%` TER and pre-2021 `GILT5YBEES` from `Nifty 5 yr Benchmark G-Sec` less `0.10%` TER (via `niftyindices.com` / CSV fallback, deterministic RBI rate CSV as secondary fallback only); never import V1's synthetic `6.50%` `LIQUIDBEES` ramp.
