# Implementation Plan: Modules 4 & 5 — `handoff-cli` & `backtest-audit`

**Source Specs:** [spec/SPEC-handoff-cli.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-handoff-cli.md), [spec/SPEC-backtest-audit.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-backtest-audit.md)  
**Quality Contract:** [CONSTRAINTS.md](file:///e:/Project%20CODEX/Prism-V2/CONSTRAINTS.md)  
**Capability Map:** [spec/capability-map.md](file:///e:/Project%20CODEX/Prism-V2/spec/capability-map.md)  
**Prior Modules:** Modules 1–3 (`market-data`, `tax-ledger`, `rebalancer`) signed off (`74 passed in 4.70s`, `87.67%` coverage baseline).

## Overview

Build Prism-V2's execution layer (`prism_v2.handoff_cli`) and empirical simulation layer (`prism_v2.backtest_audit`) cleanly on top of the shared `market_data`, `tax_ledger`, and `rebalancer` cores. First add two small atomic primitives on `SqliteTaxLedger` (`record_fill_atomic` + `record_tax_payment`), then implement `handoff-cli` (commands `deposit`, `status`, `ticket`, `record-fill`, `import-lots`, `harvest-march`), followed by `backtest-audit` (`T` Close -> `T+1` Open simulation, TRI benchmarks, XIRR/Daily TWR metrics, reporting, CLI), and finally prove 0-divergence parity in `tests/test_parity.py`.

## Architecture Decisions

1. **Atomic `SqliteTaxLedger` Extensions (`sqlite_store.py`):**
   - `record_fill_atomic(fill, *, deposit_amount=0.0, harvest_plan_id=None, allow_negative_cash=False) -> tuple[int, list[RealizedGainRecord]]` executes optional `--deposit`, `BUY`/`SELL` fill returning exact `tx_id`, and optional `harvest_plan_id` transition inside a single `BEGIN IMMEDIATE` transaction so failed harvest transitions roll back both deposit and fill.
   - `record_tax_payment(tx_date, amount, *, external_ref=None, notes="") -> int` adds `'TAX'` `tx_type` to `transactions` and enforces `0 < amount <= cash_balance` atomically so internal FY tax settlements in `backtest-audit` update `PortfolioState.cash_balance` accurately.
2. **Testable Clean-Boundary `handoff-cli` (`context.py`, `service.py`, `formatter.py`, `cli.py`):**
   - Injectable `CliProviders` separates orchestration (`service.py`) cleanly from `argparse` (`cli.py`) and formatting (`formatter.py`), defaulting production DB to `<root>/data/live/prism_ledger.db` (`tmp_path` enforced in all tests) and applying credential redaction on all CLI error strings.
   - Always prints per-symbol verification banner upfront; exits `2` strictly on `QuoteSourceError`, unoverridden active/candidate `DEPTH_UNAVAILABLE`, or `--strict-inav` block; exits `0` routing cash around `[BLOCKED: MON100]` when remaining underweight sleeves are healthy; fetches only held `EQUITY_112A` live quotes inside `harvest-march` while surfacing open `SOLD_AWAITING_REBUY` T+1 reminders first.
3. **1:1 Backtest Engine Without Shadow Math (`engine.py`, `metrics.py`, `benchmarks.py`):**
   - Invokes `SqliteTaxLedger(":memory:")`, `plan_rebalance(...)`, and `plan_march_harvest(...)` directly over aligned OHLCV/`TRI` bars (`T` Close signal -> `T+1` Open execution, adjusting buy shares downward only on overnight gap-ups to guarantee `allow_negative_cash=False`; March harvest `d_t` -> `d_{t+1}` SELL -> `d_{t+2}` REBUY).
   - Evaluates deterministic `initial_seed` (`d_0 -> d_1` with `monthly_deposit` only if `sip_day_of_month_bar == 1`), start-of-day Daily Pre-Tax TWR `r_{t+1} = (NAV[t+1] + tax_outflow[t+1]) / (NAV[t] + inflow[t+1]) - 1.0`, Act/365.25 Pre-Tax & After-Tax XIRR, terminal liquidation tax, `[PROXY_HISTORY]` provenance labeling, and continuous fractional `NIFTY50_TRI` / `NIFTYNEXT50_TRI` benchmarks priced with `tax_ledger.tax_rules`.
4. **0-Divergence Parity Gate (`tests/test_parity.py`):**
   - Runs matching scenarios end-to-end through `handoff_cli.service` and `backtest_audit.engine`, asserting bit-exact equality on emitted ticket shares/actions, FIFO realized gains, final holdings, FY taxes, and terminal cash balance.

## Task List

### Phase 1: Atomic Ledger Primitives
- [ ] Task 1: Add `record_fill_atomic` and `record_tax_payment` to `SqliteTaxLedger` (`sqlite_store.py`) with atomic rollback & idempotency tests

### Phase 2: Manual Execution Handoff CLI (`handoff-cli`)
- [ ] Task 2: Implement `handoff_cli` `context.py`, `formatter.py`, and core `service.py` handlers (`deposit`, `import-lots`, `record-fill`, `status`) + TDD tests
- [ ] Task 3: Implement `ticket` & `harvest-march` handlers, `cli.py` (`argparse`), `__main__.py`, `__init__.py`, and `pyproject.toml` `prism` script + full CLI/security tests

### Checkpoint 1: After Tasks 1–3 (`handoff-cli` Complete)
- [ ] All CLI workflow, verification banner, fail-closed, CSV import, harvest reminder, and secret-redaction tests pass (`tmp_path` only); `ruff`, `mypy --strict`, and `floor_guard.py` pass cleanly

### Phase 3: Historical Simulation & Parity Verification (`backtest-audit`)
- [ ] Task 4: Implement `backtest_audit/contracts.py` & `metrics.py` (Act/365.25 XIRR solver + Daily TWR/Sharpe/Sortino/MaxDD/Calmar) + TDD tests
- [ ] Task 5: Implement `engine.py`, `benchmarks.py`, `reporting.py`, `__init__.py`, and `__main__.py` + A/B variant & `[PROXY_HISTORY]` tests
- [ ] Task 6: Implement mandatory 1:1 `tests/test_parity.py` suite proving 0 divergence between `handoff_cli.service` and `backtest_audit.engine`

### Checkpoint 2: Modules 4–5 Complete (Full Gate + Adversarial & Security Review)
- [ ] Full suite (`tests/test_handoff_cli.py`, `tests/test_backtest_audit.py`, `tests/test_parity.py`, and all Modules 1–3 suites) passes `<= 30s` with `>= 80%` branch coverage and project baseline held/increased (`>= 87.67%` within tolerance)
- [ ] `ruff`, `mypy --strict`, and `scripts/floor_guard.py` clean; complete `doubt-driven-development` + cross-model escalation + `security-and-hardening` audit

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Existing SQLite DB schema check rejecting new `'TAX'` `tx_type` | Low | Add `'TAX'` to `transactions` CHECK cleanly on fresh `:memory:`/`tmp_path` DBs (no live production DB deployed yet; document cleanly) |
| Overnight `T+1 Open` gap causing `allow_negative_cash=False` failure in `engine.py` | High | Clamp `exec_shares` iteratively using `round(notional * stat_mult, 2)` sequential check against settled `cash_balance` before calling `record_fill` |
| XIRR Newton-Raphson failing to converge on extreme/all-positive or oscillating cashflows | Medium | Implement safeguarded bracketed Brent/bisection fallback inside `compute_xirr` raising `BacktestError` on degenerate single-sign streams |
| Accidental test mutation of `data/live/prism_ledger.db` | High | Default `tests/` fixture overrides `--db` to `tmp_path`; verify `git status` & `floor_guard.py` report clean |

## Open Questions

*(None remaining — all Phase 1 questions resolved in [spec/SPEC-handoff-cli.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-handoff-cli.md) and [spec/SPEC-backtest-audit.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-backtest-audit.md).)*
