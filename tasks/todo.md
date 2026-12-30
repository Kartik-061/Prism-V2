# Tasks: Module 6 — `etf-monitor`

**Plan Ref:** [tasks/plan.md](plan.md)  
**Spec Ref:** [spec/SPEC-etf-monitor.md](../spec/SPEC-etf-monitor.md)

*(Completed Modules 4 & 5 plan/todo history is archived cleanly in git history at `fa12e95`.)*

---

## Task 1: Promote public NSE helpers in `market_data.inav` & add `etf_monitor/contracts.py`

**Description:** Write TDD tests first for `normalize_nse_etf_symbol`, `MonitorThresholds` bounds, `DEFAULT_MONITOR_UNIVERSE`, and new public `market_data.inav` helpers, then expose clean public NSE URL/warmup/flag/symbol/session helpers in `market_data.inav` & `__init__.py` (reused by `Mon100InavClient`) and implement `src/prism_v2/etf_monitor/contracts.py`.

**Acceptance criteria:**
- [x] `market_data.inav` & `market_data.__init__` export `BROWSER_HEADERS`, `HTML_WARMUP_HEADERS`, `NSE_ETF_LIST_URL`, `NSE_ETF_HOME_URL`, `build_nse_quote_url`, `build_nse_quote_warmup_url`, `extract_nse_symbol`, `is_inav_flag_active`, and shared cookie-warmed NSE fetch helper without breaking `Mon100InavClient` behavior.
- [x] `normalize_nse_etf_symbol` strips `.NS`/`-EQ` cleanly and validates strictly against `^[A-Z0-9&-]{1,20}$` (rejecting empty/unsafe inputs with `MonitorValidationError`).
- [x] `MonitorThresholds` rejects negative/NaN/inf bounds cleanly; `DEFAULT_MONITOR_UNIVERSE` contains all 9 curated ETFs with `EtfCategory`.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_inav.py tests/test_etf_monitor.py -k "contract or normalize or helper"`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Completed `market-data` (`fa12e95`)

**Files likely touched:**
- `src/prism_v2/market_data/inav.py`
- `src/prism_v2/market_data/__init__.py`
- `src/prism_v2/etf_monitor/contracts.py`
- `tests/test_inav.py`
- `tests/test_etf_monitor.py`

**Estimated scope:** Medium (5 files)

---

## Task 2: Implement `etf_monitor` analyzer & NSE NextApi + `/api/etf` client

**Description:** Write TDD-first `MockTransport` tests in `tests/test_etf_monitor.py` covering captured `2026-12-30` payloads (`MON100`, `MAFANG`, `HNGSNGBEES` `inav=0`, `GILT5YBEES` `₹1.46 Cr`, crossed book, two-sided live book, post-close one-sided book, INR & impact-cost unit conversion, verdict precedence, and deterministic `/api/etf` discovery sorting `<= 25`), then implement `analyzer.py` and `client.py`.

**Acceptance criteria:**
- [x] `analyzer.py` collects exhaustive `reasons` and enforces strict verdict precedence `FETCH_FAILED > OVERPRICED_BLOCK > DISCOUNT_ALERT > ILLIQUID_OR_WIDE > UNVERIFIED_INAV > FAIR_LIQUID`.
- [x] Crossed books (`best_ask < best_bid`) trigger `CROSSED_ORDER_BOOK` (`ILLIQUID_OR_WIDE`); closed/one-sided books apply turnover/impact-cost checks only when two-sided spread is unavailable.
- [x] `client.py` enforces exact JSON units (`totalTradedValue` INR, `impactCost / 100.0`), isolates single-symbol failures into `FETCH_FAILED`, enforces `<= 25` NextApi discovery cap + polite delay, and never imports private `_` symbols or `angel_one`/`sqlite_store`.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_inav.py tests/test_etf_monitor.py`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Task 1

**Files likely touched:**
- `src/prism_v2/etf_monitor/analyzer.py`
- `src/prism_v2/etf_monitor/client.py`
- `tests/test_etf_monitor.py`

**Estimated scope:** Medium (3 files)

---

