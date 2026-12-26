# Spec: backtest-audit — V1

**Capability Map Ref:** [capability-map.md](file:///e:/Project%20CODEX/Prism-V2/spec/capability-map.md) (`backtest-audit`)  
**Depends On:** [SPEC-market-data.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-market-data.md) (`market-data`), [SPEC-tax-ledger.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-tax-ledger.md) (`tax-ledger`), [SPEC-rebalancer.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-rebalancer.md) (`rebalancer`)  
**Status:** Approved (Phase 1 Spec Approved with Resolved Open Questions & Seed/TWR/Tax Refinements — Ready for Phase 2/3 Plan & Tasks)

## Objective

Provide Prism-V2's isolated, empirically honest multi-asset backtest and exit-tax audit engine evaluating passive structural strategies across Indian ETFs and **TRI** benchmarks with zero duplicated trading or tax logic.

This module enforces all Project CODEX quantitative research rules (`GEMINI.md`) and resolves V1 backtest distortions (`Prism-Terminal/research/prism_backtest.py` & `tax_audit.py`):
1. **1:1 Logic Parity (No Duplicated Loop):** Uses `SqliteTaxLedger(":memory:")`, `plan_rebalance(...)`, and `plan_march_harvest(...)` directly — never parallel shadow FIFO/tax/allocation math (`tests/test_parity.py`).
2. **Realistic `T` Close Signal -> `T+1` Open Fill Semantics:** Computes signals/tickets from Day `T` Close bars (`require_live_quotes=False`, `require_mon100_inav=False`, `require_depth_check=False`) and fills on Day `T+1` Open bars + slippage + statutory fees, adjusting share quantities cleanly on overnight gap-ups so `allow_negative_cash=False` holds strictly without phantom leverage.
3. **Zero Proxy/Price-Return Distortion:** Benchmarks fairly against `NIFTY50_TRI` and `NIFTYNEXT50_TRI` (Total Return Indices, never Price Return `^NSEI`), separates unproxied **`live_only`** vs **`proxy_extended_2011`** (`[PROXY_HISTORY]` explicitly tagged per window/sleeve), and replaces V1's naive unadjusted `nav.pct_change()` (which miscounted ₹20k monthly SIP inflows as market return) with cashflow-adjusted Daily Time-Weighted Return (`TWR`) alongside exact Pre-Tax and Post-Tax Rupee `XIRR`.
4. **Controlled A/B Experiment Matrix:** Quantifies `default_liquidcase` (25% `LIQUIDCASE`) vs `gilt_split_10` (`15% LIQUIDCASE + 10% GILT5YBEES`), `enable_ltcg_trim=True` vs `False`, and March Section 112A `T+1/T+2` Tax-Gain Harvesting on vs off, all verified after **full terminal exit liquidation tax**.

## Tech Stack

- **Language:** Python 3.13+
- **Dependencies:** `pandas>=2.3.2`, `numpy>=2.2.6`, `python-dateutil>=2.9.0`, Python stdlib `dataclasses`, `math`, `datetime`
- **Upstream Modules Consumed Directly:**
  - `prism_v2.market_data`: `HistoricalDataStore`, `HistoricalSeries`, `HistoryOrigin`, `QuoteSnapshot`, `QuoteSource`, `TaxCategory`, `IST`, `get_instrument`, `normalize_symbol`
  - `prism_v2.tax_ledger`: `SqliteTaxLedger`, `FillRequest`, `TaxPolicy`, `compute_fy_tax_summary`, `indian_fy`
  - `prism_v2.rebalancer`: `RebalanceConfig`, `SleeveVariant`, `plan_rebalance`, `resolve_target_weights`
  - `prism_v2.handoff_cli`: `service` orchestrator helpers (exercised in `tests/test_parity.py`)

## Commands

```powershell
# Lint and strict static type checks
.venv\Scripts\ruff.exe check src tests scripts
.venv\Scripts\mypy.exe --strict src scripts

# Backtest & parity suite (isolated, offline mocked historical bars) and CLI runner
.venv\Scripts\pytest.exe tests/test_backtest_audit.py tests/test_parity.py --cov=src/prism_v2/backtest_audit --cov-branch --cov-report=term-missing
.venv\Scripts\python.exe -m prism_v2.backtest_audit --help
```

## Project Structure

```text
src/prism_v2/
  backtest_audit/
    __init__.py         # Public boundary exports for running single scenarios or A/B audit matrices
    __main__.py         # Enables `python -m prism_v2.backtest_audit` (stdout or explicit `--out-dir`)
    contracts.py        # BacktestScenario, StrategyMetrics, LiquidationAudit, BacktestResult, BacktestError hierarchy
    metrics.py          # Exact Rupee XIRR solver (Act/365.25), start-of-day cashflow Daily TWR CAGR/MaxDD/Sharpe/Sortino/Calmar
    engine.py           # Shared T Close -> T+1 Open simulation calling SqliteTaxLedger, plan_rebalance, plan_march_harvest
    benchmarks.py       # Matched-cashflow continuous-fractional NIFTY50_TRI / NIFTYNEXT50_TRI SIP + Sec 112A exit tax
    reporting.py        # Structured [PROXY_HISTORY] / live_only A/B comparison formatter (Markdown/CSV to caller dir)
tests/
  test_backtest_audit.py  # XIRR/TWR accuracy, T Close->T+1 Open gap handling, FY taxes, exit liquidation, A/B variants
  test_parity.py          # Direct 1:1 decision/FIFO/tax/cash parity proof between handoff_cli.service and backtest_audit.engine
```

## Public Boundary Contracts & Simulation Mechanics

### 1. Scenario Definition (`contracts.py`)

- **`BacktestScenario` (frozen dataclass, strict validation rejecting `bool`/`NaN`/invalid date windows):**
  - `name: str`
  - `history_mode: Literal["live_only", "proxy_extended_2011"]`
  - `variant: SleeveVariant = "default_liquidcase"` (`"default_liquidcase"`, `"gilt_split_10"`, or `"custom"`)
  - `custom_weights: Mapping[str, float] | None = None`
  - `start_date: date | None = None`
  - `end_date: date | None = None`
  - `initial_seed: float = 0.0` (`>= 0.0`)
  - `monthly_deposit: float = 20_000.0` (`>= 0.0`)
  - `sip_day_of_month_bar: int = 1` (`1`-indexed trading bar inside each calendar month on which `T` Close signal fires, e.g., `1st` or `5th` monthly trading day)
  - `enable_ltcg_trim: bool = True`
  - `enable_march_harvest: bool = True`
  - `march_harvest_month: int = 3`, `march_harvest_min_day: int = 15` (triggers once per FY on first bar `>= March 15` that still has `T+1` SELL and `T+2` REBUY trading bars before March 31!)
  - `tax_policy: TaxPolicy = TaxPolicy()` (`30%` slab + `4%` cess, `20%` STCG, `12.5%` LTCG, `₹1.25L` 112A exemption)
  - `external_ltcg_used: float = 0.0`
  - `rebalance_config: RebalanceConfig = RebalanceConfig(require_live_quotes=False, require_mon100_inav=False, require_depth_check=False)` (note `enable_ltcg_trim` synced consistently with scenario flag)
  - `tax_settlement_mode: Literal["internal_cash", "external_tracked"] = "internal_cash"` (see Open Question #1)

### 2. Day `T` Close Signal -> Day `T+1` Open Fill Semantics (`engine.py`)

*(Requires small helper addition in `tax-ledger`: `SqliteTaxLedger.record_tax_payment(tx_date, amount, ...)` adding `'TAX'` `tx_type`, atomically enforcing `0 < amount <= cash_balance` and decrementing SQLite `cash_balance` so internal FY tax settlements flow cleanly into `PortfolioState`.)*

Given aligned common trading dates `D = [d_0, d_1, ..., d_N]` across all required assets (`target_weights > 0`) and requested TRI benchmarks, with strict provenance tracking (`history_origins: Mapping[str, HistoryOrigin]` and `has_proxy_history: bool`, automatically tagging `[PROXY_HISTORY]` whenever any asset uses `HistoryOrigin.PROXY_HISTORY`):

1. **Daily Valuation, Daily TWR & Interim FY Tax Settlement:**
   - Value portfolio daily at `Close[d_t]`: `NAV[t] = sum(shares * Close[d_t]) + cash_balance`.
   - Start-of-day Daily Pre-Tax TWR step (exact invariant separating both investor inflows and internal tax withdrawals):
     `r_{t+1} = (NAV[t+1] + tax_outflow[t+1]) / (NAV[t] + inflow[t+1]) - 1.0` whenever `(NAV[t] + inflow[t+1]) > 0.0` (else `0.0`).
   - At interim FY boundaries (`t < N` and `indian_fy(d_{t+1}) != indian_fy(d_t)`): call `ledger.summarize_fy_taxes(ending_fy, policy=tax_policy, external_ltcg_used=external_ltcg_used)`.
     - Under default `tax_settlement_mode="internal_cash"`: pay `tax_paid = min(cash_balance, tax_due)` via `ledger.record_tax_payment(d_t, tax_paid, external_ref=...)` (`tax_outflow[t]` tracked on FY end close cleanly or next bar), carrying any shortfall `tax_due - tax_paid` in `unpaid_tax_liability` subtracted from final `net_after_tax_wealth` (`cash_balance >= 0.0` always preserved). Final FY (`indian_fy(d_N)`) taxes are isolated at terminal exit liquidation (`d_N`).
2. **Deterministic Initial Seed & Monthly SIP Execution (`d_t` Close -> `d_{t+1}` Open):**
   - **Initial Seed Schedule:** When `initial_seed > 0.0`, signal ALWAYS fires at `d_0` (`Close[d_0]`) and executes on `d_1` (`Open[d_1]`) deploying `deposit_d1 = initial_seed + (monthly_deposit if sip_day_of_month_bar == 1 else 0.0)`. (If `sip_day_of_month_bar > 1`, Month 1 `monthly_deposit` fires independently on that trading bar.)
   - On each monthly SIP signal bar `d_t` (`t < N`):
     - Build `close_quotes_T` (`QuoteSnapshot` using `Close[d_t]`, `source=QuoteSource.UNAVAILABLE`, `depth=None`).
     - Compute `plan = plan_rebalance(ledger.get_portfolio_state(), close_quotes_T, d_t, deposit_amount=deposit, target_weights=weights, config=rebalance_cfg)`.
   - On execution day `d_{t+1}` (`Open[d_{t+1}]`):
     - Call `ledger.record_cash_deposit(d_{t+1}, deposit, external_ref=f"sim-dep-{d_{t+1}.isoformat()}")` first.
     - Execute `plan.buy_tickets` sequentially in exact plan order using `Open[d_{t+1}]`:
       `exec_price = round(Open[d_{t+1}] * (1.0 + cfg.buy_slippage_bps / 10_000.0), 2)`.
       Adjust `shares = ticket.shares` downward cleanly **if** an overnight gap-up pushes `shares * exec_price + stat_cost > available_cash`: compute largest `adj_shares <= ticket.shares` fitting `available_cash` (`allow_negative_cash=False` ALWAYS holds cleanly; skip ticket only if `adj_shares == 0`, recording overnight-gap slip/skip counters).
       Call `ledger.record_fill(FillRequest(d_{t+1}, sym, "BUY", shares=adj_shares, fill_price=exec_price, statutory_cost=stat_cost, ...), allow_negative_cash=False)`.
     - Next (AFTER all `T+1` BUYs) execute `plan.trim_tickets` on `d_{t+1}` at `round(Open[d_{t+1}] * (1.0 - cfg.sell_slippage_bps / 10_000.0), 2)`.
3. **Mid-March Section 112A `d_t` Close -> `d_{t+1}` Open SELL -> `d_{t+2}` Open REBUY (`enable_march_harvest=True`):**
   - Once per FY on the designated March bar `d_t` (`month == 3 and day >= 15`, requiring `t + 2 <= N` within the same FY `indian_fy(d_{t+2}) == indian_fy(d_t)`!):
     - Call `plan_march_harvest(ledger, close_quotes_T, d_t, external_ltcg_used=..., require_live_quotes=False, next_trading_date=d_{t+2})`.
     - Execute `SELL` legs at `Open[d_{t+1}]` (using `sell_slippage_bps`, `sell_statutory_bps`, `sell_dp_fee`), then execute exact-symbol `REBUY` legs on `d_{t+2}` at `Open[d_{t+2}]` (`buy_slippage_bps`, `buy_statutory_bps`), clipping `rebuy_shares <= leg.shares` downward only if overnight gap + statutory/DP friction leaves `cash_balance < rebuy_cost` (`allow_negative_cash=False`), retaining unspent residual cash cleanly in ledger.

### 3. Terminal Full Exit Liquidation & Quantitative Metrics (`metrics.py`, `benchmarks.py`)

- **Terminal Liquidation Audit (`LiquidationAudit` at final bar `d_N`):**
  - Liquidate EVERY open holding at `Close[d_N]` less `sell_slippage_bps`, `sell_statutory_bps`, and `sell_dp_fee` per held symbol using `ledger.record_fill(..., side="SELL")` inside the `:memory:` simulation ledger.
  - Compute final FY tax via `ledger.summarize_fy_taxes(final_fy, policy=tax_policy, external_ltcg_used=external_ltcg_used)`.
  - Report:
    - `gross_liquidation_value`, `total_contributed_capital` (`initial_seed + sum(deposits)`), `interim_fy_taxes_paid`, `unpaid_tax_liability`, `terminal_exit_tax`, `total_lifetime_tax`, `net_after_tax_wealth` (`gross_liquidation_value - terminal_exit_tax - unpaid_tax_liability`), `pre_tax_xirr`, `after_tax_xirr`, `twr_cagr`, `max_drawdown`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `turnover_ratio`, and `[PROXY_HISTORY]` label / provenance tuple!
- **Matched-Cashflow TRI Benchmarks (`benchmarks.py`):**
  - On the EXACT same cash deposit dates (`d_1, ...`) and same `deposit` amounts (`initial_seed`, `monthly_deposit`), deploy `100%` into continuous fractional TRI units (`units = investable_cash / (Open_T1 * (1 + slippage_bps/10_000 + statutory_bps/10_000))`) evaluated with FIFO `tax_ledger.tax_rules` (`is_long_term`, `indian_fy`, `compute_fy_tax_summary` under `TaxCategory.EQUITY_112A` Sec 112A at final exit `d_N`), guaranteeing apples-to-apples after-tax XIRR, TWR CAGR, Max DD, and Sharpe comparison against `NIFTY50_TRI` and `NIFTYNEXT50_TRI` with zero artificial index-point integer drag.

### 4. Mandatory 1:1 Parity Guarantee (`tests/test_parity.py`)

- Exercises `handoff_cli.service` (configured with matching mock prices & live-tagged test quotes) alongside `backtest_audit.engine.run_backtest(...)` over identical dates, lots, deposits, target variants, LTCG trims, and March harvest scenarios.
- Asserts bit-exact equality on generated ticket symbol/action/shares, FIFO realized gains, final holdings, FY tax liabilities, and final cash balance (`0` divergence permitted per `CONSTRAINTS.md`).

## Code Style

```python
def compute_xirr(cashflows: Sequence[tuple[date, float]]) -> float:
    """Solve Act/365.25 money-weighted annualized return (XIRR) via bracketed Newton/bisection."""
    ...
```

- Zero mutation of `HistoricalSeries.bars` inputs; fresh `SqliteTaxLedger(":memory:")` per run; explicit `round(..., 2)` monetary consistency matching `rebalancer` and `handoff-cli`.

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% deterministic/offline with synthetic OHLCV DataFrames injected via fake `HistoricalDataStore` (never hitting Yahoo/NSE/Angel APIs or `data/live/`).
- **Test Levels:**
  1. `test_backtest_audit.py`: XIRR (verified against known analytical IRR), cashflow-adjusted TWR invariance under monthly SIP deposits, overnight gap share clamp under `allow_negative_cash=False`, internal vs tracked FY tax accounting, March harvest `T+1` SELL -> `T+2` REBUY non-netting execution, `[PROXY_HISTORY]` vs `live_only` metadata propagation, terminal liquidation tax math, `default_liquidcase` vs `gilt_split_10`, and TRI benchmark comparisons.
  2. `test_parity.py`: End-to-end 1:1 equality proof between `handoff_cli.service` and `backtest_audit.engine` across multi-month SIP + trim + March harvest + terminal tax audit.

## Boundaries

- **Always:** Execute trading/FIFO/tax logic strictly through `rebalancer` and `tax-ledger`; label any `[PROXY_HISTORY]` span prominently in every returned `BacktestResult` and report; compare equity sleeves strictly against TRI benchmarks (`NIFTY50_TRI`, `NIFTYNEXT50_TRI`).
- **Ask first:** Adding new strategy variants (e.g., tactical switches — permanently banned for Prism-V2), modifying XIRR day-count conventions, or persisting report artifacts automatically into repo root.
- **Never:** Re-implement private FIFO/tax/rebalancing math inside `backtest_audit`; compare against Price Return `^NSEI`; extrapolate backtest metrics from stale or unlabelled proxy spans; read/write production SQLite DBs during tests.

## Success Criteria

1. `run_backtest` runs full A/B variants (`default_liquidcase` vs `gilt_split_10`, `enable_ltcg_trim=True/False`, `enable_march_harvest=True/False`) across `live_only` and `[PROXY_HISTORY]` spans without custom shadow FIFO or rebalance loops.
2. `T` Close signal -> `T+1` Open execution cleanly adapts to overnight price gaps while guaranteeing `allow_negative_cash=False` throughout.
3. Cashflow-adjusted TWR risk metrics, Pre-Tax/After-Tax XIRR, terminal liquidation tax, and matched-cashflow `NIFTY50_TRI` / `NIFTYNEXT50_TRI` baselines compute accurately.
4. `tests/test_parity.py` proves 0-divergence 1:1 parity with `handoff-cli`, and `ruff`, `mypy --strict`, `pytest --cov` (`>= 80%` branch coverage, `<= 30s` runtime), and `floor_guard.py` pass cleanly.

## Out of Scope (Deferred)

- Monte Carlo bootstrap / synthetic price path generation (`GEMINI.md` bans synthetic prices).
- Live multi-threaded parameter grid-search sweeps (not needed for strictly passive structural rebalancing).

## Open Questions

*(All Phase 1 open questions resolved 2026-12-27: `tax_settlement_mode="internal_cash"` backed by `record_tax_payment` + `unpaid_tax_liability`, continuous fractional TRI units with Sec 112A terminal liquidation, `python -m prism_v2.backtest_audit` CLI entrypoint, exact start-of-day Daily TWR formula `r_{t+1} = (NAV[t+1] + tax_outflow[t+1]) / (NAV[t] + inflow[t+1]) - 1.0`, and deterministic `initial_seed` schedule.)*
