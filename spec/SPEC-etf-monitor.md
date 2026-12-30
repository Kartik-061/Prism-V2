# Spec: etf-monitor — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`etf-monitor`)  
**Depends On:** [SPEC-market-data.md](SPEC-market-data.md) (`market-data`)  
**Status:** Approved (Phase 1 Spec Approved with 3 Decisions & 5 Refinements — Ready for Phase 2/3 Plan & Implementation)

## Objective

Provide a zero-credential, public-facing **NSE ETF Premium, iNAV & Liquidity Monitor** inside Prism-V2 so Indian retail ETF investors and portfolio builders can instantly inspect real-time market price (`LTP`) vs intrinsic `iNAV`, bid-ask spread, order-book depth, impact cost, and daily rupee turnover across overseas, commodity, debt, and equity NSE ETFs—without requiring Angel One SmartAPI credentials or a SQLite Demat ledger.

Real-world problem solved directly (verified live against NSE `NextApi` on `2026-12-30`):
1. Retail broker apps display daily `% change` (`-1.27%`), hiding massive overseas LRS premiums (`MON100` trading at `₹278.25` vs `₹254.10` live iNAV = **`+9.50%`**; `MAFANG` trading at `₹220.50` vs `₹162.25` live iNAV = **`+35.90%`**).
2. NSE's `GetQuoteApi` returns `isINav: 'True'` alongside `inav: 0` for certain ETFs (`HNGSNGBEES`, `NIFTYBEES`) when live intraday iNAV is unpublished; naive parsers risk dividing by zero or confusing T-1 AMC `nav` (`priceInfo.nav`) with live iNAV. `etf-monitor` strictly enforces `inav > 0` and isolates `LIVE_INAV` from `STALE_T1_NAV_ONLY`.
3. Fixed-income / niche ETFs vary hugely in liquidity (`LIQUIDCASE` `₹326.45 Cr` turnover vs `GILT5YBEES` `₹1.46 Cr`); `etf-monitor` surfaces 5-level `orderBook` two-sided spread/ask depth during live trading, plus `impactCost %` and daily `₹ Cr` turnover regardless of market close.

## Live NSE Endpoint Verification & Unit Contracts (`2026-12-30`)

Validated directly against NSE public JSON endpoints (cookie-warmed session, zero broker keys):
- **Primary per-symbol endpoint (`200 OK`):** `https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData&marketType=N&series=EQ&symbol=<SYMBOL>` (warmed via `https://www.nseindia.com/get-quotes/equity?symbol=<SYMBOL>`).
  - Exposes `equityResponse[0]`: `metaData`, `priceInfo`, `tradeInfo`, `orderBook`, and `lastUpdateTime`.
  - **Verified JSON Units (enforced at boundary parser):**
    - `tradeInfo.totalTradedValue` and `/api/etf` `trdVal`: raw **INR rupees (`₹`)** (`1 Cr = 10_000_000.0 INR`, e.g. `201922549.84` = `₹20.19 Cr`; never treat as lakhs/crores).
    - `tradeInfo.impactCost`: NSE **percentage points** (e.g., `0.06` = `0.06%`), converted at parse boundary via `float(raw) / 100.0` (`0.0006`) so all ratio fields (`premium_pct`, `t1_nav_premium_pct`, `spread_pct`, `impact_cost_pct`) use consistent unitless decimal ratios (`0.025 == 2.50%`, `0.0035 == 0.35%`).
    - `priceInfo.inav`, `priceInfo.nav`, `tradeInfo.lastPrice`, `orderBook.lastPrice`, `metaData.closePrice`, `orderBook.buyPrice1..5`, `sellPrice1..5`: INR per unit (`inav <= 0` maps to `STALE_T1_NAV_ONLY` when `t1_nav > 0`, else `UNAVAILABLE`).
    - **LTP Resolution Fallback Order:** `tradeInfo.lastPrice` (`> 0`) -> `orderBook.lastPrice` (`> 0`) -> `metaData.closePrice` (`> 0`); absence/non-positive LTP marks the symbol `FETCH_FAILED`.