## Checkpoint 1: After Tasks 1–2 (`etf_monitor` Core Complete)
- [x] `tests/test_inav.py` & `tests/test_etf_monitor.py` pass cleanly (`MockTransport` only)
- [x] `ruff`, `mypy --strict`, and `scripts/floor_guard.py` pass cleanly

---

## Task 3: Implement table, formula-safe CSV, JSON, and single-file HTML renderers

**Description:** Write TDD tests in `tests/test_etf_monitor.py` (`tmp_path` only) covering verdict/premium sorting, explicit `[T-1 NAV]` separation, CSV append + header-once + formula-injection neutralization (`=`, `+`, `-`, `@`, `\t`, `\r`) + symlink safety, strict JSON (`allow_nan=False`), and XSS-escaped offline HTML snapshot output, then implement `src/prism_v2/etf_monitor/renderer.py`.

**Acceptance criteria:**
- [x] Terminal table never blends `t1_nav` into `live_inav` / `premium_pct`.
- [x] CSV history logger escapes formula-leading strings cleanly and refuses unsafe symlink targets.
- [x] Single-file `--html-out` snapshot escapes all untrusted exchange/error strings via `html.escape` and embeds zero external CDN/network URLs.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_etf_monitor.py -k "render or csv or html or json"`
- [x] `.venv\Scripts\ruff.exe check src tests scripts` and `.venv\Scripts\mypy.exe --strict src scripts` pass cleanly

**Dependencies:** Task 2

**Files likely touched:**
- `src/prism_v2/etf_monitor/renderer.py`
- `tests/test_etf_monitor.py`

**Estimated scope:** Small (2 files)

---

## Task 4: Wire standalone & unified CLI entrypoints and verify end-to-end

**Description:** Write CLI tests in `tests/test_etf_monitor.py` (with injected `httpx.MockTransport` & `tmp_path` only) covering `python -m prism_v2.etf_monitor`, `prism-monitor`, and `prism monitor`, `--symbols`, `--discover-top`, `--category`, `--log-csv`, `--html-out`, `--json`, and exit codes (`0`/`1`/`2`), then implement `etf_monitor/__init__.py`, `etf_monitor/__main__.py`, wire `monitor` forwarding cleanly in `handoff_cli/cli.py`, and register `prism-monitor` in `pyproject.toml`.

**Acceptance criteria:**
- [x] Both `prism-monitor` (`python -m prism_v2.etf_monitor`) and `prism monitor` run cleanly with zero Angel One config or SQLite DB (`tax_ledger` / `angel_one` / `rebalancer` not imported in `etf_monitor`).
- [x] CLI rejects invalid arguments/caps cleanly (`exit 1`) and returns `exit 2` if all requested symbols fail (`FETCH_FAILED`) or discovery hits `MonitorFetchError`.
- [x] Live read-only manual smoke check (`python -m prism_v2.etf_monitor`) succeeds against public NSE without credentials and without `RuntimeWarning`.

**Verification:**
- [x] Tests pass: `.venv\Scripts\pytest.exe tests/test_etf_monitor.py tests/test_handoff_cli.py`
- [x] Full suite & gates pass: `.venv\Scripts\ruff.exe check src tests scripts research`, `.venv\Scripts\mypy.exe --strict src scripts research`, `.venv\Scripts\python.exe scripts/floor_guard.py`, `.venv\Scripts\pytest.exe --cov=src/prism_v2 --cov-branch --cov-report=term-missing`

**Dependencies:** Task 3

**Files likely touched:**
- `src/prism_v2/etf_monitor/__init__.py`
- `src/prism_v2/etf_monitor/__main__.py`
- `src/prism_v2/handoff_cli/cli.py`
- `pyproject.toml`
- `tests/test_etf_monitor.py`

**Estimated scope:** Medium (5 files)

---

## Checkpoint 2: Module 6 Complete (Full Gate + Adversarial & Security Review)
- [x] Full offline suite (`pytest --cov=src/prism_v2 --cov-branch`, `<= 30s`, `>= 80%` diff coverage, baseline `>= 88.53%` held), `ruff`, `mypy --strict`, and `scripts/floor_guard.py` pass cleanly
- [x] Complete `doubt-driven-development` adversarial review + `security-and-hardening` audit, plus clean live read-only smoke run before committing on `main`
