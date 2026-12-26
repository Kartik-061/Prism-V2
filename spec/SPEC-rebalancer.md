# Spec: rebalancer — V1

**Capability Map Ref:** [capability-map.md](file:///e:/Project%20CODEX/Prism-V2/spec/capability-map.md) (`rebalancer`)  
**Depends On:** [SPEC-market-data.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-market-data.md) (`market-data`), [SPEC-tax-ledger.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-tax-ledger.md) (`tax-ledger`)  
**Status:** Approved (Phase 1 Spec Approved with Refinements & Resolved Open Questions — Ready for Phase 2/3 Plan & Tasks)

## Objective

Provide Prism-V2's pure, deterministic, zero-daemon threshold cash-flow rebalancing engine and market-microstructure guard layer, consumed **1:1** by both `handoff-cli` (live manual CNC LIMIT ticket generation) and `backtest-audit` (historical monthly SIP and exit-tax simulation).

This module operationalizes Project CODEX's structural findings while rejecting discredited timing rules:
1. **Strictly Passive Structural Allocation:** Zero moving-average switches (200-SMA/50-EMA) or momentum chasing (`Omni-Terminal` / `Sector-Terminal` negative results). Allocates monthly cash flows strictly by underweight deficit against strategic target weights (`±5%` absolute threshold band).
2. **`>= ₹5,000` Per-Ticket Greedy Chunking & Residual Carry-Forward:** Never emits sub-₹5,000 fractional dust tickets (`>= ₹5,000` per ETF ticket to limit fixed DP exit-fee drag). Allocates monthly cash into the top `1–3` most underweight guard-passing sleeves cleanly in whole shares and rolls integer-rounding residual cash forward into `cash_balance`.
3. **Zero-STCG +10% Trim Guard:** Freezes buys above `target + 5%`, never sells inside `target ± 5%`, and emits an optional hard risk-cap trim above `target + 10%` **only** when consecutive FIFO prefix shares are strictly LTCG (`is_long_term > 12 calendar months`, never triggering 31.2% slab STCG on Precious Metals/`MON100` or Debt ETFs).
4. **Fail-Closed `MON100` iNAV & Liquidity Guards:** Blocks `MON100.NS` buys if live premium exceeds `+2.5%` or iNAV is unavailable (zero synthetic estimate), and enforces bid-ask spread (`<= 0.35%`) and top-5 ask depth (`>= 2x` planned notional) before emitting live buy tickets.
5. **Dual Fixed-Income Variant Support:** Supports both the default 6-sleeve universe (`LIQUIDCASE.NS` 25%) and the `15% LIQUIDCASE.NS + 10% GILT5YBEES.NS` duration variant cleanly for `backtest-audit` parity comparison.

## Tech Stack

- **Language:** Python 3.13+
- **Dependencies:** Stdlib `math`, `dataclasses`, `datetime.date`, `types.MappingProxyType`, `collections.abc` (zero third-party runtime I/O or network dependencies — completely pure and synchronous)
- **Upstream Contracts:**
  - `prism_v2.market_data`: `QuoteSnapshot`, `QuoteSource`, `MarketDepth`, `INavSnapshot`, `INavSource`, `TaxCategory`, `get_instrument`, `get_default_target_weights`, `normalize_symbol`
  - `prism_v2.tax_ledger`: `PortfolioState`, `TaxLot`, `TaxPolicy`, `is_long_term`, `validate_exact_date`

## Commands

```powershell
# Lint and strict static type checks
.venv\Scripts\ruff.exe check src tests scripts
.venv\Scripts\mypy.exe --strict src scripts

# Module unit and boundary tests
.venv\Scripts\pytest.exe tests/test_rebalancer.py tests/test_guards.py --cov=src/prism_v2/rebalancer --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/prism_v2/
  rebalancer/
    __init__.py         # Public boundary exports consumed 1:1 by handoff-cli & backtest-audit
    contracts.py        # RebalanceError hierarchy, SleeveVariant, RebalanceConfig, GuardStatus, RebalanceTicket, RebalancePlan
    guards.py           # MON100 +2.5% iNAV premium blocker & <= 0.35% spread / >= 2x ask depth checks
    allocator.py        # Pure ±5% band allocator, target+5% freeze, target+10% LTCG trim, greedy >= ₹5,000 chunker
tests/
  test_guards.py        # Live quote source gate, MON100 iNAV fail-closed & +2.5% cap, spread <= 0.35%, 2x depth cap/block
  test_rebalancer.py    # Variants, ±5% freeze, +10% LTCG-only FIFO trim, 1-3 top underweight >= ₹5,000 chunking, cash roll-forward
```

## Public Boundary Contracts (`contracts.py`, `guards.py`, `allocator.py`)

### 1. Target Sleeve Variants (`contracts.py` & `allocator.py`)

- **Variant Type (`SleeveVariant = Literal["default_liquidcase", "gilt_split_10", "custom"]`):**
  - `resolve_target_weights(variant: SleeveVariant = "default_liquidcase", custom_weights: Mapping[str, float] | None = None) -> Mapping[str, float]`:
    - `"default_liquidcase"`: `{NIFTYBEES.NS: 0.250, JUNIORBEES.NS: 0.150, MON100.NS: 0.150, GOLDBEES.NS: 0.125, SILVERBEES.NS: 0.075, LIQUIDCASE.NS: 0.250}` (calls `get_default_target_weights()`).
    - `"gilt_split_10"`: `{NIFTYBEES.NS: 0.250, JUNIORBEES.NS: 0.150, MON100.NS: 0.150, GOLDBEES.NS: 0.125, SILVERBEES.NS: 0.075, LIQUIDCASE.NS: 0.150, GILT5YBEES.NS: 0.100}`.
    - `"custom"`: Normalizes keys via `normalize_symbol`, rejects `TaxCategory.NONE` benchmarks, rejects `bool`/non-finite/negative weights, verifies `abs(sum - 1.0) <= 1e-6`, and returns immutable `MappingProxyType`.

### 2. Configuration & Structured Exceptions (`contracts.py`)

- **Error Hierarchy (`RebalanceError(Exception)` -> `code`, `message`, `details`):**
  - `RebalanceValidationError(code="REBALANCE_VALIDATION_ERROR")`: Invalid config, `deposit_amount < 0`, non-exact date (`datetime`), invalid target weights, or missing/invalid symbol quote.
  - `QuoteSourceError(code="QUOTE_SOURCE_ERROR")`: Raised when `require_live_quotes=True` and any active sleeve's `QuoteSnapshot.source != QuoteSource.ANGEL_ONE_LIVE` or `ltp is None`.
- **`RebalanceConfig` (frozen dataclass with `__post_init__` validation rejecting `bool`, `NaN`/`inf`, and invalid cross-field/finite ranges: `0 < band_half_width < trim_trigger_width < 1`, `min_depth_multiple >= 1.0`, `sell_slippage_bps < 10_000.0`, `sell_statutory_bps < 10_000.0`, `max_spread_pct < 2.0`, sane non-negative caps on fees/bps/min_ticket_value, `1 <= max_tickets_per_cycle <= 50`):**
  - `min_ticket_value: float = 5_000.0` (`>= 0`)
  - `max_tickets_per_cycle: int = 3` (`>= 1`)
  - `band_half_width: float = 0.05` (absolute weight threshold; freeze buys above `target + 0.05`)
  - `trim_trigger_width: float = 0.10` (absolute weight cap; consider LTCG trim above `target + 0.10`)
  - `enable_ltcg_trim: bool = True` (disabled explicitly by `backtest-audit` when A/B benchmarking trim vs pure cash-flow throttling)
  - `max_mon100_premium: float = 0.025` (`+2.5%` iNAV cap)
  - `max_spread_pct: float = 0.0035` (`0.35%` bid-ask spread cap)
  - `min_depth_multiple: float = 2.0` (`top5_ask_notional >= 2.0 * planned_notional`, must be `>= 1.0`)
  - `buy_slippage_bps: float = 10.0` (`10 bps` passive limit collar / fill assumption)
  - `buy_statutory_bps: float = 1.5` (`1.5 bps` CNC delivery stamp + exchange + SEBI + GST)
  - `sell_slippage_bps: float = 10.0`
  - `sell_statutory_bps: float = 12.0` (exchange + SEBI + STT + GST estimate for trim tickets)
  - `sell_dp_fee: float = 15.93` (fixed CDSL DP per-ISIN sell fee for trim proceeds estimate)
  - `require_live_quotes: bool = True` (`False` permitted only for offline historical backtests)
  - `require_mon100_inav: bool = True` (`False` permitted only when backtest lacks historical iNAV series)
  - `require_depth_check: bool = True` (`False` permitted only for daily OHLCV backtests or explicit `--allow-missing-depth` CLI escape hatch)
- **Guard & Plan Output Dataclasses (`contracts.py`):**
  - `GuardStatus(symbol: str, allowed_to_buy: bool, block_reason: str | None, max_depth_capped_notional: float | None, spread_pct: float | None, top5_ask_notional: float | None, mon100_premium_pct: float | None, detail: str)`
  - `SleeveDiagnostics(symbol: str, target_weight: float, pre_shares: int, post_shares: int, ltp: float, pre_value: float, post_value: float, pre_weight: float, post_weight: float, deficit_inr: float, status: Literal["UNDERWEIGHT", "IN_BAND", "FROZEN_OVERWEIGHT", "TRIM_ELIGIBLE", "GUARD_BLOCKED"])`
  - `RebalanceTicket(symbol: str, action: Literal["BUY", "SELL"], shares: int, ltp: float, limit_price: float, trade_notional: float, estimated_statutory_cost: float, total_cash_impact: float, reason: str, expected_ltcg: float = 0.0)`
  - `RebalancePlan(as_of_date: date, target_weights: Mapping[str, float], total_nav_before: float, cash_before: float, deposit_amount: float, expected_cash_after: float, pending_settlement_cash: float, expected_post_nav: float, buy_tickets: tuple[RebalanceTicket, ...], trim_tickets: tuple[RebalanceTicket, ...], diagnostics: Mapping[str, SleeveDiagnostics], guards: Mapping[str, GuardStatus], warnings: tuple[str, ...])`
    - Note: `pending_settlement_cash = sum(t.trade_notional - t.estimated_statutory_cost for t in trim_tickets)`, and `expected_post_nav == sum(d.post_value for d in diagnostics.values()) + expected_cash_after + pending_settlement_cash`.

### 3. Market-Microstructure & iNAV Guards (`guards.py`)

- **Per-Symbol Live Quote Gate:**
  - Verify every active sleeve (`target_weight > 0`) plus any non-zero held symbol has a `QuoteSnapshot` with finite `ltp > 0.0` and key matching `normalize_symbol(snap.symbol)`.
  - When `require_live_quotes=True`: ANY symbol with `snap.source != QuoteSource.ANGEL_ONE_LIVE` raises `QuoteSourceError` immediately (no silent stale execution).
- **MON100 Fail-Closed iNAV Gate (`evaluate_buy_guard(...)`):**
  - Evaluated for `MON100.NS` when `require_mon100_inav=True`:
    - If `mon100_inav is None` or `mon100_inav.source == INavSource.UNAVAILABLE` or `mon100_inav.inav is None` or `mon100_inav.inav <= 0`: return `GuardStatus(allowed_to_buy=False, block_reason="MON100_INAV_UNAVAILABLE", ...)` (never synthesize iNAV; caller must supply manual iNAV or skip `MON100.NS`).
    - Compute `premium = (quote.ltp - mon100_inav.inav) / mon100_inav.inav`.
    - If `premium > config.max_mon100_premium` (`0.025`): return `GuardStatus(allowed_to_buy=False, block_reason="MON100_INAV_PREMIUM_EXCEEDED", mon100_premium_pct=premium, ...)`.
- **Spread & Top-5 Ask Depth Gate (`evaluate_buy_guard(...)`):**
  - Evaluated and populated in `guards` for **all active `target_weight > 0` sleeves** (`MappingProxyType[str, GuardStatus]`).
  - When `require_depth_check=True`:
    - If `quote.depth is None` or `quote.depth.spread_pct is None`: fail-closed cleanly with `block_reason="DEPTH_UNAVAILABLE"` and explicit warning (caller unlocks only via `--allow-missing-depth` mapped to `require_depth_check=False`).
    - If `quote.depth.spread_pct > config.max_spread_pct` (`0.0035`): return `GuardStatus(allowed_to_buy=False, block_reason="SPREAD_TOO_WIDE", ...)`.
    - Compute depth cap `max_depth_capped_notional = quote.depth.top5_ask_notional / config.min_depth_multiple`.
    - If `max_depth_capped_notional < config.min_ticket_value`: block buy immediately (`block_reason="INSUFFICIENT_ASK_DEPTH"`). Otherwise cap any allocated buy ticket for that sleeve to `max_depth_capped_notional` during water-fill chunking!

### 4. Passive Allocation, `+10%` LTCG-Only Trim & Water-Fill Chunker (`allocator.py`)

Given `state: PortfolioState`, `quotes: Mapping[str, QuoteSnapshot]`, `as_of_date: date`, `deposit_amount: float = 20_000.0`, `target_weights: Mapping[str, float] | None = None`, `mon100_inav: INavSnapshot | None = None`, `config: RebalanceConfig | None = None`:

1. **Validate Inputs & Empty-State Fast Path:**
   - Reject `bool`, `NaN`, `±inf`, `deposit_amount < 0.0`, `state.cash_balance < 0.0`, non-exact `as_of_date` (`datetime`), and invalid weights/quotes (`RebalanceValidationError` / `QuoteSourceError`).
   - Value **all** sleeves with `target_weight > 0` **plus** any non-zero held legacy/non-target sleeves (`target_weight == 0.0`, e.g., held `GILT5YBEES.NS` during `default_liquidcase` mode) inside NAV and `diagnostics` cleanly.
   - When `total_nav_before == 0.0 and deposit_amount == 0.0`: return clean zero-ticket `RebalancePlan` (`all weights 0.0`, `expected_cash_after=0.0`, `pending_settlement_cash=0.0`, `expected_post_nav=0.0`) with active-sleeve `guards` still populated.
2. **Pre-Rebalance & Post-Deposit Valuation:**
   - `pre_value[sym] = holdings.get(sym, 0) * quotes[sym].ltp`.
   - `total_assets_before = sum(pre_value.values())`, `total_nav_before = total_assets_before + state.cash_balance`.
   - `pre_weight[sym] = pre_value[sym] / total_nav_before` if `total_nav_before > 0` else `0.0`.
   - `post_deposit_nav = total_nav_before + deposit_amount` (`buy_budget = state.cash_balance + deposit_amount`).
3. **Optional `+10%` Hard Risk-Cap LTCG-Only Trim (`enable_ltcg_trim=True`):**
   - Triggered only when `post_deposit_nav > 0.0` and post-deposit weight `pre_value[sym] / post_deposit_nav > target_weight[sym] + config.trim_trigger_width` (`target + 0.10`), so fresh incoming SIP cash cures drift before forcing a taxable sell.
   - Determine maximum consecutive FIFO **LTCG-only** shares (`(lot.acquired_date, lot.lot_id)`): skip `TaxCategory.DEBT_50AA` / `TaxCategory.NONE` completely and stop cleanly at the **first** non-LTCG lot (`not is_long_term(lot.acquired_date, as_of_date)`).
   - Excess INR above upper neutral band (`trim_target = 0.0` for zero-target held sleeves, else `target_weight[sym] + config.band_half_width`): `excess_inr = pre_value[sym] - trim_target * post_deposit_nav`.
   - Size `desired_shares = min(consecutive_ltcg_shares, int(excess_inr // ltp))` and compute `sell_limit_price = max(0.01, round(ltp * (1.0 - config.sell_slippage_bps / 10_000.0), 2))`.
   - Compute `trade_notional = desired_shares * sell_limit_price`, `est_stat_cost = round(trade_notional * (config.sell_statutory_bps / 10_000.0) + config.sell_dp_fee, 2)`.
   - Emit SELL `RebalanceTicket` only if `desired_shares >= 1`, `trade_notional >= config.min_ticket_value`, **and** `trade_notional > est_stat_cost` (positive net proceeds). Compute `expected_ltcg` using `sell_unit_net_price = (trade_notional - est_stat_cost) / desired_shares` summed across the consumed consecutive FIFO LTCG lots (1:1 parity with `SqliteTaxLedger`). Else emit diagnostic warning and zero SELL ticket (`status` stays `"FROZEN_OVERWEIGHT"` when untrimmable Debt/STCG).
4. **Post-Trim Valuation & `+5%` Freeze:**
   - `trim_gross_removed = sum(t.shares * t.ltp for t in trim_tickets)`.
   - `pending_settlement_cash = sum(t.trade_notional - t.estimated_statutory_cost for t in trim_tickets)` (settled T+1 — NOT spent by same-day BUY tickets).
   - `target_nav_post = (total_assets_before - trim_gross_removed) + buy_budget + pending_settlement_cash`.
   - For each active sleeve (`target_weight > 0`, `remaining_val = pre_value[sym] - trim_shares[sym] * ltp`):
     - If `(pre_weight[sym] > target + config.band_half_width and remaining_val / target_nav_post > target)` or `remaining_val / target_nav_post > target + config.band_half_width`: mark `"FROZEN_OVERWEIGHT"` (`deficit = 0.0`, ineligible for buys).
     - Else `deficit = max(0.0, target_weight[sym] * target_nav_post - remaining_val)`.
     - If `not guard.allowed_to_buy`: mark `"GUARD_BLOCKED"` (`deficit > 0` preserved in diagnostics, excluded from buy candidate pool, warning appended).
5. **Water-Fill Greedy `1–3` Underweight `>= ₹5,000` Discrete Chunking:**
   - Rank guard-passing, non-frozen sleeves with `deficit > 0` deterministically by `(-deficit, -target_weight[sym], sym)`.
   - Skip any sleeve whose structural depth cap discretizes `< config.min_ticket_value` (`floor((depth_cap + 1e-9) / lp) * lp < min_ticket_value`) and promote the next ranked sleeve.
   - If `buy_budget < config.min_ticket_value` or `ranked` is empty: emit zero buy tickets, `expected_cash_after = buy_budget`.
   - Candidate count starts at `k = min(config.max_tickets_per_cycle, len(ranked), int(buy_budget // config.min_ticket_value))`.
   - Loop while `k >= 1`:
     - For each sleeve in `ranked[:k]`: `limit_price = max(0.01, round(ltp * (1 + buy_slippage_bps / 10_000), 2))`, `eff_unit_cost = limit_price * (1 + buy_statutory_bps / 10_000)`.
     - Build integer share caps (`max_shares_cap`): start from depth share cap (`floor((depth_cap + 1e-9) / lp)`); enable band share cap (`floor((band_room + 1e-9) / ltp)`) when `(total_assets_before >= 4 * config.min_ticket_value or buy_budget >= 20 * config.min_ticket_value)` and at least one sleeve in `ranked[:k]` has band room `>= config.min_ticket_value`. Skip & promote if a candidate's band cap discretizes `< min_ticket_value` before falling back to `k -= 1`.
     - **Water-fill surplus:** iteratively split remaining `buy_budget` across uncapped sleeves in `ranked[:k]` proportionally by `deficit_i`, pinning any sleeve hitting its cap and redistributing surplus cleanly among uncapped sleeves before finalizing `alloc_i`.
     - Convert `alloc_i` via `math.floor((alloc_i + 1e-9) / eff_unit_cost)` clamped directly to `max_shares_cap[sym]`, compute `estimated_statutory_cost = round(notional * (buy_statutory_bps / 10_000), 2)`, verify sequentially that `impact <= remaining_cash` (`remaining_cash -= impact`), and verify EVERY chosen sleeve satisfies `shares >= 1` and `notional >= config.min_ticket_value` (`₹5,000`). Shrink `k -= 1` only on proportional budget shortages.
   - `expected_cash_after` equals exact sequential `remaining_cash >= 0.0` matching `SqliteTaxLedger._execute_buy` 1:1, and `expected_post_nav = sum(d.post_value for d in diagnostics.values()) + expected_cash_after + pending_settlement_cash`.

## Code Style

```python
def compute_buy_limit_price(ltp: float, slippage_bps: float) -> float:
    """Compute discrete 2-decimal CNC buy limit price preserving >= 0.01 tick."""
    if not math.isfinite(ltp) or ltp <= 0.0:
        raise RebalanceValidationError(f"ltp must be finite and positive, got {ltp!r}")
    return round(ltp * (1.0 + slippage_bps / 10_000.0), 2)
```

- Pure functions (`allocator.py`, `guards.py`) take explicit inputs and never open SQLite files, mutate `PortfolioState`, call Angel One HTTP APIs, or log secrets.
- Every numerical parameter rejects `bool`, `NaN`, and `±inf`.

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), zero live network calls or broker dependencies.
- **Test Levels:**
  1. `test_guards.py`: `QuoteSourceError` on stale/offline quotes when `require_live_quotes=True`, `MON100` missing/manual/+2.49% pass vs +2.51% block, spread `0.35%` pass vs `0.36%` block, `depth=None` block, and `< 2x` top-5 ask depth block / partial cap.
  2. `test_rebalancer.py`:
     - Both `default_liquidcase` and `gilt_split_10` variants + invalid custom weights.
     - Day-1 empty portfolio `₹20,000` deposit greedy allocation into `>= ₹5,000` tickets with integer residual carried cleanly into `expected_cash_after`.
     - Sub-`₹5,000` deposit roll-forward (`₹3,500` -> 0 tickets -> `₹23,500` combined next month triggers buys).
     - Exact `+5%` buy-freeze boundary (`30.1%` on 25% target frozen) and `+10%` trim boundary (`35.1%` on 25% target emits SELL ticket **only** for consecutive `> 12m` FIFO LTCG lots, never Debt Sec 50AA or STCG lots).
     - End-to-end allocation simulation loop verifying zero negative cash, monotonic guard enforcement, and `expected_post_nav == sum(post_values) + expected_cash_after`.