- **Bulk screener endpoint (`200 OK`):** `https://www.nseindia.com/api/etf` returns `373` NSE ETFs (`symbol`, `assets`, `ltP`, `trdVal`, `nav`, `per`) in one request for `--discover-top N` screening before bounded `NextApi` live `iNav` verification (`N <= 25`, polite `0.25s` spacing).
- **Legacy `/api/quote-equity` (`403`):** Explicitly NOT used as primary; `NextApi` is primary.

## Tech Stack

- **Language:** Python 3.13+ (`mypy --strict`, zero runtime dependencies added beyond existing `httpx`)
- **Public Upstream Reuse (`prism_v2.market_data`):**
  - Existing exports: `MarketDepth`, `DepthLevel`, `ExternalPayloadError`, `IST`.
  - Clean public helpers promoted in `prism_v2.market_data.inav` (and exported in `prism_v2.market_data.__init__`, avoiding private `_`-symbol imports across packages): `BROWSER_HEADERS`, `HTML_WARMUP_HEADERS`, `NSE_ETF_LIST_URL`, `NSE_ETF_HOME_URL`, `build_nse_quote_url(symbol)`, `build_nse_quote_warmup_url(symbol)`, `extract_nse_symbol(payload)`, `is_inav_flag_active(section)`, and a shared cookie-warmed NSE HTTP fetch helper reused by both `Mon100InavClient` and `EtfMonitorClient` cleanly without changing `Mon100InavClient`'s existing `MockTransport` signature/behavior.

## Commands

*(Run directly once implemented.)*

```powershell
# Standalone zero-credential, zero-ledger entrypoints
uv run prism-monitor
uv run python -m prism_v2.etf_monitor

# Unified prism CLI forwarding subcommand (still zero broker/ledger required)
uv run prism monitor

# Custom symbols or deterministic NSE screener top-N discovery (bounded <= 25 NextApi calls)
uv run prism-monitor --symbols MON100,MAFANG,HNGSNGBEES,GOLDBEES,SILVERBEES,LIQUIDCASE,GILT5YBEES
uv run prism-monitor --discover-top 12 --category overseas

# Append history log & export static self-contained HTML dashboard snapshot
uv run prism-monitor --log-csv data/live/etf_premium_log.csv --html-out data/live/etf_monitor.html
uv run prism-monitor --json

# Quality & offline tests
uv run ruff check src tests scripts research
uv run mypy --strict src scripts research
uv run python scripts/floor_guard.py
uv run pytest tests/test_etf_monitor.py tests/test_inav.py --cov=src/prism_v2 --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/prism_v2/
  market_data/
    inav.py             # Promote clean public NextApi URL/warmup/flag/symbol/session helpers
    __init__.py         # Re-export public NSE helpers cleanly
  etf_monitor/
    __init__.py         # Public boundary exports (EtfMonitorClient, MonitorThresholds, EtfSnapshot, etc.)
    __main__.py         # Thin `python -m prism_v2.etf_monitor` runner (zero pre-import runpy warning)
    cli.py              # Standalone `prism-monitor` parser/runner & shared `add_monitor_arguments` helper
    contracts.py        # Enums, DEFAULT_MONITOR_UNIVERSE, normalize_nse_etf_symbol, dataclasses, validators, MonitorError
    client.py           # Pooled cookie-warmed NSE NextApi + /api/etf client, unit-validated parsing, bounded pacing
    analyzer.py         # Pure deterministic verdict classifier & exhaustive reasons builder
    renderer.py         # Terminal table, formula-safe CSV logger, JSON (allow_nan=False) & atomic single-file HTML report
  handoff_cli/
    cli.py              # Add `monitor` parser reusing `add_monitor_arguments` & forwarding pre-broker/pre-DB
pyproject.toml          # Register `prism-monitor = "prism_v2.etf_monitor.cli:main"`
tests/
  test_inav.py          # Regression coverage for promoted public helpers & existing Mon100InavClient parity
  test_etf_monitor.py   # Offline MockTransport suites (2026-12-30 payloads), crossed/one-sided books, CSV/HTML/CLI checks
```

