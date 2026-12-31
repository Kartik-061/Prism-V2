# Prism-V2

[![CI](https://github.com/Kartik-061/Prism-V2/actions/workflows/ci.yml/badge.svg)](https://github.com/Kartik-061/Prism-V2/actions/workflows/ci.yml)

**Passive Multi-Asset ETF Rebalancer, SQLite FIFO Tax-Lot Ledger, and Manual CNC Execution Handoff CLI for Indian Markets**

Prism-V2 replaces discretionary fund picking and brittle moving-average timing rules with a strictly passive, tax-aware capital-allocation engine built for Indian ETF taxation, secondary-market liquidity microstructure, and manual limit-order execution. It reads live market quotes and 5-level order-book depth (without ever placing automated broker orders), checks real-time `MON100` overseas ETF premium against NSE iNAV, emits `>= ₹5,000` manual CNC LIMIT tickets, maintains an atomic SQLite FIFO tax-lot ledger across four Indian tax regimes, and tests parity between the live CLI and historical backtester.

> **Important Research & Risk Disclosure**
> - **Fail-Closed By Design:** Live `ticket` generation requires every active/held sleeve to verify `source == ANGEL_ONE_LIVE` and pass spread/depth checks (`<= 0.35%` spread, `>= 2.0x` top-5 ask depth). `MON100.NS` buys are automatically frozen above `+2.50%` over live NSE iNAV (never synthesized).
> - **Observed Empirical Results:** In 6-part stress testing (`research/robustness_report.md` — thresholds and results were committed together, so this is not pre-registered), Prism-V2 scored **4 / 6 PASS, 2 / 6 FAIL**. Over the `2011–2026` `[PROXY_HISTORY]` window, threshold `±5%` inflow throttling reduced drawdown (`-20.19%` vs `-22.02%`) and 15-year `-25%` drawdown tail probability vs a blind fixed-split SIP (`min=₹0`, no Rs 5,000 minimum order), while trailing on after-tax XIRR (`11.95%` vs `12.83%`, `-88 bps/yr`) and after-tax TWR Sharpe (`0.47` vs `0.52`).

---

## Architecture

Prism-V2 separates market boundaries, accounting, allocation logic, execution formatting, simulation, and public ETF monitoring into six strictly typed modules (`Python 3.13+`, `mypy --strict`, zero duplicated core logic):

```text
  [Angel One SmartAPI (Read-Only)]     [NSE NextApi iNAV]     [niftyindices TRI / yfinance]
                 |                             |                            |
                 +-----------------------------+----------------------------+
                                               |
                                               v
                                  +-------------------------+
                                  |       market-data       |
                                  | Universe, Quotes, iNAV, |
                                  |   TRI & [PROXY] Store   |
                                  +------------+------------+
                                               |
                         +---------------------+---------------------+
                         v                                           v
            +-------------------------+                 +-------------------------+
            |       tax-ledger        |                 |        rebalancer       |
            | Atomic SQLite FIFO Lots,| --------------> | +-5% Band, +10% Trim,   |
            | 4-Regime Tax + Mar 112A |                 | >= Rs.5k Water-Fill,    |
            +------------+------------+                 | Spread/Depth/iNAV Guard |
                         ^                              +------------+------------+
                         |                                           |
                         +---------------------+---------------------+
                                               |
                         +---------------------+---------------------+
                         v                                           v
            +-------------------------+                 +-------------------------+
            |       handoff-cli       | <==== 1:1 ====> |      backtest-audit     |
            | `prism` Manual CNC CLI  |    Parity       | T Close -> T+1 Open Sim |
            | Verification Banner     |    Suite        | Act/365.25 XIRR & TWR   |
            +------------+------------+                 +-------------------------+
                         ^
                         | (`prism monitor`)
            +------------+------------+
            |       etf-monitor       |  Zero Angel One Keys / Zero SQLite DB
            | NSE Live iNAV & Book,   |  <-- [NSE NextApi + /api/etf]
            | CSV Log & HTML Snapshot |
            +-------------------------+
```

### Design Boundaries
1. **Strictly Passive Core:** Rejects moving-average switches and dual-momentum rotation (which underperformed equal weight with higher churn and tax drag in sibling research).
2. **Exact Indian Capital-Gains Matrix:** Uses `dateutil.relativedelta(years=1)` calendar-anniversary LTCG checks (avoiding naive `>= 365` day bugs), 4 statutory regimes (`EQUITY_112A`, `PRECIOUS_METAL`, `OVERSEAS_ETF`, `DEBT_50AA` + 4% cess), deterministic intra-year STCL/LTCL offsets, and up to 8 FY loss carry-forwards.
3. **Zero Same-Day ISIN Harvest Netting:** The March Section 112A (`₹1.25L` LTCG exemption) harvester tracks `PLANNED -> SOLD_AWAITING_REBUY -> COMPLETED` across `Day T` sell and `Day T+1` exact-symbol rebuy legs.
4. **Zero-Leak Broker Boundary:** Read-only Angel One calls only (`getMarketData("FULL")`, `ltpData`, `getCandleData`); `logzero` and `SmartApi` loggers are suppressed before import/session creation, and CLI errors/JSON outputs scrub secret keys, PINs, TOTPs, and JWTs.

---

## Target Universe & Guards (`default_liquidcase`)

| Sleeve | Asset Class | Indian Tax Regime | Target Weight | Microstructure / Execution Guard |
|---|---|---|---:|---|
| `NIFTYBEES.NS` | Indian Large Cap Equity | `EQUITY_112A` (20% STCG, 12.5% LTCG > `₹1.25L`, +4% cess) | `25.0%` | `ANGEL_ONE_LIVE`, `<= 0.35%` spread, `>= 2x` top-5 ask depth |
| `JUNIORBEES.NS` | Indian Next-50 Equity | `EQUITY_112A` (20% STCG, 12.5% LTCG > `₹1.25L`, +4% cess) | `15.0%` | `ANGEL_ONE_LIVE`, `<= 0.35%` spread, `>= 2x` top-5 ask depth |
| `MON100.NS` | US Nasdaq-100 Overseas ETF | `OVERSEAS_ETF` (31.2% Slab STCG, 12.5% LTCG +4% cess) | `15.0%` | Live NSE iNAV gate: **blocks buys > `+2.50%` premium** |
| `GOLDBEES.NS` | Precious Metal (Gold) | `PRECIOUS_METAL` (31.2% Slab STCG, 12.5% LTCG +4% cess) | `12.5%` | `ANGEL_ONE_LIVE`, `<= 0.35%` spread, `>= 2x` top-5 ask depth |
| `SILVERBEES.NS` | Precious Metal (Silver) | `PRECIOUS_METAL` (31.2% Slab STCG, 12.5% LTCG +4% cess) | `7.5%` | `ANGEL_ONE_LIVE`, `<= 0.35%` spread, `>= 2x` top-5 ask depth |
| `LIQUIDCASE.NS` | Growth-NAV Fixed Income | `DEBT_50AA` (Always 31.2% Slab + Cess) | `25.0%` | Growth NAV (avoids daily IDCW clutter); depth/spread guarded |

*Optional candidate variant:* `--variant gilt_split_10` shifts `10.0%` from `LIQUIDCASE.NS` into `GILT5YBEES.NS` (`15% LIQUIDCASE + 10% GILT5YBEES`).

---

## Observed Live Market Smoke Check (`2026-12-29`, NSE Market Hours)

During a live read-only NSE smoke run of `prism ticket --deposit 20000`, NSE's real-time iNAV feed caught an elevated overseas ETF premium on `MON100.NS` and blocked the overpriced buy automatically:

```text
  PRISM-V2 QUOTE VERIFICATION BANNER
  -----------------------------------------------------------------------------------------
  All active symbols verified : QuoteSource == ANGEL_ONE_LIVE
  MON100.NS LTP               : ₹281.84
  MON100 iNAV                 : ₹255.84 | Source: NSE_INAV_LIVE | Premium: +10.16% (Cap: +2.50%)
  -----------------------------------------------------------------------------------------
  [BLOCKED: MON100] Premium +10.16% exceeds +2.50% cap -> routing funds to underweight sleeves
  PROPOSED BUY TICKETS (MANUAL CNC LIMIT BUY >= ₹5,000):
    BUY     84 x LIQUIDCASE.NS   | LIMIT ₹117.81
    BUY     34 x NIFTYBEES.NS    | LIMIT ₹287.63
  Cash Roll-Forward After Buys: ₹321.59
```

Broker log files (`logs/*/app.log`) remained **0 bytes** with zero credentials, PINs, or session tokens written to disk or stdout.

---

## Empirical Audit Scorecard (`4 / 6 PASS`, `2 / 6 FAIL`)

All figures below come directly from [research/robustness_report.md](research/robustness_report.md) using Prism-V2's shared engine and `SqliteTaxLedger` with **zero post-hoc weight tuning** *(note: thresholds and results were committed together, so this is not pre-registered)*.

### 1. Six-Part Stress-Test Scorecard

| Stress Check | Pass Threshold | Observed Result | Verdict |
|---|---|---|---|
| **1. Truncation / Zero Lookahead** | `0` signal/ticket mismatches on `bars.loc[:d_t]` | `0` mismatches (`25` SIP + `16` Harvest bars) | **PASS** |
| **2. Calendar Jitter (`bar` `1/5/10/15/20`)** | After-Tax XIRR spread `<= 0.50%`, DD spread `<= 1.50%` | XIRR spread `0.12%`, Max DD spread `0.17%` | **PASS** |
| **3. Friction `3x` Resilience** | `3x` slippage + statutory + DP fee drop `<= 0.40%/yr` | `-0.13%/yr` After-Tax XIRR impact (`Default` & `Gilt10`) | **PASS** |
| **4. Simple Baseline Justification** | Beat `NIFTY50_TRI` & `75/25` on After-Tax Sharpe & Max DD | Def (`0.47` / `-20.19%`) > N50 (`0.22` / `-38.28%`) & `75/25` (`0.18` / `-27.32%`) | **PASS** |
| **5. Rolling 5Y Cohort Resilience** | Sharpe win `>= 75%`, Worst XIRR `> +4%`, **Worst DD `> -22%`** | Sharpe win `88.5%` After-Tax, Worst XIRR `+4.17%`, **Worst DD `-22.33%`** | **FAIL** |
| **6. 15Y Monte Carlo Tail Risk (`10k` paths)** | `>= 95%` paths `> -25%` Max DD, `< 1%` deeper than `-30%` | **`90.51%` `> -25%`**, `1.75%` `< -30%` (`63`-day block bootstrap) | **FAIL** |

### 2. Extended Window & Blind-Split Ablation (`2011-03-29..2026-12-24`, `₹20,000/mo` SIP, `[PROXY_HISTORY]`)

| Strategy / Control | Pre XIRR | After XIRR | Max DD | After-TWR Sharpe | Exit Tax (`₹`) | Net Wealth (`₹`) |
|---|---:|---:|---:|---:|---:|---:|
| **Prism-V2 Default (`±5%` + Trim + Harvest)** | `12.91%` | `11.95%` | `-20.19%` | `0.47` | `967,685` | `10,591,543` |
| **Prism-V2 `Gilt Split 10%` Variant** | `13.02%` | `12.04%` | `-20.35%` | `0.48` | `997,950` | `10,675,690` |
| **Blind Fixed-Split (`min=₹0`, No Harvest)** | `13.87%` | `12.75%` | `-22.05%` | `0.52` | `1,227,471` | `11,393,270` |
| **Blind Fixed-Split (`min=₹0`, +March Harvest)** | `13.79%` | `12.83%` | `-22.02%` | `0.52` | `1,057,399` | `11,475,784` |
| **Lazy `75% NIFTY50_TRI + 25% LIQUIDCASE`** | `10.71%` | `9.87%` | `-27.32%` | `0.18` | `705,076` | `8,961,310` |
| **Benchmark: `NIFTY50_TRI`** | `12.12%` | `11.17%` | `-38.28%` | `0.22` | `888,799` | `9,866,686` |

### 3. Unproxied Live ETF Window (`2024-01-17..2026-12-24`, `₹20,000/mo` SIP, `LIVE_ETF`)

| Strategy / Benchmark | Pre XIRR | After XIRR | Max DD | After-TWR Sharpe | Net Wealth (`₹`) |
|---|---:|---:|---:|---:|---:|
| **Prism-V2 Default (`±5%` + Trim + Harvest)** | `10.27%` | `8.87%` | `-15.29%` | `0.49` | `821,138` |
| **Blind Fixed-Split (`min=₹0`, No Harvest)** | `9.82%` | `8.68%` | `-17.24%` | `0.46` | `818,889` |
| **Benchmark: `NIFTY50_TRI`** | `4.48%` | `4.28%` | `-15.35%` | `0.03` | `767,721` |

*Key empirical takeaway:* March Sec 112A harvesting reduced cumulative taxes (`₹1,227,471 -> ₹1,057,399` on Blind Fixed-Split) cleanly, and `±5%` rebalancing held drawdowns `-183 bps` shallower on `2011–2026` and `-195 bps` shallower on `2024–2026`. However, after-tax TWR Sharpe is `0.47` vs `0.52` for the blind fixed split, so the engine trails on both after-tax return (`-88 bps/yr`) and risk-adjusted return over `2011–2026`, winning only on drawdown and volatility. Note also that the `min=₹0` blind fixed-split control above has no Rs 5,000 minimum order (unlike Prism-V2's `>= ₹5,000` ticket gate; a Rs 5,000-bucketed blind control is also reported in [research/robustness_report.md](research/robustness_report.md)).

---

## Quick Start

### 1. Install Dependencies (`uv` + Python `3.13+`)

```bash
uv sync --extra dev
```

*(Zero broker credentials are required to run the full offline verification suite, `prism-monitor`, or `prism status --offline`.)*

### 2. Zero-Credential Public NSE ETF Premium & Liquidity Monitor

Inspect real-time NSE `LTP vs iNAV` premiums, bid-ask spreads, NSE impact cost, and daily turnover across overseas, precious-metal, fixed-income, and equity ETFs with **no broker keys or SQLite ledger**:

```bash
# Default curated 9-ETF watchlist (`prism-monitor`, `python -m prism_v2.etf_monitor`, or `prism monitor`)
uv run prism-monitor
uv run prism monitor --category overseas

# Screen NSE's 370+ ETFs and verify top-N live iNAVs (bounded <= 25 NextApi calls)
uv run prism-monitor --discover-top 12 --category overseas

# Append history log & export single-file offline HTML dashboard snapshot
uv run prism-monitor --log-csv data/live/etf_history.csv --html-out data/live/etf_monitor.html
```

Observed live output (`2026-12-30 17:25:07 IST`): `MAFANG` (`+35.90%`, `OVERPRICED_BLOCK`), `MON100` (`+9.50%`, `OVERPRICED_BLOCK`), `GILT5YBEES` (`₹1.46 Cr`, `ILLIQUID_OR_WIDE`), `HNGSNGBEES` (`inav=0` cleanly isolated as `STALE_T1_NAV_ONLY` + `TURNOVER_BELOW_MIN`), `GOLDBEES` (`-0.15%`, `FAIR_LIQUID`), `SILVERBEES` (`+0.64%`, `FAIR_LIQUID`), and `LIQUIDCASE` (`+0.00%`, `FAIR_LIQUID`).

### 3. Optional Live Read-Only Broker Setup & Portfolio CLI

For live NSE quotes and 5-level depth during market hours (`09:15–15:30 IST`), set environment variables (`ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_KEY`) or place a gitignored `config/broker_angel_one.json` locally and verify offline mode first:

```bash
# Inspect SQLite FIFO tax ledger & lot aging offline
uv run prism status --offline

# Generate manual CNC LIMIT tickets during NSE market hours (read-only quotes + MON100 iNAV)
uv run prism ticket --deposit 20000

# Override MON100 iNAV manually only if NSE endpoints are temporarily unavailable
uv run prism ticket --deposit 20000 --mon100-inav 255.84

# Commit confirmed Demat fill atomically (with optional deposit or T+1 harvest transition)
uv run prism record-fill --side BUY --symbol NIFTYBEES.NS --shares 34 --price 287.63 --deposit 20000 --external-ref sip-2026-12

# Import existing Demat FIFO lots from CSV (columns: symbol,acquired_date,shares,unit_cost[,notes])
uv run prism import-lots --csv path/to/holdings.csv --external-ref initial-demat

# Mid-March Sec 112A T+1 tax-gain harvest planner (Day T SELL -> Day T+1 exact REBUY)
uv run prism harvest-march --date 2027-03-15 --save

# Standalone backtest & exit-tax audit runner
uv run python -m prism_v2.backtest_audit --mode proxy_extended_2011 --deposit 20000
```

### 4. Run All Quality, Security & Parity Gates (Offline)

```bash
uv run ruff check src tests scripts research
uv run mypy --strict src scripts research
uv run python scripts/floor_guard.py
uv run pytest --cov=src/prism_v2 --cov-branch --cov-report=term-missing
```

*(Verified offline: `121` tests passing, `88.92%` branch+statement coverage, `mypy --strict` clean across `38` files, `ruff` clean, and zero `floor_guard.py` violations.)*

---

## Documentation & Specifications

- Full Quantitative & Engineering Report: [PRISM_V2_REPORT.md](PRISM_V2_REPORT.md)
- Phase 6B Robustness & Stress-Test Tables: [research/robustness_report.md](research/robustness_report.md)
- Quality Floor & Diff-Guard Rules: [CONSTRAINTS.md](CONSTRAINTS.md)
- Capability Map & Module Specs: [spec/capability-map.md](spec/capability-map.md), [spec/SPEC-market-data.md](spec/SPEC-market-data.md), [spec/SPEC-tax-ledger.md](spec/SPEC-tax-ledger.md), [spec/SPEC-rebalancer.md](spec/SPEC-rebalancer.md), [spec/SPEC-handoff-cli.md](spec/SPEC-handoff-cli.md), [spec/SPEC-backtest-audit.md](spec/SPEC-backtest-audit.md), [spec/SPEC-etf-monitor.md](spec/SPEC-etf-monitor.md)
