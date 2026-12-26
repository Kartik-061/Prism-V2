# Constraints

Last reviewed: 2026-12-26 by Project CODEX

## Floor (always enforced, no setup required)

- No new suppression comments: `# noqa`, `# type: ignore`, `@ts-ignore`, `eslint-disable`, `nosemgrep`, `gitleaks:allow`, `# pragma: no cover`
- No unimplemented stubs: `raise NotImplementedError`, empty `except:` handlers, or `TODO`/`FIXME` placeholders in shipped modules
- No skipped or deleted tests: no `@pytest.mark.skip`, `@pytest.mark.xfail`, or removed assertions without a tracked exception
- No secrets in source, tests, or logs: `.env`, `*broker*.json`, `*credentials*`, `*token*.txt`, and `*.db` stay gitignored; `logzero` and `SmartApi` loggers are silenced before import/session creation so API keys, PINs, TOTPs, and JWTs never appear in logs
- Test filesystem isolation: zero unit or integration tests may read/write production SQLite DBs, CSVs, or cache directories (`tmp_path` or `:memory:` only)
- Read-only broker boundary: zero order-placement, order-modification, or GTT mutation calls (`placeOrder`, `modifyOrder`, `cancelOrder`, `gttCreateRule`) anywhere in the repository
- Bar immutability: this file does not get weakened to make a change pass

## Enforced with numbers

*(Module 1 gates active and proven against deliberate violations and clean controls on 2026-12-26; parity suite activates at Module 4/5.)*

| Dimension | Rule | Checked by | Runs at |
|---|---|---|---|
| Lint | Zero errors or warnings from project ruff rules | `uv run ruff check src tests` | every edit / task end |
| Types | Zero strict type errors across package source | `uv run mypy --strict src` | every edit / task end |
| Coverage (changed lines) | Changed lines >= 80% branch-covered | `uv run pytest --cov=src --cov-branch --cov-report=term-missing` | task end / CI |
| Test runtime budget | Full local test suite <= 30s (hard ceiling <= 90s) | `uv run pytest` | task end / CI |
| Shared-logic parity | Zero divergence between `handoff-cli` and `backtest-audit` on `rebalancer` and `tax-ledger` calls | `uv run pytest tests/test_parity.py` | task end / CI (from Module 4/5) |
| Secret & floor guard | Zero floor violations or leaked credentials in diff/logs | `python scripts/floor_guard.py` and `uv run pytest tests/test_security_logging.py` | every task |

### Rationale for Thresholds
- **Changed-line coverage >= 80%**: Forces thorough branch testing on FIFO tax boundaries, leap-year calendar anniversaries, iNAV blocking, and spread checks while permitting thin CLI formatting wrappers.
- **Test runtime <= 30s (ceiling <= 90s)**: Ensures all tests run completely offline with mocked network boundaries so verification is never bypassed.
- **Strict mypy + parity suite**: Prevents silent unit/float mismatches, phantom broker attributes (`is_mock`/`is_fallback` from V1), or drift between live SIP tickets and backtests.

## Measured, not yet enforced

| Metric | Today | Direction |
|---|---|---|
| Project line/branch coverage | 88.17% (Module 5 baseline; up from 87.67% Module 3 / 86.10% Module 2 / 83.88% Module 1) | must not fall (tolerance 0.5%) |

## Exceptions

| ID | Rule | Path | Reason | Owner | Expires |
|---|---|---|---|---|---|
| *(none)* | — | — | — | — | — |