*(Strictly acyclic dependency direction: `market_data -> etf_monitor -> handoff_cli`. Zero imports of `tax_ledger`, `angel_one`, or `rebalancer` inside `etf_monitor`.)*

## Public Boundary Contracts

### 1. Symbol Normalization & Curated Watchlist (`contracts.py`)

- `normalize_nse_etf_symbol(raw: str) -> str`:
  - Strips whitespace, converts to uppercase, strips **at most one** trailing `.NS` or `-EQ` suffix (in canonical order), and validates strictly against `^[A-Z0-9&-]{1,20}$` (rejects query chars, slashes, spaces, or empty strings with `MonitorValidationError` — preventing URL query/path injection into `GetQuoteApi`).
- `DEFAULT_MONITOR_UNIVERSE`: `MON100` (`OVERSEAS`), `MAFANG` (`OVERSEAS`), `HNGSNGBEES` (`OVERSEAS`), `GOLDBEES` (`PRECIOUS_METAL`), `SILVERBEES` (`PRECIOUS_METAL`), `LIQUIDCASE` (`FIXED_INCOME`), `GILT5YBEES` (`FIXED_INCOME`), `NIFTYBEES` (`INDIAN_EQUITY`), `JUNIORBEES` (`INDIAN_EQUITY`).

### 2. Typed Contracts (`contracts.py`)

- `EtfCategory(StrEnum)`: `OVERSEAS`, `PRECIOUS_METAL`, `FIXED_INCOME`, `INDIAN_EQUITY`, `OTHER`.
- `INavStatus(StrEnum)`: `LIVE_INAV`, `STALE_T1_NAV_ONLY`, `UNAVAILABLE`.
- `MonitorVerdict(StrEnum)`: `FETCH_FAILED`, `OVERPRICED_BLOCK`, `DISCOUNT_ALERT`, `ILLIQUID_OR_WIDE`, `UNVERIFIED_INAV`, `FAIR_LIQUID`.
- `MonitorThresholds`: bounded frozen dataclass validating finite positive thresholds (`max_premium_pct: float = 0.025`, `max_discount_pct: float = 0.025`, `max_spread_pct: float = 0.0035`, `order_size_inr: float = 20_000.0`, `min_depth_multiple: float = 2.0`, `min_turnover_inr: float = 50_000_000.0`, `max_impact_cost_pct: float = 0.0025`).
- `EtfSnapshot`: immutable dataclass holding `symbol`, `asset_description`, `category`, `ltp`, `live_inav`, `inav_status`, `premium_pct` (**strictly `None` unless `inav_status == LIVE_INAV`**), `t1_nav`, `t1_nav_date`, `t1_nav_premium_pct` (labeled `[T-1 NAV]` only), `depth: MarketDepth | None`, `impact_cost_pct`, `daily_turnover_inr`, `traded_volume`, `exchange_timestamp_raw`, `fetched_at_ist`, `verdict`, `reasons: tuple[str, ...]`, `error: str | None`.
- `MonitorReport`: immutable batch summary (`fetched_at_ist`, `snapshots: tuple[EtfSnapshot, ...]`, `warnings: tuple[str, ...]`, `mode: Literal["watchlist", "custom", "discover_top"]`).

### 3. Deterministic Classification & Verdict Precedence (`analyzer.py`)

