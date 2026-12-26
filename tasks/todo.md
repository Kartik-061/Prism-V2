# Tasks: Modules 4 & 5 — `handoff-cli` & `backtest-audit`

**Plan Ref:** [tasks/plan.md](file:///e:/Project%20CODEX/Prism-V2/tasks/plan.md)  
**Spec Refs:** [spec/SPEC-handoff-cli.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-handoff-cli.md), [spec/SPEC-backtest-audit.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-backtest-audit.md)

---

## Task 1: Add `record_fill_atomic` and `record_tax_payment` to `SqliteTaxLedger`

**Description:** Write TDD-first tests for atomic `--deposit` + `BUY`/`SELL` returning `tx_id` + `--harvest-plan-id` transition (including rollback when harvest transition fails) and `'TAX'` cash outflows (`0 < amount <= cash_balance`), then extend `src/prism_v2/tax_ledger/sqlite_store.py` cleanly.

**Acceptance criteria:**
- [x] `record_fill_atomic` executes optional deposit + BUY/SELL fill (returning `(tx_id, gains)`) + optional `harvest_plan_id` transition (`SOLD_AWAITING_REBUY` / `COMPLETED`) inside a single `BEGIN IMMEDIATE` transaction, rolling back ALL changes if harvest transition validation fails.
- [x] `record_tax_payment` validates exact `date`, positive finite `0 < amount <= cash_balance`, inserts `tx_type='TAX'`, supports SHA-256 `external_ref` idempotency, and decrements `account_state.cash_balance` atomically.
- [x] Existing `record_fill`, `record_cash_deposit`, `mark_harvest_*`, and all Module 2 tests continue passing 100%.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_tax_ledger.py tests/test_harvester.py`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Completed Modules 1–3 (`market-data`, `tax-ledger`, `rebalancer`)

**Files likely touched:**
- `src/prism_v2/tax_ledger/sqlite_store.py`
- `tests/test_tax_ledger.py`
- `tests/test_harvester.py`

**Estimated scope:** Small (3 files)

---

## Task 2: Implement `handoff_cli` context, verification formatter & ledger subcommands (`deposit`, `import-lots`, `record-fill`, `status`)

**Description:** Write TDD-first tests in `tests/test_handoff_cli.py` (using `tmp_path` SQLite DBs + injected mock providers), then implement `src/prism_v2/handoff_cli/context.py` (`CliProviders`, default `<root>/data/live/prism_ledger.db`, secret redaction), `formatter.py` (per-symbol verification banner, ticket tables, open `SOLD_AWAITING_REBUY` banner), and `service.py` (`run_deposit`, `run_import_lots`, `run_record_fill`, `run_status`).

**Acceptance criteria:**
- [x] `run_import_lots` strictly validates CSV header & rows (`symbol,acquired_date,shares,unit_cost[,notes]`), rejects malformed/benchmark/empty CSVs cleanly, and enforces `--external-ref` idempotency.
- [x] `run_record_fill` delegates to `record_fill_atomic` supporting atomic optional `--deposit` + BUY/SELL + `--harvest-plan-id` transition cleanly.
- [x] `format_verification_banner` renders per-symbol `ltp`, `QuoteSnapshot.source`, `timestamp_ist`, `spread_pct`, `top5_ask_notional`, and `MON100` `INavSource` + premium %, while `format_safe_error` redacts sensitive secret substrings cleanly.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_handoff_cli.py -k "deposit or import or record or status or redact"`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Task 1

**Files likely touched:**
- `src/prism_v2/handoff_cli/context.py`
- `src/prism_v2/handoff_cli/formatter.py`
- `src/prism_v2/handoff_cli/service.py`
- `tests/test_handoff_cli.py`

**Estimated scope:** Medium (4 files)

---

## Task 3: Implement `ticket` & `harvest-march` commands, `cli.py`, `__main__.py` & `prism` entrypoint

**Description:** Write TDD-first CLI workflow and exit-code tests in `tests/test_handoff_cli.py`, then implement `run_ticket` (`--cash-already-deposited`, `--mon100-inav`, `--strict-inav`, `--allow-missing-depth`, `--disable-ltcg-trim`), `run_harvest_march` (quoting strictly held `EQUITY_112A` symbols + open `SOLD_AWAITING_REBUY` reminders + `--save`), `cli.py` (`argparse`), `__main__.py`, `__init__.py`, and register `prism = "prism_v2.handoff_cli.cli:main"` in `pyproject.toml`.

**Acceptance criteria:**
- [x] `ticket` exits `2` on any `QuoteSource != ANGEL_ONE_LIVE`, unoverridden `DEPTH_UNAVAILABLE`, or `--strict-inav` block; exits `0` with `[BLOCKED: MON100]` routing inflows to healthy underweight sleeves when `MON100` alone fails iNAV; sets `deposit_amount=0.0` under `--cash-already-deposited`.
- [x] `harvest-march` fetches live quotes strictly for held `EQUITY_112A` symbols (`include_depth=False`), displays `SOLD_AWAITING_REBUY` Day `T+1` rebuy reminders upfront, and supports `--save` returning persisted `plan_id`s.
- [x] `python -m prism_v2.handoff_cli --help` runs cleanly and all `tests/test_handoff_cli.py` pass with zero writes outside `tmp_path`.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_handoff_cli.py`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Task 2

**Files likely touched:**
- `src/prism_v2/handoff_cli/service.py`
- `src/prism_v2/handoff_cli/cli.py`
- `src/prism_v2/handoff_cli/__main__.py`
- `src/prism_v2/handoff_cli/__init__.py`
- `pyproject.toml`
- `tests/test_handoff_cli.py`

**Estimated scope:** Medium (5 source/config + test update)

---

## Checkpoint 1: After Tasks 1–3 (`handoff-cli` Complete)
- [x] `tests/test_handoff_cli.py`, `tests/test_tax_ledger.py`, `tests/test_harvester.py`, `ruff`, `mypy --strict`, and `scripts/floor_guard.py` pass cleanly

---

## Task 4: Implement `backtest_audit` contracts and XIRR / Daily TWR metrics

**Description:** Write TDD-first XIRR analytical, cashflow-invariant Daily TWR, drawdown, Sharpe/Sortino/Calmar, and scenario-validation tests in `tests/test_backtest_audit.py`, then implement `src/prism_v2/backtest_audit/contracts.py` (`BacktestScenario`, `StrategyMetrics`, `LiquidationAudit`, `BacktestResult`, `BacktestError` hierarchy) and `metrics.py`.

**Acceptance criteria:**
- [x] `compute_xirr` solves Act/365.25 money-weighted returns accurately via bracketed solver (rejecting single-sign/degenerate cashflows cleanly with `BacktestValidationError`).
- [x] Daily Pre-Tax TWR uses exact formula `r_{t+1} = (NAV[t+1] + tax_outflow[t+1]) / (NAV[t] + inflow[t+1]) - 1.0`, remaining invariant to external SIP deposit timing while accurately measuring market Sharpe/Sortino/Max DD/Calmar.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_backtest_audit.py -k "xirr or twr or scenario"`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Completed Modules 1–3

**Files likely touched:**
- `src/prism_v2/backtest_audit/contracts.py`
- `src/prism_v2/backtest_audit/metrics.py`
- `tests/test_backtest_audit.py`

**Estimated scope:** Small (3 files)

---

## Task 5: Implement shared backtest engine, TRI benchmarks, reporting & CLI runner

**Description:** Write TDD-first `T` Close -> `T+1` Open simulation, overnight gap-up share clipping (`allow_negative_cash=False`), deterministic `initial_seed`, FY internal tax cash payment (`record_tax_payment`), March harvest `d_{t+1}` SELL -> `d_{t+2}` REBUY, terminal exit liquidation, `[PROXY_HISTORY]` provenance, `default_liquidcase` vs `gilt_split_10`, and continuous-fractional TRI benchmark tests, then implement `engine.py`, `benchmarks.py`, `reporting.py`, `__init__.py`, and `__main__.py`.

**Acceptance criteria:**
- [x] Zero duplicated FIFO, tax, or rebalancing math in `engine.py` (invokes `SqliteTaxLedger(":memory:")`, `plan_rebalance(...)`, `plan_march_harvest(...)`, and `record_tax_payment(...)` directly).
- [x] Handles `T` Close -> `T+1` Open execution with gap-up share clipping ensuring `allow_negative_cash=False` holds across all dates, plus `d_0 -> d_1` `initial_seed` schedule cleanly.
- [x] `benchmarks.py` simulates matched-cashflow continuous fractional `NIFTY50_TRI` & `NIFTYNEXT50_TRI` baselines via `tax_ledger.tax_rules` (`EQUITY_112A`), and `reporting.py` / `__main__.py` prominently label any `[PROXY_HISTORY]` run.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_backtest_audit.py`
- [x] `.venv\Scripts\python.exe -m prism_v2.backtest_audit --help` succeeds and `.venv\Scripts\ruff.exe` / `.venv\Scripts\mypy.exe` pass cleanly

**Dependencies:** Tasks 1, 4

**Files likely touched:**
- `src/prism_v2/backtest_audit/engine.py`
- `src/prism_v2/backtest_audit/benchmarks.py`
- `src/prism_v2/backtest_audit/reporting.py`
- `src/prism_v2/backtest_audit/__init__.py`
- `src/prism_v2/backtest_audit/__main__.py`
- `tests/test_backtest_audit.py`

**Estimated scope:** Medium (6 small files cleanly coherent as Task 5, all internal to `backtest_audit`)

---

## Task 6: Implement mandatory 1:1 parity suite (`tests/test_parity.py`)

**Description:** Write end-to-end 1:1 parity tests (`tests/test_parity.py`) executing identical multi-month SIP + LTCG trim + March harvest + terminal exit liquidation scenarios through BOTH `handoff_cli.service` (tmp_path DB) and `backtest_audit.engine` (:memory: DB), asserting zero divergence (`CONSTRAINTS.md` parity gate).

**Acceptance criteria:**
- [x] Verifies identical `buy_tickets` (`symbol`, `shares`), `trim_tickets`, `HarvestLeg` actions/shares, FIFO realized gains, final share holdings per symbol, FY capital-gains taxes, and final cash balance (`pytest.approx(..., abs=1e-6)`).
- [x] Tests both `default_liquidcase` and `gilt_split_10` variants across live/parity boundaries.

**Verification:**
- [x] Parity suite passes: `.venv\Scripts\pytest.exe tests/test_parity.py`
- [x] Full project suite & quality gates pass: `.venv\Scripts\ruff.exe check src tests scripts`, `.venv\Scripts\mypy.exe --strict src scripts`, `.venv\Scripts\python.exe scripts/floor_guard.py`, `.venv\Scripts\pytest.exe --cov=src/prism_v2 --cov-branch --cov-report=term-missing` (`>= 80%` branch coverage, baseline held `>= 87.67%` within tolerance, `<= 30s` runtime)

**Dependencies:** Tasks 3, 5

**Files likely touched:**
- `tests/test_parity.py`

**Estimated scope:** Small (1 file)

---

## Checkpoint 2: Modules 4–5 Complete (Final Project Gate + Adversarial Review)
- [x] All Tasks 1–6 checked off and verified after final edit
- [x] Full `pytest --cov` (`>= 80%` branch coverage, project baseline maintained, `<= 30s` runtime), `ruff`, `mypy --strict`, `floor_guard.py`, `test_parity.py`, and `test_security_logging.py` pass with observed evidence
- [x] Complete `doubt-driven-development` adversarial review (and offer cross-model review) + `security-and-hardening` audit for final Modules 4–5 sign-off
