# PRISM-V2: FULL ENGINEERING, TESTING & QUANTITATIVE AUDIT REPORT

**Framework:** Project CODEX Multi-Asset Quantitative Research  
**Repository:** `Prism-V2` (Branch `main`, synced through PR #1 `ed8d3f7`)  
**Architecture:** Strictly Passive Multi-Asset Portfolio Engine + SQLite FIFO Tax-Lot Ledger + Manual CNC LIMIT Execution Handoff + Zero-Credential NSE ETF Monitor  
**Date:** December 30, 2026  

---

## 1. Executive Summary & Mission Evolution (From V1 to V2)

`Prism-V2` was built from scratch to replace the 83-line `Prism-Terminal` V1 prototype with a strictly passive, local SQLite FIFO multi-asset portfolio engine tailored to Indian ETF taxation, secondary-market liquidity checks, and SEBI's April 1, 2026 manual-execution boundary.

> **Phase 6B Quantitative Audit Verdict (`4 / 6 PASS`, `2 / 6 FAIL` — thresholds and results were committed together, so this is not pre-registered):**
> Across `2011–2026 [PROXY_HISTORY]`, `Prism-V2` **passed** zero-lookahead truncation (`0` mismatches), calendar jitter (`0.12%` XIRR / `0.17%` DD spread), `3x` cost resilience (`-0.13%/yr`), and beating `NIFTY50_TRI` & `75/25` on After-Tax Sharpe and Max DD (`0.47 / -20.19%` vs `0.22 / -38.28%` and `0.18 / -27.32%`). It **failed** two drawdown thresholds: worst rolling 5-year Max DD hit **`-22.33%`** (threshold `> -22.0%`), and `15Y` block-bootstrap Monte Carlo kept **`90.51%`** of paths shallower than `-25%` with **`1.75%`** breaching `-30%` (targets `>= 95%` and `< 1%`). Moreover, against a `min=₹0` **Blind Fixed-Split** control over `2011–2026` (which has no Rs 5,000 minimum order), `±5%` threshold rebalancing **trailed on both after-tax return (`11.95%` vs `12.83%`, `-88 bps/yr`) and risk-adjusted return (`0.47` vs `0.52` After-TWR Sharpe)** while narrowing Max DD (`-20.19%` vs `-22.02%`), cutting volatility (`9.54%` vs `10.37%`), and reducing `15Y` MC `<-30%` tail risk (`1.75%` vs `4.08%`).

Drawing directly from negative results audited across sibling Project CODEX repositories:
- **`Omni-Terminal` (Negative Result):** Active Top-2 Dual Momentum + 200-SMA/50-EMA switching across the 5 macro ETFs trailed a passive Equal-Weight core (**14.51% vs 15.16% CAGR**, **-39.47% vs -24.83% Max DD**, **0.43 vs 0.68 Sharpe**) due to whipsaw and Indian STCG/friction drag.
- **`Sector-Terminal` (Negative Result):** Binary 200-SMA sector switching destroyed **-307 bps/yr** vs buy-and-hold (**11.68% vs 14.75%**) while leaning 240 bps/yr on a 6.50% cash assumption.
- **`Prism-Terminal` V1 Audit Findings (`PRISM_TERMINAL_REPORT.md`):**
  1. Unchecked Equal-Split SIP allowed `MON100` to compound unchecked to **39.33%** portfolio weight, while annual rebalancing beat naive equal-split after full liquidation taxes (**+₹4.16L** net wealth).
  2. V1 carried **0% Indian Fixed Income** (ignoring ~7.20% G-Sec / 6.00% RBI repo accrual), used a flat synthetic 6.50% `LIQUIDBEES.NS` ramp in historical data, stopped its dataset on `2026-11-11` against Price Return `^NSEI` (excluding dividends), misclassified LTCG via `holding_days >= 365`, lacked FIFO tax-lot persistence for March Section 112A `₹1.25L` tax-gain harvesting, lacked live `MON100` iNAV checks, logged SmartAPI headers/secrets via `logzero`, polluted production CSVs during `pytest`, and checked nonexistent `is_mock`/`is_fallback` attributes (`prism_runner.py:44`).

**Prism-V2 Core Design Rules (Non-Negotiable):**
- **Zero Tactical Timing:** Zero moving-average switches or momentum ranking — pure structural strategic targets + passive cash-flow threshold rebalancing.
- **Default 6-Sleeve Strategic Weights:** **55% Equities** (`NIFTYBEES.NS` 25.0%, `JUNIORBEES.NS` 15.0%, `MON100.NS` 15.0%) + **20% Precious Metals** (`GOLDBEES.NS` 12.5%, `SILVERBEES.NS` 7.5%) + **25% Fixed Income** (`LIQUIDCASE.NS` 25.0%), plus an A/B benchmarked **`gilt_split_10`** candidate variant (`15% LIQUIDCASE.NS + 10% GILT5YBEES.NS`).
- **Threshold Cash-Flow Rebalancing (`±5%` / `+10%` / `>= ₹5,000`):** Route monthly SIP cashflows (`default ₹20,000/mo`) greedily to the top `1–3` underweight sleeves in `>= ₹5,000` discrete CNC LIMIT tickets, carry residual rounding cash forward in SQLite, freeze buys above `target + 5%`, and emit forced trims above `target + 10%` **strictly on consecutive FIFO LTCG lots (`> 12 calendar months`)** — never triggering 31.2% slab STCG on metals/`MON100` or Debt ETFs.
- **SEBI April 1, 2026 Manual Handoff Boundary:** Read-only Angel One SmartAPI quotes and 5-level `FULL` ask depth only; zero broker order-mutation APIs anywhere in the repository.

---

## 2. System Architecture & Built Modules (`src/prism_v2/`)

All core production code adheres strictly to `spec/` contracts and the shared-logic invariant: `handoff-cli` and `backtest-audit` invoke the exact same `rebalancer` and `tax_ledger` code paths (zero parallel shadow loops).

| Module / File | Lines / Role | Key Responsibilities |
|---|---|---|
| **`market_data`** | `5` modules | |
| [universe.py](src/prism_v2/market_data/universe.py) | `194` lines | Canonical `PRISM_UNIVERSE` (6 default ETFs + `GILT5YBEES.NS` candidate + `NIFTY50_TRI` & `NIFTYNEXT50_TRI`), `SYMBOL_ALIASES`, weight validation (`sum == 1.0`). |
| [contracts.py](src/prism_v2/market_data/contracts.py) | `308` lines | Frozen dataclasses (`QuoteSnapshot`, `MarketDepth`, `DepthLevel`, `INavSnapshot`, `HistoricalSeries`), enums (`QuoteSource`, `INavSource`, `HistoryOrigin`, `TaxCategory`), zero `is_mock`/`is_fallback`. |
| [angel_one.py](src/prism_v2/market_data/angel_one.py) | `913` lines | Read-only SmartAPI client, lazy import + pre/post `logzero`/`SmartApi` secret suppression, `0.35s` monotonic pacing, `OpenAPIScripMaster.json` (`exch_seg == "NSE"`, `-EQ` filter), `getMarketData("FULL")` depth + per-symbol `ltpData` `alt_tokens` fallback + redacted `last_connect_error`/`last_quote_error` & safe `LOCAL_FALLBACK_STALE`/`UNAVAILABLE`. |
| [inav.py](src/prism_v2/market_data/inav.py) | `454` lines | Shared `NseCookieSession` (per-origin `netloc` warmup retry, thread-safe lock, URL symbol guards), NSE `NextApi` (`equityResponse[0]` + `isINav`) primary `MON100` iNAV client, fail-closed Motilal fallback, and `--mon100-inav` override. |
| [tri_history.py](src/prism_v2/market_data/tri_history.py) | `1,063` lines | `niftyindices.com` `/BackPage/...` TRI + debt fetcher, split-adjusted `yfinance` loader + `repair_yfinance_double_divided_splits` + symmetric `-45%/+80%` split-continuity validator, `bridge_index_outage_gaps`, `15:35`/`19:30 IST` intraday & publish-lag cache guards, backward return-chained `[PROXY_HISTORY]` builder, local disk cache. |
| **`tax_ledger`** | `4` modules | |
| [contracts.py](src/prism_v2/tax_ledger/contracts.py) | `219` lines | `TaxLot`, `RealizedGainRecord`, `PortfolioState` (`MappingProxyType`), `FillRequest`, `DematLotImport`, `TaxPolicy`, `FyTaxSummary`, `HarvestPlan`, `HarvestLeg`, typed `TaxLedgerError` hierarchy. |
| [tax_rules.py](src/prism_v2/tax_ledger/tax_rules.py) | `205` lines | Exact `relativedelta(years=1)` calendar-anniversary `is_long_term`, Indian FY (`Apr 1..Mar 31`), 4-regime tax matrix (`EQUITY_112A`, `PRECIOUS_METAL`, `OVERSEAS_ETF`, `DEBT_50AA`), deterministic STCL (`30% -> 20% -> 12.5% non-exempt -> 12.5% 112A`) & LTCL (`other_ltcg <-> eq_112a_ltcg`) offsets + 4% cess. |
| [sqlite_store.py](src/prism_v2/tax_ledger/sqlite_store.py) | `1,356` lines | Atomic SQLite FIFO ledger (`BEGIN IMMEDIATE`, `PRAGMA foreign_keys=ON`, file `WAL`), `account_state`, `transactions`, `lots`, `realized_gains`, `idempotency_keys` (SHA-256 `payload_hash`), `harvest_plans`, `record_fill_atomic`, `record_tax_payment`, Demat CSV batch import, chronological SELL/BUY guards. |
| [harvester.py](src/prism_v2/tax_ledger/harvester.py) | `313` lines | Mid-March Sec 112A `T+1` Harvest Planner: `(acquired_date ASC, symbol ASC, lot_id ASC)` walk, conservative `125,000 - external_ltcg_used - max(0, realized_eq_ltcg)` cap, `PLANNED` commitment reservation, `>= ₹5,000` & `>= ₹50` net tax-saved gates, Day `T` SELL -> Day `T+1` exact-symbol REBUY. |
| **`rebalancer`** | `3` modules | |
| [contracts.py](src/prism_v2/rebalancer/contracts.py) | `339` lines | `SleeveVariant` (`default_liquidcase`, `gilt_split_10`, `custom`), bounded `RebalanceConfig`, `GuardStatus`, `SleeveDiagnostics`, `RebalanceTicket`, `RebalancePlan` (including `pending_settlement_cash`), `QuoteSourceError`. |
| [guards.py](src/prism_v2/rebalancer/guards.py) | `354` lines | Per-symbol `QuoteSource.ANGEL_ONE_LIVE` gate, fail-closed `MON100` `+2.5%` iNAV cap, `<= 0.35%` bid-ask spread check, `>= 2.0x` top-5 ask depth cap (`DEPTH_UNAVAILABLE` fail-closed unless unguarded). |
| [allocator.py](src/prism_v2/rebalancer/allocator.py) | `677` lines | `±5%` band freeze, post-deposit `+10%` consecutive-LTCG FIFO trim sizing, iterative water-fill allocation across top `1–3` deficit sleeves, integer share rounding matching `SqliteTaxLedger._execute_buy` to 0 ULP cash mismatch. |
| **`handoff_cli`** | `5` modules | Subcommands (`prism` / `python -m prism_v2.handoff_cli`): `deposit`, `status`, `ticket`, `record-fill`, `import-lots`, `harvest-march`, plus pre-secret/pre-DB `monitor` forwarding. |
| [context.py](src/prism_v2/handoff_cli/context.py) | `365` lines | Injectable `CliProviders`, default gitignored `data/live/prism_ledger.db`, secret-key allowlisted credential discovery (`Prism`/`Sector`/`Omni` sibling configs) & regex redaction across tokens/JWTs/PINs. |
| [formatter.py](src/prism_v2/handoff_cli/formatter.py) | `365` lines | Mandatory per-symbol Verification Banner (`LTP`, `Source`, `IST Timestamp`, `Spread %`, `Top-5 Ask`, `MON100 iNAV`, redacted `[DIAGNOSTIC]`), custom `--db`-aware `SOLD_AWAITING_REBUY` Day `T+1` reminders, CNC LIMIT ticket tables, redacted JSON serialization (`allow_nan=False`). |
| [service.py](src/prism_v2/handoff_cli/service.py) | `690` lines | Shared CLI orchestration (`run_deposit`, `run_status`, `run_ticket`, `run_record_fill`, `run_import_lots`, `run_harvest_march`) reusing `SqliteTaxLedger.record_fill_atomic`, CSV sanitization, offline test isolation, and warning/error redaction. |
| [cli.py](src/prism_v2/handoff_cli/cli.py) / [\_\_main\_\_.py](src/prism_v2/handoff_cli/__main__.py) | `314` lines | `argparse` entrypoint (`--config`, `--no-sibling-config`, `--json` redaction, `monitor` shared-arg subparser) returning explicit exit codes (`0` OK / `[BLOCKED: MON100]` cash routing, `1` domain/validation/SQLite error, `2` non-live quote / unoverridden `DEPTH_UNAVAILABLE` / `--strict-inav`). |
| **`etf_monitor`** | `7` modules | Zero-credential, zero-DB public monitor (`prism-monitor`, `python -m prism_v2.etf_monitor`, `prism monitor`). Strictly decoupled from `angel_one`, `tax_ledger`, and `rebalancer`. |
| [contracts.py](src/prism_v2/etf_monitor/contracts.py) | `373` lines | `DEFAULT_MONITOR_UNIVERSE` (`9` curated NSE ETFs), symmetric `.NS`/`-EQ` `normalize_nse_etf_symbol`, `classify_etf_category`, ANSI/control-char sanitizer, finiteness/`bool`/IST validators, `MonitorThresholds`, `EtfSnapshot`, `MonitorReport`. |
| [analyzer.py](src/prism_v2/etf_monitor/analyzer.py) | `231` lines | Pure deterministic verdict classifier (`FETCH_FAILED > OVERPRICED_BLOCK > DISCOUNT_ALERT > ILLIQUID_OR_WIDE > UNVERIFIED_INAV > FAIR_LIQUID`), exhaustive `reasons`, crossed-book vs active 2-sided vs closed-book heuristics. |
| [client.py](src/prism_v2/etf_monitor/client.py) | `556` lines | Scoped pooled `httpx.Client` batching, unit-validated `GetQuoteApi` parser (`totalTradedValue` INR, `impactCost / 100.0`, `inav <= 0 -> STALE_T1_NAV_ONLY`), deterministic `/api/etf` `--discover-top` (`<= 25`). |
| [renderer.py](src/prism_v2/etf_monitor/renderer.py) | `523` lines | Sorted alert table, `a+` formula-safe CSV logger (`lstrip()` + ancestor symlink/directory guards), `allow_nan=False` JSON, atomic `os.replace` XSS-escaped single-file HTML snapshot with `6` KPI cards. |
| [cli.py](src/prism_v2/etf_monitor/cli.py) / [\_\_main\_\_.py](src/prism_v2/etf_monitor/__main__.py) / [\_\_init\_\_.py](src/prism_v2/etf_monitor/__init__.py) | `248` lines | Standalone CLI with eager output-path checks, `--category` across watchlist/custom/discover, exit `2` on total fetch failure (`all_failed` or `MonitorFetchError`), zero `runpy` pre-import warning. |
| **`backtest_audit`** | `6` modules | Zero shadow loops — executes `SqliteTaxLedger(":memory:")`, `plan_rebalance`, and `plan_march_harvest` directly. |
| [contracts.py](src/prism_v2/backtest_audit/contracts.py) | `247` lines | `BacktestScenario`, `LiquidationAudit`, `StrategyMetrics`, `BenchmarkResult`, `BacktestResult`, `HistoryMode` (`live_only` / `proxy_extended_2011`). |
| [metrics.py](src/prism_v2/backtest_audit/metrics.py) | `284` lines | Zero-overflow dual-anchor Act/365.25 Rupee XIRR solver (`_XIRR_POS_GRID` / `_XIRR_NEG_GRID`), start-of-day cashflow- and FY-tax-invariant Daily TWR (`(NAV[t] + tax[t]) / (NAV[t-1] + inflow[t]) - 1`), Sharpe/Sortino/Calmar/MaxDD. |
| [engine.py](src/prism_v2/backtest_audit/engine.py) | `646` lines | `T` Close signal -> `T+1` Open fill execution, overnight gap-up buy-share clipping (`allow_negative_cash=False`), FY tax carry-forward (`<= 8` FYs) & `internal_cash` settlement, March `d_t -> d_{t+1} SELL -> d_{t+2} REBUY`, terminal full exit liquidation, `_validate_alignment_coverage`. |
| [benchmarks.py](src/prism_v2/backtest_audit/benchmarks.py) | `188` lines | Matched-cashflow continuous-fractional `NIFTY50_TRI`, `NIFTYNEXT50_TRI`, and custom TRI simulator under `EQUITY_112A` Sec 112A exit liquidation. |
| [reporting.py](src/prism_v2/backtest_audit/reporting.py) / [\_\_main\_\_.py](src/prism_v2/backtest_audit/__main__.py) | `220` lines | A/B comparison tables, CSV formula-injection escaping, prominent `[PROXY_HISTORY]` attribution, `python -m prism_v2.backtest_audit`. |
| **Governance & Research** | | |
| [scripts/floor_guard.py](scripts/floor_guard.py) | `563` lines | Git-diff AST & regex guard enforcing `CONSTRAINTS.md` (zero `# noqa`, `# type: ignore`, `# pragma`, stubs, empty `except`, skipped/deleted tests, removed assertions, leaked secrets, broker order mutations, or lowered thresholds). |
| [research/robustness_audit.py](research/robustness_audit.py) | `2,533` lines | Isolated Phase 6B 6-test stress battery (truncation/lookahead, 3 blind fixed-split & Indian TRI attributions, 284 rolling `3Y`/`5Y` cohorts + 6 peak crises, calendar jitter, `1x–3x` cost stress, `10,000`-path Monte Carlo). |

---

## 3. What We Tried, Discovered, & Fixed (Full Engineering Chronology)

Across seven development & hardening commits on `main` (`7d81643` -> `d9c55c4` -> `090ddb2` -> `ace8b61` -> `75fb87c` -> `0c55a52` -> `148cfdb`, plus final polish), multi-pass adversarial code reviews, and real-world live broker tests, every structural, numeric, and data bug discovered was fixed strictly via RED -> GREEN TDD:

### A. Adversarial & Security Reconciliations During Modules 1–5 (`7d81643`)
1. **Credential Log Hygiene & iNAV Parser (`market-data`):** Hardened `_create_smart_connect` to suppress `logzero`, `SmartApi`, `SmartApi.smartConnect`, `smartConnect`, and `urllib3` handlers both before import and after initialization; fixed JSON-vs-HTML fallthrough in `inav.py` so `{"inav": null}` returns `UNAVAILABLE` immediately; filtered out `quantity <= 0` depth levels and missing-bid books accurately.
2. **FIFO & Harvest Lifecycle Atomicity (`tax-ledger`):** Replaced `executescript` inside `BEGIN IMMEDIATE`, added `UNIQUE` partial indexes on `harvest_plans(sell_tx_id)`/`rebuy_tx_id`, reserved only same-FY `PLANNED` commitments (avoiding double-deduction of `SOLD_AWAITING_REBUY`), enforced strict FIFO walk without skipping underwater/STCG lots, and added composite `record_fill_atomic` + `record_tax_payment` so CLI deposits/fills/harvest transitions roll back as one transaction.
3. **1-ULP Cash & Rounding Parity (`rebalancer`):** Aligned buy statutory cost rounding (`round(notional * stat_mult, 2)`), separated permanently cap-infeasible sleeves (promoting rank-#2 cleanly instead of shrinking `k`), added `math.floor((alloc + 1e-9) / eff)` to eliminate IEEE-754 floor drops, and isolated unsettled trim proceeds cleanly in `pending_settlement_cash` (`T+1` settled buys only).
4. **Daily TWR & Carry-Forward Tax Propagation (`backtest_audit` & `handoff_cli`):** Preserved Day-1 Open->Close TWR bar & slippage (`active_twr`), added 8-year STCL/LTCL tax loss carry-forward across FYs inside `engine.py`, avoided SIP vs March-harvest 3-bar collision windows, capped terminal small-lot DP fees (`min(stat, notional)`), and added regex redaction + HTML/CSV/JSON defensive validation across CLI inputs.

### B. Live Data & Multi-Decade Real-World Failures Caught in Phase 6 (`d9c55c4`)
When first connecting `HistoricalDataStore` to live `niftyindices.com` and `yfinance` for 2011–2026 history, three real-world production bugs emerged:
1. **`niftyindices.com` Endpoint & Payload Migration:** Legacy `.aspx` endpoints (`Backpage.aspx/...`) returned errors/HTML after NSE moved to ASP.NET Core MVC. Migrated to `/BackPage/getTotalReturnIndexString` (direct JSON lists) and routed fixed-income indices (`Nifty 1D Rate Index`, `NIFTY 5YR BENCHMARK G-SEC`) to `/BackPage/getHistoricaldatatabletoString` while blocking equity TRI fallbacks to PRI.
2. **Yahoo Finance Ex-Split Double-Division Glitches:** `yfinance(auto_adjust=True, actions=True)` pre-adjusted history before split dates AND erroneously double-divided exact split-date bars on three NSE ETFs (`NIFTYBEES.NS` on `2019-12-19`, `10x`; `GOLDBEES.NS` on `2019-12-19`, `100x`; `MON100.NS` on `2021-06-17`, `10x`). Implemented `repair_yfinance_double_divided_splits` (fixing only 1–3 bar ex-split drops that snap back by the exact split ratio) while keeping `validate_split_continuity` (`ret <= -45%` / `>= +80%`) strict so permanent unadjusted splits still fail hard.
3. **15-Year SIP XIRR `exp` Overflow Bug (`PreXIRR = -100%`):** On the first real 15.7-year `₹1.12 Cr` SIP audit, `_npv_u` overflow capping at `1e300` over `u = -500..-80` triggered a false sign flip predicting **`-100.00%` XIRR** on a `+12.87%` portfolio! Replaced with zero-overflow dual-anchor `compute_xirr` (discounting from `d0` for `u >= 0` and compounding toward `d_last` for `u < 0`, keeping every exponential `<= 0`). Added a deterministic 15-year positive/negative SIP XIRR regression test.

### C. Silent 199-Day NSE COVID Outage Discovered in Phase 6B & Ported (`090ddb2` / `ace8b61`)
1. **The Hidden Data Outage:** While inspecting why Test 3B's `2020 COVID-19 Crash` stopped at `2020-01-27` on multi-asset portfolios while `Old V1 (20%×5)` ran to `2020-04-30`, date-gap inspection revealed that **`idx_Nifty_1D_Rate_Index_2011-01-01_2024-01-24.csv` from `niftyindices.com` lacked all 199 calendar days (`135` NSE trading sessions) between `2020-01-27` and `2020-08-13`** (when `NIFTY50_TRI` fell `-37.04%` from `17,010.70` to `10,710.41`!). Because `_align_common_dates` intersects dates across all sleeves, intersecting `LIQUIDCASE.NS` with NSE's incomplete `Nifty 1D Rate Index` erased the entire March 2020 crash from `2011–2026` runs (`Default LIQUIDCASE` showed `-16.76%` fake vs **`-20.19%`** real; `NIFTY50_TRI` showed `-21.64%` fake vs **`-38.28%`** real!).
2. **Permanent Production Port (`090ddb2`):** Added `bridge_index_outage_gaps(bars, *, reference_index=None, min_gap_days=10)` into [tri_history.py](src/prism_v2/market_data/tri_history.py) (bridging 135 COVID outage days natively via exact geometric NSE-endpoint compounding without altering `< 20`-row unit fixtures), added `_validate_alignment_coverage` in [engine.py](src/prism_v2/backtest_audit/engine.py) (`BacktestDataError` on `> 30`-day internal holes or `> 15%` missing `NIFTY50_TRI` sessions), and added strict TDD regression tests (`98 passed`).

### D. Live NSE Smoke Audit, Production Bug Fixes & Minor Polishes (`0c55a52` -> `148cfdb` -> Polish)
First live NSE broker and `MON100` iNAV runs on `2026-12-28`–`2026-12-29` uncovered four production issues plus three minor polish gaps, all fixed via strict RED -> GREEN TDD:
1. **Missing `SmartConnect` Websocket Dependency & Connect/Quote Diagnostics (`0c55a52`, `148cfdb`):** Initial live login failed silently on `ModuleNotFoundError: No module named 'websocket'`. Added `websocket-client>=1.9.2` in [pyproject.toml](pyproject.toml), suppressed `logzero`/`SmartApi` loggers cleanly (`logs/*/app.log` confirmed `0` bytes), populated `last_connect_error` / `last_quote_error` with per-symbol isolation (`_truncate_safe`, `_ERR_KV_QUOTED_RE`), and rendered sanitized `[DIAGNOSTIC]` banner lines without exposing credentials.
2. **Live `MON100` iNAV Schema & NSE-Primary Deadline Fetch (`0c55a52`, `148cfdb`):** Motilal's AEM shell (`https://www.motilaloswalmf.com/inav`) ceased embedding static JSON, while NSE moved to `NextApi` (`equityResponse[0]` with `metaData`/`priceInfo.isINav`). Updated `Mon100InavClient` to query cookie-warmed NSE `NextApi` primary (sharing a single `timeout_seconds` monotonic deadline across pooled/unpooled transports, tightening Motilal HTML regex fallback, and enforcing `isINav` active flags) — verified live returning **`₹255.84` (`NSE_INAV_LIVE`)**.
3. **Intraday & Post-Close Publish-Lag Cache Guard (`148cfdb`, Polish):** Guarded `HistoricalDataStore` against saving incomplete intraday bars before `15:35 IST`, future `end_date` CSVs, or delayed-EOD `T-1` bars during the `15:35–19:30 IST` weekday settle window (`require_fresh_today=False` preserved for pre-listing proxy anchors).
4. **Secret Redaction Scope, CLI Flags & Test Static Typing (Polish):** Restricted `extract_config_file_secrets` to secret keys across `Prism-Terminal`, `Sector-Terminal`, and `Omni-Terminal`, added `--config` / `--no-sibling-config` flags and full `--json` file-secret redaction in `cli.py` + `service.py`, included custom `--db` paths in open `SOLD_AWAITING_REBUY` Day `T+1` rebuy reminders, and cleared all `5` IDE type diagnostics in `test_angel_one_quotes.py` (plus `test_parity.py`, `test_contracts_universe.py`, `test_tri_history.py`, and `test_handoff_cli.py`).

### E. Zero-Credential Public NSE ETF Monitor (`etf-monitor`, Module 6: `35ec9e4` -> `ed8d3f7`)
To make Prism-V2 immediately useful without Angel One credentials or personal capital, Module 6 shipped a standalone public NSE monitor (`prism-monitor`, `python -m prism_v2.etf_monitor`, and `prism monitor`) alongside GitHub Actions CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) and public repo packaging:
1. **Live NSE Quirk Discovery (`inav == 0` & Unit Contracts):** Direct NSE `NextApi` (`GetQuoteApi`) probes revealed `isINav: 'True'` returned alongside `inav: 0` on `HNGSNGBEES` and `NIFTYBEES` when live intraday iNAV was unavailable. `etf-monitor` strictly isolates `inav > 0` (`LIVE_INAV`) from `priceInfo.nav` (`STALE_T1_NAV_ONLY`), parses `tradeInfo.totalTradedValue` as raw INR (`1 Cr = 1e7`), divides `tradeInfo.impactCost` percentage points by `100.0`, and screens `/api/etf` (`373` ETFs) capped at `<= 25` `NextApi` calls.
2. **Adversarial & Security Reconciliation (`11` Findings Fixed via TDD):**
   - Eliminated a `runpy` pre-import `RuntimeWarning` by moving `etf-monitor` parsing/main out of `__main__.py` into [cli.py](src/prism_v2/etf_monitor/cli.py) cleanly.
   - Hardened `NseCookieSession` (`inav.py`) with per-origin `netloc` warmup tracking, thread locking, retry preservation on warmup failure, pooled batch `httpx.Client` sessions, and strict URL symbol validation.
   - Fixed Indian category collisions (`Nifty SDL Plus Gilt` -> `FIXED_INCOME`, `S&P BSE Sensex` -> `INDIAN_EQUITY`, `Goldman Sachs Nifty` -> `INDIAN_EQUITY`), double `.NS`/`-EQ` suffix symmetry, `NaN`/`inf`/`bool`/IST guards in both `classify_etf_snapshot` and `EtfSnapshot`, ANSI/control-char stripping, eager `--log-csv`/`--html-out` validation, `--category` filtering across all modes, ancestor symlink rejection, `lstrip()` CSV formula neutralization, atomic `os.replace` HTML writes, and all `6` verdict KPI cards.

---

## 4. Software Testing, Static Gates & Coverage Report

Every automated gate ran clean on `main` across all six modules (`Modules 1–6`):

| Gate / Tool | Command Executed | Result Observed |
|---|---|---|
| **Linter (`ruff`)** | `.venv\Scripts\ruff.exe check src tests scripts research` | `All checks passed!` |
| **Strict Static Types (`mypy`)** | `.venv\Scripts\mypy.exe --strict src scripts research` | `Success: no issues found in 38 source files` |
| **Floor & Secret Guard** | `.venv\Scripts\python.exe scripts/floor_guard.py` | `floor-guard: clean` |
| **Full Offline Test Suite (`pytest`)** | `.venv\Scripts\pytest.exe --cov=src/prism_v2 --cov-branch --cov-report=term-missing` | **`121 passed` (`9.48s`)**, **`88.92%` total coverage** (`>= 80%` required; `5,349` stmts / `1,908` branches; zero skipped/relaxed assertions) |
| **Linux CI Pipeline** | [.github/workflows/ci.yml](.github/workflows/ci.yml) (`ubuntu-latest`, Python `3.13`) | Active on `push` / `pull_request` (`ruff`, `mypy --strict`, diff-scoped `floor_guard.py`, `pytest --cov`) |

### Module-Level Statement + Branch Coverage (`pytest --cov`) & Test Inventory (`121` Tests Across `17` Files)

| Module Package | Key Source Coverage (`Stmts` / `Br%` Total Cover) | Test Files Covered (`Count`) |
|---|---|---|
| `prism_v2.market_data` | `universe.py` `96%`, `inav.py` `92%`, `contracts.py` `90%`, `angel_one.py` `84%`, `tri_history.py` `83%` | `test_contracts_universe.py` (`9`), `test_angel_one_quotes.py` (`9`), `test_inav.py` (`13`), `test_tri_history.py` (`5`), `test_etf_history_proxy.py` (`10`), `test_security_logging.py` (`12` shared) |
| `prism_v2.tax_ledger` | `contracts.py` `99%`, `tax_rules.py` `96%`, `harvester.py` `94%`, `sqlite_store.py` `87%` | `test_tax_rules.py` (`5`), `test_tax_ledger.py` (`8`), `test_harvester.py` (`5`) |
| `prism_v2.rebalancer` | `contracts.py` `96%`, `allocator.py` `94%`, `guards.py` `91%` | `test_guards.py` (`6`), `test_rebalancer.py` (`8`) |
| `prism_v2.etf_monitor` | `contracts.py` `95%`, `analyzer.py` `98%`, `renderer.py` `92%`, `cli.py` `91%`, `client.py` `86%` | `test_etf_monitor.py` (`9`, incl. AST broker/ledger/rebalancer isolation check) |
| `prism_v2.handoff_cli` | `cli.py` `95%`, `service.py` `91%`, `context.py` `87%`, `formatter.py` `84%` | `test_handoff_cli.py` (`7`), `test_security_logging.py` (CLI redaction), `test_parity.py` (`3`) |
| `prism_v2.backtest_audit` | `reporting.py` `94%`, `__main__.py` `93%`, `contracts.py` `92%`, `engine.py` `87%`, `benchmarks.py` `85%`, `metrics.py` `85%` | `test_backtest_audit.py` (`6`), `test_parity.py` (`3`) |
| Infrastructure & Bootstrap | `scripts/floor_guard.py`, project bootstrap | `test_floor_guard.py` (`5`), `test_bootstrap.py` (`1`) |

---

## 5. Historical Data Coverage & Native vs COVID-Restored Integrity

All historical datasets reside in gitignored `data/cache/` (`2011-01-01` through `2026-12-24` trading sessions):
- **Live ETF History (`live_only`):** `NIFTYBEES.NS` (`1,227` bars), `JUNIORBEES.NS` (`1,227`), `MON100.NS` (`1,229`), `GOLDBEES.NS` (`1,227`), `SILVERBEES.NS` (`1,204` from `2022-02-04`), `LIQUIDCASE.NS` (`722` from `2024-01-17`), `GILT5YBEES.NS` (`1,225` from `2022-01-03`; full `2021-04-07+` in extended history), `NIFTY50_TRI` (`1,235`), `NIFTYNEXT50_TRI` (`1,235`).
- **Extended `[PROXY_HISTORY]` Disclosures (`2011–2026`):**
  - `SILVERBEES.NS` (`2011-01-03..2022-02-03`): COMEX Silver (`SI=F`) × USD/INR (`INR=X`), backward return-chained from `SILVERBEES` first verified close.
  - `LIQUIDCASE.NS` (`2011-01-03..2024-01-16`): `Nifty 1D Rate Index` less `0.25%` annual TER (with NSE outage dates geometrically bridged from exact published closes), backward return-chained from `LIQUIDCASE` first verified close.
  - `GILT5YBEES.NS` (`2011-01-03..2021-04-06`): `NIFTY 5YR BENCHMARK G-SEC` less `0.10%` annual TER, backward return-chained from `GILT5YBEES` first verified close.
  - Official Benchmarks (`EXCHANGE_OFFICIAL_TRI`, `3,961` bars `2011-01-03..2026-12-24`): `NIFTY50_TRI`, `NIFTYNEXT50_TRI`, `NIFTY500_TRI`, `NIFTYMIDCAP150_TRI`.

| Dataset Variant (`2011-03-29..2026-12-24`, `Default LIQUIDCASE`) | Pre XIRR | After XIRR | TWR CAGR | Max DD | After-TWR Sharpe | Net Wealth |
|---|---:|---:|---:|---:|---:|---:|
| **Raw NSE Outage (Historical Trap — Feb–Aug 2020 Missing)** | 12.87% | 11.92% | 11.81% | -16.76% | 0.45 | ₹1,03,05,643 |
| **Phase 6B Full Calendar Bridge (`202` dates bridged)** | 12.91% | 11.95% | 11.90% | -20.19% | 0.47 | ₹1,05,91,543 |
| **Native `HistoricalDataStore` (`090ddb2`, `135` >10d outage dates bridged)** | **12.91%** | **11.95%** (`11.9471%`) | **11.81%** | **-20.15%** (`-20.1540%`) | — | **₹1,05,88,176** |

---

## 6. Phase 6B Quantitative Robustness & Stress-Test Results

Full empirical tables live in [research/robustness_report.md](research/robustness_report.md). Thresholds and results were committed together, so this is not pre-registered (no post-hoc weight tuning was applied).

### A. Six-Part Audit Scorecard (`2011–2026 [PROXY_HISTORY]`)

| Audit Criterion | Pass Threshold | Observed Result | Verdict |
|---|---|---|---|
| **1. Truncation / Zero Lookahead** | `0` ticket/share/cash/tax mismatches under `bars.loc[:d_t]` | `0` mismatches (`25` SIP + `16` Harvest dates); proxy daily return drift `<= 5.052e-16` | **PASS** |
| **2. Calendar Jitter (`sip_day_bar` 1,5,10,15,20)** | After-Tax XIRR spread `<= 0.50%` AND Max DD spread `<= 1.50%` | After-Tax XIRR spread **`0.12%`**, Max DD spread **`0.17%`** | **PASS** |
| **3. Execution Friction (`3x` vs `1x`)** | `3x` After-Tax XIRR drop `<= 0.40%/yr` | `Default` **`-0.13%/yr`**, `Gilt10` **`-0.13%/yr`** | **PASS** |
| **4. Simple Baseline Justification (`2011–2026`)** | Beats `NIFTY50_TRI` & `75/25` on After-Tax Sharpe AND Max DD | `Default` (`0.47` / `-20.19%`) vs `N50` (`0.22` / `-38.28%`) vs `75/25` (`0.18` / `-27.32%`) | **PASS** |
| **5. Rolling 5Y Cohort Resilience (`N = 130`)** | Sharpe win `>= 75%` vs `N50`, Worst XIRR `> +4.0%`, Worst DD `> -22.0%` | Sharpe win `94.6%` Pre / `88.5%` After; Worst XIRR `+4.17%`; **Worst DD `-22.33%`** | **FAIL** |
| **6. Block-Bootstrap Monte Carlo (`15Y`, `10k` paths)** | `>= 95%` paths Max DD `> -25.0%` AND `< 1%` deeper than `-30.0%` | `Default`: **`90.51% > -25%`**, **`1.75% < -30%`** (`Gilt10`: `90.05% > -25%`) | **FAIL** |

### B. Strategy & Indian Benchmark Attribution (`₹20,000/mo` SIP, After Full Liquidation Tax)

#### Extended Window (`2011-03-29..2026-12-24`, `₹37.20L–₹37.40L` Contributed Across `[PROXY_HISTORY]`)

| Strategy / Benchmark | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Total Tax | Net Wealth |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`Blind Fixed-Split (min=₹0, No Harvest)`** | 13.87% | **12.75%** | 12.97% | -22.05% | 10.36% | 0.62 | **0.52** | 0.60 | ₹12,27,471 | **₹1,13,93,270** |
| **`Blind Fixed-Split (min=₹0, +March Harvest)`** | 13.79% | **12.83%** | 12.84% | -22.02% | 10.37% | 0.61 | **0.52** | 0.61 | ₹10,57,399 | **₹1,14,75,784** |
| **`Blind Fixed-Split (min=₹5k/bkt, +March Harvest)`** | 13.71% | **12.75%** | 12.62% | -21.96% | 10.25% | 0.60 | **0.50** | 0.61 | ₹10,44,635 | **₹1,13,91,094** |
| **Default `LIQUIDCASE` (±5% + Trim + Harv)** | 12.91% | 11.95% | 11.90% | -20.19% | 9.54% | 0.57 | 0.47 | 0.57 | ₹9,67,685 | ₹1,05,91,543 |
| **Gilt Split `10%` (±5% + Trim + Harv)** | 13.02% | 12.04% | 12.14% | -20.35% | 9.63% | 0.59 | 0.48 | 0.57 | ₹9,97,950 | ₹1,06,75,690 |
| Threshold ±5% (No Trim + Harv) | 12.81% | 11.85% | 11.83% | -20.19% | 9.56% | 0.56 | 0.46 | 0.56 | ₹9,52,280 | ₹1,04,97,426 |
| `Band=0.98` Label-Only Ablation (`0/190` Order Diffs, No Trim) | 12.81% | 11.85% | 11.83% | -20.19% | 9.56% | 0.56 | 0.46 | 0.56 | ₹9,52,280 | ₹1,04,97,426 |
| `75% NIFTY50_TRI + 25% LIQUIDCASE` | 10.71% | 9.87% | 9.46% | -27.32% | 12.10% | 0.24 | 0.18 | 0.28 | ₹7,05,076 | ₹89,61,310 |
| `55% NIFTY50_TRI + 20% GOLDBEES + 25% LIQ` | 11.07% | 10.21% | 9.98% | -20.31% | 9.46% | 0.37 | 0.28 | 0.39 | ₹7,56,674 | ₹92,39,886 |
| `Old V1 Equal-Weight (20%×5, 0% Debt)` | 15.09% | 14.15% | 13.61% | -24.63% | 13.42% | 0.53 | 0.46 | 0.57 | ₹11,72,891 | ₹1,29,59,234 |
| Benchmark: `NIFTY50_TRI` | 12.12% | 11.17% | 11.08% | -38.28% | 16.30% | 0.28 | 0.22 | 0.29 | ₹8,88,799 | ₹98,66,686 |
| Benchmark: `NIFTYNEXT50_TRI` | 14.39% | 13.35% | 13.57% | -40.35% | 17.97% | 0.39 | 0.34 | 0.38 | ₹12,11,822 | ₹1,20,31,210 |
| Benchmark: `NIFTY500_TRI` | 13.35% | 12.34% | 12.09% | -38.12% | 16.09% | 0.35 | 0.28 | 0.36 | ₹10,54,823 | ₹1,09,79,089 |
| Benchmark: `NIFTYMIDCAP150_TRI` | 17.64% | 16.49% | 16.07% | -43.05% | 17.27% | 0.55 | 0.49 | 0.58 | ₹18,18,804 | ₹1,60,95,411 |

#### Unproxied Live ETF Window (`2024-01-17..2026-12-24`, `₹7.20L` Contributed, `LIVE_ETF`)

| Strategy / Benchmark | Origin | After XIRR | TWR CAGR | Max DD | After-TWR Sharpe | Net Wealth |
|---|---|---:|---:|---:|---:|---:|
| **`Blind Fixed-Split (min=₹0, No Harvest)`** | `LIVE_ETF` | 8.68% | 13.49% | -17.24% | 0.46 | ₹8,18,889 |
| **`Blind Fixed-Split (min=₹0, +March Harvest)`** | `LIVE_ETF` | 8.57% | 13.43% | -17.29% | 0.45 | ₹8,17,580 |
| **`Blind Fixed-Split (min=₹5k/bkt, +March Harvest)`** | `LIVE_ETF` | 8.09% | 12.23% | -16.70% | 0.38 | ₹8,11,799 |
| **Default `LIQUIDCASE`** | `LIVE_ETF` | **8.87%** | 13.42% | -15.29% | **0.49** | ₹8,21,138 |
| **Gilt Split `10%`** | `LIVE_ETF` | **8.93%** | 13.57% | **-14.75%** | **0.50** | ₹8,21,780 |
| `75% NIFTY50_TRI + 25% LIQUIDCASE` | `LIVE_ETF` | 4.02% | 6.65% | -11.36% | -0.04 | ₹7,64,678 |
| `55% NIFTY50_TRI + 20% GOLDBEES + 25% LIQ` | `LIVE_ETF` | 6.09% | 9.85% | -11.85% | 0.26 | ₹7,88,476 |
| `Old V1 (20%×5)` *(from `2022-02-04`, 5y)* | `LIVE_ETF` | 17.93% | 16.33% | -24.63% | 0.48 | ₹18,23,590 |
| `NIFTY50_TRI` / `NIFTY500_TRI` / `NEXT50_TRI` / `MID150_TRI` | `EXCHANGE_OFFICIAL_TRI` | 4.28% / 4.54% / 4.81% / 5.16% | 7.14%–11.21% | -15.35%..-26.28% | 0.03–0.25 | ₹7.68L–₹7.78L |

### C. Rolling `3Y` / `5Y` Cohorts, `6` Crisis Tests, Jitter, Cost & Monte Carlo Summary

- **Rolling 3-Year (`N = 154`) & 5-Year (`N = 130`) Monthly SIP Cohorts (`2011-04..2026-12`):**
  - **5Y After-Tax XIRR (`Default LIQUIDCASE` vs `Blind (₹0, No Harv)`):** `Default` Mean **11.32%**, Median **10.82%**, p25 **9.18%**, p10 **8.13%**, Worst **+4.17%** (vs `Blind (₹0, No Harv)` Mean **11.47%**, Worst **+3.69%**; `NIFTY50_TRI` Worst **-2.94%**, `75/25` Worst **-0.51%**).
  - **5Y Max DD (`Default` vs `Blind (₹0, No Harv)` / `N50` / `75-25`):** Mean **-14.30%** (vs `-28.49%` / `-21.30%`), Worst **-22.33%** (**FAIL** vs `-22.0%` floor; vs `Blind (₹0, No Harv)` **`-20.66%`**, `NIFTY50_TRI -39.38%`, `75/25 -32.50%`).
  - **Win Rates (`Default LIQUIDCASE`):** Beats `NIFTY50_TRI` on Pre-Tax / After-Tax Sharpe in **94.6% / 88.5%** of 5Y cohorts (`98.5%` shallower DD), and `75/25` in **94.6% / 80.8%** (`92.3%` shallower DD), though raw 5Y After-Tax XIRR win rate is **26.2%** vs `NIFTY50_TRI` (**31.8%** over 3Y). Against **`Blind (₹0, No Harv)`**, `Default` wins in only **35.4%** (5Y) / **40.3%** (3Y) on After-Tax XIRR and **49.2%** (5Y) / **51.9%** (3Y) on Max DD (`56.2%` / `48.1%` After-Tax Sharpe); against **`Blind (₹0, +Harv)`**, `Default` wins **55.4%** (5Y) / **55.8%** (3Y) on After-Tax XIRR and **61.5%** (5Y) / **55.8%** (3Y) on After-Tax Sharpe.
- **Peak-Funded Crisis Stress (`₹10L` Seed + `₹20k/mo` SIP Across 6 Regimes):**
  - **Wins Heavily vs `NIFTY50_TRI`:** `2011–2013 Rupee Taper` (`Default +12.42%` net / `-7.87%` DD vs `Blind (₹0, +Harv) +15.16%` vs `NIFTY50_TRI -2.29%`), `2020 COVID-19` (`Default -5.76%` / `-20.47%` DD vs `Blind (₹0, +Harv) -3.66%` / `-20.00%` vs `NIFTY50_TRI -18.20%` / `-38.32%` DD), `2021–2024 Omni Lost Cycle` (`Default +30.82%` / `-11.02%` DD vs `Blind (₹0, +Harv) +30.66%` vs `N50 +30.40%` / `-16.34%` DD), and `2024–2026 Indian Consolidation` (`Default +14.65%` vs `Blind (₹0, +Harv) +16.43%` vs `N50 +1.51%`).
  - **Weak Spots (Losses / Lags):** **`2018 IL&FS`** (`Default -7.01%` / `Gilt10 -7.38%` / `Blind (₹0, +Harv) -7.46%` net vs `75/25 -4.22%` / `N50 -5.95%`, though Prism kept DD shallower `-7.68%` vs `-13.34%`) and **`2022 Fed Hike + Tech -33%`** (`Default +1.87%` After / `+2.08%` Pre XIRR, `Blind (₹0, +Harv) +1.60%` After XIRR, `Gilt10 +1.49%` / `+1.66%` lagged `75/25` & `NIFTY50_TRI` `+3.12%` / `+3.46%` XIRR, while capping DD at `-9.89%` vs `-15.86%`).
- **Robustness to Operational Timing & Fees:**
  - **Calendar Jitter (`1, 5, 10, 15, 20`):** Spread is only **0.12%** XIRR (`11.83%..11.95%`) / **0.17%** DD across `2011–2026`, and **0.41%** XIRR / **0.98%** DD live (`2024–2026`).
  - **Friction `1x / 2x / 3x`:** At `3x` total slippage + statutory + CDSL DP charges, After-Tax XIRR loses only **0.13%/yr** (`Default` `11.95% -> 11.82%`, `Gilt10` `12.04% -> 11.91%`).
  - **Monte Carlo (`10,000` paths, `63`-day blocks, seed `42`):** Over `5Y` horizons, `Default` keeps **97.23%** of paths shallower than `-25%` (`P(DD < -30%) = 0.44%`). Over `15Y`, `Default` keeps **90.51%** shallower than `-25%` (**FAIL** vs `>= 95%`; `Worst 5% = -26.93%`, `P(DD < -30%) = 1.75%` vs `< 1%`, `P(DD < -35%) = 0.24%`), outperforming **`Blind (₹0, No Harv)`** (`83.58% > -25%`, `3.91% < -30%`, `0.73% < -35%`), **`Blind (₹0, +Harv)`** (`83.07% > -25%`, `4.08% < -30%`, `0.76% < -35%`), **`75/25`** (`36.94% > -25%`, `32.99% < -30%`), and **`NIFTY50_TRI`** (`18.53% > -25%`, `69.65% < -30%`).

---

## 7. Honest Verdict, Full Attribution & Operational Next Steps

### 1. Final Quantitative Verdict: `4 / 6 PASS`, `2 / 6 FAIL`
Thresholds and results were committed together, so this is not pre-registered; with zero post-hoc parameter tuning applied, `Prism-V2` **passed 4** engineering/robustness checks (zero lookahead, calendar jitter, `3x` fee drag, and `2011–2026` After-Tax Sharpe/DD vs `NIFTY50_TRI` and `75/25`) and **failed 2** drawdown-tail checks:
- **Fail 1 (Rolling 5Y Worst Drawdown):** `Default` recorded **`-22.33%`** worst 5Y rolling Max DD against the **`> -22.0%`** ceiling (`Blind Fixed-Split (₹0, No Harv)` worst 5Y Max DD was `-20.66%`).
- **Fail 2 (15Y Bootstrapped Tail Risk):** `Default` kept **`90.51%`** of `10,000` 15-year paths shallower than `-25%` (`< 95%` target) and had **`1.75%`** deeper than `-30%` (`> 1.0%` limit).

### 2. Clean 5-Way Strategy Attribution (`Blind Fixed-Split` vs `Prism-V2 Threshold`)

*(Note: `min=₹0` blind controls have no Rs 5,000 minimum order, whereas the engine enforces `>= ₹5,000` per ticket; `Variant 3` applies the Rs 5,000 per-bucket gate for a closer comparison.)*

| Variant (`25/15/15/12.5/7.5/25` Strategic Weights) | 2011–2026 Pre / After XIRR | 2011–2026 Max DD | 2011–2026 After-TWR Sharpe | 2011–2026 Total Tax | 2011–2026 Net Wealth | 2024–2026 Live After XIRR | 2024–2026 Live Max DD |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`1. Blind Fixed-Split (min=₹0, No Harvest)`** | 13.87% / **12.75%** | -22.05% | **0.52** | ₹12,27,471 | ₹1,13,93,270 | 8.68% | -17.24% |
| **`2. Blind Fixed-Split (min=₹0, +March Harvest)`** | 13.79% / **12.83%** | -22.02% | **0.52** | ₹10,57,399 | **₹1,14,75,784** | 8.57% | -17.29% |
| **`3. Blind Fixed-Split (min=₹5k/bkt, +March Harvest)`** | 13.71% / **12.75%** | -21.96% | 0.50 | ₹10,44,635 | ₹1,13,91,094 | 8.09% | -16.70% |
| **`4. Threshold ±5% (No Trim + March Harvest)`** | 12.81% / **11.85%** | **-20.19%** | 0.46 | ₹9,52,280 | ₹1,04,97,426 | — | — |
| **`5. Default ±5% + +10% Trim + March Harvest`** | 12.91% / **11.95%** | **-20.19%** | 0.47 | ₹9,67,685 | ₹1,05,91,543 | **8.87%** | **-15.29%** |

**Observed Contribution of Each Component:**
- **Threshold Rebalancing (`±5%`) Trails Blind SIP on Return and Sharpe:** Over `2011–2026 [PROXY_HISTORY]`, greedy deficit-routing (`Variant 4`) trailed `Blind Fixed-Split (₹0, +Harv)` (`Variant 2`, no Rs 5,000 minimum order) by **`-98 bps/yr`** (`11.85%` vs `12.83%`, `-₹9.78L`), and `Default` (`Variant 5`) trailed on both after-tax XIRR (**`-88 bps/yr`**, `-₹8.84L`) and after-tax TWR Sharpe (**`0.47` vs `0.52`**), because deficit allocation systematically starved outperforming winners (`MON100`, Gold, Silver). Note also that `Band=0.98` vs `Band=0.05` had **`0/190` SIP order differences** (`0/36` live), confirming greedy deficit ranking—not the `+5%` freeze threshold—caused this under-allocation to winners.
- **Asset Mix vs Rebalancing Separation (`55/20/25` vs `Old V1` vs `Default`):** Drawdown damping relative to `100% NIFTY50_TRI` (`-38.28%`) comes overwhelmingly from holding **25% Fixed Income + 20% Precious Metals**: even a 3-ETF `55% NIFTY50_TRI + 20% GOLDBEES + 25% LIQUIDCASE` core already hit **`-20.31%` Max DD** and **`9.46%` Vol** without Next50, Nasdaq, or Silver. Higher return vs `55/20/25` (`11.95%` / `12.83%` vs `10.21%`) came from selecting **Nifty Next 50, Nasdaq 100 (`MON100`), and Silver** (`Old V1` 20%×5 with 0% Debt returned `15.09%` Pre / `14.15%` After-Tax XIRR at `-24.63%` Max DD).
- **What the Engine Mechanics Actually Deliver:**
  1. **March Sec 112A Tax-Gain Harvesting (`+₹82,514` net wealth):** On the clean blind portfolio (`Variant 2 vs 1`), annual `₹1.25L` basis step-ups cut lifetime total taxes by **`₹1,70,072`** (`₹12.27L -> ₹10.57L`) and lifted net wealth by **`+₹82,514`** (`+8 bps/yr`).
  2. **Tail-Risk & Chop Compression (Not CAGR):** Compared with `Blind (₹0, +Harv)`, `Default` lowered `2011–2026` volatility (`10.37% -> 9.54%`), trimmed Max DD (`-22.02% -> -20.19%`), cut `15Y` Monte Carlo `P(DD < -30%)` in half (**`4.08% -> 1.75%`**), and outperformed all three blind controls in the choppy `2024–2026 LIVE_ETF` window (**`8.87%` / `-15.29%` DD** vs **`8.09%–8.68%` / `-16.70%..-17.29%`**), while structurally preventing single-sleeve runaway concentration (`MON100` `39.33%` in V1).
  3. **`>= ₹5,000` Ticket Gate vs `+10%` LTCG Trim:** Enforcing `>= ₹5,000` per bucket (`Variant 3 vs 2`) cost **`-8 bps/yr`** (`-₹84,690`) over 15 years (`-48 bps/yr` over 3 live years via delayed fractional bucket deployment). Adding `+10%` LTCG trims (`Variant 5 vs 4`) added **`+0.10%/yr`** (`+₹94,117`) — **too small to claim as an edge**.

### 3. Variant Choice (`Default 25% LIQUIDCASE` vs `10% GILT5YBEES`), Live Checks & Pre-Flight
- **Variant Choice:** `Gilt Split 10%` added **+9 bps/yr** (`12.04%` vs `11.95%` 15Y; `8.93%` vs `8.87%` live) with identical `3x` cost drag (`-0.13%/yr`), slightly higher `2022` rate-hike sensitivity (`+1.66%` vs `+2.08%`), and must pass live `FULL` bid-ask spread (`<= 0.35%`) & top-5 depth (`>= 2x`) verification before replacing `LIQUIDCASE`-only.
- **Verified Live Read-Only Smoke Results (`2026-12-29` Angel One CLI & `2026-12-30` Public ETF Monitor):**
  - `status` (`2026-12-29 19:52–19:55 IST`): Returned `[VERIFIED LIVE: ALL SYMBOLS ANGEL_ONE_LIVE]` across all 6 default sleeves (`GOLDBEES` ₹102.52, `JUNIORBEES` ₹772.31, `LIQUIDCASE` ₹117.69, `MON100` ₹281.84, `NIFTYBEES` ₹287.34, `SILVERBEES` ₹142.01; plus `GILT5YBEES` ₹66.21 under `--variant gilt_split_10`), with `status --json` exiting `0` cleanly.
  - `MON100` iNAV & Depth Gate (`2026-12-29`): Resolved `₹255.84` (`INavSource.NSE_INAV_LIVE`, `+10.16%` premium vs `+2.50%` cap). Default `ticket --deposit 20000` (after market close when bid book is cleared) failed closed cleanly with exit `2` `[DEPTH_UNAVAILABLE]`; with `--allow-missing-depth` it exited `0`, flagged `[BLOCKED: MON100]`, and routed `₹20,000` into `84 x LIQUIDCASE.NS` + `34 x NIFTYBEES.NS` (`₹321.59` roll-forward cash).
  - Secret Log Proof: Both `logs/2026-12-28/app.log` and `logs/2026-12-29/app.log` remained `0` bytes.
  - Zero-Credential `etf-monitor` (`2026-12-30 17:25–17:26 IST`): `python -m prism_v2.etf_monitor` (`exit 0`, zero warnings) scanned all 9 curated ETFs with zero broker credentials/SQLite DB — flagging `MAFANG` (`₹220.50` vs `₹162.25` iNAV = **`+35.90%`**) and `MON100` (`₹278.25` vs `₹254.10` iNAV = **`+9.50%`**) as `OVERPRICED_BLOCK`; `GILT5YBEES` (`₹1.46 Cr` turnover) and `HNGSNGBEES` (`inav=0` -> `STALE_T1_NAV_ONLY` + `₹1.73 Cr` turnover) as `ILLIQUID_OR_WIDE`; `JUNIORBEES` (`₹25.04 Cr`) and `NIFTYBEES` (`₹279.59 Cr`) as `UNVERIFIED_INAV`; and `SILVERBEES` (`+0.64%`, `₹374.71 Cr`), `GOLDBEES` (`-0.15%`, `₹293.90 Cr`), and `LIQUIDCASE` (`+0.00%`, `₹326.45 Cr`) as `FAIR_LIQUID`. `python -m prism_v2.handoff_cli monitor --category overseas --html-out ...` exited `0` cleanly and wrote an XSS-safe single-file HTML snapshot.
- **Final Pre-Order Check (`09:15–15:30 IST` Market Hours):**
  1. During live NSE market hours, run `.venv\Scripts\python.exe -m prism_v2.handoff_cli status` and `.venv\Scripts\python.exe -m prism_v2.handoff_cli ticket --deposit 20000` (without `--allow-missing-depth`) to confirm live intraday bid-ask spreads (`<= 0.35%`) & top-5 ask depth (`>= 2x`) on `LIQUIDCASE` / `GILT5YBEES` / equities / metals.
  2. If migrating existing Demat holdings, run `import-lots --csv <path> --external-ref initial-demat`.
  3. Place emitted manual CNC **LIMIT** orders with broker, record fills via `record-fill --external-ref ...`, and execute once-yearly mid-March `harvest-march --save` (`Day T` SELL -> `Day T+1` exact-symbol REBUY via `record-fill --harvest-plan-id <id>`).
