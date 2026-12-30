# Implementation Plan: Module 6 — `etf-monitor`

**Source Spec:** [spec/SPEC-etf-monitor.md](../spec/SPEC-etf-monitor.md)  
**Quality Contract:** [CONSTRAINTS.md](../CONSTRAINTS.md)  
**Capability Map:** [spec/capability-map.md](../spec/capability-map.md)  
**Prior Modules:** Modules 1–5 complete and CI-verified on `main` (`fa12e95`, `110 passed`, `88.53%` total coverage).

## Overview

Build `prism_v2.etf_monitor` cleanly on top of promoted public NSE session/URL/flag helpers in `prism_v2.market_data.inav`—giving retail ETF users a zero-credential, zero-ledger monitor for live NSE `LTP vs iNAV` premiums, crossed/two-sided vs post-close liquidity checks, deterministic `/api/etf` top-N discovery (`<= 25`), append-only CSV logging, JSON export, and single-file XSS-safe HTML dashboard snapshots, exposed via `prism-monitor`, `python -m prism_v2.etf_monitor`, and `prism monitor`.

## Architecture Decisions

1. **Public NSE Session Reuse Without Duplication (`market_data/inav.py`, `__init__.py`):**
   - Promote `BROWSER_HEADERS`, `HTML_WARMUP_HEADERS`, `NSE_ETF_LIST_URL`, `NSE_ETF_HOME_URL`, `build_nse_quote_url`, `build_nse_quote_warmup_url`, `extract_nse_symbol`, `is_inav_flag_active`, and a shared `NsePublicSession` / `fetch_nse_text_with_warmup` helper directly inside `market_data.inav` and export via `market_data.__init__`, refactoring `Mon100InavClient` onto it with zero behavior/API break in `tests/test_inav.py`.
2. **Pure Boundary Validation & Exact JSON Units (`etf_monitor/contracts.py`, `client.py`):**
   - Enforce `normalize_nse_etf_symbol` regex `^[A-Z0-9&-]{1,20}$` stripping `.NS`/`-EQ` cleanly before query construction.
   - Convert `tradeInfo.impactCost` percentage points via `/ 100.0`, keep `tradeInfo.totalTradedValue` and `/api/etf` `trdVal` strictly in INR (`₹`), resolve LTP as `tradeInfo.lastPrice -> orderBook.lastPrice -> metaData.closePrice`, filter `inav <= 0` into `STALE_T1_NAV_ONLY` / `UNAVAILABLE`, and reuse `MarketDepth.from_levels` cleanly on 5-level `orderBook`.
3. **Deterministic Verdict Precedence & Crossed vs Post-Close Handling (`etf_monitor/analyzer.py`):**
   - Collect all triggered conditions in `EtfSnapshot.reasons`: crossed books (`best_ask < best_bid`) flag `CROSSED_ORDER_BOOK` immediately; active two-sided books check `spread_pct` & `top5_ask_notional`; closed/one-sided books apply `daily_turnover_inr < ₹5.0 Cr` or `impact_cost_pct > 0.25%`.
   - Resolve `MonitorVerdict` deterministically: `FETCH_FAILED > OVERPRICED_BLOCK > DISCOUNT_ALERT > ILLIQUID_OR_WIDE > UNVERIFIED_INAV > FAIR_LIQUID`.
4. **Zero-Credential Entrypoints & Safe Output Formats (`renderer.py`, `__main__.py`, `handoff_cli/cli.py`):**
   - Provide formula-safe append-only CSV logging, `allow_nan=False` JSON, pure-stdlib `html.escape` single-file HTML snapshots (no external CDNs), and register both `prism-monitor` and `prism monitor` forwarding cleanly to `etf_monitor` without importing `tax_ledger` or `angel_one`.

## Task List

### Phase 1: Foundation & Contracts
- [x] Task 1: Promote public NSE helpers in `market_data.inav` (`__init__.py`) and implement `etf_monitor/contracts.py` (`DEFAULT_MONITOR_UNIVERSE`, `normalize_nse_etf_symbol`, `MonitorThresholds`, `EtfSnapshot`, `MonitorReport`) with TDD tests in `tests/test_inav.py` and `tests/test_etf_monitor.py`

### Phase 2: Parser, Classifier & NSE Client
- [x] Task 2: Implement `etf_monitor/analyzer.py` (exact verdict precedence, exhaustive `reasons`, crossed vs 2-sided vs closed-book heuristics) and `etf_monitor/client.py` (`parse_nse_symbol_payload`, deterministic `screen_nse_etf_candidates`, `EtfMonitorClient`) + `MockTransport` TDD tests

### Checkpoint 1: Core Engine Complete
- [x] `tests/test_inav.py` & `tests/test_etf_monitor.py`, `ruff`, `mypy --strict`, and `scripts/floor_guard.py` pass cleanly

### Phase 3: Renderers, CLI Wiring & Verification
- [x] Task 3: Implement `etf_monitor/renderer.py` (terminal table, formula-safe CSV logger, strict JSON, single-file XSS-safe HTML dashboard) + `tmp_path` TDD tests
- [x] Task 4: Implement `etf_monitor/__init__.py` & `__main__.py`, register `prism-monitor` in `pyproject.toml`, wire thin `prism monitor` forwarding in `handoff_cli/cli.py`, and run full CLI + offline/live verification

### Checkpoint 2: Module 6 Complete (Full Gate + Adversarial & Security Review)
- [x] Full `pytest --cov=src/prism_v2 --cov-branch` (`<= 30s`, `>= 80%` diff coverage, baseline `>= 88.53%` held within tolerance), `ruff`, `mypy --strict`, `floor_guard.py`, live read-only smoke test (`python -m prism_v2.etf_monitor`), and `doubt-driven-development` + `security-and-hardening` audit clean

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Refactoring `market_data/inav.py` breaks subtle `Mon100InavClient` timeout/warmup tests | High | Preserve existing `Mon100InavClient` constructor/kwargs & `MockTransport` test signatures cleanly; run `tests/test_inav.py` immediately in Task 1 |
| NSE `/api/etf` or `NextApi` returns malformed numbers, `inav: 0`, or HTML injection in `assets` | Medium | Reject non-finite/non-positive numbers per field cleanly, isolate per-symbol `FETCH_FAILED`, escape all CSV formulas and HTML output |
| `--discover-top` triggers excessive requests to `nseindia.com` | Medium | Hard-cap `top_n <= 25`, sort deterministically by `(-abs_t1_premium, -trdVal, symbol)`, enforce configurable `0.25s` live delay (`0.0s` in tests) |

## Open Questions

*(None remaining — all Phase 1 design decisions and refinements resolved in [spec/SPEC-etf-monitor.md](../spec/SPEC-etf-monitor.md).)*