## Boundaries

- **Always:** Validate symbols via `market_data.normalize_symbol`; enforce `>= ₹5,000` minimum buy/trim ticket size unless explicitly overridden in `RebalanceConfig`; preserve integer shares and `expected_cash_after >= 0.0`; reuse exact `rebalancer` functions from both `handoff-cli` and `backtest-audit`.
- **Ask first:** Changing strategic target weights, changing `±5%` / `+10%` threshold bands, changing `+2.5%` `MON100` iNAV cap, or loosening spread/depth caps.
- **Never:** Include SMA/EMA switching or momentum timing rules; place/dispatch broker orders; sell STCG or `DEBT_50AA` holdings in automated `+10%` trim checks; emit a synthetic `MON100` iNAV estimate.

## Success Criteria

1. `resolve_target_weights` validates both `default_liquidcase` (6 sleeves, 25% `LIQUIDCASE`) and `gilt_split_10` (`15% LIQUIDCASE + 10% GILT5YBEES`).
2. `evaluate_buy_guard` enforces `ANGEL_ONE_LIVE` per symbol, fail-closed `MON100` `+2.5%` iNAV gate, `<= 0.35%` spread, and `>= 2x` top-5 ask depth cap/blocker.
3. `plan_rebalance` enforces `±5%` buy-freeze, strictly-LTCG (`> 12m`) `+10%` trim check, greedy `1–3` underweight `>= ₹5,000` discrete allocation with zero sub-₹5,000 tickets, and exact `cash_balance` carry-forward.
4. `ruff`, `mypy --strict`, `pytest --cov` (`>= 80%` branch coverage, project baseline maintained `>= 86.10%` within `0.5%` tolerance), and `floor_guard.py` pass cleanly.

## Out of Scope (Deferred)

- Direct NSE holiday calendar network scraping (handled manually by user / `next_trading_date` CLI flag).
- Tax-loss harvesting automation outside March Sec 112A LTCG step-up.
- Multi-currency FX hedging for `MON100`.

## Open Questions

*(All Phase 1 open questions resolved 2026-12-26: trim target `target + 5%` with settled-only same-day `BUY` cash and `pending_settlement_cash` T+1 tracking, fail-closed `DEPTH_UNAVAILABLE` with `--allow-missing-depth` CLI escape hatch, and water-fill capping with uncapped surplus redistribution.)*
