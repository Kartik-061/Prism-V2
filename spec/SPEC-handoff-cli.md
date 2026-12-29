# Spec: handoff-cli — V1

**Capability Map Ref:** [capability-map.md](file:///e:/Project%20CODEX/Prism-V2/spec/capability-map.md) (`handoff-cli`)  
**Depends On:** [SPEC-market-data.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-market-data.md) (`market-data`), [SPEC-tax-ledger.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-tax-ledger.md) (`tax-ledger`), [SPEC-rebalancer.md](file:///e:/Project%20CODEX/Prism-V2/spec/SPEC-rebalancer.md) (`rebalancer`)  
**Status:** Approved (Phase 1 Spec Approved with Resolved Open Questions & Composite Atomic Fill Refinement — Ready for Phase 2/3 Plan & Tasks)

## Objective

Provide Prism-V2's zero-daemon manual execution CLI (`prism` / `python -m prism_v2.handoff_cli`) that pulls read-only Angel One live quotes, 5-level NSE order-book depth, and `MON100` live iNAV, checks local SQLite FIFO tax lots, emits deterministic `>= ₹5,000` CNC **LIMIT** buy/trim/`T+1` harvest tickets, and records confirmed execution fills back into SQLite atomically.

This module enforces all live-operations safety rules from Project CODEX and SEBI's April 1, 2026 boundary:
1. **No Phantom Fallbacks:** Replaces Prism-V1's `is_mock` / `is_fallback` check (`prism_runner.py:44`) with an explicit mandatory **per-symbol Verification Banner** displaying `QuoteSnapshot.source`, `ltp`, `timestamp_ist`, `spread_pct`, `top5_ask_notional`, and `MON100` `INavSource` + premium %, failing closed whenever any active/held symbol lacks `QuoteSource.ANGEL_ONE_LIVE`.
2. **Zero Automated Order Dispatch:** Prints clear manual CNC LIMIT order tickets (`buy`, `trim`, `harvest sell/rebuy`) for human placement; never imports or invokes SmartAPI order-mutation APIs.
3. **Zero Same-Day Harvest Netting:** Surfaces open `SOLD_AWAITING_REBUY` Day `T+1` rebuy reminders prominently in both `harvest-march` and `status`, and supports `--harvest-plan-id` lifecycle completion on `record-fill`.
4. **Live/Test Isolation & Redacted Secrets:** Defaults production ledger path to gitignored `data/live/prism_ledger.db` (`--db` override), initializes credentials strictly via `AngelOneQuoteClient` log-suppressed session builder, and redacts sensitive fields from formatted CLI errors.

## Tech Stack

- **Language:** Python 3.13+
- **CLI Parsing & Formatting:** Python stdlib `argparse`, `csv`, `json`, `sys`, `pathlib.Path`, `dataclasses`, `datetime` (zero extra external runtime dependencies)
- **Console Entrypoint (`pyproject.toml`):** `prism = "prism_v2.handoff_cli.cli:main"` (`python -m prism_v2.handoff_cli`)
- **Upstream Orchestration Contracts:**
  - `prism_v2.market_data`: `AngelOneQuoteClient`, `Mon100InavClient`, `QuoteSnapshot`, `QuoteSource`, `INavSnapshot`, `INavSource`, `normalize_symbol`, `get_instrument`
  - `prism_v2.tax_ledger`: `SqliteTaxLedger`, `DematLotImport`, `FillRequest`, `PortfolioState`, `TaxPolicy`, `compute_fy_tax_summary`, `indian_fy`, `is_long_term`, `plan_march_harvest`
  - `prism_v2.rebalancer`: `RebalanceConfig`, `RebalancePlan`, `SleeveVariant`, `plan_rebalance`, `resolve_target_weights`

## Commands

```powershell
# Lint and strict static type checks
.venv\Scripts\ruff.exe check src tests scripts
.venv\Scripts\mypy.exe --strict src scripts

# Isolated CLI workflow & security tests (tmp_path DBs + injected mock providers only)
.venv\Scripts\pytest.exe tests/test_handoff_cli.py tests/test_security_logging.py --cov=src/prism_v2/handoff_cli --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/prism_v2/
  handoff_cli/
    __init__.py         # Public CLI entrypoint + injectable AppContext exports for testability & parity
    __main__.py         # Enables `python -m prism_v2.handoff_cli`
    context.py          # AppDeps factory, default live DB resolver, redacted error formatter
    formatter.py        # Verification banner, ticket table renderer, JSON serializer, open harvest reminder
    service.py          # Pure-boundary command handlers shared with parity tests (status, ticket, record-fill, import-lots, harvest-march)
    cli.py              # argparse CLI parser, exit codes (0=ok, 1=domain/validation error, 2=quote/guard block)
tests/
  test_handoff_cli.py   # Subcommands, banner/fail-closed gates, --harvest-plan-id, CSV import, secret redaction, tmp_path isolation
```

## Public Boundary Contracts (`context.py`, `formatter.py`, `service.py`, `cli.py`)

### 1. Default Storage & Dependency Injection (`context.py`)

- **Default DB Path:** `<project_root>/data/live/prism_ledger.db` (resolved cleanly at runtime; overridden via `--db <path>` or explicit injection in tests).
  - **Safety Invariant:** Tests MUST NEVER leave `--db` pointing at the default path (every test passes `tmp_path / "ledger.db"` or `":memory:"`).
- **Injectable Dependencies (`CliProviders` dataclass):**
  - Accepts custom `quote_client_factory`, `inav_client_factory`, `ledger_factory`, `today_fn: Callable[[], date]`, and `redact_secrets: Sequence[str]` so unit/integration/parity tests run 100% offline with zero live SmartAPI or HTTP calls.
- **Credential & Error Redaction (`format_safe_error`):**
  - Strips any configured API keys, client codes, PINs, TOTP secrets, JWT tokens, and bearer strings (including pre-init sibling repo secrets across `Prism-Terminal`, `Sector-Terminal`, and `Omni-Terminal`) and surfaces redacted broker `last_connect_error` / `last_quote_error` diagnostics safely when quotes degrade. Never logs raw credential objects.

### 2. Mandatory Per-Symbol Verification Banner (`formatter.py`)

Rendered before ANY `ticket` or `harvest-march` execution output (and optionally `status`):
- Lists each active/held symbol (`NIFTYBEES.NS`, `JUNIORBEES.NS`, `MON100.NS`, `GOLDBEES.NS`, `SILVERBEES.NS`, `LIQUIDCASE.NS`, plus held `GILT5YBEES.NS` / custom sleeves):
  `Symbol | LTP (₹) | Source | Timestamp (IST) | Spread (%) | Top-5 Ask (₹)`
- For `MON100.NS`, prints a dedicated iNAV line:
  `MON100 iNAV: ₹<inav> | Source: <INavSource> | Premium: <+/-pct%> (Cap: +2.50%)` (or `UNAVAILABLE` if failed).
- Prints explicit fail-closed status banner (`[VERIFIED LIVE: ALL SYMBOLS ANGEL_ONE_LIVE]` vs `[BLOCKED: STALE / UNAVAILABLE QUOTES]`).

### 3. CLI Commands & Flags (`service.py` & `cli.py`)

*(Requires small backward-compatible helper addition in `tax-ledger`: `SqliteTaxLedger.record_fill_atomic(...)` returning `(tx_id, realized_gains)` and wrapping deposit + BUY/SELL fill + optional `harvest_plan_id` transition inside a single `BEGIN IMMEDIATE` transaction so deposit/fill/transition never partially commit.)*

| Command | Arguments & Flags | Behavior & Exit Semantics |
|---|---|---|
| `deposit` | `--amount FLOAT` (required, `> 0`), `--date YYYY-MM-DD` (default IST today), `--external-ref STR`, `--notes STR`, `--db PATH` | Records a cash inflow (`< ₹5,000` roll-forward or bank deposit) cleanly into `SqliteTaxLedger.record_cash_deposit(...)` with SHA-256 `external_ref` idempotency and prints updated cash balance. |
| `status` | `--db PATH`, `--variant {default_liquidcase,gilt_split_10}`, `--fy FYYYYY-YY`, `--ltcg-used FLOAT`, `--offline`, `--config PATH`, `--no-sibling-config`, `--json` | Opens SQLite read/status view: prints holdings, open lot LTCG vs STCG breakdown per symbol, `cash_balance`, pending `SOLD_AWAITING_REBUY` harvest reminders (including custom `--db` when non-default), FY capital-gains summary (`Sec 112A` remaining headroom), and live drift weights (or holdings cost summary when `--offline`). |
| `ticket` | `--deposit FLOAT` (default `20000.0`), `--cash-already-deposited` (sets `deposit_amount=0.0`, sizing strictly from settled `state.cash_balance`), `--db PATH`, `--variant {default_liquidcase,gilt_split_10}`, `--mon100-inav FLOAT`, `--strict-inav` (exit `2` if `MON100` iNAV blocked), `--allow-missing-depth`, `--disable-ltcg-trim`, `--config PATH`, `--no-sibling-config`, `--json` | Fetches live quotes (`include_depth=True`) + `MON100` iNAV (`manual_override` if `--mon100-inav` given). Passes `state`, `quotes`, `deposit_amount` (`0.0` if `--cash-already-deposited`), `mon100_inav`, and `RebalanceConfig(require_depth_check=not allow_missing_depth, enable_ltcg_trim=not disable_ltcg_trim)` into `plan_rebalance(...)`. Prints Verification Banner first; exits `2` on `QuoteSourceError`, unoverridden active/candidate `DEPTH_UNAVAILABLE`, or `--strict-inav` block. Otherwise routes cash around `[BLOCKED: MON100]` (`exit 0`), redacts any file/session secrets across banners, `mon100_inav.error`, `plan.warnings`, and `--json`, and prints manual CNC **LIMIT** tickets (`>= ₹5,000`), `expected_cash_after`, and `pending_settlement_cash`. |
| `record-fill` | `--side {BUY,SELL}`, `--symbol STR`, `--shares INT`, `--price FLOAT`, `--date YYYY-MM-DD` (default IST today), `--statutory-cost FLOAT` (`0.0`), `--deposit FLOAT` (optional inflow committed atomically in same tx), `--external-ref STR`, `--harvest-plan-id INT`, `--notes STR`, `--allow-negative-cash`, `--db PATH` | Executes `SqliteTaxLedger.record_fill_atomic(...)` in a single `BEGIN IMMEDIATE` transaction: optionally credits `--deposit`, records the `BUY`/`SELL` returning `tx_id`, and transitions `--harvest-plan-id` (`mark_harvest_sold` on `SELL` / `mark_harvest_completed` on `BUY`) atomically with full rollback on any failure. |
| `import-lots` | `--csv PATH`, `--as-of YYYY-MM-DD`, `--external-ref STR`, `--db PATH` | Reads CSV columns `symbol,acquired_date,shares,unit_cost[,notes]` (strip/validate strict finite positive values and `YYYY-MM-DD` dates), rejects benchmark/invalid symbols or empty files (`exit 1`), and calls `ledger.import_demat_lots(...)` atomically. |
| `harvest-march` | `--date YYYY-MM-DD` (default IST today), `--next-trading-date YYYY-MM-DD`, `--ltcg-used FLOAT` (`0.0`), `--min-ticket-value FLOAT` (`5000.0`), `--min-tax-saved FLOAT` (`50.0`), `--allow-small-harvest`, `--save`, `--db PATH`, `--config PATH`, `--no-sibling-config`, `--json` | **First** checks `list_harvest_plans(status="SOLD_AWAITING_REBUY")` and prints prominent T+1 REBUY reminder banners (repeating `--db` for custom ledger paths). Fetches live Angel One quotes specifically for held `EQUITY_112A` symbols (`NIFTYBEES.NS`, `JUNIORBEES.NS`, `include_depth=False` — unrelated sleeves never block March equity harvesting), renders Verification Banner, calls `plan_march_harvest(..., require_live_quotes=True)`. If `--save` passed and legs exist, calls `save_harvest_plan(plan)` and prints created `plan_id`s for `record-fill --harvest-plan-id`. |

## Code Style

```python
def run_ticket_command(
    *,
    db_path: Path,
    deposit_amount: float = 20_000.0,
    variant: SleeveVariant = "default_liquidcase",
    mon100_inav_override: float | None = None,
    allow_missing_depth: bool = False,
    enable_ltcg_trim: bool = True,
    providers: CliProviders | None = None,
) -> tuple[RebalancePlan, dict[str, QuoteSnapshot], INavSnapshot]:
    """Orchestrate quote fetch, MON100 iNAV validation, and passive rebalance planning."""
    ...
```

- Clean separation between pure orchestration (`service.py`, returning typed results for `tests/test_parity.py`) and terminal I/O rendering (`formatter.py`, `cli.py`).
- All subprocess/CLI invocations sanitize sensitive tokens/strings and enforce non-zero exit codes on `QuoteSourceError`, `TaxLedgerError`, `RebalanceError`, or `MarketDataError`.

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% isolated on `tmp_path` + mocked `AngelOneQuoteClient` / `Mon100InavClient` (zero real broker logins, zero writes to `data/live/`).
- **Test Levels (`tests/test_handoff_cli.py`):**
  1. `ticket` verification banner & fail-closed tests (`LOCAL_FALLBACK_STALE` on 1 of 6 symbols aborts cleanly with exit code `2`; `DEPTH_UNAVAILABLE` blocked by default vs permitted under `--allow-missing-depth`; `--mon100-inav` override vs automatic iNAV block routing cash cleanly).
  2. `import-lots` CSV parsing, malformed row rejection, and idempotent replay (`--external-ref`).
  3. `record-fill` deposit pairing, `BUY`/`SELL` FIFO updates, idempotency replay, and `--harvest-plan-id` lifecycle (`PLANNED -> SOLD_AWAITING_REBUY -> COMPLETED`, rejecting same-day `REBUY`).
  4. `harvest-march` `SOLD_AWAITING_REBUY` reminder display, `--save` persistence, and cash-buffer/holiday warnings.
  5. Secret redaction verification ensuring CLI exception formatting & stdout/stderr never leak dummy `ANGEL_*` secrets when broker init/fetch errors occur.

## Boundaries

- **Always:** Print the per-symbol verification banner before any trade ticket; enforce `ANGEL_ONE_LIVE` per symbol before live `ticket` / `harvest-march`; isolate tests to `tmp_path`; redact credentials in error formatting.
- **Ask first:** Changing CLI command names/flags after shipping, adding broker order-placement integrations, or storing ledger state outside SQLite.
- **Never:** Allow `pytest` to touch `data/live/prism_ledger.db`; invoke SmartAPI order-mutation endpoints; execute same-day same-ISIN harvest sells and buys; swallow `QuoteSourceError` silently.

## Success Criteria

1. `prism ticket` fails closed whenever any active/held symbol lacks `ANGEL_ONE_LIVE` or live depth (unless `--allow-missing-depth`), renders the complete per-symbol verification banner, and invokes `rebalancer.plan_rebalance` directly.
2. `prism import-lots`, `prism record-fill` (with `--external-ref` and `--harvest-plan-id`), `prism status`, and `prism harvest-march` (including `SOLD_AWAITING_REBUY` T+1 reminders) execute atomically against `tmp_path` SQLite DBs cleanly.
3. Zero credential leakage in CLI stdout/stderr/logs under simulated SmartAPI auth and fetch failures (`test_handoff_cli.py` + `test_security_logging.py`).
4. `ruff`, `mypy --strict`, `pytest --cov` (`>= 80%` branch coverage, project baseline maintained), and `floor_guard.py` pass cleanly.

## Out of Scope (Deferred)

- Web dashboard / GUI or background daemon scheduler (`/cron` auto-polling).
- Interactive broker OAuth browser popups or broker CSV statement auto-sync.

## Open Questions

*(All Phase 1 open questions resolved 2026-12-27: dedicated `deposit` subcommand + `--deposit` on `record-fill` via atomic `record_fill_atomic`, `[BLOCKED: MON100]` exit `0` routing unless `--strict-inav`, `--cash-already-deposited` setting `deposit_amount=0.0`, and held `EQUITY_112A`-scoped quote fetch in `harvest-march`.)*