1. Evaluate **all** applicable diagnostic checks independently and populate `EtfSnapshot.reasons` exhaustively (so e.g. `MAFANG` shows `PREMIUM_ABOVE_CAP` plus any spread warning, and `HNGSNGBEES` shows both `TURNOVER_BELOW_MIN` and `STALE_T1_NAV_ONLY`):
   - **Fetch Failure:** `FETCH_ERROR` if upstream fetch or boundary parsing failed.
   - **iNAV Valuation Check:**
     - If `inav_status == LIVE_INAV` and `premium_pct > max_premium_pct`: record `PREMIUM_ABOVE_CAP`.
     - If `inav_status == LIVE_INAV` and `premium_pct < -max_discount_pct`: record `DISCOUNT_BELOW_FLOOR`.
     - If `inav_status != LIVE_INAV`: record `STALE_T1_NAV_ONLY` or `INAV_UNAVAILABLE`.
   - **Liquidity & Microstructure Check (strictly handles crossed vs two-sided vs closed/one-sided books):**
     - **Crossed book (`depth is not None and depth.best_bid is not None and depth.best_ask is not None and depth.best_ask < depth.best_bid`):** `MarketDepth.from_levels` yields `spread_pct=None` — explicitly flag `"CROSSED_ORDER_BOOK"` (`ILLIQUID_OR_WIDE`) BEFORE applying closed-book heuristics.
     - **Two-sided active book (`depth is not None and depth.spread_pct is not None`):** check `depth.spread_pct > max_spread_pct` (`SPREAD_ABOVE_MAX`) and `depth.top5_ask_notional < order_size_inr * min_depth_multiple` (`ASK_DEPTH_BELOW_MIN`). Do **not** trigger post-close heuristic when two-sided book is present.
     - **Closed or one-sided book (`depth is None` or `depth.spread_pct is None` without crossed book):** apply post-close liquidity heuristic ONLY here — flag `TURNOVER_MISSING` / `TURNOVER_BELOW_MIN` (`daily_turnover_inr is None or daily_turnover_inr < min_turnover_inr`) and `IMPACT_COST_ABOVE_MAX` (`impact_cost_pct is not None and impact_cost_pct > max_impact_cost_pct`).
2. Assign final `MonitorVerdict` using locked strict precedence:
   `FETCH_FAILED > OVERPRICED_BLOCK > DISCOUNT_ALERT > ILLIQUID_OR_WIDE > UNVERIFIED_INAV > FAIR_LIQUID`.

### 4. Deterministic `--discover-top N` Screening (`client.py`)

