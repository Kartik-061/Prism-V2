# Spec: tax-ledger — V1

**Capability Map Ref:** [capability-map.md](file:///e:/Project%20CODEX/Prism-V2/spec/capability-map.md) (`tax-ledger`)  
**Depends On:** [SPEC-market-data.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-market-data.md) (`market-data`)  
**Status:** Approved (Phase 1 Spec Approved — Ready for Phase 2/3 Plan & Tasks)

## Objective

Provide Prism-V2's deterministic SQLite FIFO tax-lot ledger, Indian Finance Act capital-gains computation engine, existing Demat lot importer, and mid-March Section 112A `₹1.25L` LTCG tax-gain harvesting planner (`T+1` delivery-safe sell -> rebuy workflow).

This module fixes four Prism-V1 defects:
1. Replacing V1's `holding_days >= 365` bug (`tax_audit.py`, `prism_backtest.py`) with exact Indian calendar-anniversary arithmetic (`sold_date > acquired_date + relativedelta(years=1)` so leap years and exact 1-year boundaries are classified accurately).
2. Separating `EQUITY_112A` (`NIFTYBEES`, `JUNIORBEES`), `PRECIOUS_METAL` (`GOLDBEES`, `SILVERBEES`), `OVERSEAS_ETF` (`MON100`), and `DEBT_50AA` (`LIQUIDCASE`, `GILT5YBEES`) tax treatments instead of V1's simplified 2-bucket `EQUITY` vs `NON_EQUITY` shortcut (missing slab STCG on Precious Metals/Overseas ETFs and always-slab Sec 50AA on Debt ETFs).
3. Eliminating same-day same-ISIN harvest netting risk by enforcing a two-day `T+1` harvest plan (`Day T` CNC sell -> `Day T+1` exact-symbol CNC rebuy after delivery/proceeds clear cleanly).
4. Tracking cumulative realized FY equity LTCG + user `--ltcg-used` external headroom + uninvested `cash_balance` atomically in SQLite with strict `tmp_path`/`:memory:` test isolation (zero production CSV/DB pollution).

## Tech Stack

- **Language:** Python 3.13+
- **Storage:** Python stdlib `sqlite3` (`PRAGMA foreign_keys = ON`, `isolation_level = None` with explicit `BEGIN IMMEDIATE`, `WAL` on file-backed DBs and skipped on `:memory:`, `.close()` + context manager support)
- **Date & Tax Math:** `python-dateutil>=2.9.0` (`relativedelta`), stdlib `dataclasses`, `hashlib` (SHA-256 `payload_hash`), `datetime.date`
- **Upstream Contract:** `prism_v2.market_data` (`TaxCategory`, `QuoteSnapshot`, `QuoteSource`, `get_instrument`, `normalize_symbol`)

## Commands

```powershell
# Lint and strict static type checks
.venv\Scripts\ruff.exe check src tests scripts
.venv\Scripts\mypy.exe --strict src scripts

# Module unit, FIFO, tax-law, and T+1 harvest tests (tmp_path / :memory: only)
.venv\Scripts\pytest.exe tests/test_tax_ledger.py tests/test_tax_rules.py tests/test_harvester.py --cov=src/prism_v2/tax_ledger --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/prism_v2/
  tax_ledger/
    __init__.py         # Public boundary exports for rebalancer, handoff-cli, backtest-audit
    contracts.py        # Typed dataclasses, enums, TaxLedgerError hierarchy
    tax_rules.py        # Calendar anniversary, Indian FY helpers, deterministic loss-offset & cess engine
    sqlite_store.py     # Atomic SQLite FIFO lot store, cash ledger, Demat importer, idempotency_keys, harvest_plans
    harvester.py        # Mid-March Sec 112A ₹1.25L T+1 sell->rebuy harvest planner
tests/
  test_tax_rules.py     # Leap-year anniversary, FY boundaries, loss-offset priority, 4-category tax & cess math
  test_tax_ledger.py    # SQLite FIFO matching, chronological guard, rollback, SHA-256 idempotency, cash, lot import
  test_harvester.py     # March ₹1.25L cap, min_ticket + min_tax_saved gates, lot ordering, T+1 non-netting tickets
```

## Public Boundary Contracts (`contracts.py`, `tax_rules.py`, `sqlite_store.py`, `harvester.py`)

### 1. Tax & Holding Period Rules (`tax_rules.py`)

- **Financial Year Helper (`indian_fy(trade_date: date) -> str`):**
  - April 1 through March 31 (`2026-04-01` .. `2027-03-31` -> `"FY2026-27"`).
- **Exact Holding Period (`is_long_term(acquired_date: date, sold_date: date) -> bool`):**
  - Raises `TaxValidationError` if `sold_date < acquired_date`.
  - Returns `sold_date > (acquired_date + relativedelta(years=1))`.
  - Example: bought `2025-03-15` -> selling on `2026-03-15` is **STCG** (`False`); selling on `2026-03-16` is **LTCG** (`True`). Bought on leap day `2024-02-29` -> `2024-02-29 + relativedelta(years=1) == 2025-02-28`, so selling on `2025-03-01` is **LTCG** (`True`).
- **Asset-Class Tax Matrix (`TaxPolicy`, default `marginal_slab_rate=0.30`, `cess_rate=0.04`, `sec112a_annual_exemption=125_000.0`):**

| `TaxCategory` | Holding `<= 12m` (`STCG`) | Holding `> 12m` (`LTCG`) | Annual ₹1.25L Exemption | Effective Cess |
|---|---|---|---|---|
| `EQUITY_112A` (`NIFTYBEES`, `JUNIORBEES`) | `20.0%` | `12.5%` | Yes (shared FY aggregate) | `+4%` (`* 1.04`) |
| `PRECIOUS_METAL` (`GOLDBEES`, `SILVERBEES`) | Marginal slab (`30.0%`) | `12.5%` | No | `+4%` (`* 1.04`) |
| `OVERSEAS_ETF` (`MON100`) | Marginal slab (`30.0%`) | `12.5%` | No | `+4%` (`* 1.04`) |
| `DEBT_50AA` (`LIQUIDCASE`, `GILT5YBEES`) | Marginal slab (`30.0%`) | Marginal slab (`30.0%`) | No | `+4%` (`* 1.04`) |

- **Deterministic Intra-Year Loss-Offset Priority (`compute_fy_tax_summary(...)`):**
  1. Aggregate raw realized gains into four FY buckets: `eq_112a_ltcg`, `eq_112a_stcg`, `other_ltcg`, `slab_gains`.
  2. **STCL Offset Priority** (from negative `slab_gains` / `eq_112a_stcg`, highest-taxed gains first):
     `slab_gains (30%)` → `eq_112a_stcg (20%)` → `other_ltcg (12.5% non-exempt)` → `eq_112a_ltcg (12.5% above ₹1.25L)`.
     Any unabsorbed negative STCG/slab pool becomes `carry_forward_stcl` (`>= 0.0`).
  3. **LTCL Cross-Offset** (LTCG losses NEVER offset STCG or `slab_gains`):
     `other_ltcg <-> eq_112a_ltcg` mutually absorb any negative LTCG balance. Any unabsorbed negative LTCG pool becomes `carry_forward_ltcl` (`>= 0.0`).
  4. Apply `remaining_sec112a_exemption = max(0.0, 125_000.0 - external_ltcg_used)` and `taxable_eq_ltcg = max(0.0, net_eq_112a_ltcg - remaining_sec112a_exemption)`.
  5. Compute `base_tax = net_slab * marginal_slab_rate + net_eq_stcg * 0.20 + (net_other_ltcg + taxable_eq_ltcg) * 0.125`, `cess = base_tax * cess_rate`, `total_tax = base_tax + cess`.

### 2. SQLite FIFO Lot Store (`sqlite_store.py`)

- **Error Hierarchy (`TaxLedgerError`):**
  - `TaxValidationError(code="TAX_VALIDATION_ERROR")`
  - `InsufficientHoldingsError(code="INSUFFICIENT_HOLDINGS")`
  - `InsufficientCashError(code="INSUFFICIENT_CASH")`
  - `ChronologicalOrderError(code="CHRONOLOGICAL_ORDER_ERROR")`
  - `IdempotencyConflictError(code="IDEMPOTENCY_CONFLICT")`
- **Typed Models (`contracts.py`):**
  - `TaxLot(lot_id: int, symbol: str, acquired_date: date, original_shares: int, remaining_shares: int, unit_cost: float, tax_category: TaxCategory)`
  - `RealizedGainRecord(sell_tx_id: int, lot_id: int, symbol: str, acquired_date: date, sold_date: date, shares_sold: int, buy_unit_cost: float, sell_unit_net_price: float, gross_gain: float, is_long_term: bool, tax_category: TaxCategory, financial_year: str)`
  - `PortfolioState(holdings: dict[str, int], cash_balance: float, open_lots: tuple[TaxLot, ...], fy_realized_eq_ltcg: dict[str, float])`
  - `FillRequest(trade_date: date, symbol: str, side: Literal["BUY", "SELL"], shares: int, fill_price: float, statutory_cost: float = 0.0, external_ref: str | None = None, notes: str = "")`
    - *Sec 48 cost note:* `statutory_cost` represents caller-supplied Sec 48 deductible transaction costs (e.g., brokerage, exchange/SEBI fees, stamp duty/DP charges; excluding non-deductible STT when caller strips STT).
  - `DematLotImport(symbol: str, acquired_date: date, shares: int, unit_cost: float, notes: str = "")`
- **Lifecycle & Concurrency (`SqliteTaxLedger`):**
  - Accepts `db_path: Path | str = ":memory:"`.
  - Implements `.close()` and `__enter__` / `__exit__` context manager protocol.
  - Configures `isolation_level = None`, executes `PRAGMA foreign_keys = ON`, and sets `PRAGMA journal_mode = WAL` **only** when `db_path != ":memory:"`.
  - Executes all mutations inside explicit `BEGIN IMMEDIATE ... COMMIT` (rolling back cleanly on any exception).
- **Core Operations on `SqliteTaxLedger` (shared 1:1 by `handoff-cli` and `backtest-audit`):**
  - `record_cash_deposit(tx_date: date, amount: float, *, external_ref: str | None = None) -> int`:
    - Validates `amount > 0` and finite (`TaxValidationError`).
    - Enforces `external_ref` + SHA-256 `payload_hash` idempotency (`IdempotencyConflictError` on mismatch; returns original `tx_id` on identical retry).
  - `record_fill(fill: FillRequest, *, allow_negative_cash: bool = False) -> list[RealizedGainRecord]`:
    - Validates `shares > 0`, `fill_price > 0` (finite), `statutory_cost >= 0` (finite), canonical `normalize_symbol(fill.symbol)`.
    - Enforces `external_ref` + SHA-256 `payload_hash` idempotency via `idempotency_keys` table: mismatched payload raises `IdempotencyConflictError`; identical retry returns saved `list[RealizedGainRecord]` (`[]` for `BUY`) without mutating SQLite.
    - **`BUY`:** Checks `cash_balance >= (shares * fill_price + statutory_cost)` unless `allow_negative_cash=True` (else raises `InsufficientCashError`). Computes `unit_cost = (shares * fill_price + statutory_cost) / shares`, inserts `transactions` + `lots`, decrements `cash_balance`.
    - **`SELL`:** Verifies `sum(open_lots.remaining_shares) >= shares` (else `InsufficientHoldingsError`). Computes `sell_unit_net_price = (fill.shares * fill.fill_price - fill.statutory_cost) / fill.shares` (prorating `statutory_cost` uniformly per share across multi-lot fills). Consumes open lots in strict FIFO order `(acquired_date ASC, id ASC)`. For each consumed lot, verifies `lot.acquired_date <= fill.trade_date` (else raises `ChronologicalOrderError` and rolls back). Records `RealizedGainRecord` rows and adds `(fill.shares * fill.fill_price - fill.statutory_cost)` to `cash_balance`.
  - `import_demat_lots(lots: Sequence[DematLotImport], *, external_ref: str | None = None, as_of_date: date | None = None) -> int`:
    - Atomic bulk import validating `shares > 0`, finite `unit_cost > 0`, `acquired_date <= (as_of_date or date.today())`, canonical symbol normalization, and `external_ref` + SHA-256 `payload_hash` idempotency without altering `cash_balance`.
  - `get_portfolio_state() -> PortfolioState`
  - `get_holdings() -> dict[str, int]`
  - `get_eligible_ltcg_lots(symbol: str, as_of_date: date) -> tuple[TaxLot, ...]`
  - `summarize_fy_taxes(financial_year: str, *, policy: TaxPolicy | None = None, external_ltcg_used: float = 0.0) -> FyTaxSummary`

### 3. March Section 112A `T+1` Tax-Gain Harvester (`harvester.py`)

- `HarvestLeg(symbol: str, action: Literal["SELL", "REBUY"], scheduled_date: date, shares: int, limit_price: float, estimated_proceeds_or_cost: float, estimated_ltcg: float)`
- `HarvestPlan(financial_year: str, trigger_date: date, rebuy_date: date, headroom_remaining: float, expected_ltcg_harvested: float, legs: tuple[HarvestLeg, ...], warnings: tuple[str, ...])`
- `plan_march_harvest(ledger: SqliteTaxLedger, quotes: Mapping[str, QuoteSnapshot], as_of_date: date, *, external_ltcg_used: float = 0.0, min_ticket_value: float = 5000.0, min_tax_saved: float = 50.0, allow_small_harvest: bool = False, require_live_quotes: bool = True, next_trading_date: date | None = None) -> HarvestPlan`:
  1. Verifies quotes for `EQUITY_112A` symbols (`NIFTYBEES.NS`, `JUNIORBEES.NS`) have `ltp > 0` and (when `require_live_quotes=True`) `quote.source == QuoteSource.ANGEL_ONE_LIVE`.
  2. Computes conservative FY headroom: `headroom = max(0.0, 125_000.0 - external_ltcg_used - max(0.0, fy_realized_eq_ltcg))`.
  3. Collects all open `EQUITY_112A` lots where `is_long_term(lot.acquired_date, as_of_date)` is `True` and `quote.ltp > lot.unit_cost`, sorted deterministically by **`(acquired_date ASC, symbol ASC, lot_id ASC)`**.
  4. Accumulates integer shares across eligible lots up to `headroom` (without exceeding `headroom`), aggregating planned sell shares per symbol.
  5. Applies two viability gates per symbol sell leg:
     - **Scale gate:** If `not allow_small_harvest` and `sell_notional < min_ticket_value` (`₹5,000`), skip that symbol leg cleanly with an explicit warning.
     - **Net tax-benefit gate:** Compute `estimated_tax_saved = estimated_ltcg * 0.13` (`12.5% * 1.04`); if `estimated_tax_saved < min_tax_saved` (`₹50.0`), skip that symbol leg cleanly with a warning so micro-gains never burn Demat DP exit fees.
  6. Schedules paired **`Day T` SELL** + **`Day T+1` exact-symbol REBUY** legs (`rebuy_date = next_trading_date` if provided, else `_next_weekday(as_of_date)` with an explicit holiday-check warning in `HarvestPlan.warnings`). Never emits same-day same-ISIN buy+sell pairs.
  7. Supports persisting and transitioning `harvest_plans` rows (`PLANNED` -> `SOLD_AWAITING_REBUY` -> `COMPLETED` / `CANCELLED`) inside `SqliteTaxLedger`.

## Code Style

```python
from __future__ import annotations

from datetime import date
from dateutil.relativedelta import relativedelta


def is_long_term(acquired_date: date, sold_date: date) -> bool:
    """Return True strictly when holding exceeds 12 calendar months (> 1 year)."""
    if sold_date < acquired_date:
        raise TaxValidationError(
            f"sold_date ({sold_date}) cannot precede acquired_date ({acquired_date})"
        )
    return sold_date > (acquired_date + relativedelta(years=1))
```

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% isolated (`:memory:` and `tmp_path` SQLite files only).
- **Test Levels:**
  1. `test_tax_rules.py`: Exact 12-month boundary (`2025-03-15` -> `2026-03-15` STCG vs `2026-03-16` LTCG), leap-year `2024-02-29` (`2025-02-28` STCG vs `2025-03-01` LTCG), FY rollover (`2026-03-31` vs `2026-04-01`), deterministic STCL priority (`30% -> 20% -> 12.5% non-exempt -> 12.5% 112A`) & LTCL cross-offset (`other_ltcg <-> eq_112a_ltcg`, never STCG), carry-forward pools, and 4% cess.
  2. `test_tax_ledger.py`: `.close()` & context manager, `:memory:` skipping `WAL`, `PRAGMA foreign_keys = ON`, chronological SELL guard (`acquired_date > trade_date` -> `ChronologicalOrderError`), `InsufficientCashError` on BUY, `InsufficientHoldingsError` rollback, prorated `sell_unit_net_price` across multi-lot fills, `external_ref` + SHA-256 `payload_hash` idempotency across deposit/BUY/SELL/import (returning saved `RealizedGainRecord`s on SELL replay and raising `IdempotencyConflictError` on mismatch).
  3. `test_harvester.py`: Deterministic `(acquired_date, symbol, lot_id)` ordering, conservative headroom (`125_000 - external - max(0, realized)`), `min_ticket_value=5000.0` + `allow_small_harvest=True` + `min_tax_saved=50.0` gates, `require_live_quotes` rejecting `LOCAL_FALLBACK_STALE`, holiday warning when `next_trading_date is None`, and strict `SELL.scheduled_date < REBUY.scheduled_date` exact-symbol rebuy verification.

## Boundaries

- **Always:** Wrap multi-table SQLite mutations in `BEGIN IMMEDIATE` transactions; validate symbols via `market_data.normalize_symbol`; use `relativedelta(years=1)` strictly; enforce SHA-256 `payload_hash` idempotency; keep tests on `:memory:`/`tmp_path`.
- **Ask first:** Changing schema migrations for shipped production DBs, altering statutory tax rates/exemptions, or adding multi-PAN/family account grouping.
- **Never:** Mutate production `data/live/` SQLite during tests; emit same-day same-ISIN harvest sell+rebuy legs; use `>= 365` day approximations; allow unvalidated raw SQL string interpolation.

## Success Criteria

1. `is_long_term` passes exact 12-month boundary and leap-year tests (`2024-02-29` -> `2025-03-01` LTCG; `2025-03-15` -> `2026-03-15` STCG).
2. `SqliteTaxLedger` executes FIFO lot consumption atomically, enforces chronological SELL + cash/holdings checks, and honors `external_ref` + SHA-256 `payload_hash` idempotency across deposits, fills, and Demat lot imports.
3. Deterministic intra-year STCL/LTCL offset rules, all four `TaxCategory` regimes, and 4% cess compute accurately.
4. `plan_march_harvest` uses `(acquired_date, symbol, lot_id)` ordering, conservative headroom, `min_ticket_value` + `min_tax_saved` gates, `require_live_quotes`, holiday warning, and strict `T+1` exact-symbol `REBUY` scheduling.
5. `ruff`, `mypy --strict`, `pytest --cov` (`>= 80%` branch coverage, `<= 30s` total runtime), and `floor_guard.py` pass cleanly.

## Out of Scope (Deferred)

- Grandfathering pre-Jan-31-2018 equity LTCG acquisition costs.
- Automatic STT / CDSL DP fee calculation inside `tax-ledger` (handled by caller / `rebalancer` via `FillRequest.statutory_cost`).
- Multi-account / joint-holder DEMAT ledgers.

## Open Questions

*(All Phase 1 open questions resolved 2026-12-26: `min_ticket_value=5000.0` + `allow_small_harvest=False` + `min_tax_saved=50.0`, and strict exact-symbol `T+1` rebuy.)*