- Validates `1 <= top_n <= 25` (`MonitorValidationError` otherwise).
- Fetches `/api/etf` once (`NSE_ETF_LIST_URL`, cookie-warmed via `NSE_ETF_HOME_URL`).
- Parses valid rows via `normalize_nse_etf_symbol` + positive finite `ltP`, applies optional `--category` filter (`overseas`, `precious_metal`, `fixed_income`, `indian_equity`) and optional minimum screening turnover floor (`min_screen_turnover_inr = 1_000_000.0`, i.e., `₹10L` default so zero-volume dead ETFs don't crowd `--discover-top`, overridable in API).
- Sorts candidates deterministically by `(-abs_t1_premium_ratio, -trd_val, symbol)` (using `+1.0` sentinel if `t1_nav <= 0` so computable T-1 dislocations rank first cleanly without random tie drift), then fetches `NextApi` live `iNav` + `orderBook` for the top `min(top_n, 25)` symbols cleanly with `request_delay_seconds` pacing.

### 5. Renderers, Eager Validation & CLI Filtering (`renderer.py`, `cli.py`)

- **Terminal Table:** Clear color-free table sorting by `--sort-by {verdict,premium,turnover,preset}`, explicitly separating `Live iNAV` (`Prem%`) vs `[T-1 NAV]` columns and reporting `Two-Sided Spread %` (`N/A` if closed/one-sided), `Impact %`, `Turnover (₹ Cr)`, `Verdict`, and concise `Reasons`.
- **CLI Filtering & Exit Semantics:** `--category` filters symbols across `monitor_watchlist()`, `monitor_symbols()`, and `discover_and_monitor()`; `--log-csv` and `--html-out` are validated upfront before hitting NSE; total fetch outages (`all_failed` or `MonitorFetchError`) return exit `2`.
- **Append-Only CSV Logger (`--log-csv`):** Atomic-safe text append (`a+` seek-end check) writing headers once on empty/new file, rejecting empty/whitespace, directory, and ancestor symlink targets safely, and neutralizing Excel/Sheets CSV formula injection (`=`, `+`, `-`, `@`, `\t`, `\r`) via `text.lstrip()` + `'` prefix.
- **Self-Contained Static HTML Snapshot (`--html-out`):** Single-file atomic (`os.replace`) offline HTML+CSS report (`html.escape(..., quote=True)` on all dynamic strings; all 6 KPI verdict cards reconciling to `Scanned`), zero external CDN/script/font requests, interactive `dataset` + `classList.toggle` category/verdict filters (zero `innerHTML`).
- **JSON Output (`--json`):** Strict `allow_nan=False` serialized summary.

## Code Style

```python
def classify_etf_snapshot(
    *,
    symbol: str,
    asset_description: str,
    category: EtfCategory,
    ltp: float | None,
    live_inav: float | None,
    t1_nav: float | None,
    t1_nav_date: str | None,
    depth: MarketDepth | None,
    impact_cost_pct: float | None,
    daily_turnover_inr: float | None,
    traded_volume: int | None,
    exchange_timestamp_raw: str | None,
    fetched_at_ist: datetime,
    thresholds: MonitorThresholds,
    error: str | None = None,
) -> EtfSnapshot:
    """Classify verified market fields into an immutable verdict with full reasons."""
    ...
```

- `from __future__ import annotations`, full `mypy --strict`, docstrings on all public symbols, zero `# noqa`, `# type: ignore`, `# pragma`, stubs, or empty `except`.

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline using `httpx.MockTransport` fixtures captured from the `2026-12-30` NSE responses (`MON100`, `MAFANG`, `HNGSNGBEES` `inav=0`, `GILT5YBEES` `₹1.46 Cr`, `GOLDBEES`, `LIQUIDCASE`, crossed book, 2-sided active book, HTTP 403/500/timeout) and `tmp_path` for CSV/HTML artifacts.
- **Coverage & Timing:** `>= 80%` branch+statement coverage on new/changed lines, keeping project coverage baseline (`>= 88.53%` within `CONSTRAINTS.md` tolerance) and test runtime `<= 30s`.

## Boundaries

- **Always:** Keep `etf-monitor` 100% free of Angel One credentials and SQLite ledger state; enforce exact raw JSON units; label `STALE_T1_NAV_ONLY` honestly without fake `premium_pct`; escape CSV & HTML outputs; enforce `<= 25` NextApi calls in discovery; keep tests strictly offline (`MockTransport` + `tmp_path`).
- **Ask first:** Adding persistent background polling daemons, live localhost web servers, external CDN dependencies, or Angel One order/quote coupling inside `etf_monitor`.
- **Never:** Import `SmartApi` or `sqlite_store` inside `etf_monitor`; hit live `nseindia.com` inside `pytest`; synthesize missing `iNAV`; claim two-sided spread when `orderBook` is closed/one-sided or crossed.

## Success Criteria

1. `uv run python -m prism_v2.etf_monitor`, `uv run prism-monitor`, and `uv run prism monitor` execute cleanly with zero broker config or SQLite DB present.
2. `prism_v2.market_data.inav` exposes clean public NSE helpers reused by `Mon100InavClient` and `EtfMonitorClient` with zero duplicate warmup logic and 100% passing `tests/test_inav.py`.
3. Parser & analyzer enforce exact NSE JSON units (`totalTradedValue` INR, `impactCost / 100.0`), normalize symbols strictly, reject `inav <= 0` (`HNGSNGBEES` / `NIFTYBEES`), distinguish crossed vs two-sided vs post-close books cleanly, and obey exact verdict precedence `FETCH_FAILED > OVERPRICED_BLOCK > DISCOUNT_ALERT > ILLIQUID_OR_WIDE > UNVERIFIED_INAV > FAIR_LIQUID` with all `reasons` populated.
4. `--discover-top` deterministically ranks `/api/etf` dislocations, caps `NextApi` calls at `<= 25`, CSV logging neutralizes formula injection, and `--html-out` escapes untrusted inputs cleanly with zero external network links.
5. `ruff check`, `mypy --strict src scripts research`, `scripts/floor_guard.py`, and `pytest --cov` (`>= 80%` diff coverage, baseline preserved, `<= 30s`) all pass cleanly.

## Out of Scope (Deferred)

- FastAPI/React localhost server or hosted cron alerts (can be a V2 delta if needed).
- Intraday WebSocket streaming or historical multi-year iNAV DB.

## Open Questions

*(None remaining — all Phase 1 design decisions and refinements locked above.)*
